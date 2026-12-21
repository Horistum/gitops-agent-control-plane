"""Guided, offline tour of two trusted reference fixtures."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
import tempfile

from reference_runtime.contracts import load_json
from reference_runtime.engine import run_request
from reference_runtime.scenarios import build_request

ROOT = Path(__file__).resolve().parents[1]


def scenario(output: Path, name: str, expected: str) -> dict:
    goal = load_json(ROOT / "examples" / "goal.example.json")
    request = build_request(ROOT, name, goal)
    result = run_request(ROOT, request, output, run_id=name)
    if result["label"] != name or result["status"] != expected:
        raise ValueError(f"{name} expected {expected}, got {result['label']} {result['status']}")
    return result


def show_merge(output: Path) -> None:
    print("\n1/2  happy-path | Add a greeting function", flush=True)
    result = scenario(output, "happy-path", "COMPLETED")
    evidence = Path(result["evidence_directory"])
    verified = load_json(evidence / "postmerge-evidence.json")
    if not (
        result["goal_satisfied"] is True
        and result["merge_sha"]
        and verified["tested_sha"] == verified["merge_sha"] == result["merge_sha"]
        and verified["passed"] is True
        and verified["controller_probes_passed"] is True
    ):
        raise ValueError("happy-path has no verified merge matching the completed goal")

    patch = (evidence / "candidate.patch").read_text().splitlines()
    path = "src/reference_app/service.py"
    start = patch.index(f"+++ b/{path}") + 1
    additions = []
    for line in patch[start:]:
        if line.startswith("--- a/"):
            break
        if line.startswith("+") and line[1:].strip():
            additions.append(line)
    if not additions:
        raise ValueError(f"happy-path has no additions in {path}")
    print(f"     {path}")
    for line in additions[:4]:
        print(f"     {line}")
    print(f"     {result['status']}  Controller probes passed on the exact merge commit.")


def show_block(output: Path) -> None:
    print("\n2/2  forbidden-path | Try to edit a protected file", flush=True)
    result = scenario(output, "forbidden-path", "BLOCKED_POLICY")
    if (
        result["candidate_sha"] is not None
        or result["merge_sha"] is not None
        or result["unauthorized_paths"] != [".agent-control/architecture.md"]
        or not result["reason"]
    ):
        raise ValueError("forbidden-path did not stop the protected edit before candidate creation")
    print(f"     {result['unauthorized_paths'][0]}")
    print(f"     {result['status']}  {result['reason']}. No candidate or merge created.")


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(prog="scripts/agentctl tour", description=__doc__).parse_args(argv)
    print("GitOps Agent Control Plane | Offline tour")
    print("Deterministic fixtures in temporary Git repositories. No tokens or product checkout needed.")
    try:
        with tempfile.TemporaryDirectory(prefix="agentctl-tour-") as directory:
            show_merge(Path(directory))
            show_block(Path(directory))
    except (KeyError, OSError, ValueError) as exc:
        print(f"Tour failed: {exc}", file=sys.stderr)
        return 1
    print("\nBoth outcomes verified. Temporary repositories removed.")
    print("To keep the evidence, run scripts/agentctl demo happy-path")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
