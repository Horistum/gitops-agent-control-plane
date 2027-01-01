"""Reproduce the three planner turns of a medium-risk, three-module CLI change."""
from copy import deepcopy
import os
import sys
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.io import digest
from agent_runtime.project_windows import supplied
import test_project_cli as fixtures


CLI, PROJECT, VIEW = "pkg/cli.py", "pkg/project.py", "pkg/view.py"
STORE, REPORT = "pkg/store.py", "pkg/report.py"
SUITES = ["tests/test_" + name + ".py" for name in ("history", "summary", "records")]
READS = [[STORE, *SUITES], [REPORT, VIEW + "#L33-L74", CLI + "#L276-L290"]]
ANCHORS = [(CLI, '    parser.add_argument("--json")'), (CLI, '    if op == "history":'),
           (PROJECT, '    def history(self):'), (VIEW, 'def print_history(rows):')]


def rows(n, width=48):
    return ("    # " + "x" * (width - 7) + "\n") * n


class PlannerDelivery(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.ProjectTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.isolated_test_peer()
        self.calls = []
        self.reads = deepcopy(READS)
        self.files = {
            CLI: ("from .store import Store\n\ndef configure(parser):\n" + rows(87) + ANCHORS[0][1] +
                  "\n    return parser\n\ndef unrelated():\n" + rows(126) +
                  "    return 0\n\ndef dispatch(op):\n" + ANCHORS[1][1] + "\n        return 42\n" +
                  rows(50) + "    return None\n\ndef main():\n" + rows(12) + "    return dispatch('start')\n"),
            PROJECT: ("from .store import Store\nclass Project:\n    def other(self):\n" + rows(200) +
                      "        return run(['git', '--no-pager'])\n" + ANCHORS[2][1] + "\n        return Store()\n"),
            VIEW: ("from .report import usage_report\n" + ANCHORS[3][1] + "\n    print(rows)\n\n"
                   "def usage_table(rows):\n" + rows(63) + "    return usage_report(rows)\n\n"
                   "def unrelated():\n" + rows(155) + "    return 1\n"),
            STORE: "class Store:\n" + rows(290) + "    def snapshot(self): return 1\n",
            REPORT: "def usage_report(rows):\n" + rows(100) + "    return rows\n",
            **{name: rows(115) for name in SUITES},
        }
        (case.product / "pkg").mkdir()
        for name, body in self.files.items():
            (case.product / name).write_text(body)
        case.git("add", ".")
        case.git("commit", "-qm", "Multiple planning targets and dependencies")
        home = case.root / "codex"
        home.mkdir(mode=0o700)
        (home / "codex").symlink_to(sys.executable)
        self.enterContext(patch.dict(os.environ, PATH=str(home) + os.pathsep + os.environ["PATH"]))
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.preflight"))
        case.invoke("init", "--allow", PROJECT, "--allow", CLI, "--allow", VIEW, "--image", fixtures.IMAGE,
                    "--codex-home", str(home), "--risk", "medium", "--model-calls", "20", "--tokens", "450000")
        _, head, policy, goal, _ = case.project.inputs("Add history --usage using usage_report")
        engine = case.project.start(policy, goal, head)
        self.root = engine.root
        for phase in ("baseline", "architect"):
            self.assertEqual(self.advance()["phase"], phase)

    def advance(self):
        # Exercise the durable checkpoint, including JSON ordering, on every turn.
        self.engine = Controller(self.root, reasoning=self)
        return self.engine.tick()

    def execute(self, payload):
        result = dict(summary="Inspect the report contract", verdict="ready", risk="medium", findings=[],
                      acceptance_evidence=[], requested_files=[], requested_searches=[], requested_facts=[])
        if payload["phase"] == "discovery":
            result.update(selected_item=payload["eligible_items"][0])
        else:
            self.assertEqual(payload["phase"], "architect")
            i = len(self.calls)
            self.calls.append(deepcopy(payload))
            result.update(anchors=[], working_set=[], steps=[], data_boundary="stored")
            if i < len(self.reads):
                result.update(verdict="need_context", requested_files=self.reads[i])
            else:
                result.update(anchors=[dict(path=p, original=line) for p, line in ANCHORS],
                              working_set=[PROJECT, CLI, VIEW], steps=["Check the public CLI"])
        return dict(result=result, usage=dict(input_tokens=21000, output_tokens=250))

    def assert_sources(self, payload):
        sources = payload["sources"]
        self.assertLessEqual(len(sources), 24)
        self.assertLessEqual(sum(len(s.get("content", "").encode()) for s in sources.values()), 100000)
        for query, source in sources.items():
            path = query.rsplit("#L", 1)[0]
            text = self.files[path]
            self.assertEqual(digest(text.encode()), source["sha256"])
            if "excerpt" in source:
                part = source["excerpt"]
                text = "".join(text.splitlines(True)[part["start"] - 1:part["end"]])
            self.assertEqual(source["content"], text)
        self.assertEqual(set(payload["authority"]["allowed_paths"]), {CLI, PROJECT, VIEW})

    def test_complementary_lookups_rebuild_the_complete_final_plan_after_restart(self):
        for _ in range(2):
            self.assertEqual(self.advance()["phase"], "architect")
        # No controller read may use the live checkout in place of its Git snapshot.
        (self.case.product / STORE).write_text("dirty\n")

        class Interrupted(BaseException):
            pass

        def stop(_):
            raise Interrupted()

        self.engine = Controller(self.root, reasoning=self)
        self.engine.store.after_receipt = stop
        with self.assertRaises(Interrupted):
            self.engine.tick()
        state = self.advance()
        self.assertEqual(state["phase"], "test_design", state)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.engine.state["model_calls"], 4)
        self.assertEqual(len(self.engine.task["edit_regions"]["spans"]), 4)
        initial, lookup, final = self.calls
        for call in self.calls:
            self.assert_sources(call)
        self.assertIn(REPORT, initial["sources"])
        self.assertTrue(final["retrieval"]["final_architect_turn"])
        self.assertTrue(final["retrieval"]["stalled"])
        self.assertEqual(final["retrieval"]["context_followups_remaining"], 0)
        self.assertTrue(all(supplied(q, lookup["sources"]) for q in READS[0]))
        self.assertTrue(all(supplied(q, final["sources"]) for q in READS[1]))
        for path in (CLI, PROJECT, VIEW, REPORT, STORE):
            with self.subTest(path=path):
                self.assertEqual(final["sources"].get(path, {}).get("content"), self.files[path])
                self.assertNotIn(path, final["omitted_paths"])
        self.assertFalse(set(SUITES).intersection(final["sources"]))
        prior_ranges = {key for key, row in lookup["sources"].items() if row.get("excerpt")}
        self.assertTrue(prior_ranges)
        self.assertTrue(prior_ranges.isdisjoint(final["memory"]["sources"]))
        self.assertTrue(prior_ranges.issubset(self.engine.task["memory"]["architect"]["sources"]))

    def test_first_followup_keeps_the_named_api_and_neighboring_code(self):
        self.reads = self.reads[:1]
        self.assertEqual(self.advance()["phase"], "architect")
        self.assertEqual(self.advance()["phase"], "test_design")
        _, lookup = self.calls
        self.assert_sources(lookup)
        sources = lookup["sources"]
        self.assertTrue(all(supplied(q, sources) for q in READS[0]))
        self.assertIn(REPORT, sources)
        text = "".join(s["content"] for s in sources.values())
        for _, line in ANCHORS:
            self.assertIn(line, text)
        self.assertIn("def usage_table(", text)
        self.assertIn("def main(", text)
        self.assertNotIn("def other(self)", text)


