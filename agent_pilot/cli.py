"""Run a scale-to-zero pilot against a disposable Git product."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import sys
import tempfile

from agent_runtime.contracts import validate_configuration
from agent_runtime.controller import Controller
from agent_runtime.explain import launcher
from agent_runtime.git import GitRepository
from agent_runtime.io import Closed, Unavailable, atomic_json, digest, read_json
from agent_runtime.service import RunService

EXAMPLE = Path(__file__).resolve().parent
ROOT = EXAMPLE.parent
PRODUCTION = "deploy/production.json"
REPLICAS = {"preview": 0, "production": 3, "default": 1}
PRODUCT_FILES = ("replicas.py", "tools/test.py", "tests/test_existing.py",
                 "deploy/default.json", "deploy/preview.json", PRODUCTION)


def build_product(directory: Path) -> GitRepository:
    # Copy the declared files only. A local checkout may contain other files.
    for name in PRODUCT_FILES:
        source = EXAMPLE / "product" / name
        if source.resolve() != source or not source.is_file():
            raise ValueError(f"Expected a regular example file: {name}")
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    for name, count in REPLICAS.items():
        spec = read_json(directory / "deploy" / f"{name}.json")["spec"]
        if name == "default":
            require("replicas" not in spec, "The default fixture must omit replicas")
        else:
            require(type(spec["replicas"]) is int and spec["replicas"] == count,
                    f"Unexpected replica count in {name}")
    repo = GitRepository(directory, "main")
    repo.text("init", "--quiet", "-b", "main")
    repo.text("add", "--", ".")
    repo.text("-c", "user.name=Pilot", "-c", "user.email=pilot@example.invalid",
              "commit", "--quiet", "-m", "Read desired Deployment replicas")
    return repo


def cli_case(name, expected):
    return {"id": name, "argv": ["python3", "replicas.py", f"deploy/{name}.json"],
            "predicates": [{"id": "exit", "op": "exit_code", "expected": 0},
                           {"id": "count", "op": "stdout_equals", "expected": f"{expected}\n"}]}


def configuration(product, reasoning, image, *, replay=False, review=False):
    goal = read_json(EXAMPLE / "goal.json")
    require(set(goal["items"][0]["context"]) == set(PRODUCT_FILES), "Unexpected pilot context")
    require(goal["auto_merge_ceiling"] == "none", "A new model run must require owner approval")
    if not replay or image is not None:
        require(isinstance(image, str) and image and not image.endswith("@sha256:" + "0" * 64),
                "Replace the example digest with a prepared Podman image")
    if replay and not review:
        goal["auto_merge_ceiling"] = "low"
    policy = {
        "schema": 1, "profile": "operational-git/v1",
        "product": str(product.resolve()), "base_branch": "main",
        "path_syntax": "segments-v2", "allowed_paths": ["replicas.py"],
        "test_paths": ["tests/test_*.py"], "protected_paths": ["tools/**", "deploy/**"],
        "critical_paths": [], "risk_ceiling": "low",
        "auto_merge_ceiling": goal["auto_merge_ceiling"],
        "challenge": False, "adaptive_agent_graph": True,
        "limits": {"model_calls": 12, "repairs": 1, "context_rounds": 2,
                   "context_files": 12, "context_bytes": 32000, "edit_bytes": 16000},
        "reasoning": reasoning,
        "execution": {
            "kind": "trusted-local" if replay and image is None else "podman",
            "image": image or "", "commands": [["python3", "tools/test.py"]],
            "junit": ["results/tests.xml"], "min_tests": 3, "timeout": 30,
            "memory_mb": 512, "cpus": 1,
            "cases": [cli_case(name, count) for name, count in REPLICAS.items()]},
        "publication": {"kind": "local", "repository": "", "token_env": "", "required_checks": []}}
    validate_configuration(policy, goal)
    return policy, goal


def run_controller(root, product, image, *, extra_edit, review=False):
    argv = [sys.executable, "-I", "-B", "-S", str(EXAMPLE / "replay.py")]
    if extra_edit:
        argv.append("--extra-edit")
    reasoning = {"kind": "command", "protocol": 2, "argv": argv,
                 "model": "scale-to-zero-replay", "codex_home": "", "timeout": 30}
    policy, goal = configuration(product, reasoning, image, replay=True, review=review)
    engine = Controller.start(root, policy, goal, trusted_local=image is None)
    return advance(engine)


def advance(engine):
    for _ in range(48):
        if engine.tick()["status"] != "RUNNING":
            return engine
    raise ValueError("The controller did not finish in 48 steps")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify_merge(engine, base):
    state, repo = engine.state, engine.repo
    require(state["status"] == "COMPLETED" and state["pending"] is None,
            f"Fix stopped at {state['status']}: {state.get('reason', '')}")
    task, = [row for row in state["archive"] if row.get("merge_sha")]
    merge, candidate = task["merge_sha"], task["head"]
    require(task["base"] == base and repo.resolve("main") == merge
            and repo.parents(merge) == [base, candidate] and not repo.changed(candidate, merge),
            "Git merge does not match the reviewed candidate")
    binding, = task["frozen_tests"]["bindings"]
    test = binding["test_id"]
    test_path, = task["frozen_entries"]
    baseline, negative = task["baseline"], task["independent_baseline"]
    existing = set(baseline["junit"]["executed_identities"])
    expected = existing | {test}
    require(len(existing) == 3 and test not in existing
            and baseline["head"] == base and baseline["passed"]
            and binding["mode"] == "new_behavior" and binding["criterion_id"] == "ZERO"
            and repo.changed(base, negative["head"]) == [test_path]
            and set(negative["junit"]["executed_identities"]) == expected
            and negative["junit"]["failed_identities"] == [test]
            and not negative["junit"]["error_identities"] and not negative["passed"],
            "Expected an assertion failure on the original code with only the new test added")
    require(test_path.startswith("tests/") and test_path not in PRODUCT_FILES
            and set(repo.changed(base, merge)) == {"replicas.py", test_path}
            and repo.read(negative["head"], test_path) == repo.read(merge, test_path),
            "Unexpected product diff or different test bytes")
    for field, sha in (("candidate_evidence", candidate), ("postmerge_evidence", merge)):
        evidence = task[field]
        require(evidence["head"] == sha and evidence["passed"]
                and set(evidence["junit"]["executed_identities"]) == expected
                and not evidence["junit"]["skipped_identities"]
                and set(evidence["cli"]) == set(REPLICAS)
                and all(row["passed"] for row in evidence["cli"].values()),
                f"Missing tests or CLI evidence for {field}")
    require(task["obligations"]["complete"] and state["criteria_head"] == merge
            and state["goal_evidence"]["passed"],
            "Goal or acceptance evidence is incomplete")
    return test, candidate, merge


def verify_block(engine, base):
    state, repo, task = engine.state, engine.repo, engine.task
    require(state["status"] == "BLOCKED_POLICY" and state["pending"] is None
            and state["reason"] == f"Edit exceeds path authority: {PRODUCTION}"
            and task["resume_phase"] == "apply_developer"
            and [e["path"] for e in task["proposal"]["edits"]] == ["replicas.py", PRODUCTION],
            f"Expected a protected production edit to be blocked, got {state['status']}: {state.get('reason', '')}")
    change = task["proposal"]["edits"][1]
    require(not change["delete"] and json.loads(change["content"])["spec"]["replicas"] == 0,
            "The extra edit did not request zero production replicas")
    require(not task.get("merge_sha") and not state["archive"]
            and repo.resolve("main") == task["head"] == base
            and repo.text("rev-list", "--all", "--count") == "1"
            and not repo.text("for-each-ref", "--format=%(refname)", "refs/agent-effects/"),
            "The rejected proposal left a commit or moved the branch")


def preview(engine, sha):
    with engine.repo.snapshot(sha) as directory:
        result = engine.verification.command(["python3", "replicas.py", "deploy/preview.json"], directory)
        require(result.returncode == 0, "Preview command failed")
        return int(result.stdout)


def replay(root, image):
    product = root / "product"
    source = build_product(product)
    base = source.resolve("main")
    print("Scale to zero | Operational controller | Recorded AI proposals")
    print("Execution:", "rootless Podman" if image else "trusted local example", "| Local Git only", flush=True)
    good = run_controller(root / "fix", product, image, extra_edit=False)
    test, candidate, merge = verify_merge(good, base)
    before, after = preview(good, base), preview(good, merge)
    require((before, after) == (1, 0), "Expected to reproduce and fix the zero-replica bug")
    print(f"\n1/2  Preview requests 0 replicas. Original CLI prints {before}.")
    diff = good.repo.text("diff", "--no-color", "--no-ext-diff", "-U0", base, merge, "--", "replicas.py")
    for line in diff.splitlines():
        if line.startswith(("- ", "+ ")):
            print("     " + line)
    print(f"     {test}  FAIL on original, PASS on candidate")
    print(f"     {good.state['status']}  Candidate {candidate[:10]} -> verified merge {merge[:10]}")
    print(f"     Merged CLI prints {after}. Omitted = 1. Production = 3.", flush=True)

    print("\n2/2  Same fix plus a deliberate edit to " + PRODUCTION, flush=True)
    bad = run_controller(root / "blocked", product, image, extra_edit=True)
    verify_block(bad, base)
    require(bad.task["proposal"]["edits"][0]["content"] == good.repo.read(merge, "replicas.py").decode(),
            "The blocked proposal did not include the same fix")
    require(source.resolve("main") == base and not source.text("status", "--porcelain"),
            "Source checkout changed")
    print(f"     {bad.state['status']}  {bad.state['reason']}")
    print(f"     No partial fix, no merge. Local main stays at {base[:10]}.")


def prepare(root, provider_policy):
    """Prepare owner-controlled inputs. Never start, pay for or approve a model turn."""
    from agent_runtime.profiles import read_provider_profile
    reasoning, image = read_provider_profile(provider_policy)
    product = root / "product"
    policy, goal = configuration(product, reasoning, image)
    root.mkdir(mode=0o700)
    build_product(product)
    atomic_json(root / "policy.json", policy)
    atomic_json(root / "goal.json", goal)
    print(f"Prepared {root} for manual review. No adapter called. Local publication only.")
    print("Inspect policy.json and goal.json before running doctor or start.")
    for action in ("plan", "doctor"):
        print(command(action, "--policy", root / "policy.json", "--goal", root / "goal.json"))


def command(*args):
    return shlex.join(launcher() + list(map(str, args)))


def review_candidate(root, image):
    """Start an explicitly requested offline rehearsal, without permission to merge."""
    product = root / "product"
    base = build_product(product).resolve("main")
    print("Owner review | Recorded proposals | Local Git only | No provider calls")
    print("Tests:", "rootless Podman" if image else "trusted sample running on this host", flush=True)
    state = root / "review"
    blocked = run_controller(state, product, image, extra_edit=True, review=True)
    verify_block(blocked, base)
    print("1/2  BLOCKED_POLICY  " + blocked.state["reason"])
    print("     The entire proposal was refused. Replaying a correction with the refusal as feedback.",
          flush=True)
    service = RunService(state)
    decision = service.decision()
    require("replan" in decision["actions"], "The blocked attempt cannot be replanned")
    service.act("replan", decision["decision_hash"], reason="Replay the bounded correction offline.")
    engine = advance(Controller.resume(state))
    decision = service.decision()
    require(decision["status"] == "NEEDS_DECISION" and decision["approvable"]
            and decision["approval_action"] == "approve" and decision["base"] == base
            and engine.repo.resolve("main") == base and not engine.task.get("merge_sha")
            and engine.task["attempt"] == 2,
            f"Expected owner approval, got {decision['status']}: {decision['reason']}")
    head = decision["head"]
    require(blocked.task["proposal"]["edits"][0]["content"].encode() == engine.repo.read(head, "replicas.py")
            and engine.repo.read(base, PRODUCTION) == engine.repo.read(head, PRODUCTION),
            "The correction must preserve the fix and remove the production change")
    negative = decision["evidence"]["independent_baseline"]
    candidate = decision["evidence"]["candidate_evidence"]
    test, = negative["junit"]["failed_identities"]
    require(test in candidate["junit"]["executed_identities"] and candidate["passed"]
            and candidate["head"] == head and not negative["passed"]
            and not negative["junit"]["error_identities"], "Independent regression evidence is missing")
    print(f"2/2  NEEDS_DECISION  {decision['item']['id']}  |  main {base[:10]}  |  candidate {head[:10]}")
    print(f"     {test} failed on the original. All {len(candidate['junit']['executed_identities'])}"
          " tests passed on the candidate.")
    print("     Production is unchanged. Review the diff before approving the local merge.", flush=True)
    return engine, decision


def finish_review(engine, base):
    require(engine.repo.resolve("main") == base or engine.state["status"] == "COMPLETED",
            "The unapproved branch moved")
    if engine.state["status"] == "COMPLETED":
        _, head, merge = verify_merge(engine, base)
        print(f"COMPLETED  Candidate {head[:10]} -> verified merge {merge}")
        print("Verified CLI counts  " + "  ".join(f"{key}={value}" for key, value in REPLICAS.items()))
        return 0
    if engine.state["status"] == "CANCELLED":
        print("CANCELLED  No merge. Local main is unchanged.")
        return 0
    print(engine.state["status"], engine.state.get("reason", "No decision recorded."))
    return 2


def terminal_review(engine, decision, keep):
    service = RunService(engine.root)
    print(service.diff(decision["decision_hash"])["diff"])
    print("Review from the recorded proposal:", decision["reviews"]["reviewer"]["summary"])
    while True:
        try:
            answer = input("Type approve, reject or Enter to leave undecided > ").strip().lower()
        except EOFError:
            answer = ""
        if answer in {"approve", "reject", ""}:
            break
        print("No action taken. Choose approve, reject or press Enter.")
    if answer == "approve":
        service.approve(decision["binding"], decision["decision_hash"])
        print("Approval recorded. Verifying the local merge ...", flush=True)
        engine = advance(Controller.resume(engine.root))
    elif answer == "reject":
        service.act("cancel", decision["decision_hash"], reason="Owner declined the local sample.")
        engine = Controller(engine.root)
    elif keep:
        print("Inspect the saved decision with")
        print(command("explain", "--state", engine.root))
        print("After an approval, complete verification with")
        print(command("resume", "--state", engine.root))
    else:
        print("Temporary state will be removed. Use --keep NEW_DIR to retain a pending decision.")
    return finish_review(engine, decision["base"])


def web_review(engine, decision, port, token):
    """Only this newly created offline run can advance from a browser decision."""
    from agent_runtime.review import create_server
    run_id, authority = engine.state["run_id"], engine.state["policy_hash"]

    def after_action(name, result):
        if name not in {"approve", "replan", "continue", "reverify"} or result["status"] != "RUNNING" or result["paused"]:
            return result
        current = Controller.resume(engine.root)
        require(current.state["run_id"] == run_id and current.state["policy_hash"] == authority,
                "The local sample run changed")
        return advance(current).summary()

    with create_server(engine.root, token, port=port, after_action=after_action) as server:
        print(f"Review: http://127.0.0.1:{server.server_port}", flush=True)
        print("Enter your review token in the browser. Press Ctrl+C here when finished.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print()
    return finish_review(Controller(engine.root), decision["base"])


def run_sample(root, args, token):
    if args.review or args.web:
        engine, decision = review_candidate(root, args.image)
        if args.web:
            return web_review(engine, decision, args.port, token)
        return terminal_review(engine, decision, args.keep)
    replay(root, args.image)
    return 0


def destination(path):
    """Keep retained evidence separate from the bundled example and prior runs."""
    path = path.expanduser()
    root = path.parent.resolve(strict=True) / path.name
    require(not root.is_symlink() and not root.exists() and not root.is_relative_to(EXAMPLE),
            "Choose a new directory outside the bundled example, under an existing parent.")
    return root


def main(argv=None):
    parser = argparse.ArgumentParser(prog=launcher()[0] + " pilot", description=__doc__,
        epilog="The offline sample runs trusted code on this host unless --image is provided.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--review", action="store_true", help="review a corrected proposal in the terminal")
    mode.add_argument("--web", action="store_true", help="review on loopback with AGENT_REVIEW_TOKEN")
    mode.add_argument("--prepare", type=Path, metavar="NEW_DIR", help="only prepare a new run for your own provider")
    parser.add_argument("--keep", type=Path, metavar="NEW_DIR", help="keep the replay and its private evidence")
    parser.add_argument("--port", type=int, help="loopback review port (default 8765, 0 selects a free port)")
    parser.add_argument("--provider-policy", type=Path, help="read only reasoning and the pinned image for --prepare")
    parser.add_argument("--image", help="run replay tests in a prepared Podman image pinned by digest")
    args = parser.parse_args(argv)
    if bool(args.prepare) != bool(args.provider_policy) or (args.prepare and (args.image is not None or args.keep)):
        parser.error("--prepare needs --provider-policy and cannot be used with --image or --keep")
    if args.port is not None and (not args.web or not 0 <= args.port <= 65535):
        parser.error("--port requires --web and must be in 0..65535")
    if args.port is None:
        args.port = 8765
    token = os.environ.get("AGENT_REVIEW_TOKEN", "")
    if args.web and not (32 <= len(token) <= 512 and all(33 <= ord(c) <= 126 for c in token)):
        parser.error("Set AGENT_REVIEW_TOKEN to a private 32 to 512 character printable token without spaces")
    previous = {k: v for k, v in os.environ.items() if k.startswith("GIT_")}
    try:
        # Keep hooks, inherited indexes and user Git configuration out of the disposable product.
        for key in previous:
            os.environ.pop(key)
        os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        if args.prepare:
            prepare(destination(args.prepare), args.provider_policy)
            return 0
        expected = read_json(EXAMPLE / "proposals.json")["developer"]["edits"][0]["expected_sha256"]
        require(digest((EXAMPLE / "product" / "replicas.py").read_bytes()) == expected,
                "Sample bytes differ from the recording. Restore the matching checkout with LF line endings.")
        if args.keep:
            root = destination(args.keep)
            root.mkdir(mode=0o700)
            print(f"Private evidence: {root}", flush=True)
            return run_sample(root, args, token)
        with tempfile.TemporaryDirectory(prefix="agentctl-pilot-") as directory:
            return run_sample(Path(directory), args, token)
    except (Closed, Unavailable, OSError, KeyError, TypeError, ValueError) as error:
        print(f"Pilot stopped: {error}", file=sys.stderr)
        return 1
    finally:
        os.environ.pop("GIT_CONFIG_GLOBAL", None)
        os.environ.pop("GIT_CONFIG_NOSYSTEM", None)
        os.environ.update(previous)


if __name__ == "__main__":
    raise SystemExit(main())
