"""Path-specific evidence for shared validators under the autonomous repair policy."""
import unittest
from unittest.mock import patch

from agent_runtime import project_evidence as evidence
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.project_mutations import select
from agent_runtime.reasoning import provider_request
from agent_runtime.store import Store
from agent_runtime.verification import Verification
import test_project_evidence as fixtures
from test_project_mutations import Blobs


SOURCE = b'''def inspect(entries, pending, nested, transform):
    def validate(value, ref):
        if not isinstance(value, dict) or transform(value) != ref:
            raise ValueError("invalid binding")
    for item in entries.values():
        validate(item["data"], item["id"])
    for item in pending + []:
        if "data" in item:
            validate(item["data"], item["id"])
    class Reader:
        def read(self, record):
            validate(record["data"], record["id"])
    Reader().read(nested)
'''


def sample(raw, old=b"", **options):
    repo = Blobs({"app.py": raw}, {"app.py": old})
    return select(repo, "base", "head", ["app.py"], autonomous=True, **options)


class CallSites(unittest.TestCase):
    def test_exactly_one_caller_is_relaxed_and_every_predicate_still_runs(self):
        for raw in (SOURCE, SOURCE.replace(b"\n", b"\r\n")):
            alternatives = sample(raw)
            self.assertEqual([row["call_line"] for row in alternatives], [6, 9, 12])
            for index, row in enumerate(alternatives):
                self.assertEqual(row["line"], 3)
                self.assertEqual(row["content"].count(b"\r"), raw.count(b"\r"))
                self.assertEqual(row["content"].count(b"\n"), raw.count(b"\n"))
                namespace = {}
                # The input is the static fixture above, never a provider response.
                exec(row["content"], namespace)
                visited = []

                def transform(data):
                    visited.append(data)
                    return data["key"]

                def inspect(damaged):
                    items = [{"id": i, "data": {"key": i}} for i in range(3)]
                    items[damaged]["id"] = 99
                    namespace["inspect"]({"first": items[0]}, [items[1]], items[2], transform)

                inspect(index)
                self.assertEqual(visited, [{"key": 0}, {"key": 1}, {"key": 2}])
                for other in set(range(3)) - {index}:
                    with self.assertRaises(ValueError):
                        inspect(other)

    def test_legacy_sample_and_replay_stable_even_when_files_shift(self):
        raw = SOURCE + b"\ndef other(x):\n    if not x: raise ValueError()\n"
        legacy = select(Blobs({"app.py": raw}), "base", "head", ["app.py"])
        self.assertEqual([r["line"] for r in legacy], [16])
        self.assertEqual(sample(raw, maximum=1), legacy)
        self.assertFalse(sample(b"# shifted\n" + raw, raw))
        self.assertEqual(sample(raw), sample(raw))
        before = SOURCE.replace(b'validate(record["data"], record["id"])', b'pass')
        self.assertEqual([r["call_line"] for r in sample(SOURCE, before)], [12])

    def test_skip_aliases_rebinding_and_unsupported_control_flow(self):
        for alt in (SOURCE + b"    alias = validate\n",
                    SOURCE.replace(b"nested, transform", b"nested, transform, validate"),
                    SOURCE.replace(b"def validate", b"@decorator\n    def validate"),
                    SOURCE.replace(b"transform(value)", b"(x := transform(value))"),
                    SOURCE.replace(b"entries.values()", b"stream()"),
                    SOURCE.replace(b"for item in pending + []:", b"while item:"),
                    SOURCE.replace(b"    class Reader:", b"    validate = other\n    class Reader:"),
                    SOURCE.replace(b"def validate", b"_agentctl_omit_raise = 1\n    def validate")):
            with self.subTest(alt=alt):
                self.assertEqual(sample(alt), [])

    def test_limit_is_independent_of_requested_sample_size(self):
        many = SOURCE + b'    validate(nested["data"], nested["id"])\n' * 20
        self.assertEqual(len(sample(many, maximum=10_000)), 8)

    def test_incomplete_review_on_an_existing_fix_collects_all_isolated_gaps(self):
        task = dict(frozen_tests={"bindings": [], "checks": []}, guard_checks=[
            dict(path="m.py", line=3, call_line=n, status="survived", failed=[]) for n in (6, 9, 12)])
        output = dict(verdict="fix", findings=[dict(kind="correctness", severity="medium", description="fault")],
                      checked_probes=[], guard_assessments=[
                          dict(id="G1", test_id="", reason="Alternate path", status="gap")])
        self.assertEqual(len(evidence.review(task, output)["findings"]), 2)
        result = evidence.review(task, output, batch=True)
        self.assertEqual(len(result["findings"]), 4)
        self.assertEqual(result["findings"][0], output["findings"][0])
        text = str(result["findings"])
        for n in (6, 9, 12):
            self.assertEqual(text.count("call line " + str(n)), 1)
        alone = evidence.review(task, dict(output, findings=[]), batch=True)
        self.assertEqual(len(alone["findings"]), 3)
        bare = dict(output, findings=[], guard_assessments=[])
        self.assertEqual(evidence.review(task, bare, batch=True)["findings"], [])


