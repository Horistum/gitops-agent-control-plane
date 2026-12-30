"""Offline protocol peer for CI. Assert delivery uses real inventory and retrieval."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runtime_support import proposal


def answer(payload):
    phase, task = payload["phase"], payload["task"]
    if phase == "discovery":
        assert "app.py" in payload["retrieval"]["inventory"]["paths"]
        assert not task["context"]
    if phase == "architect" and not task.get("turn"):
        return dict(proposal(payload), verdict="need_context", requested_searches=["value"],
                    requested_files=["app.py"])
    if phase == "architect":
        assert payload["task"]["search_results"]["value"]["matches"]
        assert "return 1" in payload["sources"]["app.py"]["content"]
    if phase == "tester":
        assert "return 2" in payload["sources"]["app.py"]["content"]
    result = proposal(dict(payload, task=dict(task, context=["app.py"])))
    if phase == "tester":
        path, = payload["authority"]["test_paths"]
        result["edits"][0]["path"] = path
        if "Python unittest discovery" in task_description(payload):
            result["bindings"][0]["test_id"] = Path(path).stem + "." + result["bindings"][0]["test_id"]
    return result


def task_description(payload):
    return payload["goal"]["items"][0]["description"]


if __name__ == "__main__":
    request = json.load(sys.stdin)
    if request.get("schema") == "command-reasoning/check/v1":
        json.dump(dict(schema=request["schema"], ready=True, protocol=1, model_called=False), sys.stdout)
    else:
        json.dump(answer(request["input"]), sys.stdout)