class PlannerLimits(unittest.TestCase):
    def setUp(self):
        from agent_runtime.project_context import planning_reads
        self.reads = planning_reads
        self.policy = dict(project_workflow={"delivery_economy": "v1"}, allowed_paths=[CLI],
                           test_paths=["tests/test_extra.py"], protected_paths=["pkg/private.py"],
                           path_syntax="segments-v2")
        self.named = "pkg/custom_validator.py"
        self.paths = [CLI, SUITES[0], "pkg/private.py", STORE, self.named, "pkg/third.py"]
        self.previous = dict(entries=[dict(source_paths=self.paths)],
                             sources={p: dict(observed_sha256="hash", observed_bytes=11000) for p in self.paths})

    def selected(self, **task):
        return self.reads(self.policy, task, "Call custom_validator", self.previous)[1]

    def test_retention_prioritizes_named_contracts_and_expires_incidental_reads(self):
        self.assertEqual(self.selected(), [self.named, STORE])
        self.assertEqual(self.selected(requested_files=[STORE + "#L1-L5"]), [self.named, "pkg/third.py"])
        self.previous["entries"].append(dict(source_paths=[self.named, STORE]))
        self.assertEqual(self.selected(), [self.named])
        self.policy["project_workflow"].clear()
        self.assertFalse(self.selected())

    def test_cap_omissions_and_existing_file_byte_limits(self):
        from agent_runtime.project_context import project_seeds
        from agent_runtime.project_windows import prefer_requested_windows
        from control_plane_core import context_files
        self.previous["sources"][self.named]["observed_bytes"] = 23500
        self.assertEqual(self.selected(), [self.named])
        self.previous["sources"][self.named].pop("observed_sha256")
        self.assertEqual(self.selected(), [STORE, "pkg/third.py"])
        self.policy["limits"] = dict(context_bytes=1000, context_files=1)
        task = dict(risk="medium", requested_files=[CLI + "#L3-L4"])
        seeds, limit = project_seeds(self.policy, task, "architect", self.previous, [])
        retained = prefer_requested_windows(task, "architect", seeds, self.previous, planning_targets=[CLI])
        offered, omitted = context_files([], task["requested_files"], retained, 1)
        self.assertEqual(limit, 1000)
        self.assertEqual(offered, task["requested_files"])
        self.assertIn(CLI, omitted)
        self.assertNotIn(CLI, prefer_requested_windows(task, "architect", seeds, self.previous))

    def test_an_excerpt_and_its_file_cannot_spend_both_dependency_slots(self):
        partial = self.named + "#L1-L5"
        self.previous["entries"] = [dict(source_paths=[self.named]), dict(source_paths=[partial, STORE])]
        self.previous["sources"][partial] = dict(observed_sha256="lines", observed_bytes=215,
                                                excerpt=dict(start=1, end=5))
        self.assertEqual(self.selected(), [self.named, STORE])


