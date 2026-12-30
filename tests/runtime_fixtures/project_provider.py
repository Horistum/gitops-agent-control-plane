"""Offline protocol peer for CI. Assert delivery uses real inventory and retrieval."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime_support import proposal


def answer(payload, *, regions=False):
    result = _answer(payload, regions=regions)
    check = payload["retrieval"].get("independent_checks")
    if check:
        result["data_boundary"] = "internal"
        if payload["phase"] == "tester":
            result["edits"][0]["content"] += (
                "\ndef check_signature(case, variant):\n"
                "    with case.assertRaises(TypeError):\n"
                "        value(1)\n")
            result["probes"] = [dict(criterion_id="AC-1", kind="boundary",
                                     helper="check_signature", base_failures=[])]
        if "observed" in check:
            result["checked_probes"] = [row["test_id"] for row in check["observed"]]
    return result


def _answer(payload, *, regions=False):
    phase, task = payload["phase"], payload["task"]
    if regions and phase in ("architect", "developer"):
        assert payload["retrieval"]["edit_protocol"] == "regions/v1"
    if phase == "discovery":
        assert "app.py" in payload["retrieval"]["inventory"]["paths"]
        assert not task["context"]
    if phase == "architect" and not task.get("turn"):
        return dict(proposal(payload), verdict="need_context", requested_searches=["value"],
                    requested_files=["app.py"], **({"anchors": []} if regions else {}))
    if phase == "architect":
        assert payload["task"]["search_results"]["value"]["matches"]
        assert "return 1" in payload["sources"]["app.py"]["content"]
    if phase == "tester":
        assert "return 2" in payload["sources"]["app.py"]["content"]
    if regions and phase == "developer":
        region, = payload["retrieval"]["editable_regions"]
        assert region["path"] == "app.py" and not region["whole_file"]
        assert region["first_line"] == 2 and region["line_count"] == 1
        revised = bool(task["repairs"])
        assert region["content"] == ("    return 2\n" if revised else "    return 1\n")
        if revised:
            selected, = payload["retrieval"]["owner_selected_hunks"]
            assert (selected["new_start"], selected["new_end"]) == (1, 2)
        content = "    return 2  # Rechecked after feedback\n" if revised else "    return 2\n"
        return dict(verdict="ready", summary="Replace the planned return line.", risk="low",
                    requested_files=[], requested_searches=[], requested_facts=[], findings=[],
                    acceptance_evidence=[], replacements=[dict(id=region["id"], delete_file=False, content=content)])
    result = proposal(dict(payload, task=dict(task, context=["app.py"])))
    if regions and phase == "architect":
        result["anchors"] = [dict(path="app.py", original="    return 1\n")]
    preserved = [row for row in payload["criteria"] if row["kind"] == "compatibility"]
    if phase == "test_design":
        result["scenarios"].extend(dict(criterion_id=row["id"], description=row["text"]) for row in preserved)
    if phase == "tester":
        path, = payload["authority"]["test_paths"]
        result["edits"][0]["path"] = path
        if "Python unittest discovery" in task_description(payload):
            result["bindings"][0]["test_id"] = Path(path).stem + "." + result["bindings"][0]["test_id"]
        if preserved:
            criterion, = preserved
            assert criterion["text"] == "value() still returns an integer."
            result["edits"][0]["content"] += (
                "    def test_return_type(self):\n"
                "        self.assertIs(type(value()), int)\n")
            identity = result["bindings"][0]["test_id"].rsplit(":", 1)[0] + ":test_return_type"
            result["bindings"].append(dict(criterion_id=criterion["id"], test_id=identity, mode="regression"))
    return result


def task_description(payload):
    return payload["goal"]["items"][0]["description"]


if __name__ == "__main__":
    request = json.load(sys.stdin)
    version = 2 if sys.argv[1:] == ["--v2"] else 1
    if request.get("schema") == "command-reasoning/check/v1":
        json.dump(dict(schema=request["schema"], ready=True, protocol=version, model_called=False), sys.stdout)
    elif version == 2:
        assert request["schema"] == "command-reasoning/v2"
        assert request["output_schema"] == request["response_schema"]["properties"]["result"]
        result = answer(request["input"], regions=True)
        assert set(request["output_schema"]["required"]) == set(result)
        json.dump(dict(schema=request["schema"], result=result, usage=dict(input_tokens=100, output_tokens=30),
                       provider=dict(id="fixture", model=request["model"], request_id=request["effect_id"])), sys.stdout)
    else:
        json.dump(answer(request["input"]), sys.stdout)
