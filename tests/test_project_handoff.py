"""A dependency may cross a role boundary. A proposal or an old observation may not."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_runtime.io import canonical
from agent_runtime.project_context import protect_delivery
from agent_runtime.project_handoff import shared_sources
from agent_runtime.reasoning import provider_request
from runtime_support import proposal
import test_project_context as fixtures


class SharedSourceTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.config["reasoning"]["protocol"] = 2
        case.config["allowed_paths"] = ["app.py", "cli.py"]
        case.config["protected_paths"].append("private.py")
        case.goal["objective"] = "Read usage with the existing CLI"
        self.files = {
            "cli.py": "".join(f"# cli line {i}\n" for i in range(1, 200)),
            "usage.py": "def usage(): return 'original'\n",
            "store.py": "".join(f"# stored record number {i:03d} not a fixture\r\n" for i in range(1, 300)),
            "private.py": "# do not share\n",
            "binary.py": "not text\0",
        }
        for path, content in self.files.items():
            (case.product / path).write_bytes(content.encode())
        repo = GitRepository(case.product, "main")
        repo.command("add", ".")
        repo.command("commit", "-qm", "Dependencies")
        self.requests = []

    def execute(self, payload):
        self.requests.append(deepcopy(payload))
        phase = payload["phase"]
        output = proposal({**payload, "phase": "reviewer" if phase == "developer" else phase})
        if phase == "architect":
            output.update(summary="ARCHITECT PRIVATE", working_set=[], anchors=[])
            if not payload["task"].get("context_rounds"):
                output.update(verdict="need_context", requested_files=[
                    "private.py", "binary.py", "tests/test_base.py", "missing.py",
                    "store.py#L21-L230", "usage.py"])
            else:
                output.update(working_set=["app.py", "cli.py"], anchors=[
                    dict(path="app.py", original="    return 1"),
                    dict(path="cli.py", original="# cli line 2")])
        elif phase == "test_design":
            output["summary"] = "DESIGN PRIVATE"
        elif phase == "developer":
            output.update(acceptance_evidence=[], replacements=[], verdict="need_context",
                          requested_files=["README.md"])
        return {"result": output, "usage": {}}

    def start(self):
        self.case.start(tokens=320000)
        engine = self.engine = self.case.engine
        engine.reasoning = self
        for phase in ("baseline", "architect", "architect", "test_design", "developer"):
            status = engine.tick()
            self.assertEqual(status["phase"], phase, status)
        self.payload = dict(phase="developer", sources={}, retrieval={}, task={})

    def test_exact_git_observations_and_unmodified_scope_survive_replay(self):
        self.start()
        design = self.requests[-1]
        self.assertIn("usage.py", design["sources"])
        self.assertNotIn("store.py#L21-L120", design["sources"])
        self.assertNotIn(b"ARCHITECT PRIVATE", canonical(design))
        (self.case.product / "usage.py").write_text("dirty worktree\n")

        class Crash(BaseException):
            pass

        def crash(_):
            raise Crash()

        self.engine.store.after_receipt = crash
        with self.assertRaises(Crash):
            self.engine.tick()
        developer = self.requests[-1]
        self.assertNotIn(b"ARCHITECT PRIVATE", canonical(developer))
        self.assertNotIn(b"DESIGN PRIVATE", canonical(developer))
        self.assertEqual(developer["memory"], {})
        self.assertEqual(developer["authority"]["allowed_paths"], ["app.py", "cli.py"])
        self.assertEqual({r["path"] for r in developer["retrieval"]["editable_regions"]}, {"app.py", "cli.py"})
        rows = developer["sources"]
        self.assertEqual(rows["usage.py"]["content"], self.files["usage.py"])
        self.assertEqual(rows["store.py#L21-L120"]["content"],
                         "".join(self.files["store.py"].splitlines(True)[20:120]))
        for query in ("private.py", "binary.py", "tests/test_base.py", "missing.py", "cli.py"):
            self.assertNotIn(query, rows)
        cli = [r["excerpt"] for q, r in rows.items() if q.startswith("cli.py#L")]
        self.assertEqual(len(cli), 2)
        self.assertEqual(cli[1]["start"], cli[0]["end"] + 1)
        self.assertEqual(rows, self.engine.repo.context(self.engine.task["head"], rows, 100000))
        count = len(self.requests)
        recovered = Controller(self.engine.root, reasoning=self)
        self.assertEqual(recovered.tick()["phase"], "developer")
        self.assertEqual(len(self.requests), count)
        seen = recovered.task["memory"]["developer"]["sources"]
        self.assertEqual(seen["store.py#L21-L120"]["excerpt"], rows["store.py#L21-L120"]["excerpt"])
        recovered.tick()
        followup = self.requests[-1]["sources"]
        self.assertIn("README.md", followup)
        self.assertNotIn("usage.py", followup)
        self.assertNotIn("store.py#L21-L120", followup)

    def test_read_requires_matching_task_authority_range_and_both_hashes(self):
        self.start()
        task, state = self.engine.task, self.engine.state
        self.assertEqual(set(shared_sources(self.engine, self.payload)), {"usage.py", "store.py#L21-L120"})
        for target, key in [(task, "head"), (task, "spec_hash"), (task, "goal_hash"), (task, "base"),
                            (state, "policy_hash"), (task["role_results"]["architect"], "verdict")]:
            with self.subTest(key=key), patch.dict(target, {key: "changed"}):
                self.assertEqual(shared_sources(self.engine, self.payload), {})
        row = task["memory"]["architect"]["sources"]["store.py#L21-L230"]
        for key in ("sha256", "observed_sha256", "excerpt", "observed_bytes"):
            with self.subTest(key=key), patch.dict(row, {key: 1}):
                self.assertEqual(list(shared_sources(self.engine, self.payload)), ["usage.py"])

    def test_sources_yield_to_existing_content_file_slots_bytes_and_role_cap(self):
        self.start()
        engine, payload = self.engine, self.payload
        payload["sources"] = engine.repo.context(engine.task["head"], ["usage.py#L1-L1"], 1000)
        self.assertEqual(list(shared_sources(engine, payload)), ["store.py#L21-L120"])
        for key, limit in [("context_files", 1), ("context_bytes", 100)]:
            with patch.dict(engine.policy["limits"], {key: limit}):
                self.assertEqual(shared_sources(engine, payload), {})
        ledger = engine.store.token_budget
        payload["retrieval"]["context_followups_remaining"] = 1
        with patch("agent_runtime.project_handoff.shared_sources", return_value={}):
            protect_delivery(engine, payload, {})
        cost = ledger.estimate(provider_request({**payload, "effect_id": "0" * 64}))
        report = ledger.report()
        report["by_role"]["developer"] = {"remaining": 2 * cost}
        with patch.dict(engine.policy["limits"]["tokens"]["limits"], developer=2 * cost), \
                patch.object(ledger, "report", return_value=report):
            protect_delivery(engine, payload, {})
        self.assertEqual(payload["retrieval"]["context_followups_remaining"], 1)
        self.assertEqual(list(payload["sources"]), ["usage.py#L1-L1"])