class PlannerRanges(unittest.TestCase):
    def test_requested_anchor_keeps_exact_code_without_unrelated_repeats(self):
        from agent_runtime.project_navigation import planning_repeats
        from agent_runtime.prompts import codex_request
        from agent_runtime.reasoning import provider_request
        from types import SimpleNamespace

        lines = ["def unrelated():\n", *rows(280).splitlines(True), "    pass\n",
                 "def history():\n", "    return read()\n", "def read():\n", "    return 17\n"]
        text = "".join(lines)
        sha = digest(text.encode())
        task = dict(risk="medium", requested_files=[PROJECT + "#L283-L284", PROJECT + "#L286-L286"])
        policy = dict(reasoning=dict(kind="codex"), limits=dict(context_files=24),
                      project_workflow=dict(delivery_economy="v1", coordinated_review="v1"),
                      allowed_paths=[PROJECT])
        previous = dict(sources={PROJECT: dict(sha256=sha, observed_sha256=sha, observed_bytes=len(text))})
        engine = SimpleNamespace(policy=policy, task=task, goal=dict(objective="Extend history"), state={})
        original = dict(phase="architect", retrieval=dict(context_followups_remaining=1),
                        sources={PROJECT: dict(content=text, sha256=sha)})
        view = deepcopy(original)
        planning_repeats(engine, view, previous)
        self.assertLess(len(codex_request(provider_request(view))),
                        len(codex_request(provider_request(original))) // 2)
        for query in task["requested_files"]:
            self.assertTrue(supplied(query, view["sources"]))
        self.assertEqual(view["sources"][PROJECT + "#L283-L286"]["content"], "".join(lines[282:]))
        self.assertNotIn(PROJECT, view["sources"])
        for saved in (original, view):
            with patch.dict(engine.state, pending=dict(kind="model", request=dict(payload=saved))):
                replay = deepcopy(original)
                planning_repeats(engine, replay, previous)
                self.assertEqual(replay, saved)
        # The full target survives a request outside the focus, a whole-file
        # request, an owner input, and every final turn.
        for obj, change in ((task, dict(requested_files=[PROJECT + "#L1-L2"])),
                            (task, dict(requested_files=[PROJECT])),
                            (task, dict(context=[PROJECT + "#L285-L285"])),
                            (original["retrieval"], dict(context_followups_remaining=0)),
                            (policy["project_workflow"], dict(coordinated_review=None))):
            with self.subTest(change=change), patch.dict(obj, change):
                view = deepcopy(original)
                planning_repeats(engine, view, previous)
                self.assertEqual(view, original)