class SharedValidationDelivery(unittest.TestCase):
    def answer(self, payload):
        if payload["phase"] in ("reviewer", "architect_accept"):
            response = self.fixture.trial.reply(payload)
            result = response["result"]
            check = payload["retrieval"]["independent_checks"]
            result["checked_probes"] = [row["ref"] for row in check["observed"]]
            self.assertIn("call_line", provider_request(payload)["instructions"])
            self.assertNotIn("sha256", str(check["guard_checks"]))
            self.assertEqual(check["guard_checks"][1]["example_failures"], ["P1"])
            misses = [row["call_line"] for row in check["guard_checks"] if row["status"] == "survived"]
            self.reviews.append(misses)
            if misses:
                result.update(verdict="fix", guard_assessments=[], findings=[
                    dict(kind="testing", severity="medium", description="Cover the alternate field.")])
            return response
        response = self.fixture.answer(payload)
        if payload["phase"] == "developer":
            edit, = response["result"]["replacements"]
            edit["content"] = edit["content"].replace(
                "    if n == 33 or n == 34:\n        raise ValueError('reserved')\n",
                "    def validate(code):\n"
                "        if code == 33:\n"
                "            raise ValueError('reserved')\n"
                "    validate(n)\n"
                "    validate(record.get('alternate'))\n"
                "    validate(record.get('extra'))\n")
        if payload["phase"] == "tester":
            check = payload["retrieval"]["independent_checks"]
            self.assertIn("guard_targets", provider_request(payload)["instructions"])
            sites = payload["retrieval"]["guard_targets"]["app.py"]
            self.assertEqual(sites, [dict(line=8), *(dict(line=8, call_line=n) for n in (10, 11, 12))])
            edit, = response["result"]["edits"]
            if "supplement" in check:
                self.assertIn("call line 11", check["supplement"])
                self.assertIn("call line 12", check["supplement"])
                edit["content"] = edit["content"].replace(
                    "{'n': 33 if variant == 'revision' else 34}",
                    "{'n': 32, ('alternate' if variant == 'revision' else 'extra'): 33}")
            else:
                edit["content"] = edit["content"].replace(
                    "    case.assertEqual(value({'n': 0}), 0)",
                    "    case.assertEqual(value({'n': 0}), 0)\n"
                    "    with case.assertRaises(ValueError):\n"
                    "        value({'n': 33})")
        return response

    def test_recover_guard_receipt_repair_two_sibling_paths_in_one_pass_and_remeasure(self):
        fixture = self.fixture = fixtures.IsolatedChecks()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.reviews = []
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        engine = fixture.start()
        self.assertEqual(engine.tick()["phase"], "independent_verify")
        calls = engine.state["model_calls"]

        def crash(_):
            raise KeyboardInterrupt

        engine.store.after_receipt = crash
        with self.assertRaises(KeyboardInterrupt):
            engine.tick()
        pending = Store(fixture.root).state["pending"]
        self.assertEqual(pending["request"]["payload"]["guard"]["call_line"], 10)
        replay = Controller(fixture.root)
        with patch.object(Verification, "observe", side_effect=AssertionError("unexpected execution")):
            self.assertEqual(replay.tick()["phase"], "independent_verify")
        self.assertEqual(replay.task["guard_checks"][1]["receipt"], pending["id"])
        self.assertEqual(replay.state["model_calls"], calls)
        self.assertIn("NEEDS_DECISION", fixture.invoke("resume", expected=2))
        end = Controller(fixture.root)
        self.assertEqual(self.reviews, [[11, 12], [], []])
        self.assertEqual((end.task["repairs"], end.task["test_repairs"]), (0, 1))
        self.assertEqual(fixture.trial.observed.count("developer"), 1)
        self.assertEqual(fixture.trial.observed.count("tester"), 2)
        self.assertFalse(end.task.get("merge_sha"))
        self.assertEqual(end.state["model_calls"], len(fixture.trial.observed))
        observed = end.task["guard_checks"]
        self.assertEqual([r["status"] for r in observed], ["detected"] * 4)
        self.assertIn("AgentctlNegativeControls:test_1_boundary", observed[1]["failed"][0])
        self.assertEqual(len({r["mutated_sha256"] for r in observed}), 4)
        self.assertEqual(len({r["original_sha256"] for r in observed}), 1)
        evidence.require(end)
        for override in (dict(call_line=10), dict(mutated_sha256="wrong"), dict(receipt=pending["id"])):
            with patch.dict(observed[2], override), self.assertRaises(Closed):
                evidence.require(end)
