#!/usr/bin/env python3
"""Mandatory CI container integration; reasoning peer is explicitly a test fixture."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
from agent_runtime.controller import Controller
from runtime_support import build_product, goal, policy


def check_guard_trials(root, image):
    """Distinguish a tested shared guard from an untested caller without a model."""
    from types import SimpleNamespace
    from agent_runtime import project_evidence, unittest_runner
    from agent_runtime.git import GitRepository
    from agent_runtime.store import Store, runtime_fingerprint
    from agent_runtime.verification import Verification
    from control_plane_core import fingerprint

    product = root / "guard-product"
    build_product(product)
    repo = GitRepository(product, "main")
    base = repo.resolve("HEAD")
    (product / "app.py").write_text("""def value(n=1, neighbor=1):
    def check(sample):
        if sample < 0:
            raise ValueError("negative")
    check(n)
    check(neighbor)
    if n > 9:
        raise ValueError("too large")
    return n
""")
    (product / "tests/test_bounds.py").write_text("""import unittest
from app import value

class Bounds(unittest.TestCase):
    def test_lower(self):
        self.assertEqual(value(0), 0)
        with self.assertRaises(ValueError):
            value(-1)
""")
    repo.command("add", "app.py", "tests/test_bounds.py")
    repo.command("commit", "-qm", "Check only the lower bound")
    head = repo.resolve("HEAD")
    config = policy(product)
    config["project_workflow"] = {"evidence_review": "v1", "autonomous_repair": "v1"}
    report = "results/guards.xml"
    config["execution"].update(kind="podman", image=image, min_tests=2, junit=[report], cases=[],
                               commands=[unittest_runner.command("tests", report)])
    verifier = Verification(config["execution"])
    verifier.preflight()
    bound = "test_bounds.Bounds:test_lower"
    result = verifier.observe(repo, head, base, fingerprint("bounds"))
    if not result["passed"] or bound not in result["junit"]["executed_identities"]:
        raise SystemExit("Guard fixture failed before the isolated alternatives")

    task = dict(id="bounds", attempt=1, phase="independent_verify", head=head, base=base,
                spec_hash=result["spec_hash"], candidate_evidence=result, working_set=["app.py"],
                frozen_tests={"bindings": [{"test_id": bound}]}, role_results={})
    state = dict(task=task, policy_hash=fingerprint(config), runtime_hash=runtime_fingerprint(),
                 run_id="bounds", effect_epoch=1, model_calls=0)
    engine = SimpleNamespace(repo=repo, task=task, state=state, policy=config, verification=verifier,
                             store=Store(root / "guard-state", state), advance=lambda: task.update(phase="reviewer"))
    if not project_evidence.start(engine):
        raise SystemExit("Expected two guards and two distinct call sites")
    expected = [(None, "detected", [bound]), (None, "survived", []),
                (5, "detected", [bound]), (6, "survived", [])]
    for _ in expected:
        if task["phase"] != "independent_verify":
            raise SystemExit("Review opened before checking all guards")
        project_evidence.step(engine)
    project_evidence.require(engine)
    checks = [(row.get("call_line"), row["status"], row["failed"]) for row in task["guard_checks"]]
    if (checks != expected or task["phase"] != "reviewer"
            or set(project_evidence.unresolved(task)) != {"G2", "G4"}
            or state["model_calls"] or repo.resolve("HEAD") != head or repo.text("status", "--porcelain")):
        raise SystemExit(f"Unexpected guard evidence or checkout change: {checks}")
    print("Verified Podman guard checks. Two detections, two survivors including the untested caller. No model calls.")


def check_project_setup(root, product, configuration):
    """Run the public setup and approval commands against the test product."""
    cli = ROOT / "scripts" / "agentctl"
    profile, output = root / "provider.json", root / "inputs"
    readiness = {"schema": "command-reasoning/check/v1", "ready": True, "protocol": 1, "model_called": False}
    peer = dict(configuration["reasoning"], check_argv=[sys.executable, "-c", f"print({json.dumps(readiness)!r})"])
    profile.write_text(json.dumps({"reasoning": peer, "execution": configuration["execution"]}))
    subprocess.run([cli, "init", "--non-interactive", "--product", product, "--output", output,
                    "--provider-policy", profile, "--source", "app.py", "--test-file", "tests/test_task_1.py",
                    "--protect", "tools/**", "--command", "python3 tools/test.py", "--junit", "results/*.xml",
                    "--objective", "Change the return value", "--acceptance", "Calling value() must return 2."],
                   cwd=ROOT, check=True)
    inputs = ["--policy", output / "policy.json", "--goal", output / "goal.json"]
    state = ["--state", output / "run"]

    def invoke(*args, expected=0):
        result = subprocess.run([cli, "run", *args], cwd=ROOT, text=True, stdout=subprocess.PIPE)
        if result.returncode != expected or not result.stdout.strip():
            raise SystemExit(f"Unexpected {args[0]} result ({result.returncode}): {result.stdout[-1000:]}")
        return json.loads(result.stdout.splitlines()[-1])

    if not invoke("doctor", *inputs)["ready"]:
        raise SystemExit("The prepared owner profile was not ready")
    if invoke("start", *inputs, *state, expected=2)["status"] != "NEEDS_DECISION":
        raise SystemExit("The initialized run did not stop for review")
    decision = invoke("decision", *state)
    if not decision["approvable"] or decision["approval_purpose"] != "candidate-merge":
        raise SystemExit("Expected owner approval of the tested candidate")
    invoke("approve", *state, "--binding", decision["binding"], "--decision-hash", decision["decision_hash"])
    if invoke("resume", *state)["status"] != "COMPLETED":
        raise SystemExit("The owner-approved run did not complete")
    final = Controller(output / "run")
    if (final.policy["execution"]["kind"] != "podman" or final.policy["publication"]["kind"] != "local"
            or final.repo.parents(final.repo.resolve("main")) != [decision["base"], decision["head"]]
            or not final.state["archive"][0]["postmerge_evidence"]["passed"]):
        raise SystemExit("The owner-approved local merge did not match the reviewed candidate")
    print("Verified project setup, readiness, mandatory approval and merge using the offline test peer.")


def check_project_commands(root, product, image):
    """Exercise the everyday CLI using real snapshots and a test-only protocol peer."""
    from test_project_cli import prepare_focused_suite, profile
    profile_path = root / "project-profile.json"
    configuration = profile(product, image)
    peer = [*configuration["reasoning"]["argv"], "--v2"]
    configuration["reasoning"].update(protocol=2, model="offline-regions", argv=peer, check_argv=peer)
    profile_path.write_text(json.dumps(configuration))
    env = dict(os.environ, XDG_STATE_HOME=str(root / "state-home"))

    def invoke(*args, answer="", expected=0):
        result = subprocess.run([ROOT / "scripts" / "agentctl", *args], input=answer, cwd=product,
                                text=True, env=env, stdout=subprocess.PIPE)
        if result.returncode != expected:
            raise SystemExit(f"Unexpected {args[0]} result ({result.returncode}): {result.stdout[-3000:]}")
        return result.stdout

    selection = prepare_focused_suite(product)
    original = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=product)
    invoke("init", "--allow", "app.py", "--provider-policy", profile_path, "--tokens", "320000", *selection)
    if "Original tests 2 | failures 0 | errors 0" not in invoke("doctor"):
        raise SystemExit("Expected both selected test modules in the baseline")
    invoke("run", "Return two from value()", "--keep", "value() still returns an integer.",
           "--review-code", answer="run\n", expected=2)
    first = json.loads(invoke("status", "--json"))
    if first["phase"] != "tester":
        raise SystemExit("Code review did not stop before independent testing")
    invoke("budget", "--tokens", "350000", answer="increase 350000\n")
    if json.loads(invoke("usage", "--json"))["token_budget"]["limit"] != 350000:
        raise SystemExit("Owner budget increase did not survive process restart")
    invoke("resume", expected=2)
    if json.loads(invoke("status", "--json"))["status"] != "NEEDS_DECISION":
        raise SystemExit("Project did not stop for review")
    diff = invoke("diff")
    if "return 2" not in diff or "Independent check AC-1 boundary" not in diff or "new behavior 1 | preserved behavior 2" not in diff:
        raise SystemExit("Missing candidate diff or independent behavior checks")
    reviewed = json.loads(invoke("status", "--json"))
    hunks = re.findall(r"^([0-9a-f]{16}) app\.py base 2,1 candidate 2,1$", diff, re.MULTILINE)
    if len(hunks) != 1:
        raise SystemExit("Expected one selectable return-line change")
    invoke("revise", "Recheck the value change and keep the interface.", "--hunk", hunks[0], answer="revise\n")
    invoke("resume", expected=2)
    revised = json.loads(invoke("status", "--json"))
    if revised["status"] != "NEEDS_DECISION" or revised["head"] == reviewed["head"]:
        raise SystemExit("Owner correction did not produce a fresh, reviewable candidate")
    invoke("approve", answer="approve\n")
    invoke("resume")
    result = json.loads(invoke("status", "--json"))
    history = json.loads(invoke("history", "--status", "COMPLETED", "--limit", "1", "--json"))
    if [row["run_id"] for row in history] != [first["run_id"]]:
        raise SystemExit("Completed run missing from local history")
    invoke("export", "review/result")
    if (result["status"] != "COMPLETED" or not result["merge_sha"]
            or result["merge_sha"] != subprocess.check_output(
                ["git", "rev-parse", "review/result"], cwd=product, text=True).strip()
            or original != subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=product)
            or subprocess.check_output(["git", "status", "--porcelain"], cwd=product)):
        raise SystemExit("Verified branch export changed the checkout or lost the result")
    if subprocess.check_output(["git", "show", "review/result:app.py"], cwd=product) != (
            b"def value():\n    return 2  # Rechecked after feedback\n"):
        raise SystemExit("Unexpected source after planned region and selected-hunk revision")
    print("Verified project CLI, regions/v1 over command/v2, focused unittest, regression binding, "
          "budget increase, selected-hunk revision, "
          "fresh approval, history and local export.")

    def wait_for_status(expected):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            current = json.loads(invoke("status", "--json"))
            if current["status"] == expected:
                return current
            if current["status"] not in {"RUNNING", "WAITING_EXTERNAL"}:
                raise SystemExit(f"Background delivery stopped at {current['status']} in {current['phase']}")
            time.sleep(1)
        raise SystemExit(f"Background delivery did not reach {expected}")

    # Launch from the public CLI and let its process exit. No client calls tick
    # or resume. An explicit decision on the temporary fixture unlocks the merge.
    launch = invoke("run", "Return two from value()", "--keep", "value() still returns an integer.",
                    "--background", answer="run\n")
    if "Supervisor started" not in launch:
        raise SystemExit("Missing supervisor startup acknowledgement")
    held = wait_for_status("NEEDS_DECISION")
    if held["merge_sha"] or "new behavior 1 | preserved behavior 2" not in invoke("diff"):
        raise SystemExit("Background delivery did not retain both independent checks before approval")
    if "Supervisor active" not in invoke("approve", "--full", answer="approve\n"):
        raise SystemExit("Owner confirmation did not disclose automatic continuation")
    final = wait_for_status("COMPLETED")
    if (not final["merge_sha"] or final["model_calls"] != held["model_calls"]
            or final["run_id"] != held["run_id"] or final["run_id"] == first["run_id"]
            or original != subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=product)):
        raise SystemExit("Background worker lost its run binding or changed the source checkout")
    print("Verified detached project from initial goal through Podman, owner decision and postmerge checks.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--guards-only", action="store_true", help="Run only the isolated guard fixture")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="agent-podman-integration-") as directory:
        root = Path(directory)
        if args.guards_only:
            if not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", args.image):
                parser.error("--guards-only requires a local image pinned by digest")
            check_guard_trials(root, args.image)
            return
        product = root / "product"
        build_product(product)
        configuration = policy(product)
        configuration["execution"].update(kind="podman", image=args.image)
        controller = Controller.start(root / "state", configuration, goal())
        for _ in range(100):
            result = controller.tick()
            if result["status"] != "RUNNING":
                break
        print(json.dumps(result, indent=2))
        if result["status"] != "COMPLETED":
            # This script owns a disposable public test product; printing these
            # receipts is safe and makes real execution failures diagnosable.
            for path in sorted((controller.root / "receipts").glob("*.json")):
                receipt = json.loads(path.read_text())
                if receipt["request"]["kind"] == "verify":
                    print(json.dumps(receipt["output"], indent=2), flush=True)
            raise SystemExit("Real Podman lifecycle did not complete")
        evidence = controller.state["archive"][0]
        assert evidence["independent_baseline"]["junit"]["failed_identities"] == ["TASK1:test_value"]
        assert evidence["postmerge_evidence"]["passed"]
        print("Verified actual rootless Podman baseline, negative control, candidate and merge execution. Model transport: test protocol peer.")
        check_guard_trials(root, args.image)
        check_project_setup(root, product, configuration)
        check_project_commands(root, product, args.image)
        from agent_runtime.git import GitRepository
        from scripts.history_trials.gates import external_checks
        from scripts.history_trials.run import production_driver
        reference = GitRepository(ROOT, "")
        revision = reference.resolve("HEAD")
        execution = dict(configuration["execution"], timeout=120)
        priority = ["test_requestless", "test_verify_payload", "test_not_started"]
        if production_driver().observe(reference, revision, execution, priority) != []:
            raise SystemExit("Targeted and remaining history checks failed against the trusted controller revision")
        if not external_checks(reference, revision, execution):
            raise SystemExit("Isolated history checks failed against the trusted controller revision")
        print("Verified the history acceptance suite on a fresh controller snapshot in rootless Podman.")
    subprocess.run([str(ROOT / "scripts" / "agentctl"), "pilot", "--image", args.image],
                   cwd=ROOT, check=True)
    reviewed = subprocess.run([ROOT / "scripts" / "agentctl", "pilot", "--review", "--image", args.image],
                              cwd=ROOT, input="approve\n", text=True, stdout=subprocess.PIPE, check=True)
    print(reviewed.stdout)
    if not all(status in reviewed.stdout for status in ("BLOCKED_POLICY", "NEEDS_DECISION", "COMPLETED")):
        raise SystemExit("The interactive pilot did not complete the corrected, approved merge")


if __name__ == "__main__":
    main()
