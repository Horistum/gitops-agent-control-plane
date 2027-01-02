"""Bounded local Codex development trials. Run with python3 -IBS scripts/history_trials/run.py."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from agent_runtime.explain import PHASE_LABELS
from agent_runtime.git import GitRepository, sha
from agent_runtime.io import Closed, Unavailable, atomic_json, digest, locked
from agent_runtime.production_checks import ProductionChecks, require_driver
from agent_runtime.project import Project
from agent_runtime.project_cli import _doctor, parser
from agent_runtime.project_forecast import print_run_forecast, progress_estimate
from agent_runtime.project_pause import apply_pause
from agent_runtime.project_progress import StepProgress
from agent_runtime.project_revision import can_revise
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.token_budget import TokenBudget
from scripts.history_trials import continuation
from scripts.history_trials.gates import DIAGNOSTICS, Grant, external_checks, require


SOURCES = ("agent_runtime/project.py", "agent_runtime/project_cli.py", "agent_runtime/project_status.py")
PATTERNS = ("test_project_history.py", "test_agentctl_*.py", "test_usage_*.py")
MINIMUM = 32
OBJECTIVE = ("Add agentctl history --usage so operators can compare reported model consumption across local "
             "runs and see a combined total. Separate CLI options, project selection and presentation across "
             "the three authorized modules. Reuse the existing validated usage_report without changing it.")
PRESERVE = ("Without --usage preserve history text and JSON, repeated status filters, ordering and limits. "
            "Preserve standalone usage output, read-only inspection, private directory and project/run "
            "identity checks. No Git, model, network or writes during inspection.")
ACCEPT = ('With --usage apply the existing exact status union, ordering and limit before reading usage. '
          'Check all run identities as before. Use the same validated snapshot per run. Read receipts only '
          'for selected runs. Invalid selected evidence must return exit 2 with empty stdout and no private '
          'data. JSON must contain only runs and totals. Each run has run_id, updated_at, status and these '
          'six metrics: reserved_calls, recorded_calls, unknown_outcomes, not_dispatched, reported_tokens, '
          'partial. Totals have only the same six metrics over selected runs. Sum observed input plus '
          'output once. Never add cache or estimates. Use null when neither counter was observed and '
          'preserve reported zero. Partial is true for unknown outcomes or any recorded call missing input '
          'or output. Not-dispatched alone is not partial. Empty selection gives runs=[], zero counts, null '
          'tokens and partial=false. Text shows the same metrics per run and a Total row, with - for null '
          'and a visible partial marker. Exclude objectives, prompts, raw receipts and provider metadata. '
          'Test the public CLI with temporary records, including filtered totals, zero, incomplete usage '
          'and corrupt evidence. Assert exit status before parsing JSON so unsupported options fail by '
          'assertion on the base.')
BOUNDARIES = (
    " Preserve statuses including NEEDS_DECISION and historical timestamps. Validate both separately. "
    "Pending and abandoned intents may omit request even with a token budget. Validate the ledger. Only "
    "not_started is unsent and must reject any receipt, even one first visible at usage_report entry. "
    "Count matching late receipts once for started or dispatched. Without one, missing dispatch or started "
    "is unknown. Test partial with null tokens on row and Total. Only model intents carry dispatch_state. "
    "Check object payload, run, kind and fingerprint of each supplied request including consumed metadata "
    "and verify. Use balanced valid controls. Preserve historical "
    "Codex details. Print counts in order, then tokens and partial or *.")
STRATEGIES = (
    "",
    " Plan from the actual read and write sites in store.py, recovery.py and usage.py and existing history "
    "fixtures. Group related checks into one request. Preserve historical variants and test each rejected "
    "field with a valid control, keeping unrelated fingerprints and accounting consistent.",
    " Trace each output field from its trusted source. Check empty, filtered, pending, consumed and abandoned "
    "cases in one table. Group independent counterexamples and their passing controls before submitting.")


def checkout(source, product, base):
    """Fetch only the named local commit. Do not copy remotes, hooks, local changes or state."""
    product.mkdir(mode=0o700)
    repo = GitRepository(product, "lab")
    repo.command("init", "--quiet", "--initial-branch=lab", "--template=")
    repo.command("-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
                 "fetch", "--no-tags", "--no-recurse-submodules", str(source.resolve(strict=True)), base)
    # A local fetch can succeed without copying the shallow boundary. Walk
    # the pinned ancestry now, before a private merge or any paid calls.
    require(repo.text("rev-parse", "--is-shallow-repository") == "false"
            and repo.command("rev-list", "--count", base, check=False).returncode == 0,
            "The trial needs complete history. Use a local source with all ancestors of the product commit.")
    repo.command("checkout", "--quiet", "-B", "lab", base)
    require(repo.resolve("HEAD") == base and not repo.text("remote"), "Expected the isolated benchmark revision.")


def production_driver():
    directory = Path(__file__).parent
    return ProductionChecks((directory / "history_checks.py").read_text(encoding="utf-8"),
                            DIAGNOSTICS, external_checks, digest((directory / "gates.py").read_bytes()),
                            witnesses=("test_late_receipt", "test_partial", "test_budgeted_unsent",
                                       "test_consumed_requests"))


def configure(project, args, index):
    options = ["init", "--test-file", "tests/test_history_usage_{id}.py", "--no-related-tests",
               "--min-tests", str(MINIMUM), "--tokens", str(args.tokens), "--model-calls", str(args.calls)]
    for path in SOURCES:
        options.extend(["--allow", path])
    for pattern in PATTERNS:
        options.extend(["--test-pattern", pattern])
    project.configure(parser().parse_args(options))
    checkout_repo, head, policy, goal, plan = project.inputs(
        OBJECTIVE + STRATEGIES[index], ACCEPT + BOUNDARIES, keep=[PRESERVE])
    require(head == args.base and policy["reasoning"]["kind"] == "codex" and policy["execution"]["kind"] == "podman"
            and policy["project_workflow"]["autonomous_repair"] == "v1"
            and set(policy["allowed_paths"]) == set(SOURCES), "Wrong benchmark profile.")
    policy["project_workflow"].update(coordinated_review="v1", production_checks=production_driver().identity)
    print_run_forecast(policy, goal, plan)
    _doctor(checkout_repo, head, policy, goal)
    return policy, goal


def settled(status, usage):
    return not (status["paused"] or status["pending_effect"] or usage["unknown_outcomes"]
                or usage["not_dispatched"] or usage["recorded_calls"] != status["model_calls"]
                or usage["token_budget"]["overrun"])


def classify(status, usage):
    """Only a settled engineering failure can spend another trial's allocation."""
    code = (status.get("diagnostic") or {}).get("code")
    if settled(status, usage):
        if status["status"] == "FAILED" and code in {"VERIFICATION_FAILED", "CONTEXT_LIMIT"}:
            return "retry"
        if status["status"] == "BLOCKED_POLICY" and code == "TOKEN_BUDGET_EXHAUSTED":
            return "retry"
    return "hold"


