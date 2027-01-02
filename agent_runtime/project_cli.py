"""One local change from a natural-language request to a verified Git branch."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

from .controller import Controller
from .contracts import ROLE_SCHEMAS
from .codex_limits import read_limits
from .diagnostics import safe_text
from .doctor import diagnose
from .formatting import table
from .io import Closed, locked
from .planning import plan_table
from .project import DEFAULT_IMAGE, Project, export_result
from .project_forecast import print_run_forecast
from .project_status import limit_rows, print_history, print_status, usage_table
from .project_supervisor import start_background, supervisor_active
from .service import RunService
from .store import Store, validate_authority
from .terminal_review import decide, show_diff
from .verification import Verification


def _positive_integer(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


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
    init.add_argument("--image", help=f"Local Podman name or digest (default {DEFAULT_IMAGE})")
    init.add_argument("--codex-home", type=Path, help="Authenticated Codex home (default CODEX_HOME or ~/.codex)")
    init.add_argument("--model", help="Codex model override")
    init.add_argument("--provider-policy", type=Path, help="Trusted adapter and image profile instead of defaults")
    init.add_argument("--tests", default="tests", help="Python unittest discovery directory (default tests)")
    init.add_argument("--test-pattern", action="append", default=[], metavar="GLOB",
                      help="Select unittest filenames under --tests (default test_*.py). "
                           "Repeat to combine patterns. Quote wildcards. The new independent test is included.")
    init.add_argument("--no-related-tests", action="store_true",
                      help="Use only the configured unittest patterns and new independent test")
    init.add_argument("--test-file", help="New independent test file. {id} expands to a fresh suffix per run.")
    init.add_argument("--command", action="append", default=[], help="Custom test argv, quoted, no shell. Repeatable.")
    init.add_argument("--junit", action="append", default=[], help="Generated XML selector for custom commands")
    init.add_argument("--timeout", type=int, default=120, help="Seconds per test command")
    init.add_argument("--min-tests", type=int, default=1)
    init.add_argument("--model-calls", type=int, default=24, help="Lifetime calls per goal (default 24)")
    init.add_argument("--tokens", type=int, help="Optional estimated token admission budget per goal")
    init.add_argument("--role-tokens", action="append", default=[], metavar="ROLE=N",
                      help="Set a fixed per-run cap, e.g. tester=80000. Requires --tokens. "
                           "Repeat for other roles. Valid roles include " + ", ".join(sorted(ROLE_SCHEMAS)) + ".")
    init.add_argument("--risk", choices=("low", "medium", "high"), default="medium", help="Risk and ceiling")
    init.add_argument("--replace", action="store_true", help="Replace settings for future runs only")
    add("doctor", "Check credentials, isolation, budget and original tests without generation.")
    start = add("run", "Describe one observable behavior change. Show scope and ask before sending context.")
    start.add_argument("objective", help="Goal in plain language")
    start.add_argument("--accept", help="Behavior to assert independently (default same as goal)")
    start.add_argument("--keep", action="append", default=[], metavar="BEHAVIOR",
                       help="Require a regression test that passes before and after the change. Repeatable.")
    start.add_argument("--coordinate", action="store_true",
                       help="Combine independent reviews. Allow the chief to transfer one unused "
                            "production repair to tests within the same limits.")
    start.add_argument("--from-run", metavar="ID",
                       help="Offer a cancelled run's production diff to the developer as an untrusted draft")
    start.add_argument("--omit-hunk", action="append", metavar="ID",
                       help="Exclude this change from a --from-run draft. Repeat for more.")
    start.add_argument("--dry-run", action="store_true", help="Preview scope and budget offline")
    resume = add("resume", "Advance the current run with the original permissions and remaining budget.")
    recover = add("recover", "Rebuild a candidate as a negative control and retain its independent tests "
                  "for a new coordinated run. Review the preview before cancelling the old run.")
    recover.add_argument("source_run", metavar="ID")
    recover.add_argument("--correct", required=True, metavar="DEFECT", help="Observed failure of the original goal")
    recover.add_argument("--dry-run", action="store_true", help="Check eligibility without cancelling or generating")
    recover.set_defaults(coordinate=True, from_run=None, omit_hunk=None)
    for sub in (start, resume, recover):
        sub.add_argument("--background", action="store_true",
                         help="Supervise this run after terminal exit. Wait at owner decisions.")
        sub.add_argument("--one", action="store_true", help="Advance one controller step at most")
        sub.add_argument("--review-code", action="store_true",
                         help="Stop after the developer's changes pass the original tests, before the tester")
    for name in ("status", "usage"):
        sub = add(name, "Show state and next actions." if name == "status" else "Inspect model consumption.",
                  historical=True)
        sub.add_argument("--json", action="store_true", help="Print the original structured runtime projection")
        if name == "status":
            sub.add_argument("--limits", action="store_true",
                             help="Also query current Codex account windows. May use the network, no generation.")
        else:
            sub.add_argument("--repairs", action="store_true",
                             help="Group reported tokens by attempt, repair and role, including initial work.")
    context = add("context", "Inspect requested and supplied sources without printing file contents.", historical=True)
    context.add_argument("--role", choices=sorted(ROLE_SCHEMAS), help="Show only this role")
    display = context.add_mutually_exclusive_group()
    display.add_argument("--summary", action="store_true", help="Compare calls, lookups and tokens without paths")
    display.add_argument("--json", action="store_true", help="Print structured source coverage per turn")
    limits = add("limits", "Check Codex limits online after init or on the current run. No generation.")
    limits.add_argument("--json", action="store_true", help="Print the bounded account observation as JSON")
    history = add("history", "List local runs for this checkout, newest update first.")
    history.add_argument("--status", action="append", metavar="STATUS", help="Match any repeated exact status")
    history.add_argument("--usage", action="store_true", help="Show reported consumption and totals, excluding objectives")
    history.add_argument("--limit", type=_positive_integer, metavar="N", help="Show at most N runs")
    history.add_argument("--json", action="store_true", help="Print JSON with full objectives or usage totals")
    budget = add("budget", "Inspect token admission or explicitly increase this run's total.")
    budget.add_argument("--tokens", type=_positive_integer, metavar="TOTAL",
                        help="New total for this run, including existing reservations. Role caps stay fixed.")
    revise = add("revise", "Return the current candidate to the developer without merging.")
    revise.add_argument("feedback", help="Describe the requested correction within the original goal and scope")
    restore = add("restore", "List source changes or restore selected hunks locally without a model call.")
    for sub in (restore, revise):
        sub.add_argument("--hunk", action="append", metavar="ID",
                         help="Limit the correction to this exact change from agentctl diff. Repeat for more.")
    add("diff", "Show plan, findings, verification and candidate patch.", historical=True)
    for name, description in (
        ("approve", "Review and authorize the displayed plan or merge in the private run repository."),
        ("reject", "Reject the unmerged candidate and end this run."),
        ("pause", "Pause the current run between steps."),
        ("continue", "Confirm lifting an owner pause. A supervisor can continue automatically."),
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
                             help="Wait for cooldown and check Codex limits online before asking for consent.")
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
    for path in policy["test_paths"][1:]:
        print("Extra test", path, "| reserved for independent regression checks")
    print("Provider ", reasoning["kind"], reasoning["model"] or "(default)", "|", reasoning["argv"][0])
    print("Image    ", policy["execution"]["image"])
    print("Limits   ", policy["limits"]["model_calls"], "model calls |",
          policy["limits"].get("tokens", {}).get("total", "no separate"), "token budget")
    caps = policy["limits"].get("tokens", {}).get("limits", {})
    if caps:
        print("Role caps", ", ".join(f"{role}={cap}" for role, cap in sorted(caps.items())))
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
    if tests["skipped_identities"]:
        print("Skipped tests do not count as coverage. Check image dependencies and run the complete suite in CI.")
    if not result["passed"]:
        for identity in (tests["failed_identities"] + tests["error_identities"])[:5]:
            print("  ", repr(safe_text(identity)), repr(safe_text(tests["details"].get(identity, ""), limit=500)))
        for row in result["commands"]:
            print("Exit", row["exit_code"], repr(safe_text(row["stderr_diagnostic"] or row["diagnostic"])))
        raise Closed("Fix the baseline, discovery or JUnit output before running a goal.")
    print("Ready. No generation. Provider quota is untested.")


def _drive(engine, one, review_code=False):
    from .project_progress import StepProgress

    for _ in range(1 if one else 256):
        before = (engine.task or {}).get("phase", engine.state["phase"])
        calls = engine.state["model_calls"]
        with StepProgress(before) as progress:
            summary = engine.tick()
        detail = ""
        frame = engine.task or engine.state.get("discovery") or {}
        activity = frame.get("context_activity")
        if summary["model_calls"] > calls and activity and before == summary["phase"]:
            round_info = activity[-1]
            detail = f" | {round_info['kind']} round {frame['context_rounds']}"
            if round_info["kind"] == "need_context":
                detail += f" | files {round_info['files']}, searches {round_info['searches']}"
        if summary["model_calls"] > calls and engine.store.token_budget is not None:
            from .project_forecast import progress_estimate
            budget = engine.store.token_budget.report()
            detail += f" | tokens left {budget['remaining']}" + progress_estimate(engine.state, budget)
        print(f"{summary['status']:<18} {before} -> {summary['phase']} | "
              f"calls {summary['model_calls']}/{engine.policy['limits']['model_calls']}{detail}", flush=True)
        if progress.stop_requested:
            print("Stopped after the current step. Check agentctl status before continuing.", file=sys.stderr)
            break
        if summary["status"] != "RUNNING" or summary["paused"]:
            break
        checkpoint = engine.policy.get("project_workflow", {}).get("review_code")
        # A recovered first pass already has frozen tests from the previous run.
        first_check = not frame.get("frozen_tests") or bool((frame.get("supplement") or {}).get("reproduce_criteria"))
        if (before == "verify" and summary["phase"] == "tester"
                and (review_code or (checkpoint and first_check))):
            print("Original tests passed. Inspect with agentctl diff before resuming independent checks.")
            break
    print_status(engine.root)
    if progress.stop_requested and summary["status"] != "COMPLETED":
        return 130
    return 0 if summary["status"] == "COMPLETED" else 2


def _advance(root, args, engine=None):
    if args.background:
        pid = start_background(root)
        print("Supervisor started | PID", pid, "| run", root.name)
        print("Next: agentctl status  |  agentctl pause  |  agentctl context --summary")
        return 0
    if supervisor_active(root):
        raise Closed("A supervisor is already active. Use agentctl status or agentctl pause.")
    from .project_pause import apply_pause
    with locked(root / "project-driver"):
        if apply_pause(root):
            raise Closed("Pause still pending. Check agentctl status.")
        if engine is None:
            from .project_driver import foreground_driver
            engine = Controller.resume(root)
            engine.production_checks = foreground_driver(engine.state)
        return _drive(engine, args.one, args.review_code)


def _start(project, args):
    doctor = args.command_name == "doctor"
    recovery = draft = None
    if args.command_name == "recover":
        from .project_recovery import prepare
        checkout, head, policy, goal, plan, draft, recovery = prepare(
            project, args.source_run, args.correct, preview=args.dry_run)
    else:
        checkout, head, policy, goal, plan = project.inputs(
            "Check project readiness" if doctor else args.objective, None if doctor else args.accept,
            keep=() if doctor else args.keep)
    _describe(policy, plan.get("test_patterns"))
    if plan.get("related_tests") is not None:
        print("Related tests", ", ".join(map(repr, plan["related_tests"])) or "(none)")
    from .project_edits import scoped_provider
    print("Source edits", "planned regions" if scoped_provider(policy) else "whole files (legacy adapter)")
    if policy["project_workflow"].get("architect_consultation"):
        print("Recovery  Chief architect consultation for blocked roles within existing limits")
        if policy["project_workflow"].get("quality_control") == "v2":
            print("Quality   Data integrity probes, repeated repairs and budget-aware review")
            if policy["project_workflow"].get("delivery_economy") == "v1":
                print("Economy   Adaptive context with protected delivery and repair capacity")
            if policy["project_workflow"].get("autonomous_repair") == "v1":
                from .project_mutations import MAX_AUTONOMOUS
                print("Evidence  Paired controls and up to", MAX_AUTONOMOUS, "isolated guard checks per candidate")
                print("Recovery  One initial test correction, separate production and test repairs, fixed total limits")
            elif policy["project_workflow"].get("evidence_review") == "v1":
                print("Evidence  Paired controls, separate test repairs and up to 3 isolated guard checks per candidate")
    if doctor:
        _doctor(checkout, head, policy, goal)
        return 0
    if args.coordinate:
        if policy["project_workflow"].get("autonomous_repair") != "v1":
            raise Closed("--coordinate requires direct Codex and built-in unittest discovery.")
        policy["project_workflow"]["coordinated_review"] = "v1"
        print("Review    Combine independent findings on the same candidate before correcting tests.")
        print("Reserve   Chief may transfer one unused production repair to tests. Limits stay fixed.")
    policy["project_workflow"]["review_code"] = args.review_code
    if args.background:
        print("Background supervision continues after terminal exit within the displayed limits.")
        print("Owner decisions and uncertain calls wait for consent. Eligible work resumes automatically.")
    if args.review_code:
        print("Review    Stop after original tests, before requesting independent tests.")
    if args.omit_hunk and not args.from_run:
        raise Closed("--omit-hunk requires --from-run.")
    if args.from_run is not None:
        from .change_review import read_draft
        draft = read_draft(project, args.from_run, policy, head, preview=args.dry_run, omit=args.omit_hunk)
    if draft is not None:
        policy["project_workflow"]["draft_digest"] = draft["digest"]
        print("Draft    ", draft["run"], "| candidate", draft["head"])
        print("Draft SHA-256", draft["digest"], "| patch bytes", len(draft["patch"].encode()))
        print("Source changes for developer only", repr(draft["paths"]))
        if args.omit_hunk:
            print("Excluded source hunks", *args.omit_hunk)
            if args.dry_run:
                from .terminal_review import _escape
                for line in draft["patch"].split("\n"):
                    print("|", _escape(line))
        if recovery is None:
            print("New run and budget. No prior approvals, evidence, tests or pending calls transfer.")
        else:
            print("Correction", repr(args.correct))
            if args.dry_run:
                print("If still active, cancel only with the original controller after checking this preview.")
            print("Retain   ", len(recovery["tests"]["edits"]), "test modules | hash", recovery["tests"]["hash"])
            print("New run and budget. Replan, reproduce on the retained tree and rerun all checks.")
            print("No prior approvals, passing results, pending calls or spending authority transfer.")
    print("Revision ", head)
    print("Objective", repr(goal["objective"]))
    print("Accept   ", repr(goal["items"][0]["acceptance"][0]["text"]))
    for criterion in goal["items"][0]["acceptance"][1:]:
        print("Preserve ", repr(criterion["text"]))
    print(plan_table(plan))
    print_run_forecast(policy, goal, plan, recovery=recovery)
    if args.dry_run:
        return 0
    project.available()
    print("\nThe provider may receive any tracked file, paths, test diagnostics and this goal.")
    print("Write restrictions do not limit reads. Model calls may incur charges.")
    if input("Type 'run' to start or press Enter to leave unchanged > ").strip() != "run":
        print("No action taken.")
        return 0
    _doctor(checkout, head, policy, goal)
    engine = project.start(policy, goal, head, draft=draft, recovery=recovery)
    return _advance(engine.root, args, engine)


def _account_limits(project, root):
    if root is None:
        reasoning = project.configuration()["policy"]["reasoning"]
    else:
        state = Store(root).state
        validate_authority(state)
        reasoning = state["policy"]["reasoning"]
    if reasoning["kind"] == "codex" and Path(reasoning["codex_home"]).resolve().is_relative_to(project.product):
        raise Closed("Codex account checks require a home outside the product checkout.")
    return read_limits(reasoning)


def _execute(project, args):
    op = args.command_name
    if op in {"run", "resume", "recover"} and args.background and (args.one or args.review_code):
        raise Closed("--background cannot be combined with --one or --review-code.")
    if op == "init":
        _describe(project.configure(args), args.test_pattern)
        print("Saved", project.settings, "\nNext: agentctl doctor")
        return 0
    if op in ("doctor", "run", "recover"):
        return _start(project, args)
    if op == "history":
        if args.usage:
            from .project_usage import history_output
            try:
                rows = project.history(status=args.status, limit=args.limit, usage=True)
                output = history_output(rows, json_output=args.json)
            except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError, OverflowError):
                # Private state, provider metadata and file names are not diagnostics.
                raise Closed("Unable to validate selected history usage evidence.") from None
            print(output)
        else:
            print_history(project.history(status=args.status, limit=args.limit), json_output=args.json)
        return 0
    if op == "limits":
        # A broken pointer or invalid run must never silently select a different account.
        root = project.root() if os.path.lexists(project.current) else None
        limits = _account_limits(project, root)
        print(json.dumps(limits) if args.json else table(limit_rows(limits)))
        return 0 if limits["status"] == "available" else 2
    root = project.root(getattr(args, "run_id", None))
    if op == "context":
        from .project_context_report import print_context
        return print_context(root, role=args.role, json_output=args.json, summary=args.summary)
    if op == "budget":
        from .project_budget import budget_command
        return budget_command(root, args.tokens)
    if op == "revise":
        from .project_revision import revise
        return revise(root, args.feedback, args.hunk)
    if op == "restore":
        from .project_restore import restore
        return restore(root, args.hunk)
    if op == "status":
        limits = _account_limits(project, root) if args.limits else None
        if args.json:
            status = RunService(root).status()
            if limits is not None:
                status["codex_limits"] = limits
            print(json.dumps(status))
        else:
            print_status(root, historical=bool(args.run_id), limits=limits)
    elif op == "usage":
        if args.repairs:
            from .project_usage import repair_output, repair_usage
            try:
                output = repair_output(repair_usage(Store(root)), json_output=args.json)
            except (OSError, ValueError, RuntimeError, LookupError, TypeError, AttributeError, OverflowError):
                raise Closed("Unable to validate repair usage evidence.") from None
            print(output)
            return 0
        value = RunService(root).usage()
        print(json.dumps(value) if args.json else usage_table(value))
    elif op == "resume":
        return _advance(root, args)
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
