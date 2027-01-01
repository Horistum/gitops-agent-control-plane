"""One rejection can hide several independently enforced criteria."""
from unittest import TestCase
from unittest.mock import patch

from agent_runtime import project_evidence as evidence
from agent_runtime.controller import Controller
from agent_runtime.io import Closed
from agent_runtime.reasoning import provider_request
import test_project_coordination as fixtures
from test_project_guard_sites import sample


SOURCE = b'''def read(record):
    if (not isinstance(record, dict)  # outer shape
            or not isinstance(
                record.get("data"), dict)):  # inner shape
        raise ValueError("invalid input")
    return "ok"
'''


class FieldChecks(TestCase):
    def test_isolates_nested_rejection_preserving_short_circuit_and_exceptions(self):
        for source in (SOURCE, SOURCE.replace(b"record", "řádek".encode()).replace(b"\n", b"\r\n")):
            with self.subTest(source=source):
                whole, nested = sample(source, tracked=[], isolate_fields=True)
                self.assertEqual([whole], sample(source, tracked=[]))
                self.assertNotEqual(whole["target"], nested["target"])
                self.assertEqual(nested["last_or_line"], 3)
                changed = nested["content"]
                self.assertEqual(changed.count(b"\r\n"), source.count(b"\r\n"))
                self.assertIn(b"# inner shape", changed)
                self.assertIn(b'raise ValueError("invalid input")', changed)
                # Execute only a fixed local fixture, never a provider response.
                names = {}
                exec(changed, names)
                read = names["read"]
                self.assertEqual(read({"data": {}}), "ok")
                self.assertEqual(read({"data": []}), "ok")
                with self.assertRaises(ValueError):
                    read([])

                class Fault(dict):
                    def get(self, name):
                        raise RuntimeError("actual lookup")

                with self.assertRaisesRegex(RuntimeError, "actual lookup"):
                    read(Fault())

    def test_legacy_and_full_sample_unchanged_unless_exact_disputed_site_is_pinned(self):
        self.assertEqual(sample(SOURCE), sample(SOURCE, isolate_fields=True))
        self.assertFalse(sample(SOURCE, SOURCE, tracked=[], isolate_fields=True))
        unsafe = SOURCE.replace(b"record.get", b"record.pop")
        self.assertFalse(sample(unsafe, tracked=[], isolate_fields=True))
        scalar = b"def read(n):\n    if n < 0 or n > 99: raise ValueError\n"
        for raw in (SOURCE.replace(b" or ", b" and "), scalar):
            self.assertEqual(sample(raw, tracked=[]), sample(raw, tracked=[], isolate_fields=True))
        functions = [SOURCE.replace(b"read", f"read{i}".encode()) for i in range(10)]
        expanded = b"".join(functions)
        ordinary = sample(expanded, tracked=[])
        self.assertEqual(len(ordinary), 8)
        self.assertEqual(ordinary, sample(expanded, tracked=[], isolate_fields=True))
        target = sample(functions[0], tracked=[], isolate_fields=True)[1]["target"]
        moving = sample(b"# shift\n" + expanded, tracked=[target], isolate_fields=True)
        self.assertEqual(len(moving), 8)
        row, = [r for r in moving if r["target"] == target]
        self.assertEqual(row["last_or_line"], 4)
        other = SOURCE.replace(b'"data"', b'"new_key"')
        self.assertFalse({r["target"] for r in sample(SOURCE, tracked=[], isolate_fields=True)}
                         & {r["target"] for r in sample(other, tracked=[], isolate_fields=True)})


class FieldDelivery(TestCase):
    def answer(self, payload):
        response = self.peer.answer(payload)
        phase, result = payload["phase"], response["result"]
        if phase == "developer":
            edit, = result["replacements"]
            edit["content"] = edit["content"].replace("    return n if", (
                "    if (record.get('reserved') is True or\n"
                "            not isinstance(record.get('data', {}), dict)):\n"
                "        raise ValueError('bad input')\n"
                "    return n if"))
        if phase == "tester":
            check = payload["retrieval"]["independent_checks"]
            first, second = payload["retrieval"]["guard_targets"]["app.py"]
            self.assertEqual(second, dict(line=first["line"], last_or_line=first["line"] + 1))
            self.assertIn("last_or_line", provider_request(payload)["instructions"])
            edit, = result["edits"]
            if "supplement" in check:
                self.assertEqual(check["isolate_guards"], [dict(path="app.py", **second)])
                self.assertIn("last OR operand", check["supplement"])
                edit["content"] = (
                    "from app import value\n"
                    "def check_revision(case, variant):\n"
                    "    case.control(value({'n': 3, 'data': {}}), 3)\n"
                    "    with case.assertRaises(ValueError):\n"
                    "        value({'n': 3, 'data': [] if variant == 'revision' else 's'})\n")
            else:
                edit["content"] = edit["content"].replace(
                    "    case.assertEqual(value({'n': 0}), 0)",
                    "    case.assertEqual(value({'n': 0}), 0)\n"
                    "    with case.assertRaises(ValueError):\n"
                    "        value({'n': 3, 'reserved': True})")
        if phase in ("reviewer", "architect_accept"):
            self.assertIn("last_or_line", provider_request(payload)["instructions"])
            whole, tail = payload["retrieval"]["independent_checks"]["guard_checks"]
            self.assertEqual(whole["status"], "detected")
            self.seen.append((phase, tail["status"]))
            if tail["status"] == "survived":
                result["guard_assessments"] = []
            # Omit the assessment on purpose. The controller must never let a
            # general rejection and two ready verdicts waive this missing proof.
        return response

    def test_two_independent_passes_cannot_waive_the_unexercised_field(self):
        self.peer = fixtures.Coordinated()
        self.addCleanup(self.peer.doCleanups)
        self.peer.setUp()
        self.peer.trial.review_gap = False
        self.peer.gaps = {}
        self.peer.args = ("run", "Return two. Reject reserved records and invalid data shapes.", "--coordinate")
        self.seen = []
        self.enterContext(patch("agent_runtime.reasoning.Reasoning.execute", side_effect=self.answer))
        state = self.peer.drive()
        self.assertEqual(self.seen, [(phase, status) for status in ("survived", "detected")
                                     for phase in ("reviewer", "architect_accept")])
        self.assertEqual((state["task"]["repairs"], state["task"]["test_repairs"]), (0, 1))
        self.assertEqual(self.peer.trial.observed.count("developer"), 1)
        self.assertEqual(self.peer.trial.observed.count("tester"), 2)
        self.assertEqual(state["model_calls"], len(self.peer.trial.observed))
        self.assertIn("last OR operand line", self.peer.trial.invoke("diff"))
        engine = Controller(self.peer.trial.project.root())
        evidence.require(engine)
        whole, tail = engine.task["guard_checks"]
        self.assertEqual(len(tail["failed"]), 2)
        for change in (dict(last_or_line=100), dict(receipt=whole["receipt"]), dict(target=whole["target"])):
            with patch.dict(tail, change), self.assertRaises(Closed):
                evidence.require(engine)
        self.peer.trial.invoke("approve", answer="approve")
        self.peer.trial.invoke("resume")
        self.assertEqual(self.peer.trial.state()["status"], "COMPLETED")
