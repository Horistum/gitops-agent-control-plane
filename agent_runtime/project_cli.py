"""One local change from a natural-language request to a verified Git branch."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .controller import Controller
from .codex_limits import read_limits
from .diagnostics import safe_text
from .doctor import diagnose
from .formatting import table
from .io import Closed
from .planning import plan_table
from .project import Project, export_result
from .project_status import limit_rows, print_status, usage_table
from .service import RunService
from .store import Store, validate_authority
from .terminal_review import decide, show_diff
from .verification import Verification


def parser():
    cli = argparse.ArgumentParser(prog="agentctl", description=__doc__, allow_abbrev=False,
        epilog="Start in a clean checkout. Use agentctl init --help to configure tests and write permissions.")
    commands = cli.add_subparsers(dest="command_name", required=True)

    def add(name, help_text, *, historical=False):
        sub = commands.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        sub.add_argument("--product", type=Path, default=Path.cwd(), help="Product checkout root (default cwd)")
        if historical:
            sub.add_argument("--run-id", help="Inspect a retained run key from history instead of the current run")
        return sub

    init = add("init", "Save private settings for this checkout, with no model or test execution.")
    init.add_argument("--allow", action="append", help="Editable file, directory or quoted pattern. Repeat for more.")
    init.add_argument("--protect", action="append", default=[], help="Protected pattern overriding write scope")
    init.add_argument("--image", help="Local Podman name or digest (default python:3.12-slim from docker.io)")
    init.add_argument("--codex-home", type=Path, help="Authenticated Codex home (default CODEX_HOME or ~/.codex)")
    init.add_argument("--model", help="Codex model override")
    init.add_argument("--provider-policy", type=Path, help="Trusted adapter and image profile instead of defaults")
    init.add_argument("--tests", default="tests", help="Python unittest discovery directory (default tests)")
    init.add_argument("--test-pattern", action="append", default=[], metavar="GLOB",
                      help="Select unittest filenames under --tests (default test_*.py). "
                           "Repeat to combine patterns. Quote wildcards. The new independent test is included.")
    init.add_argument("--test-file", help="New independent test file. {id} expands to a fresh suffix per run.")
    init.add_argument("--command", action="append", default=[], help="Custom test argv, quoted, no shell. Repeatable.")
    init.add_argument("--junit", action="append", default=[], help="Generated XML selector for custom commands")
    init.add_argument("--timeout", type=int, default=120, help="Seconds per test command")
    init.add_argument("--min-tests", type=int, default=1)
    init.add_argument("--model-calls", type=int, default=24, help="Lifetime calls per goal (default 24)")
    init.add_argument("--tokens", type=int, help="Optional estimated token admission budget per goal")
    init.add_argument("--risk", choices=("low", "medium", "high"), default="medium", help="Risk and ceiling")
    init.add_argument("--replace", action="store_true", help="Replace settings for future runs only")
    add("doctor", "Check credentials, isolation, budget and original tests without generation.")
    start = add("run", "Describe one observable behavior change. Show scope and ask before sending context.")
    start.add_argument("objective", help="Goal in plain language")
    start.add_argument("--accept", help="Behavior to assert independently (default same as goal)")
    start.add_argument("--dry-run", action="store_true", help="Preview scope and budget offline")
    resume = add("resume", "Advance the current run with the original permissions and remaining budget.")
    for sub in (start, resume):
        sub.add_argument("--one", action="store_true", help="Advance one controller step at most")
    for name in ("status", "usage"):
        sub = add(name, "Show state and next actions." if name == "status" else "Inspect model consumption.",
                  historical=True)
        sub.add_argument("--json", action="store_true", help="Print the original structured runtime projection")
        if name == "status":
            sub.add_argument("--limits", action="store_true",
                             help="Also query current Codex account windows. May use the network, no generation.")
    limits = add("limits", "Query the current run's Codex account windows without resuming or generating.")
    limits.add_argument("--json", action="store_true", help="Print the bounded account observation as JSON")
    add("history", "List local runs for this checkout.")
    add("diff", "Show plan, findings, verification and candidate patch.", historical=True)
    for name, description in (
        ("approve", "Review and authorize the displayed plan or merge in the private run repository."),
        ("reject", "Reject the unmerged candidate and end this run."),
        ("cancel", "Stop unmerged work, preserving history."),
        ("retry", "Review a recovery action for an interrupted or failed operation."),
        ("replan", "Retire this attempt and plan again within this run's budget."),
    ):
        sub = add(name, description)
        if name in {"approve", "retry"}:
            sub.add_argument("--full", action="store_true",
                             help="Include model summaries and the full candidate patch before confirmation.")
        if name == "retry":
            sub.add_argument("--wait", action="store_true",
                             help="Wait for the local Codex cooldown before asking for explicit consent.")
    export = add("export", "Create a new local branch at a verified merge. Does not switch or push.",
                 historical=True)
    export.add_argument("branch", help="New local branch name")
    return cli


def _describe(policy, patterns=()):
    reasoning = policy["reasoning"]
    print("Product  ", policy["product"], "| branch", policy["base_branch"])
    print("Writable ", ", ".join(policy["allowed_paths"]))
    print("Protected", ", ".join(policy["protected_paths"]) or "(built-in restrictions)")
    if patterns:
        print("Test patterns", ", ".join(dict.fromkeys(patterns)))
    print("New test ", policy["test_paths"][0])
    print("Provider ", reasoning["kind"], reasoning["model"] or "(default)", "|", reasoning["argv"][0])
    print("Image    ", policy["execution"]["image"])
    print("Limits   ", policy["limits"]["model_calls"], "model calls |",
          policy["limits"].get("tokens", {}).get("total", "no separate"), "token budget")
    print("Local Git only. Owner approval is required before merge.")


def _doctor(checkout, head, policy, goal):
    report = diagnose(policy, goal)
    for name in ("budget", "reasoning", "execution"):
        check = report["checks"][name]
        print(name, check, report.get(name, {}).get("reason", ""))
    if not report["ready"]:
        raise Closed("Readiness failed. Check the image, login and adapter readiness handshake.")
    result = Verification(policy["execution"]).observe(checkout, head, head, "doctor")
    tests = result["junit"]
    print("Original tests", len(tests["executed_identities"]), "| failures", tests["assertion_failures"],
          "| errors", tests["errors"], "| skipped", len(tests["skipped_identities"]))
    if not result["passed"]:
        for identity in (tests["failed_identities"] + tests["error_identities"])[:5]:
            print("  ", repr(safe_text(identity)), repr(safe_text(tests["details"].get(identity, ""), limit=500)))
        for row in result["commands"]:
            print("Exit", row["exit_code"], repr(safe_text(row["stderr_diagnostic"] or row["diagnostic"])))
        raise Closed("Fix the baseline, discovery or JUnit output before running a goal.")
    print("Ready. No generation. Provider quota is untested.")


def _drive(engine, one):
    for _ in range(1 if one else 256):
        before = (engine.task or {}).get("phase", engine.state["phase"])
        summary = engine.tick()
        print(f"{summary['status']:<18} {before} -> {summary['phase']} | "
              f"calls {summary['model_calls']}/{engine.policy['limits']['model_calls']}", flush=True)
        if summary["status"] != "RUNNING" or summary["paused"]:
            break
    print_status(engine.root)
    return 0 if summary["status"] == "COMPLETED" else 2


def _start(project, args):
    doctor = args.command_name == "doctor"
    checkout, head, policy, goal, plan = project.inputs(
        "Check project readiness" if doctor else args.objective, None if doctor else args.accept)
    _describe(policy, plan.get("test_patterns"))
    if doctor:
        _doctor(checkout, head, policy, goal)
        return 0
    print("Revision ", head)
    print("Objective", repr(goal["objective"]))
    print("Accept   ", repr(goal["items"][0]["acceptance"][0]["text"]))
    print(plan_table(plan))
    if args.dry_run:
        return 0
    project.available()
    print("\nThe provider may receive any tracked file, paths, test diagnostics and this goal.")
    print("Write restrictions do not limit reads. Model calls may incur charges.")
    if input("Type 'run' to start or press Enter to leave unchanged > ").strip() != "run":
        print("No action taken.")
        return 0
    _doctor(checkout, head, policy, goal)
    return _drive(project.start(policy, goal, head), args.one)


def _execute(project, args):
    op = args.command_name
    if op == "init":
        _describe(project.configure(args), args.test_pattern)
        print("Saved", project.settings, "\nNext: agentctl doctor")
        return 0
    if op in ("doctor", "run"):
        return _start(project, args)
    if op == "history":
        project.ready()
        runs = project.home / "runs"
        for path in sorted(runs.iterdir()) if runs.exists() else []:
            if not (path / "state.json").exists():
                continue
            state = Store(project.root(path.name)).state
            print(path.name, state["updated_at"], state["status"], repr(state["goal"]["objective"][:160]))
        return 0
    root = project.root(getattr(args, "run_id", None))
    limits = None
    if op == "limits" or (op == "status" and args.limits):
        state = Store(root).state
        validate_authority(state)
        reasoning = state["policy"]["reasoning"]
        if reasoning["kind"] == "codex" and Path(reasoning["codex_home"]).resolve().is_relative_to(project.product):
            raise Closed("Codex account checks require a home outside the product checkout.")
        limits = read_limits(reasoning)
        if op == "limits":
            print(json.dumps(limits) if args.json else table(limit_rows(limits)))
            return 0 if limits["status"] == "available" else 2
    if op == "status":
        if args.json:
            status = RunService(root).status()
            if limits is not None:
                status["codex_limits"] = limits
            print(json.dumps(status))
        else:
            print_status(root, historical=bool(args.run_id), limits=limits)
    elif op == "usage":
        value = RunService(root).usage()
        print(json.dumps(value) if args.json else usage_table(value))
    elif op == "resume":
        return _drive(Controller.resume(root), args.one)
    elif op == "diff":
        return show_diff(root)
    elif op == "export":
        merge = export_result(project, root, args.branch)
        print("Created local branch", args.branch, "at verified merge", merge)
        print("Working tree and current branch unchanged. Nothing pushed.")
    else:
        return decide(root, op, full=getattr(args, "full", False), wait=getattr(args, "wait", False))
    return 0


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        # Project workflows bind Git to explicit directories. Environment
        # redirects can cause a clone, an update or a diff against another repo.
        if any(k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                                         "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")):
            raise Closed("Run in a clean shell without Git directory or object overrides.")
        return _execute(Project(args.product), args)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Use agentctl status before resuming. No automatic retry.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print("Stopped.", safe_text(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
