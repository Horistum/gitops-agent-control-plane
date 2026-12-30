"""Architect follow-ups keep relevant evidence inside the active project window."""
import unittest

from control_plane_core.schema import SchemaValidationError, validate_instance
from agent_runtime.contracts import ROLE_SCHEMAS, SCOPED_SCHEMAS, response_schema
from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_runtime.io import Closed
from agent_runtime.project_context import requested_windows
from agent_runtime.project_context_report import context_report
from agent_runtime.unittest_runner import command
from runtime_support import InProcessProvider
import test_project_context as fixtures


class ArchitectContextTests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectContextTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.config["reasoning"]["protocol"] = 2

    def start(self, *requests):
        def answer(payload, response, _index):
            if payload["phase"] != "architect":
                return
            turn = payload["task"].get("context_rounds", 0)
            if turn < len(requests):
                response.update(verdict="need_context", requested_files=requests[turn],
                                working_set=[], anchors=[])
            else:
                response.update(working_set=["app.py"],
                                anchors=[dict(path="app.py", original="    return 1")])

        self.case.start()
        self.engine = self.case.engine
        self.peer = self.engine.reasoning = InProcessProvider(answer)
        for expected in ("baseline", "architect"):
            status = self.engine.tick()
            self.assertEqual(status["phase"], expected, status)

    def test_architect_gets_real_suite_names_without_reading_tests_or_granting_write_access(self):
        config = self.case.config
        config["test_paths"] = ["tests/test_independent.py"]
        config["execution"]["commands"] = [
            command("tests", "results.xml", ["test_base.py", "test_missing.py"],
                    independent=config["test_paths"][0])]
        self.start(["tests/guessed.py"])
        for phase in ("architect", "test_design"):
            self.assertEqual(self.engine.tick()["phase"], phase)
            payload = self.peer.calls[-1]
            self.assertEqual(payload["retrieval"]["existing_test_paths"], ["tests/test_base.py"])
            self.assertNotIn("tests/test_base.py", payload["sources"])
            self.assertEqual(payload["authority"]["allowed_paths"], ["app.py"])

    def test_oversized_request_survives_restart_without_overreading_or_changing_receipt(self):
        lines = [f"# row {i}\n" for i in range(1, 551)]
        product = self.case.product
        (product / "guide.py").write_text("".join(lines))
        repo = GitRepository(product, "main")
        repo.command("add", "guide.py")
        repo.command("commit", "-qm", "Long dependency")
        original = ["guide.py#L1-L500", "README.md"]
        self.start(original)
        self.assertEqual(self.engine.tick()["phase"], "architect")
        self.engine = Controller(self.engine.root, reasoning=self.peer)
        self.assertEqual(self.engine.tick()["phase"], "test_design")
        paths = ["guide.py#L1-L400", "guide.py#L401-L500"]
        payload = self.peer.calls[-1]
        self.assertEqual(payload["task"]["requested_files"], [*paths, "README.md"])
        sources = payload["sources"]
        self.assertEqual("".join(sources[p]["content"] for p in paths), "".join(lines[:500]))
        self.assertIn("content", sources["README.md"])
        self.assertIn("content", sources["app.py"])
        initial, plan = context_report(self.engine.store, "architect")["calls"]
        self.assertEqual(initial["requested_files"], original)
        self.assertEqual(plan["split_ranges"], 1)
        self.assertEqual(plan["rejected_ranges"], 0)
        self.assertEqual(plan["excerpts"], paths)
        self.assertEqual(len(self.peer.calls), 3)
        with self.assertRaisesRegex(Closed, "400 ordered lines"):
            repo.context(repo.resolve("main"), original, 100000)

    def test_split_final_request_replays_without_a_second_dispatch(self):
        # app.py was already supplied. README supplies new information, so
        # use the same request again to force a final decision.
        self.start(["app.py#L1-L500", "README.md#L1-L500", "app.py#L1-L400"], ["README.md#L1-L500"])
        self.assertEqual(self.engine.tick()["phase"], "architect")
        self.assertEqual(self.engine.tick()["phase"], "architect")

        class Crash(BaseException):
            pass

        def crash(_):
            raise Crash()

        self.engine.store.after_receipt = crash
        with self.assertRaises(Crash):
            self.engine.tick()
        self.assertTrue(self.peer.calls[-1]["retrieval"]["final_architect_turn"])
        self.assertEqual(self.peer.calls[-1]["retrieval"]["excerpt_adjustments"]["split"], 1)
        replay = Controller(self.engine.root, reasoning=self.peer)
        self.assertEqual(replay.tick()["phase"], "test_design")
        self.assertEqual(len(self.peer.calls), 4)
        self.assertEqual(replay.state["model_calls"], 4)
        self.assertIsNone(replay.state["pending"])

    def test_tail_beyond_end_is_not_inverted_or_counted_as_observed_content(self):
        self.start(["README.md#L1-L500"])
        self.engine.tick()
        self.assertEqual(self.engine.tick()["phase"], "test_design")
        source = self.peer.calls[-1]["sources"]["README.md#L401-L500"]
        self.assertEqual(source["reason"], "past_end")
        self.assertTrue(source["omitted"])
        self.assertNotIn("excerpt", source)
        memory = self.engine.task["memory"]["architect"]["sources"]
        self.assertNotIn("observed_sha256", memory["README.md#L401-L500"])

    def test_bad_windows_offer_feedback_without_losing_valid_sources_or_looping(self):
        self.start(["README.md#L9-L2", "README.md"], ["app.py#L1-L999999999", "app.py"])
        self.engine.tick()
        status = self.engine.tick()
        self.assertEqual(status["phase"], "architect", status)
        first = self.peer.calls[-1]
        self.assertEqual(first["task"]["feedback"][-1]["kind"], "context_protocol")
        self.assertIn("400 lines", first["task"]["feedback"][-1]["detail"])
        self.assertIn("content", first["sources"]["README.md"])
        self.assertFalse(first["retrieval"]["final_architect_turn"])
        self.assertEqual(self.engine.tick()["phase"], "test_design")
        _, second, final = context_report(self.engine.store, "architect")["calls"]
        self.assertEqual([second["rejected_ranges"], final["rejected_ranges"]], [1, 1])
        self.assertTrue(final["final_architect_turn"])
        self.assertTrue(final["stalled"])
        self.assertEqual(final["followups_remaining"], 0)
        self.assertEqual(len(self.peer.calls), 4)

    def test_window_capacity_and_path_guards(self):
        paths = ["p#L1-L401", "q#L2-L401"]
        self.assertEqual(requested_windows(paths, 2), (["q#L2-L401"], 0, 1))
        self.assertEqual(requested_windows(paths, 3), (["p#L1-L400", "p#L401-L401", "q#L2-L401"], 1, 0))
        with self.assertRaisesRegex(Closed, "Unsafe repository path"):
            requested_windows(["../bad#L1-L500"], 1)

    def test_final_architect_contract_keeps_scope_and_cannot_request_more_reads(self):
        for protocol, schemas in [(None, ROLE_SCHEMAS), ("regions/v1", SCOPED_SCHEMAS)]:
            retrieval = {"edit_protocol": protocol, "final_architect_turn": True}
            fields = response_schema(dict(phase="architect", retrieval=retrieval))["properties"]
            self.assertEqual("anchors" in fields, bool(protocol))
            self.assertEqual(fields["verdict"]["enum"], ["ready", "blocked"])
            for name in ("requested_files", "requested_searches", "requested_facts"):
                with self.assertRaises(SchemaValidationError):
                    validate_instance(["again"], fields[name])
                validate_instance([], fields[name])
            self.assertIn("need_context", schemas["architect"]["properties"]["verdict"]["enum"])

    def test_seed_and_dependencies_survive_restart_without_crossing_roles(self):
        # The writable source set can exceed the optional recent-read allowance.
        product = self.case.product
        for path in ("cli.py", "view.py", "app.py"):
            with (product / path).open("a") as source:
                source.write("# " + "x" * 14300 + "\n")
        repo = GitRepository(product, "main")
        repo.command("add", "app.py", "cli.py", "view.py")
        repo.command("commit", "-qm", "Three writable modules")
        seeds = ["app.py", "cli.py", "view.py"]
        self.case.config["allowed_paths"] = seeds
        self.start(["README.md", "missing.py"], ["tools/test.py"])
        for expected in ("architect", "architect", "test_design", "developer"):
            self.engine = Controller(self.engine.root, reasoning=self.peer)
            status = self.engine.tick()
            self.assertEqual(status["phase"], expected, status)
        _, initial, lookup, plan, design = self.peer.calls
        self.assertEqual(set(initial["sources"]), set(seeds))
        self.assertTrue(lookup["sources"]["missing.py"]["missing"])
        for payload in (lookup, plan):
            self.assertFalse(payload["retrieval"].get("stalled"))
            for path in [*seeds, "README.md"]:
                self.assertEqual(payload["sources"].get(path, {}).get("content"),
                                 (product / path).read_text(), path)
            self.assertNotIn("tools/test.py", payload["authority"]["allowed_paths"])
        self.assertIn("content", plan["sources"]["tools/test.py"])
        self.assertNotIn("missing.py", plan["sources"])
        self.assertNotIn("README.md", design["sources"])
        self.assertNotIn("tools/test.py", design["sources"])

    def test_requested_source_wins_last_file_slot(self):
        self.case.config["limits"]["context_files"] = 1
        self.start(["README.md"], ["tests/test_base.py"])
        for path in ("app.py", "README.md", "tests/test_base.py"):
            self.engine.tick()
            sources = self.peer.calls[-1]["sources"]
            self.assertEqual(list(sources), [path])
            self.assertIn("content", sources[path])

    def test_requested_source_wins_under_byte_pressure(self):
        self.case.config["limits"]["context_bytes"] = 1000
        product = self.case.product
        with (product / "app.py").open("a") as source:
            source.write("# " + "x" * 950 + "\n")
        GitRepository(product, "main").command("commit", "-qam", "Large source")
        self.start(["tests/test_base.py"])
        self.engine.tick()
        status = self.engine.tick()
        self.assertEqual(status["phase"], "test_design", status)
        sources = self.peer.calls[-1]["sources"]
        self.assertIn("content", sources["tests/test_base.py"])
        self.assertIn("app.py", self.peer.calls[-1]["omitted_paths"])
        self.assertIn("observed_sha256", self.engine.task["memory"]["architect"]["sources"]["app.py"])
        self.assertLessEqual(sum(len(s.get("content", "").encode()) for s in sources.values()), 1000)

    def test_alternating_already_seen_excerpts_allow_one_decision_only(self):
        self.start(["README.md"], ["app.py#L1-L2"], ["README.md#L1-L1"])
        for _ in range(3):
            status = self.engine.tick()
        turn = self.peer.calls[-1]
        self.assertEqual(turn["phase"], "architect")
        self.assertTrue(turn["retrieval"].get("stalled"))
        self.assertEqual(turn["retrieval"]["context_followups_remaining"], 0)
        self.assertFalse(turn["retrieval"].get("final_test_turn"))
        self.assertEqual(status["status"], "BLOCKED_POLICY", status)
        self.assertEqual(status["diagnostic"]["code"], "CONTEXT_LIMIT", status)
        self.assertEqual(self.engine.tick()["status"], "BLOCKED_POLICY")
        self.assertEqual(len(self.peer.calls), 4)
        self.assertEqual(self.engine.state["model_calls"], 4)
        self.assertIsNone(self.engine.state["pending"])