def await_recovery(status, stop):
    """Wait only for a controller-scheduled technical retry. The tick rechecks it."""
    recovery = status.get("technical_recovery") or {}
    if (recovery.get("failure_kind") not in {"transport", "not_dispatched"}
            or recovery.get("exhausted") is not False
            or recovery.get("pending_id") != status.get("pending_effect")):
        return False
    deadline = recovery.get("next_attempt")
    if type(deadline) is not int or deadline - time.time() > 3600:
        return False
    with StepProgress("technical_recovery", logged=True):
        while (delay := deadline - time.time()) > 0:
            if stop.exists():
                return False
            time.sleep(min(delay, 2))
    return not stop.exists()


def _phase(status):
    phase = status["phase"]
    return phase if isinstance(phase, str) and phase in PHASE_LABELS else "step"


def drive(service, grant, execution, stop, *, failures=None):
    """One foreground writer. A stale snapshot or an uncertain result never triggers a retry."""
    from agent_runtime.project_revision import _intent
    repo = GitRepository(service.root / "product.git", "lab")
    approved = None
    driver = production_driver()
    require_driver(Store(service.root).state["policy"], driver)
    for _ in range(256):
        status = service.status()
        if stop.exists() or status["paused"]:
            return "hold"
        if status["status"] == "WAITING_EXTERNAL" and not await_recovery(status, stop):
            return "hold"
        if status["status"] in {"RUNNING", "WAITING_EXTERNAL"}:
            if apply_pause(service.root):
                return "hold"
            # Report only the last known phase. Never poll a live run or its provider.
            with StepProgress(_phase(status), logged=True):
                require(service.tick(production_checks=driver)["outcome"] == "observed", "Another writer is active.")
            current = service.status()
            if status["phase"] == "verify":
                task = Store(service.root).state.get("task") or {}
                checks = task.get("production_checks", [])
                if checks and checks[-1]["head"] == status["head"]:
                    failed = checks[-1]["failed"]
                    print("Early CLI checks", "failed" if failed else "passed", *failed, flush=True)
                    if failures is not None and failed:
                        failures.append(failed)
            detail = ""
            if current["model_calls"] > status["model_calls"]:
                state = Store(service.root).state
                ledger = TokenBudget.for_run(service.root, state)
                if ledger is not None:
                    budget = ledger.report()
                    detail = f" | tokens left {budget['remaining']}" + progress_estimate(state, budget)
            print(current["status"], _phase(current), "| calls", str(current["model_calls"]) + detail, flush=True)
            continue
        usage = service.usage()
        if status["status"] not in {"NEEDS_DECISION", "COMPLETED"}:
            if approved or service.decision()["approval_findings"]:
                return "hold"
            return classify(status, usage)
        require(settled(status, usage), "Unsettled calls or token overrun.")
        if status["status"] == "COMPLETED":
            merge = grant.completed(service, repo, approved)
            with StepProgress("postmerge_checks", logged=True):
                require(external_checks(repo, merge, execution, script=driver.script),
                        "External checks failed on the private merge.")
            return "verified"
        if approved:
            return "hold"
        candidate = grant.candidate(service)
        problems = []
        with StepProgress("candidate_checks", logged=True):
            passed = external_checks(repo, candidate["head"], execution, script=driver.script, problems=problems)
        if not grant.allow_private_merge:
            print("External checks", "passed" if passed else "failed", "| private decision not delegated.")
            return "hold"
        if stop.exists() or apply_pause(service.root):
            return "hold"
        if passed:
            grant.approve(service, candidate)
            approved = candidate
            continue
        require(problems, "Unknown external check failure. Inspect Podman before retrying.")
        if failures is not None:
            failures.append(sorted(problems))
        print("External checks failed", *sorted(problems), flush=True)
        state = Store(service.root).state
        if not can_revise(state, service.root):
            return "retry"
        message = "External CLI checks failed. Correct and reproduce the affected cases. " + " ".join(
            DIAGNOSTICS[name] for name in sorted(set(problems)))
        binding, _, _ = _intent(state, repo, message, (), False)
        service.act("revise", candidate["decision_hash"], binding=binding, reason=message)
    return "hold"


