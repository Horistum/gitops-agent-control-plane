"""V8.1. Live commands are audit, supplement --send, draft, oppose and develop."""
import argparse
import os
import subprocess as sp
import sys

from agent_runtime.io import ReportedError
from agent_runtime.reasoning import Reasoning
from agent_runtime.verification import Verification
from .common import clean, require
from .delivery import approve_plan, deliver, owner, recover, retry_delivery, show_diff
from .investigation import assessment, audits, decide, display, draft, opposition, verify
from .report import inspect, report, show_budget
from .sessions import AUDITS, final, investigate
from .trial import DEFAULT_TOTAL, Trial


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("self-test", "prepare", "import-v8", "supplement", "doctor", "audit", "draft", "verify", "oppose", "plan", "decide",
                 "approve-plan", "develop", "inspect", "diff", "approve", "reject", "replan",
                 "resume", "report", "explain", "recover", "retry-delivery"):
        p = commands.add_parser(name, allow_abbrev=False)
        if name == "prepare":
            p.add_argument("--tokens", type=int, default=DEFAULT_TOTAL,
                           help=f"Lifetime admission limit (default {DEFAULT_TOTAL})")
        if name == "supplement":
            p.add_argument("--only", choices=["A", "B"], required=True)
            p.add_argument("--send", action="store_true", help="Confirm one new request in the terminal")
        if name == "audit":
            p.add_argument("--only", choices=["A", "B"])
        if name in ("audit", "draft", "oppose", "develop"):
            p.add_argument("--one", action="store_true", help="At most one model dispatch")
        if name in ("audit", "draft", "oppose"):
            p.add_argument("--retry-unknown", action="store_true", help="Confirm one replacement with --one")
        if name == "decide":
            choice = p.add_mutually_exclusive_group(required=True)
            choice.add_argument("--as-planned", action="store_true")
            choice.add_argument("--ids", nargs="+", help="Verified ids to deliver together")
            choice.add_argument("--none", action="store_true")
            p.add_argument("--reason", default="", help="Required for overrides. Local text, no secrets.")
        if name == "inspect":
            p.add_argument("--probes", action="store_true")
            p.add_argument("--details", action="store_true")
        if name == "diff":
            p.add_argument("--all", action="store_true", help="No approval stamp")
    return parser.parse_args(argv)


def execute(trial, args):
    op = args.command
    if op == "self-test":
        import unittest
        # Discover only trusted tests in the pinned controller. Avoid importing
        # any product code. The provider and container boundaries are simulated.
        suite = unittest.TestSuite()
        for pattern in ("test_v8_*.py", "test_findings.py", "test_source_index.py", "test_cooldown.py",
                        "test_token_budget.py", "test_token_policy.py"):
            suite.addTests(unittest.TestLoader().discover(str(trial.controller / "tests"), pattern))
        result = unittest.TextTestRunner(verbosity=1).run(suite)
        require(result.testsRun > 0 and result.wasSuccessful() and not result.skipped,
                "Offline verification incomplete.")
        print("PASS | local fixtures only | no Codex generation, Podman, V5 or network required")
        return
    if op == "import-v8":
        from .continuation import import_v8
        import_v8(trial)
        return show_budget(trial)
    if op == "prepare":
        require(0 < args.tokens <= 10**9, "Enter a positive token budget up to 1 billion.")
        trial.bootstrap(True, args.tokens)
        return
    trial.bootstrap(False)
    if op == "supplement":
        from .continuation import supplement
        supplement(trial, "audit_" + args.only.lower(), send=args.send)
        return show_budget(trial)
    if op == "doctor":
        Reasoning(trial.policy["reasoning"]).preflight(readiness=True)
        Verification(trial.policy["execution"]).preflight()
        print("Login and runner preflight passed. No generation. Provider quota is untested.")
        return show_budget(trial)
    if op == "inspect":
        return inspect(trial, args.details, args.probes)
    if op in ("audit", "draft", "oppose"):
        require(not args.retry_unknown or args.one, "Use --one when replacing an unknown.")
        mode = dict(live=True, one=args.one, retry=args.retry_unknown)
        if op == "audit":
            require(args.only or not args.one, "Use --only A or --only B with --one.")
            for role in (("audit_" + args.only.lower(),) if args.only else AUDITS):
                rows = investigate(trial, role, {}, **mode)
                if rows is None:
                    return
                print(role, final(rows, role)["verdict"])
            if not args.only:
                claims, groups = audits(trial)
                print("Closed audits", len(claims), "claims | measurement groups", groups, "| Next: draft")
        elif op == "draft":
            claims, groups = audits(trial)
            print("Closed audits", len(claims), "claims | measurement groups", groups)
            if draft(trial, **mode) is not None:
                print("Review inspect --probes before local verify.")
        elif opposition(trial, **mode) is not None:
            print("Review inspect --details --probes before local plan.")
        return
    if op == "verify":
        verify(trial)
        print("Next: oppose")
    elif op == "plan":
        display(assessment(trial, execute=True))
        print("Next: decide")
    elif op == "decide":
        decide(trial, args)
    elif op == "approve-plan":
        approve_plan(trial)
    elif op in ("develop", "resume"):
        deliver(trial, resume=op == "resume", one=getattr(args, "one", False))
        inspect(trial)
    elif op == "diff":
        show_diff(trial, args.all)
    elif op == "recover":
        recover(trial)
    elif op == "retry-delivery":
        retry_delivery(trial)
    elif op == "report":
        report(trial)
    elif op == "explain":
        inspect(trial, details=True)
        if (trial.state / "state.json").exists():
            from agent_runtime.service import RunService
            data = RunService(trial.state).explain()
            print(clean(data["summary"]))
            for line in data["guidance"]:
                print(clean(line))
    else:
        owner(trial, op)


def main(work, controller, revision):
    args = arguments(sys.argv[1:])
    os.chdir(controller)
    trial = Trial(work, controller, revision)
    try:
        execute(trial, args)
    except (KeyboardInterrupt, EOFError):
        print("Stopped. Inspect before continuing. No automatic retry.", file=sys.stderr)
        return 130
    except (ReportedError, OSError, ValueError, KeyError, TypeError, sp.SubprocessError) as exc:
        print("Stopped", clean(exc), "| inspect before continuing. No automatic retry.", file=sys.stderr)
        if isinstance(exc, ReportedError) and exc.details.get("category"):
            print("Hint", clean(exc.details["category"]), "| cooldown", getattr(exc, "retry_after", 0), file=sys.stderr)
        return 2
    return 0
