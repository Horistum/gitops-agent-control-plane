"""Isolated product checks. Never include these programs in investigation inputs."""
from .common import TEST_SCOPE, require

RUNNER = f"""import sys, unittest, xml.etree.ElementTree as ET
from pathlib import Path
from agent_pilot.product.tools.test import Report
sys.path.insert(0, str(Path('tests').resolve()))
modules = ['test_usage_core', 'test_workflow_core', 'test_control_core',
           'test_execution_core', 'test_verification_core']
for path in sorted([*Path('tests').glob('test_v4_*.py'), *Path('tests').glob('test_v5_*.py'),
                    *Path('.').glob({TEST_SCOPE!r})]):
    if not path.stem.isidentifier():
        raise ValueError('Tests must have importable module names')
    modules.append(path.stem)
suite = unittest.defaultTestLoader.loadTestsFromNames(modules)
result = Report()
suite.run(result)
Path('results').mkdir(exist_ok=True)
ET.ElementTree(result.suite).write('results/codex49-v8.xml', encoding='utf-8')
print('unittest', result.testsRun, 'failures', len(result.failures), 'errors', len(result.errors))
sys.exit(0 if result.testsRun and result.wasSuccessful() else 1)
"""


# A separate black-box acceptance check, never delivered as a role's answer.
# This standard V4 compatibility check is run on candidates and after each merge.
# The same probe can render real, stripped-down per-call metrics after the run.
CLI_PROBE = r'''import json,sys,secrets,subprocess,tempfile,re
from pathlib import Path
from control_plane_core import fingerprint
keys=("input_tokens","output_tokens","cached_input_tokens")
def exercise(rows):
    with tempfile.TemporaryDirectory() as folder:
        root=Path(folder)
        (root/"receipts").mkdir()
        refs={}
        for i,(role,u,error) in enumerate(rows):
            q={"kind":"model","run_id":"probe","turn":i,"payload":{"phase":role}}
            out={"usage":u,"provider":{"id":"private_slot_329"}}
            if error: out["protocol_error"]="invalid response"
            key=fingerprint(q)
            refs[key]={"kind":"model","output_hash":fingerprint(out)}
            (root/"receipts"/(key+".json")).write_text(json.dumps(dict(
                request=q,output=out,output_hash=fingerprint(out))))
        state=dict(schema=1,run_id="probe",model_calls=len(rows),revision=1,receipts=refs,
                   pending=None,policy={"reasoning":{"kind":"codex"}})
        (root/"state.json").write_text(json.dumps(state))
        def snap(): return {p:p.read_bytes() for p in root.rglob("*") if p.is_file()}
        before=snap()
        def cli(*args):
            return subprocess.check_output([sys.executable,"-B","-S","-m","agent_runtime",
                "usage","--state",folder,*args],text=True,timeout=12)
        doc=json.loads(cli())
        assert doc==json.loads(cli("--format","json"))
        table=cli("--format","table")
        assert snap()==before and table.strip() and "private_slot_329" not in table
        by=doc["by_role"]
        roles=sorted({r or "unknown" for r,_,_ in rows})
        assert sorted(by)==roles and doc["recorded_calls"]==len(rows)
        positions=[]
        for role in roles:
            group=[(u,e) for r,u,e in rows if (r or "unknown")==role]
            block=by[role]
            assert block["recorded_calls"]==len(group)
            assert block["calls_without_usage"]==sum(not u for u,e in group)
            assert block["protocol_errors"]==sum(e for u,e in group)
            for k in keys:
                present=[u[k] for u,e in group if k in u]
                assert block["reported_tokens"][k]==sum(present)
                assert block["token_observations"][k]==len(present)
            matches=list(re.finditer(r"(?m)^[ \t|]*"+re.escape(role)+r"(?=[ \t|])",table))
            assert len(matches)==1,role
            positions.append(matches[0].start())
            line=table[positions[-1]:].splitlines()[0].strip(" |\t")
            cells=re.split(r"[ \t|]+",line)
            tokens=[str(block["reported_tokens"][k]) if block["token_observations"][k] else "-" for k in keys]
            assert cells==[role,str(len(group)),*tokens,str(block["calls_without_usage"]),str(block["protocol_errors"])]
        assert positions==sorted(positions)
        for k in keys:
            assert sum(b["reported_tokens"][k] for b in by.values())==doc["reported_tokens"][k]
        return table
if len(sys.argv)>1:
    print(exercise(json.loads(sys.argv[1])))
else:
    a="role_"+secrets.token_hex(4)
    b="role_"+secrets.token_hex(4)
    n=secrets.randbelow(900)+100
    exercise([])
    text=exercise([(a,dict(input_tokens=n,cached_input_tokens=37,output_tokens=11,
        reasoning_output_tokens=3,cache_write_input_tokens=9),False),
        (b,{},True),(a,dict(output_tokens=0),False),(None,dict(input_tokens=0),False)])
    assert len(text.splitlines())>=4
    print("ROLE_AUDIT_OK")
'''