def efficiency(report, turns):
    """Measure one session without crediting a cheap stop as a completed delivery."""
    fields = ("input_tokens", "output_tokens")
    complete = (report["calls"] > 0 and not report["unknown"] and len(turns) == report["calls"]
                and all(row["status"] in {"recorded", "saved", "protocol_error"}
                        and all(k in row["usage"] for k in fields)
                        for row in turns))
    measured = sum(row["usage"][k] for row in turns for k in fields) if complete else None
    reads = [r for r in turns if r["verdict"] == "need_context"]
    lookups = sum(row["usage"][k] for row in reads for k in fields) if complete else None
    verified = report["outcome"] == "verified" and report["status"] == "COMPLETED" and bool(report["merge"])
    target = "unverified"
    if verified:
        target = "unmeasured"
        if complete:
            target = "met" if report["calls"] <= 14 and measured <= 350000 else "exceeded"
    return dict(target=target, reported_tokens=measured, lookups=len(reads), lookup_tokens=lookups)


def record(session, results, outcome, service, failures, *, grant=None):
    from agent_runtime.project_context_report import context_report
    status, usage = service.status(), service.usage()
    fields = ("role", "round", "status", "verdict", "source_bytes", "repeated_source_bytes", "lookup_limit",
              "lookup_reason", "followups_remaining", "requested_files", "requested_searches",
              "searches_with_hits", "secondary_matches", "omitted", "dropped")
    store = Store(service.root)
    calls = context_report(store)["calls"]
    task = store.state.get("task") or next(iter(reversed(store.state.get("archive", []))), {})
    results.append(dict(outcome=outcome, run=service.root.name, status=status["status"],
                        phase=status["phase"], stop=(status["diagnostic"] or {}).get("code"),
                        turns=[{key: row[key] for key in fields if key in row} for row in calls],
                        failed_checks=failures,
                        calls=usage["reserved_calls"], unknown=usage["unknown_outcomes"],
                        tokens=usage["token_budget"]["charged"], merge=status["merge_sha"]))
    if task.get("production_checks"):
        results[-1]["early_checks"] = task["production_checks"]
    score = results[-1]["efficiency"] = efficiency(results[-1], calls)
    if grant is not None:
        continuation.seal(results[-1], grant, status, usage)
    atomic_json(session / "results.json", results)
    report = results[-1]
    print("Trial", len(results), "|", outcome, "|", report["status"], "| tokens", report["tokens"],
          "| private merge", report["merge"] or "-", flush=True)
    reported, lookups = score["reported_tokens"], score["lookup_tokens"]
    print("Efficiency target (14 calls, 350000 reported tokens)", score["target"],
          "| calls", report["calls"], "| reported", reported if reported is not None else "-",
          "| lookups", score["lookups"], "| lookup tokens", lookups if lookups is not None else "-", flush=True)
    if report["stop"]:
        print("Stop", report["stop"], "| run", report["run"], flush=True)
    if report.get("checkpoint"):
        print("Minimum total for next admission", report["needed"], "| short by", report["needed"] - report["limit"],
              "| keep this session and run ID for --resume-session.", flush=True)


