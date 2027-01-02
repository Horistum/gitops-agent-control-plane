"""Serve reviewed role proposals only. Git, tests and verdicts belong to the controller."""
import json
from pathlib import Path
import sys


def main():
    request = json.load(sys.stdin)
    payload = request["input"]
    phase = payload["phase"]
    if request["schema"] != "command-reasoning/v2" or request["model"] != "scale-to-zero-replay":
        raise ValueError("Unexpected replay configuration")
    proposals = json.loads(Path(__file__).with_name("proposals.json").read_text(encoding="utf-8"))
    proposal = proposals[phase]
    correction = any(row.get("kind") == "previous_edit_rejected" and row.get("phase") == "developer"
                     and row.get("path") == "deploy/production.json"
                     for row in payload["task"].get("feedback", []))
    attempt = payload["task"].get("attempt", 1)
    if phase == "developer" and sys.argv[1:] == ["--extra-edit"] and attempt == 2 and not correction:
        raise ValueError("Missing feedback from the rejected proposal")
    if phase == "developer" and sys.argv[1:] == ["--extra-edit"] and attempt == 1:
        # Deliberate negative control, never attributed to the recorded model.
        path = "deploy/production.json"
        source = payload["sources"][path]
        manifest = json.loads(source["content"])
        manifest["spec"]["replicas"] = 0
        proposal["edits"].append({"path": path, "expected_sha256": source["sha256"],
                                  "delete": False, "content": json.dumps(manifest, indent=2) + "\n"})
    json.dump({"schema": request["schema"], "result": proposal, "usage": {},
               "provider": {"id": "offline-replay", "model": request["model"], "request_id": ""}},
              sys.stdout)


if __name__ == "__main__":
    main()