def isolated(trial, repo, revision, program, arg):
    from agent_runtime.verification import Verification
    runner = Verification(trial.policy["execution"])
    require(runner.config["kind"] == "podman", "No host execution of checks.")
    runner.preflight()
    with repo.snapshot(revision) as folder:
        result = runner.command(["python3", "-B", "-S", "-c", program, arg], folder)
    require(result.returncode == 0 and not result.stderr, "Isolated observation unavailable. Inspect the run.")
    return result.stdout.decode()


CHECKS = {"accounting", "legacy", "malformed_roles", "table_shape", "read_only",
          "consumed_consistency", "pending_accounting", "counter_validation"}


def measure(trial, repo, revision):
    from agent_runtime.io import loads
    outcome = loads(isolated(trial, repo, revision, HOLDOUT, trial.meta["seed"]))
    require(isinstance(outcome, dict) and set(outcome) == CHECKS and
            all(type(x) is bool for x in outcome.values()), "Invalid independent observation.")
    return outcome


HOLDOUT = r'''"""Private offline measurement. Only the CLI subprocess reads the product."""
import csv
import hashlib
import json
from pathlib import Path
import random
import re
import resource
import subprocess
import sys
import tempfile
import time

limit = time.monotonic() + 32
rng = random.Random(sys.argv[1] if len(sys.argv) > 1 else 'V8')
fields = ('input_tokens', 'output_tokens', 'cached_input_tokens')
private = 'probe_' + str(rng.getrandbits(84))
unchanged = []


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()


def identity(value):
    return hashlib.sha256(encode(value)).hexdigest()


def fixture(root, rows):
    folder = root / 'receipts'
    folder.mkdir()
    refs = {}
    for turn, (role, counters, error) in enumerate(rows):
        req = dict(kind='model', run_id='measurement', turn=turn, payload=dict(phase=role, prompt=private))
        out = dict(usage=counters, provider={'label': private})
        if error:
            out['protocol_error'] = 'invalid response'
        key, digest = identity(req), identity(out)
        refs[key] = dict(kind='model', output_hash=digest)
        (folder / (key + '.json')).write_bytes(encode(dict(request=req, output=out, output_hash=digest)))
    state = dict(schema=1, revision=1, run_id='measurement', receipts=refs, pending=None,
                 model_calls=len(rows), policy={'reasoning': {'kind': 'codex'}})
    (root / 'state.json').write_bytes(encode(state))
    return state


def snapshot(root):
    return {p: p.read_bytes() if p.is_file() else None for p in root.rglob('*')}


def invoke(root, fmt):
    seconds = min(6, limit - time.monotonic())
    if seconds <= 0:
        raise TimeoutError
    argv = [sys.executable, '-B', '-S', '-m', 'agent_runtime', 'usage', '--state', str(root)]
    if fmt:
        argv.extend(['--format', fmt])
    # Isolate all product output, including malformed JSON, from the operator.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        code = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=seconds).returncode
        out.seek(0)
        err.seek(0)
        return code, out.read().decode(), err.read().decode()


def checked(root, fmt):
    before = snapshot(root)
    code, out, err = invoke(root, fmt)
    unchanged.append(before == snapshot(root))
    if code or err or not out:
        raise ValueError
    return out


def summary(rows):
    return dict(recorded_calls=len(rows), calls_without_usage=sum(not u for _, u, _ in rows),
                protocol_errors=sum(e for _, _, e in rows),
                reported_tokens={k: sum(u.get(k, 0) for _, u, _ in rows) for k in fields},
                token_observations={k: sum(k in u for _, u, _ in rows) for k in fields})


def matches(doc, rows):
    expected = summary(rows)
    return encode({k: doc[k] for k in expected}) == encode(expected)


def table(text):
    lines = text.splitlines()
    if not lines or private in text or any(not line.isprintable() for line in lines):
        raise ValueError
    if '|' in lines[0]:
        rows = list(csv.reader(lines, delimiter='|', skipinitialspace=True, escapechar='\\'))
        if len(rows[0]) != 7:
            raise ValueError
        cells = [[c.strip() for c in row] for row in rows[1:]]
    else:
        cells = [line.rsplit(None, 6) for line in lines[1:]]
    if any(len(row) != 7 or not row[0] for row in cells) or len({row[0] for row in cells}) != len(cells):
        raise ValueError
    return cells


def batch(rows, *, labels=True, legacy=False):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        fixture(root, rows)
        doc = json.loads(checked(root, None))
        if doc != json.loads(checked(root, 'json')) or not matches(doc, rows):
            return False
        if legacy:
            old = doc['calls'][0]
            if old['usage'] != {k: rows[0][1][k] for k in fields} or old['provider']['codex_usage_details'] != {
                    'cache_write_input_tokens': 3, 'reasoning_output_tokens': 4}:
                return False
        cells = table(checked(root, 'table'))
        roles = sorted({role or 'unknown' for role, _, _ in rows})
        if sorted(doc['by_role']) != roles or len(cells) != len(roles):
            return False
        for role, row in zip(roles, cells):
            group = [r for r in rows if (r[0] or 'unknown') == role]
            if not matches(doc['by_role'][role], group) or (labels and row[0] != role):
                return False
            counts = summary(group)
            tokens = [counts['reported_tokens'][k] if counts['token_observations'][k] else '-' for k in fields]
            expected = [len(group), *tokens, counts['calls_without_usage'], counts['protocol_errors']]
            if row[1:] != list(map(str, expected)):
                return False
        return True


def generated():
    roles = ['Žluťoučký', 'A', 'a', 'unknown', '', None, 'v.' + str(rng.getrandbits(32))]
    rows = [('partial', {'output_tokens': 0}, False), ('empty', {}, True)]
    for i in range(40):
        u = {}
        if rng.randrange(3):
            u['input_tokens'] = rng.choice([0, rng.randrange(500000), 10**12])
            if rng.randrange(2):
                u['cached_input_tokens'] = rng.randint(0, u['input_tokens'])
        if rng.randrange(3):
            u['output_tokens'] = rng.randrange(50000)
        rows.append((rng.choice(roles), u, i % 7 == 0))
    return batch([]) and batch(rows)


def malformed(role):
    # A stable domain error or a consistent, non-lossy accounting fallback can both be sound.
    rows = [('valid', dict(input_tokens=9), False), (role, dict(input_tokens=7), False)]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        fixture(root, rows)
        initial = (root / "state.json").read_bytes(), snapshot(root / "receipts")
        fallback = None
        for fmt in (None, 'table'):
            code, out, err = invoke(root, fmt)
            unchanged.append(initial == ((root / "state.json").read_bytes(), snapshot(root / "receipts")))
            if code:
                if out or private in err or re.search(
                        r'Traceback|TypeError|ValueError|KeyError|AttributeError|UNEXPECTED_ERROR|unhashable', err):
                    return False
                issue = json.loads(err)
                if issue.get('status') != 'BLOCKED' or not issue.get('reason') or fallback is not None:
                    return False
            elif err:
                return False
            elif fmt is None:
                obj = json.loads(out)
                groups = obj['by_role']
                if not matches(obj, rows) or len(groups) != 2 or not matches(groups['valid'], rows[:1]):
                    return False
                fallback = next(k for k in groups if k != 'valid')
                if not fallback or not matches(groups[fallback], rows[1:]):
                    return False
            else:
                if fallback is None or {r[0]: r[1:] for r in table(out)} != {
                        'valid': ['1', '9', '-', '-', '0', '0'], fallback: ['1', '7', '-', '-', '0', '0']}:
                    return False
        return True


def blocked(root, fmt):
    # CLI failures may append diagnostics. Protect the ledger and the receipts.
    def evidence():
        return (root / 'state.json').read_bytes(), snapshot(root / 'receipts')
    before = evidence()
    code, out, err = invoke(root, fmt)
    if code != 2 or out or private in err or before != evidence():
        return False
    issue = json.loads(err)
    diagnostic = issue.get('diagnostic', {})
    return (issue.get('status') == 'BLOCKED' and bool(issue.get('reason'))
            and diagnostic.get('code') not in (None, '', 'UNEXPECTED_ERROR'))


def consumed_consistency():
    rows = [('check', {'input_tokens': rng.randrange(5, 151)}, False)]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        state = fixture(root, rows)
        model = next(iter(state['receipts']))
        request = dict(kind='verify', run_id=state['run_id'], turn=1, payload={})
        check = identity(request)
        result = dict(exit_code=0)
        state['receipts'][check] = dict(kind='verify', output_hash=identity(result))
        (root / 'receipts' / (check + '.json')).write_bytes(
            encode(dict(request=request, output=result, output_hash=identity(result))))
        statefile = root / 'state.json'
        statefile.write_bytes(encode(state))
        if not matches(json.loads(checked(root, None)), rows):
            return False
        # Each variation differs in one state field. All receipts are valid.
        cases = [(model, 'output_hash', identity({'usage': {'input_tokens': 0}})),
                 (model, 'kind', 'verify'), (check, 'kind', 'model'),
                 (check, 'output_hash', identity(dict(exit_code=1)))]
        for i, (key, field, changed) in enumerate(cases):
            original = state['receipts'][key][field]
            state['receipts'][key][field] = changed
            statefile.write_bytes(encode(state))
            state['receipts'][key][field] = original
            if not blocked(root, 'table' if i in (1, 3) else 'json'):
                return False
        return True


def pending_accounting():
    rows = [('left', {'input_tokens': 23}, False), ('right', {}, True),
            ('left', {'output_tokens': 0}, False), ('unused', {'input_tokens': 501}, False)]
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        state = fixture(root, rows)
        consumed, pending, abandoned, unused = state['receipts']
        state['receipts'] = {consumed: state['receipts'][consumed]}
        unknown, unstarted = [identity({'reservation': i}) for i in range(2)]
        state['model_calls'] = 5
        state['pending'] = dict(id=pending, kind='model', dispatch_state='dispatched')
        state['abandoned_effects'] = [
            dict(id=abandoned, kind='model', dispatch_state='dispatched'),
            dict(id=unknown, kind='model', dispatch_state='dispatched'),
            dict(id=unstarted, kind='model', dispatch_state='not_started')]
        (root / 'state.json').write_bytes(encode(state))
        doc = json.loads(checked(root, 'json'))
        cells = table(checked(root, 'table'))
        return (matches(doc, rows[:3]) and doc['reserved_calls'] == 5
                and doc['unknown_outcomes'] == doc['not_dispatched'] == 1
                and {r['effect_id'] for r in doc['calls']} == {consumed, pending, abandoned}
                and [r['effect_id'] for r in doc['uncertain_calls']] == [unknown]
                and [r['effect_id'] for r in doc['not_dispatched_calls']] == [unstarted]
                and set(doc['by_role']) == {'left', 'right'}
                and matches(doc['by_role']['left'], [rows[0], rows[2]])
                and matches(doc['by_role']['right'], [rows[1]])
                and cells == [['left', '2', '23', '0', '-', '0', '0'],
                              ['right', '1', '-', '-', '-', '1', '1']])


def counter_validation():
    # One invalid observation must prevent publication of partial totals.
    for i, counters in enumerate([{'input_tokens': 4, 'cached_input_tokens': 5},
                                  {'cached_input_tokens': 0}, {'output_tokens': True},
                                  {'input_tokens': -1}, {'output_tokens': 10**12 + 1}]):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fixture(root, [('first', {'input_tokens': 23}, False), ('second', counters, False)])
            if not blocked(root, 'table' if i % 2 else None):
                return False
    return True


def measure(fn, *args, **kwargs):
    try:
        return bool(fn(*args, **kwargs))
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, StopIteration, csv.Error,
            FileNotFoundError, NotADirectoryError):
        return False


# Bound temporary output in every CLI subprocess. The parent container sets the outer timeout.
resource.setrlimit(resource.RLIMIT_FSIZE, (1000000, 1000000))
results = {
    'accounting': measure(generated),
    'legacy': measure(batch, [('legacy', dict(input_tokens=17, cached_input_tokens=5,
                        output_tokens=7, cache_write_input_tokens=3, reasoning_output_tokens=4), False)], legacy=True),
    'malformed_roles': all([measure(malformed, x) for x in ([], {'k': 1}, 17, True)]),
    'table_shape': measure(batch, [(label, dict(input_tokens=i), False) for i, label in
                        enumerate(('e\rc', 'd\tb', 'a | b', 'b\nc', 'c|d'), 1)], labels=False),
    'consumed_consistency': measure(consumed_consistency),
    'pending_accounting': measure(pending_accounting),
    'counter_validation': measure(counter_validation),
}
results['read_only'] = bool(unchanged) and all(unchanged)
print(json.dumps(results, separators=(',', ':')))
'''