def options(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    target = cli.add_mutually_exclusive_group(required=True)
    target.add_argument("--resume-session", type=Path, help="Continue the last settled run-level token stop")
    cli.add_argument("--run-id", help="Full run ID for --resume-session")
    target.add_argument("--source", type=Path,
                     help="Local Git checkout containing the pinned history-multi-status revision")
    cli.add_argument("--base", help="Full local source commit ID")
    cli.add_argument("--start", action="store_true", help="Allow Codex calls. Default runs preflight only.")
    cli.add_argument("--allow-private-merge", action="store_true",
                     help="Delegate only the lab's verified local candidate decision, never export or push.")
    cli.add_argument("--debug-controller", action="store_true",
                     help="After settled failures, allow one extra 20-minute Codex session outside trial "
                          "budgets to diagnose and edit an offline controller copy.")
    cli.add_argument("--attempts", type=int, choices=range(1, len(STRATEGIES) + 1))
    cli.add_argument("--successes", type=int, help="Number of verified independent runs to request")
    cli.add_argument("--tokens", type=int, help="Estimated admission per fresh trial or explicit new total for this run")
    cli.add_argument("--calls", type=int, help="Maximum model calls per fresh trial")
    args = cli.parse_args(argv)
    if args.resume_session is not None:
        if not (args.start and args.run_id and args.tokens is not None and 1 <= args.tokens <= 1000000):
            cli.error("--resume-session requires --start --run-id ID --tokens NEW_TOTAL (up to 1000000)")
        if args.debug_controller or any(value is not None for value in
                                        (args.calls, args.attempts, args.successes, args.base)):
            cli.error("Continuation preserves the existing trial and cannot start new attempts or diagnosis.")
        return args
    if not args.base or args.run_id is not None:
        cli.error("--source requires --base. Only --resume-session takes a --run-id.")
    args.attempts = 1 if args.attempts is None else args.attempts
    args.successes = 1 if args.successes is None else args.successes
    args.calls = 20 if args.calls is None else args.calls
    args.tokens = 450000 if args.tokens is None else args.tokens
    try:
        sha(args.base)
    except Closed as exc:
        cli.error(str(exc))
    if not 1 <= args.successes <= args.attempts or not 1 <= args.calls <= 40 or not 1 <= args.tokens <= 1000000:
        cli.error("Use 1..attempts successes, 1..40 calls and 1..1000000 estimated tokens per trial.")
    if (args.allow_private_merge or args.debug_controller) and not args.start:
        cli.error("Private merge delegation and controller diagnosis require --start.")
    return args


def _execute(session, results, service, grant, execution, failures, granted_revision=None):
    """The driver lock spans every dispatch and the durable final report."""
    outcome = None
    try:
        outcome = drive(service, grant, execution, session / "STOP", failures=failures)
    finally:
        # A durable intent advances the revision before any new reservation.
        # Preserve the checkpoint on interruption before the first such step.
        # Reopening still checks the exact grant, state and ledger.
        if outcome is not None or granted_revision is None or Store(service.root).state["revision"] != granted_revision:
            record(session, results, outcome or "hold", service, failures, grant=grant)
    return outcome


def resume(args, session):
    with continuation.reopen(args, session, SOURCES, MINIMUM) as retained:
        outcome = _execute(session, *retained)
    if outcome == "verified":
        print("Verified COMPLETED. Nothing exported or pushed.")
        return 0
    print("Stopped without a verified completion. No implicit restart.")
    return 2


def run(args, session):
    stop = session / "STOP"
    results = []
    print("Session", session, "| touch", stop, "to stop after a step.", flush=True)
    print("Local Codex receives tracked product content, test diagnostics and this goal.")
    print("Authorized trials", args.attempts if args.start else 0, "| maximum calls",
          args.attempts * args.calls if args.start else 0, "| estimated admission",
          args.attempts * args.tokens if args.start else 0, "| delegate private merge", args.allow_private_merge)
    for index in range(args.attempts):
        if stop.exists():
            break
        product = session / f"product-{index + 1}"
        checkout(args.source, product, args.base)
        project = Project(product)
        print("Trial", index + 1, "| product", product, flush=True)
        with StepProgress("preflight", logged=True):
            policy, goal = configure(project, args, index)
        if not args.start:
            print("Preflight passed. No generation or merge.")
            return 0
        if stop.exists():
            break
        engine = project.start(policy, goal, args.base)
        service = RunService(engine.root)
        print("Run", service.root, flush=True)
        grant = Grant(engine.root, product, args.base, engine.state["policy_hash"], engine.state["runtime_hash"],
                      frozenset(SOURCES), frozenset(policy["test_paths"]), MINIMUM, args.allow_private_merge)
        with locked(service.root / "project-driver"):
            outcome = _execute(session, results, service, grant, policy["execution"], [])
        if sum(row["outcome"] == "verified" for row in results) >= args.successes:
            print("Verified COMPLETED. Nothing exported or pushed.")
            return 0
        if outcome == "hold":
            break
    if (args.debug_controller and results and results[-1]["outcome"] == "retry"
            and not stop.exists()):
        from scripts.history_trials.diagnosis import diagnose
        with StepProgress("controller_diagnosis", logged=True):
            diagnose(ROOT, session, results)
    print("Stopped without the requested number of verified completions. No implicit restart.")
    return 2


def main():
    args = options()
    os.umask(0o077)
    for name in list(os.environ):
        if name.startswith("GIT_"):
            del os.environ[name]
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    os.environ.setdefault("CODEX_HOME", str(Path.home() / ".codex"))
    try:
        session = (continuation.session_directory(args.resume_session) if args.resume_session is not None
                   else Path(tempfile.mkdtemp(prefix="agentctl-trials.", dir=Path.home())))
        os.environ["XDG_STATE_HOME"] = str(session / "state")
        with locked(session):
            if args.resume_session is not None:
                return resume(args, session)
            return run(args, session)
    except (Closed, Unavailable, OSError) as exc:
        print("Stopped.", ascii(str(exc)[:400]), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted. Inspect the retained run before any further dispatch.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
