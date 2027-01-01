"""Contract navigation on a separate queue product, using only immutable Git inputs."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_runtime.io import canonical
from agent_runtime.project_edits import editable_regions, region_sources
from agent_runtime.project_context import read_sources
from agent_runtime.project_handoff import developer_evidence, shared_sources
import test_project_dependency_windows as fixtures


class ReadContracts(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.Dependencies()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.task, self.policy, self.engine = case.task, case.policy, case.engine
        self.adapter = "pkg/dispatcher.py"
        self.schema = "pkg/formats.py"
        self.compare = "encoding/primitives.py"
        self.handler = "pkg/replay.py"
        additions = {
            case.allowed[0]: "from .dispatcher import Runner\n" + case.files[case.allowed[0]],
            case.storage: "from encoding import normalize as key\n" + case.files[case.storage].replace(
                "return self.items", "if key(self.items) != self.saved: raise ValueError\n        return self.items"),
            self.compare: "def normalize(data):\n    return sorted(data)\n\nSECRET = 0\n",
            "encoding/__init__.py": "from .primitives import normalize\nraise Exception('Never imported')\n",
            self.schema: "FORMATS = {'file': str, 'queue': bytes}\nSECRET = 0\n",
            self.adapter: """from .records import Queue as Buffer
from .formats import FORMATS
class Runner:
    def __init__(self):
        self.target = Buffer()
    def send(self, job):
        from .replay import deliver
        if job['state'] in {'PAUSED', 'DONE', 'EXPIRED'}:
            return
        job['state'] = 'SENT'
        if job['type'] in FORMATS:
            self.target.submit('file')
        deliver(self)
""",
            self.handler: """from .formats import FORMATS as known
def deliver(engine):
    if engine.type not in known:
        raise ValueError('bad format')
    engine.target.submit('queue')
    engine.target.submit('queue')
    engine.other.submit('SECRET')
