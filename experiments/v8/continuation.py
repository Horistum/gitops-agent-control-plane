"""One owner-confirmed context supplement for an explicitly blocked audit.

Import only the closed investigation prefix. No original session, authority,
receipt or budget is edited. The supplement has its own effect journal, but
charges the original auditor's role in the shared lifetime ledger.
"""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import tempfile

from agent_runtime.git import GitRepository
from agent_runtime.io import read_json
from agent_runtime.reasoning import Reasoning, provider_request
from agent_runtime.source_index import SourceIndex
from agent_runtime.token_budget import TokenBudget
from control_plane_core.schema import validate_instance
from .common import (BASE, BRANCH, DELIVERY_LIMIT, OBJECTIVE, PROTECTED, clean, confirm,
                     digest, fresh_copy, read, require, save)
from .context import pack_supplement
from .sessions import (AUDITS, TURNS, contract, final, payload_for, registered,
                       saved_pending, session, transcript)
from .trial import ROLE_LIMITS, Trial, configuration

ORIGINAL = "8394f84f8ff8803c63736586b889bdd72e036e2e"


@contextmanager
def _snapshot(root):
    """Use the V8 writer's existing mutex, without creating any source files."""
    info = root.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700, "Expected the original private V8 directory.")
    fd = os.open(root / ".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and not info.st_mode & 0o077, "Unsafe V8 lock.")
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("V8 is busy. Wait for the active command.") from None
        require(not any(p.is_symlink() for p in root.iterdir()), "Unexpected link in V8.")
        source = Trial(root, root / "controller", ORIGINAL)
        require(not any(p.exists() for p in (source.state, source.plan, source.accept, source.seal))
                and {p.name for p in source.audit.iterdir()} == set(AUDITS)
                and not any(p.is_symlink() for p in source.audit.rglob("*")),
                "Only a V8 audit prefix with no later work can be imported.")
        source.bootstrap(False)
        yield source
    finally:
        os.close(fd)


def _validated_audits(source):
    index = SourceIndex(GitRepository(source.product, BRANCH), BASE)
    snapshots = {}
    for role in AUDITS:
        store = session(source, role, {})
        state = store.state
        rows = transcript(store)
        require(not state["pending"] and not state.get("abandoned_effects")
                and 0 < len(rows) <= TURNS[role] and len(rows) == state["model_calls"]
                and set(state["receipts"]) == {key for key, _, _ in rows}
                and {p.name for p in (store.root / "receipts").iterdir()}
                == {key + ".json" for key, _, _ in rows},
                "Import requires complete, settled audit receipts only.")
        for turn, (_, request, output) in enumerate(rows):
            require("result" in output and "protocol_error" not in output
                    and not final(rows[:turn], role)
                    and request["payload"] == payload_for(index, role, {}, rows[:turn], legacy=True),
                    f"{role} source replay or protocol mismatch.")
            validate_instance(output["result"], contract(role)[0])
        outcome = final(rows, role)
        require(outcome and outcome["verdict"] == rows[-1][2]["result"]["verdict"]
                and outcome["verdict"] in ("ready", "no_findings", "blocked"),
                "Import requires explicit final audit outcomes.")
        snapshots[role] = (store, rows)
    require(any(_omissions(rows, role) for role, (_, rows) in snapshots.items()),
            "No explicitly blocked audit with missing source content.")
    return snapshots


def _stage(source, trial, folder):
    snapshots = _validated_audits(source)
    totals = source.budget.report()
    carried = {key: totals[key] for key in ("recorded", "charged", "input_tokens",
                                            "output_tokens", "cached_input_tokens")}
    previous = dict(meta=source.meta, usage=carried,
                    audits={role: digest(rows) for role, (_, rows) in snapshots.items()})
    policy = configuration(trial.product, source.meta["codex"], source.meta["image"], DELIVERY_LIMIT)
    meta = dict(source.meta, program=trial.program, policy=digest(policy), imported=previous)
    budget = TokenBudget(folder / "budget.json", meta["total"], ROLE_LIMITS,
                         overhead=10000, output_reserve=2000, scope=digest(meta))
    for role, (store, rows) in snapshots.items():
        dest = folder / "investigation" / role
        save(dest / "state.json", read(store.path))
        with registered(role):
            for key, request, output in rows:
                # Replay admission locally. A receipt must agree with the exact
                # provider envelope and every settled counter in the old ledger.
                envelope = provider_request(dict(request["payload"], effect_id=key))
                require(budget.reserve(key, role, envelope), "Duplicate prior reservation.")
                budget.record(key, output.get("usage", {}))
                save(dest / "receipts" / (key + ".json"), store.read_receipt(key))
    require(budget.report() == totals and read(budget.path)["entries"] == read(source.budget.path)["entries"],
            "V8 receipts and token ledger disagree.")
    save(folder / "baseline.json", read_json(source.home / "baseline.json"))
    if source.cooldown.path.exists():
        save(folder / "cooldown.json", read(source.cooldown.path))
    save(folder / "ready.json", meta)
    return carried


def import_v8(trial):
    """Publish ready.json last. A partial import is never live or a fresh run."""
    require(not trial.ready.exists() and not trial.state.exists() and not trial.plan.exists(),
            "Use inspect. No existing experiment will be replaced.")
    original = trial.home.parent / "gitops-codex49-v8"
    require(original != trial.home, "Use a separate V8.1 directory.")
    with _snapshot(original) as source, tempfile.TemporaryDirectory(dir=trial.home) as tmp:
        folder = Path(tmp)
        carried = _stage(source, trial, folder)
        fresh_copy(source.product, trial.product, BASE)
        trial.inputs.mkdir(exist_ok=True, mode=0o700)
        for name in ("investigation", "baseline.json", "budget.json", "cooldown.json", "ready.json"):
            path, target = folder / name, trial.home / name
            if not path.exists():
                require(not target.exists(), "Unexpected destination file.")
            elif target.exists():
                # Restart only an identical, uncommitted import.
                require(_files(target) == _files(path), "Conflicting partial import. No overwrite.")
            else:
                path.rename(target)
    trial.bootstrap(False)
    print("Imported V8 | recorded", carried["recorded"], "| charged", carried["charged"],
          "| baseline reused | no generation. Inspect source coverage before supplementing.")


def _files(path):
    if path.is_file():
        return read(path)
    require(path.is_dir() and not any(p.is_symlink() for p in path.rglob("*")), "Unsafe partial import.")
    return {str(p.relative_to(path)): read(p) for p in path.rglob("*") if p.is_file()}


def _omissions(rows, role):
    if (len(rows) != TURNS[role] or rows[-1][2].get("result", {}).get("verdict") != "blocked"
            or rows[-1][2]["result"].get("hypotheses") or "protocol_error" in rows[-1][2]):
        return []
    last = rows[-1][1]["payload"]["sources"]
    requested = rows[-2][2]["result"]["requested_files"]
    # Preserve the auditor's own request order. No path is taken from model prose.
    return list(dict.fromkeys(q for q in requested if last.get(q, {}).get("omitted")
                              and "content" not in last[q]))


def _check_import(trial, role, rows):
    if "imported" in trial.meta:
        require(digest(rows) == trial.meta["imported"]["audits"][role],
                f"Imported {role} evidence changed.")


def audit_history(trial, role, rows):
    """Downstream citation checks see the auditor's original and additional sources."""
    _check_import(trial, role, rows)
    if not (trial.audit / (role + "_supplement") / "state.json").exists():
        return rows
    require(_omissions(rows, role), "Supplement has no matching omitted sources.")
    extra = session(trial, role, digest(rows), supplement=True)
    records = transcript(extra)
    require(not extra.state["pending"] and len(records) == 1 and
            extra.state.get("approved_context") == digest(records[0][1]["payload"]),
            "Incomplete or inconsistent supplement. Inspect before continuing.")
    return rows + records


def _request(trial, role, rows, omitted):
    summary = rows[-1][2]["result"]["summary"]
    request = dict(phase=role, goal=OBJECTIVE, base=BASE, context_followups_remaining=0,
                   authority=dict(allowed_paths=["agent_runtime/*.py"], protected_paths=PROTECTED),
                   progress=summary, sources={}, matches={})
    report = trial.budget.report()
    available = min(report["remaining"], report["by_role"][role]["remaining"])
    # The envelope includes the schema, role instructions and a fixed-width effect id.

    def estimate():
        return trial.budget.estimate(provider_request(dict(request, effect_id="0"*64)))

    allowance = min(16000, 3 * (available - estimate()))
    require(allowance >= 512, "Insufficient remaining token allowance for omitted context.")
    index = SourceIndex(GitRepository(trial.product, BRANCH), BASE)
    request.update(pack_supplement(index, omitted, allowance))
    require(any(item.get("content") for item in request["sources"].values()),
            "No omitted content fits. No model request.")
    require(estimate() <= available, "Supplement would exceed the role or run limit.")
    return request


def supplement(trial, role, *, send=False):
    """Preview is offline. An interrupted dispatch can only consume a saved receipt."""
    require(role in AUDITS and not trial.plan.exists() and not trial.seal.exists()
            and not trial.state.exists() and not (trial.audit / "probe").exists()
            and not (trial.audit / "opponent").exists(), "Investigation is no longer open.")
    rows = transcript(session(trial, role, {}))
    _check_import(trial, role, rows)
    omitted = _omissions(rows, role)
    require(omitted and final(rows, role)["verdict"] == "blocked",
            "Only an explicitly blocked final audit with omitted requests can be supplemented.")
    folder = trial.audit / (role + "_supplement")
    binding = digest(rows)
    store = None
    pending = None
    if (folder / "state.json").exists():
        store = session(trial, role, binding, supplement=True)
        if transcript(store):
            print("Supplement already recorded. No request sent.")
            return
        pending = store.state["pending"]
    with registered(role):
        replay = bool(pending and saved_pending(store))
        require(not pending or replay or pending["dispatch_state"] == "not_started",
                "Unknown supplement outcome. No second dispatch permitted.")
        payload = pending["request"]["payload"] if pending else _request(trial, role, rows, omitted)
        require(not pending or store.state.get("approved_context") == digest(payload),
                "Pending context no longer matches the owner decision.")
        envelope = provider_request(dict(payload, effect_id="0"*64))
        from .report import source_status
        print(role, "| saved receipt" if replay else "| one additional request",
              "| estimated tokens", trial.budget.estimate(envelope))
        source_status(payload["sources"])
        if not send:
            print("Preview only. No generation. Use --send for interactive confirmation.")
            return
        provider = Reasoning(trial.policy["reasoning"])
        provider.cooldown = trial.cooldown
        if not replay:
            trial.cooldown.check()
            approval = digest(dict(role=role, evidence=binding, payload=payload, program=trial.program))
            confirm("supplement " + role + " " + approval[:12])
            require(read(trial.ready) == trial.meta and transcript(session(trial, role, {})) == rows,
                    "Audit changed during confirmation.")
        if store is None:
            store = session(trial, role, binding, create=True, supplement=True)
        store.state["approved_context"] = digest(payload)
        try:
            result = store.effect("model", payload, lambda key: provider.execute(dict(payload, effect_id=key)),
                                  prepare=provider.prepare)
        finally:
            provider.discard_preparation()
        store.state["task"]["turn"] += 1
        store.save()
        print(role, "supplement", clean(result.get("result", {}).get("verdict", "protocol_error")),
              "| inspect --details before continuing.")