""",
        }
        for path, text in additions.items():
            dest = case.product / path
            dest.parent.mkdir(exist_ok=True)
            dest.write_bytes(text.replace("\n", "\r\n").encode())
        case.repo.command("add", ".")
        case.repo.command("commit", "-qm", "Known producers")
        self.head = head = case.repo.resolve("main")
        self.task["edit_regions"]["spans"][0].update(start=2, end=3)
        self.task.update(base=head, head=head, memory={})
        for role in ("architect", "test_design"):
            self.task["role_results"][role] = dict(head=head, base=head, spec_hash="plan", verdict="ready")
        case.record("architect", case.repo.context(head, [*case.allowed, case.api], 100000))
        case.record("test_design", case.repo.context(head, [case.storage, case.reserved], 100000))
        spans = self.task["edit_regions"]["spans"]
        edits = editable_regions(case.repo, self.task, spans, 100000)
        rows, omitted = read_sources(case.repo, head, region_sources(spans), [], 100000)
        self.payload = dict(phase="developer", sources=rows, omitted_paths=omitted,
                            retrieval=dict(editable_regions=edits))

    def packet(self):
        before = deepcopy((self.payload, self.engine.task, self.engine.policy))
        prior = shared_sources(self.engine, self.payload)
        rows = developer_evidence(self.engine, self.payload, prior)
        self.assertEqual(before, (self.payload, self.engine.task, self.engine.policy))
        self.assertEqual(rows, self.case.repo.context(self.head, rows, 100000))
        return rows

    def test_bound_peer_reexport_dispatch_and_delegated_literal_consumers(self):
        rows = self.packet()
        text = "".join(r["content"] for r in rows.values())
        for part in ("def summarize_queue", "def get_message", "def submit", "def normalize",
                     "FORMATS = ", "EXPIRED", "SENT", "if engine.type not in known", "submit('file')"):
            self.assertIn(part, text)
        self.assertEqual(text.count("submit('queue')"), 1)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("Never share", text)
        for path in (self.compare, self.adapter, self.handler):
            (self.case.product / path).write_text("raise Exception('not a Git read')")
        self.assertEqual(rows, self.packet())

    def test_stale_partial_or_unapproved_cross_role_data_cannot_supply_a_contract(self):
        memory = self.task["memory"]["test_design"]
        result = self.task["role_results"]["test_design"]
        observed = memory["sources"][self.case.storage]
        for target, change in [(result, dict(verdict="blocked")), (result, dict(head="stale")),
                               (memory, dict(revision="wrong")), (observed, dict(observed_sha256="bad"))]:
            with patch.dict(target, change):
                self.assertNotIn(b"def normalize", canonical(self.packet()))
        del self.task["memory"]["test_design"]
        self.case.record("test_design", self.case.repo.context(self.head, [self.case.storage + "#L1-L20"], 5000))
        data = canonical(self.packet())
        self.assertIn(b"def get_message", data)
        self.assertNotIn(b"def normalize", data)
        self.assertNotIn(b"def submit", data)

    def test_authority_and_caps_never_expand(self):
        for key in ("critical_paths", "protected_paths", "test_paths"):
            with patch.dict(self.policy, {key: [self.compare, self.handler]}):
                data = canonical(self.packet())
                self.assertNotIn(b"def normalize", data)
                self.assertNotIn(b"submit('queue')", data)
        for key, value in (("repairs", 1), ("critical", True), ("frozen_tests", {"edits": []})):
            with patch.dict(self.task, {key: value}):
                self.assertNotIn(b"def normalize", canonical(self.packet()))
        required = [*self.payload["sources"].values(), *self.payload["retrieval"]["editable_regions"]]
        size = sum(len(r["content"].encode()) for r in required)
        with patch.dict(self.policy["limits"], context_bytes=size + 560, context_files=len(self.payload["sources"]) + 3):
            packet = self.packet()
            self.assertLessEqual(len(packet), 3)
            self.assertLessEqual(sum(len(r["content"].encode()) for r in packet.values()), 560)

    def test_chief_retry_preserves_new_sources_without_repeating_whole_peer(self):
        prior = {**self.payload["sources"], **self.packet()}
        self.case.record("developer", prior)
        self.task.update(turn=8, repairs=1, consultations=[
            dict(role="developer", target="developer", turn=8, head=self.head, fresh_evidence=True)])
        self.task["requested_files"] = [self.schema]
        self.payload["sources"].update(self.case.repo.context(self.head, [self.schema], 10000))
        packet = self.packet()
        self.assertNotIn(self.schema, packet)
        self.assertIn(b"def summarize_queue", canonical(packet))
        with patch.dict(self.task, turn=9):
            self.assertFalse(self.packet())


class OptionalSourceLimits(unittest.TestCase):
    def test_parser_refusal_or_ambiguous_line_offsets_leave_no_excerpt(self):
        from agent_runtime.project_dependency_windows import _module

        self.assertEqual(_module("def valid():\r\n    return 1\r\n")[0].end_lineno, 2)
        for marker in ("\x00", "\x0b", "\x0c", "\x1d", "\x85", "\u2028", "\u2029"):
            with self.subTest(marker=marker):
                self.assertEqual(_module("# comment" + marker + "\nvalue = 1"), [])
        with patch("ast.parse", side_effect=MemoryError("Parser stack overflowed")) as parse:
            self.assertEqual(_module("#" * 100001), [])
            parse.assert_not_called()
            self.assertEqual(_module("deep = 1"), [])
            parse.assert_called_once()

    def test_missing_oversize_or_invalid_peer_cannot_be_followed(self):
        from agent_runtime.project_contract_sources import _Modules
        from types import SimpleNamespace
        from unittest.mock import Mock
        from agent_runtime.io import digest

        policy = dict(test_paths=[], critical_paths=[], allowed_paths=[], protected_paths=[],
                      path_syntax="segments-v2")
        repo = Mock()
        repo.tree.return_value = {f"m{i}.py": None for i in range(25)}
        engine = SimpleNamespace(policy=policy, task=dict(head="rev", working_set=[]), repo=repo)
        graph = _Modules(engine)
        self.assertEqual(graph.load("absent.py"), [])
        repo.context.assert_not_called()
        for i in range(25):
            path = f"m{i}.py"
            text = "value=0\n" + "#" * 99980
            if graph.remaining < len(text):
                value = dict(omitted=True, bytes=len(text))
            else:
                value = dict(content=text, sha256=digest(text.encode()))
            repo.context.return_value = {path: value}
            self.assertEqual(bool(graph.load(path)), i < 3)
        self.assertEqual(repo.context.call_count, 20)
        self.assertLess(graph.remaining, 100000)

    def test_parser_refusal_preserves_full_source_and_declines_optional_sites(self):
        from types import SimpleNamespace
        from agent_runtime.io import digest
        from agent_runtime.project_focus import _excerpts
        from agent_runtime.project_repair_sources import _sites

        # A parser resource limit must keep the original candidate in view.
        text = "def operate():\n    return 2\n" + "#" * 8200
        source = dict(content=text, sha256=digest(text.encode()))
        engine = SimpleNamespace(task=dict(base="base"), repo=SimpleNamespace(
            read=lambda rev, path: text.replace("return 2", "return 1").encode()))
        with patch("ast.parse", side_effect=MemoryError("Parser stack overflowed")) as parse:
            self.assertEqual(_excerpts(engine, "app.py", source), {})
            self.assertEqual(list(_sites(text, {"operate"})), [])
            self.assertEqual(parse.call_count, 2)


class PlanningContracts(unittest.TestCase):
    def setUp(self):
        suite = self.suite = ReadContracts()
        self.addCleanup(suite.doCleanups)
        suite.setUp()
        self.engine, self.task, self.policy = suite.engine, suite.task, suite.policy
        self.api = suite.case.api
        self.storage = suite.case.storage
        self.task.update(working_set=[], context_rounds=1, requested_files=[self.storage + "#L1-L400"])
        self.planning = self.task["memory"]["architect"]

    def packet(self, accept=lambda q, payload: True):
        from agent_runtime.project_requested import recover_reads
        from agent_runtime.prompts import PROJECT_PROFILE

        before = deepcopy(self.task)
        paths = [*self.suite.case.allowed, self.api, *self.task["requested_files"]]
        repo = self.engine.repo
        sources = repo.context(self.task["head"], paths, 100000)
        payload = dict(phase="architect", sources=sources, retrieval=dict(codex_profile=PROJECT_PROFILE))
        recover_reads(self.engine, payload, accept)
        self.assertEqual(self.task, before)
        self.assertEqual(payload["sources"], repo.context(self.task["head"], payload["sources"], 100000))
        self.assertEqual({q: payload["sources"][q] for q in paths}, sources)
        return {q: r for q, r in payload["sources"].items() if q not in sources}

    def test_planner_receives_only_bounded_git_declarations_and_reopens_a_displaced_peer(self):
        # The second role has its own observations. Only use the planner's reads.
        self.assertNotIn(self.storage, self.planning["sources"])
        (self.suite.case.product / self.storage).write_text("raise Exception('dirty tree')")
        rows = self.packet()
        for name in (b"def normalize", b"EXPIRED", b"FORMATS =", b"if engine.type not in known"):
            self.assertIn(name, canonical(rows))
        self.assertNotIn(b"SECRET", canonical(rows))
        self.assertLessEqual(len(rows), 4)
        self.assertLessEqual(sum(len(r["content"].encode()) for r in rows.values()), 5000)

        self.suite.case.record("architect", self.engine.repo.context(
            self.task["head"], self.task["requested_files"], 100000))
        self.task.update(context_rounds=2, requested_files=[self.suite.schema])
        replay = self.packet()
        self.assertTrue(all(q.startswith(self.storage + "#L") for q in replay))
        self.assertIn(b"def get_message", canonical(replay))
        self.assertIn(b"def submit", canonical(replay))
        self.assertNotIn(b"unrelated", canonical(replay))
        with patch.dict(self.task, requested_files=[self.storage + "#L1-L3"]):
            self.assertEqual(self.packet(), {})

    def test_no_plan_supplements_without_current_observations_and_admission(self):
        self.assertEqual(self.packet(lambda *_: False), {})
        first = next(iter(self.packet()))
        with patch.dict(self.policy["limits"], context_files=len(self.suite.case.allowed) + 2 + 1):
            self.assertEqual(list(self.packet()), [first])
        size = len(self.engine.repo.read(self.task["head"], self.api))
        with patch.dict(self.policy["limits"], context_bytes=size):
            self.assertEqual(self.packet(), {})
        for target, change in (
                (self.policy, dict(critical_paths=[self.storage])),
                (self.policy, dict(protected_paths=[self.storage])),
                (self.planning, dict(revision="wrong")),
                (self.planning["sources"][self.api], dict(observed_sha256="bad")),
                (self.task, dict(requested_files=[self.storage + "#L1-L10"])),
                (self.task, dict(repairs=1)), (self.task, dict(critical=True))):
            with self.subTest(change=change), patch.dict(target, change):
                self.assertEqual(self.packet(), {})

    def test_planner_replays_only_declarations_that_fit_the_original_role_cap(self):
        from agent_runtime.context import context_revision
        from agent_runtime.project_context import protect_delivery
        from agent_runtime.prompts import PROJECT_PROFILE
        from agent_runtime.reasoning import provider_request
        from agent_runtime.token_budget import TokenBudget
        import test_project_review_plan as plans

        trial = plans.ReviewPlanning()
        self.addCleanup(trial.doCleanups)
        trial.setUp()
        engine, task, policy = trial.runtime.engine, trial.task, trial.policy
        engine.repo = self.engine.repo
        engine.goal["objective"] = self.engine.goal["objective"]
        task.update(head=self.task["head"], base=self.task["base"], requested_files=self.task["requested_files"])
        policy.update(allowed_paths=self.suite.case.allowed, protected_paths=[])
        prior = deepcopy(self.planning)
        prior["revision"] = context_revision(task, trial.state["policy_hash"])
        task["memory"]["architect"] = prior
        rows = engine.repo.context(task["head"], [*policy["allowed_paths"], self.api, *task["requested_files"]], 100000)

        def quote():
            payload = dict(phase="architect", sources=deepcopy(rows), goal=engine.goal, task={}, memory=prior,
                           retrieval=dict(codex_profile=PROJECT_PROFILE, context_followups_remaining=0))
            protect_delivery(engine, payload, prior)
            return payload

        original = quote()
        self.assertIn(b"def normalize", canonical(original["sources"]))
        cost = trial.runtime.ledger.estimate(provider_request(dict(original, effect_id="0" * 64)))
        settings = policy["limits"]["tokens"]
        settings["limits"] = {"architect": cost - 1}
        engine.store.token_budget = TokenBudget(trial.runtime.fixture.floor.home / "limited", **settings)
        limited = quote()
        self.assertLess(len(limited["sources"]), len(original["sources"]))
        self.assertEqual({q: limited["sources"][q] for q in rows}, rows)
        self.assertEqual(engine.store.token_budget.report()["reserved"], 0)
        for saved in (original, limited):
            with patch.dict(trial.state, pending=dict(kind="model", request=dict(payload=saved))), patch.object(
                    engine.store.token_budget, "report", side_effect=AssertionError):
                self.assertEqual(quote(), saved)
