"""CLI approval bound to the exact reviewed candidate and measured behavior."""
import re
import sys

from .common import (BASE, BRANCH, clean, confirm, digest, full_sources, model_records,
                     read, require, save, test_prefix)
from .investigation import show_plan, verify_record
from .probes import assigned, check_replays, classify, replay_cases


def postmerge_matches(trial, completed):
    if not completed:
        return True
    revision = completed[-1]["merge_sha"]
    ids = [k for task in completed for k in assigned(trial, task["id"])]
    path = trial.home / "replays" / ("postmerge-" + revision + ".json")
    if not path.is_file():
        return False
    cases = read(trial.plan)["cases"]
    try:
        records = read(path)
        return isinstance(records, dict) and set(records) == set(ids) and all(
            row.get("revision") == revision and row.get("case") == key and
            row.get("spec") == digest(cases[key]["probe"]["result"]) and
            row.get("status") == classify(cases[key]["probe"]["result"], row["observations"])
            == "CONTRADICTED" for key, row in records.items())
    except (ValueError, KeyError, TypeError, RuntimeError, AttributeError):
        return False


def merged_checks(trial, engine):
    """Confirm previously approved observations before spending budget on another task."""
    completed = ledger(engine)
    if postmerge_matches(trial, completed):
        return
    revision = completed[-1]["merge_sha"]
    ids = [k for task in completed for k in assigned(trial, task["id"])]
    records = replay_cases(trial, engine.repo, revision, ids, "postmerge")
    require(all(row["status"] == "CONTRADICTED" for row in records.values()),
            "Postmerge probe mismatch. Stop and inspect. Resume can repeat the local check.")
    print("Postmerge probe targets met", len(ids), "|", revision[:12])


def approve_plan(trial):
    require(not trial.accept.exists() and not trial.state.exists(), "Plan already in use.")
    require(trial.plan.is_file(), "No owner selection yet. Complete opposition and use decide first.")
    require(not trial.seal.exists(), "Final measurements already opened. This trial is closed.")
    show_plan(trial)
    policy, goal = trial.proposal()
    binding = trial.binding(policy, goal)
    save(trial.inputs / "policy.json", policy)
    save(trial.inputs / "goal.json", goal)
    print("Local only. Medium risk ceiling. Each item requires a separate owner merge approval.")
    print("Inspect full goal and policy under", trial.inputs)
    confirm("approve-plan " + binding["config"][:12])
    require(trial.binding(*trial.proposal()) == binding and read(trial.inputs / "policy.json") == policy
            and read(trial.inputs / "goal.json") == goal, "Plan changed while awaiting approval.")
    save(trial.accept, binding)
    print("Plan authorized. Run develop for the next eligible item.")


REVIEWS = ("reviewer", "challenge_review", "architect_accept")


def verified(stage):
    return bool(stage and stage.get("passed") and
                stage.get("cli", {}).get("role-audit", {}).get("passed")
                and not stage["junit"]["skipped_identities"])


def ledger(engine):
    """Check all previously accepted merges and their exact trees, including across restart."""
    state = engine.state
    completed = [a for a in state["archive"] if a.get("merge_sha") and a["phase"] == "done"]
    require([a["id"] for a in completed] == state["completed"], "Completion ledger mismatch.")
    tip = BASE
    for task in completed:
        head, merge = task["head"], task["merge_sha"]
        require(task["base"] == tip and task.get("approval") and
                engine.repo.parents(merge) == [tip, head] and
                engine.repo.text("rev-parse", merge+"^{tree}") == engine.repo.text("rev-parse", head+"^{tree}") and
                task["postmerge_evidence"]["head"] == merge and verified(task["postmerge_evidence"]),
                "Parent, approval or verification mismatch in the local merge chain.")
        tip = merge
    live = engine.task or {}
    observed = engine.repo.resolve(BRANCH)
    pending = state.get("pending") or {}
    interrupted = (pending.get("kind") == "merge" and live.get("approval")
                   and engine.repo.parents(observed) == [tip, live["head"]]
                   and ("Agent-Effect: " + pending["id"]) in engine.repo.text(
                       "show", "-s", "--format=%B", observed).splitlines())
    require(tip == state["base"] and live.get("base", tip) == tip and
            (observed == (live.get("merge_sha") or tip) or interrupted),
            "Local branch moved or merge not yet reconciled. Use explain.")
    if state["status"] == "COMPLETED":
        require(len(completed) == len(engine.goal["items"]) and state["goal_evidence"]["passed"],
                "Machine conditions incomplete.")
    return completed


def ensure_submission(engine):
    task = engine.task
    phase = task["phase"]
    edits = task["proposal"]["edits"]
    require(edits and not any(e["delete"] for e in edits), "Deletion or empty edits refused before apply.")
    if phase == "apply_tester" and task.get("frozen_tests"):
        require(edits == task["frozen_tests"]["edits"], "Frozen tests differ.")
        return
    role = phase.removeprefix("apply_")
    records = [(q, r) for _, q, r in model_records(engine.store)
               if q["item"] == task["id"] and q["attempt"] == task["attempt"]
               and q["epoch"] == engine.state["effect_epoch"] and q["turn"] == task["turn"] - 1
               and q["payload"]["phase"] == role and q["payload"]["task"]["head"] == task["head"]
    ]
    require(len(records) == 1, "Missing current proposal receipt.")
    request, response = records[0]
    require(response["result"] == task["proposal"] and response["result"]["verdict"] == "ready",
            "Proposal differs from the original Codex observation.")
    full = set(full_sources(request))
    if role == "developer":
        existing = {e["path"] for e in edits if e["expected_sha256"]}
        require(existing <= full, "An existing source was not read in full. Use inspect --details.")
    else:
        changed = set(engine.repo.changed(task["base"], task["head"]))
        require(changed.intersection(full), "No updated implementation read by tester. Use inspect --details.")
        prefix = test_prefix(task["id"])
        allowed = re.compile(re.escape(prefix) + r"[A-Za-z0-9_]+\.py")
        require(all(allowed.fullmatch(e["path"]) and not e["expected_sha256"] for e in edits),
                f"Expected fresh importable tests under {prefix}*.py. No files applied.")


def deliver(trial, resume=False, one=False):
    from agent_runtime.controller import Controller
    require(trial.accept.exists(), "Use approve-plan before development.")
    if not (trial.state / "state.json").exists():
        require(not resume, "No delivery yet. Use develop.")
        Controller.start(trial.state, trial.policy, trial.goal, external_budget=True)
    engine = trial.engine()
    state = engine.state
    ledger(engine)
    merged_checks(trial, engine)
    if state["status"] in ("COMPLETED", "NEEDS_DECISION"):
        return
    from agent_runtime.recovery import technical_status
    pending = state.get("pending") or {}
    if state["status"] == "WAITING_EXTERNAL":
        require(technical_status(state, int(engine.clock()))["action"] not in ("wait", "exhausted"),
                "Controller technical backoff is active. Inspect before continuing.")
    # Archived unknowns still have their full reservation. Only a *current*
    # uncertainty or a pending local effect requires explicit reconciliation.
    unstarted = pending.get("kind") == "model" and pending.get("dispatch_state") == "not_started"
    require(state["status"] in ("RUNNING", "WAITING_EXTERNAL") and not state["paused"]
            and (not pending or unstarted) and not state.get("owner_intent"),
            "Run is held, paused or has pending work. Inspect and explain before recovery.")
    if not resume:
        trial.cooldown.check()
    else:
        class Offline:
            @staticmethod
            def prepare():
                raise SystemExit("Resume cannot start a model request.")

            @staticmethod
            def execute(payload):
                raise SystemExit("Resume cannot dispatch a model request.")

        engine.reasoning = Offline()
    engine.verification.preflight()
    initial = state["model_calls"]
    count = len(state["completed"])
    if not resume:
        engine.reasoning.preflight(readiness=True)
    for _ in range(160):
        task = engine.task or {}
        phase = task.get("phase", "reconcile")
        all_done = len(state["completed"]) == len(engine.goal["items"])
        if resume:
            if phase == "reconcile" and not all_done:
                print("Next item requires develop. No model was called.")
                return
            require(phase in ("merge", "postmerge", "done", "reconcile")
                    and (not task or task.get("approval")), "Resume requires an approved local merge.")
        else:
            if phase in ("postmerge", "done") or (phase == "merge" and task.get("approval")) or all_done:
                print("Use resume to finalize the approved item.")
                return
            require(len(state["completed"]) == count, "Item boundary changed.")
        if phase in ("apply_developer", "apply_tester"):
            ensure_submission(engine)
        if phase == "developer" and not task.get("repairs"):
            require(task.get("plan") and task.get("working_set") and task.get("test_design"),
                    "No executable architecture and test plan. Inspect before replan.")
        continuing = (state.get("pending") or {}).get("kind") == "model"
        before = state["model_calls"]
        revision = state["revision"]
        repairs = task.get("repairs", 0)
        status = engine.tick()
        state = engine.state
        current = engine.task or {}
        print(f"{status['status']:<16} {status.get('item') or '-':<9} {phase} -> {status['phase']} | "
              f"delivery {state['model_calls']}/{trial.policy['limits']['model_calls']}", flush=True)
        require(not resume or state["model_calls"] == initial, "Unexpected model request during finalization.")
        if len(state["completed"]) > count:
            merged_checks(trial, engine)
            count = len(state["completed"])
            if not resume:
                return
        if state["status"] != "RUNNING" or state["paused"] or state.get("pending"):
            return
        require(state["revision"] > revision, "Controller made no progress.")
        if current.get("repairs", 0) > repairs:
            feedback = current["feedback"][-1]
            print("  REPAIR", current["repairs"], "from", feedback.get("phase"), "to", current["phase"],
                  "| frozen tests", bool(current.get("frozen_tests")), flush=True)
        if state["model_calls"] != before or continuing:
            receipt = engine.store.read_receipt(engine.store.last_effect_id)
            output = receipt["output"]
            answer = output.get("result") or {}
            frame = current or state.get("discovery") or {}
            activity = (frame.get("context_activity") or [{}])[-1]
            if (output.get("protocol_error") or activity.get("kind") == "context_protocol" or
                (answer.get("verdict") == "need_context" and
                 (answer.get("edits") or answer.get("bindings") or
                  frame.get("memory", {}).get(receipt["request"]["payload"]["phase"], {}).get("repeats", 0)))):
                print("GUARD STOP | incomplete, repeated or invalid response. Inspect before further generation.")
                return
            if one:
                print("Stopped after one new model request.")
                return
    raise SystemExit("Transition guard reached. Inspect the run.")


def candidate(trial):
    from agent_runtime.decisions import decision_document
    engine = trial.engine()
    ledger(engine)
    doc = decision_document(engine.state)
    proof = doc["evidence"].get("candidate_evidence")
    require(doc["status"] == "NEEDS_DECISION" and doc["approvable"] and not doc["paused"] and
            doc["approval_purpose"] == "candidate-merge" and doc["approval_action"] == "approve" and
            doc["base"] == engine.state["base"] and verified(proof) and proof["head"] == doc["head"]
            and not doc.get("pull_request"), "No approvable local candidate. Use inspect.")
    for role in REVIEWS:
        r = doc["reviews"].get(role, {})
        require(r.get("verdict") == "ready" and r["head"] == doc["head"],
                f"Missing review of the exact candidate by {role}.")
    tests = engine.task["frozen_tests"]
    before = doc["evidence"]["independent_baseline"]["junit"]
    red = {b["test_id"] for b in tests["bindings"] if b["mode"] == "new_behavior"}
    old = set(engine.task["baseline"]["junit"]["executed_identities"])
    bound = {b["test_id"] for b in tests["bindings"]}
    require(red and red == set(before["failed_identities"]) and not before["error_identities"] and
            bound - red - old and (old | bound) <= set(proof["junit"]["executed_identities"]),
            "Require assertion failures on the immediate base and fresh passing compatibility coverage.")
    return engine, doc


def stamp(doc):
    return {k: doc[k] for k in ("run_id", "base", "head", "binding", "decision_hash")}


def show_diff(trial, cumulative=False):
    if cumulative:
        engine = trial.engine()
        ledger(engine)
        base = BASE
        head = (engine.task or {}).get("head") or engine.state["base"]
    else:
        engine, doc = candidate(trial)
        base, head = doc["base"], doc["head"]
    print("Cumulative changes" if cumulative else "Candidate", base, "->", head)
    raw = engine.repo.command("diff", "--no-ext-diff", "--no-textconv", "--no-color",
                              base, head, "--").stdout.decode("utf-8")
    require(raw, "No changes.")
    for line in raw.split("\n"):
        print(line if line.isprintable() else clean(line, len(line)))
    sys.stdout.flush()
    if not cumulative:
        # A failed refresh must invalidate any earlier review of this same decision.
        if trial.seen.exists():
            trial.seen.unlink()
        evidence = check_replays(trial, engine, doc)
        save(trial.seen, dict(decision=stamp(doc), replay=evidence))
        print("Review complete. To authorize this candidate only, run approve.")


def owner(trial, choice):
    from agent_runtime.actions import action
    from agent_runtime.decisions import decision_document
    from agent_runtime.planning import replan_minimum
    if choice == "approve":
        engine, d = candidate(trial)
        replay = trial.home / "replays" / ("candidate-" + d["head"] + ".json")
        require(trial.seen.exists() and replay.exists() and
                read(trial.seen) == dict(decision=stamp(d), replay=digest(read(replay))),
                "No matching displayed decision. Run diff and inspect this candidate first.")
        print("LOCAL MERGE ONLY", d["item"]["id"], d["base"], "->", d["head"])
        for role in REVIEWS:
            print(role, clean(d["reviews"][role]["summary"], 450))
            for finding in d["reviews"][role]["findings"]:
                print(" ", finding["severity"], clean(finding["description"]))
        print("Negative control", clean(d["evidence"]["independent_baseline"]["junit"]["failed_identities"]))
        print("Candidate tests", len(d["evidence"]["candidate_evidence"]["junit"]["executed_identities"]),
              "| CLI passed | decision", d["decision_hash"][:12])
        confirm("approve " + d["head"][:12])
        _, current = candidate(trial)
        verify_record(trial, read(trial.plan))
        require(stamp(current) == stamp(d) and
                read(trial.seen) == dict(decision=stamp(d), replay=digest(read(replay))),
                "Decision changed during review.")
        operation = "approve"
    else:
        engine = trial.engine()
        d = decision_document(engine.state)
        operation = "cancel" if choice == "reject" else "replan"
        require(operation in d["actions"] and not d.get("pending_effect") and not d.get("merge_sha")
                and d["status"] not in ("COMPLETED", "CANCELLED"), "Action unavailable. Use explain.")
        if operation == "replan":
            need = replan_minimum(engine.state)
            left = engine.policy["limits"]["model_calls"] - engine.state["model_calls"]
            require(left >= need, f"Insufficient budget for replan. Minimum {need}, remaining {left}.")
            print("Retire the current attempt. Keep the approved goal, frozen tests and call budget.")
        else:
            print("Cancel ALL remaining work. Earlier verified local merges stay in the trial.")
        print("Run", d["run_id"], "candidate", d.get("head"))
        confirm(choice + " " + d["decision_hash"][:12])
    status = action(trial.state, operation, binding=d["binding"] if operation == "approve" else None,
                    decision_hash=d["decision_hash"], reason="V8 interactive owner decision")
    print("Recorded", operation, "|", status["status"], status["phase"])
    if operation == "approve":
        print("Use resume. No web server, token or further model request is required.")
    elif operation == "replan":
        print("Use develop to begin a new attempt on the same approved backlog.")


def recover(trial):
    """Complete one interrupted local effect or consume a fully recorded model result."""
    from agent_runtime.actions import action
    from agent_runtime.decisions import decision_document
    engine = trial.engine()
    ledger(engine)
    state = engine.state
    doc = decision_document(state)
    pending = state.get("pending")
    require(pending and not state["paused"] and not state.get("owner_intent"),
            "No eligible interruption. Use inspect and explain.")
    kind = pending["kind"]
    require(kind in ("model", "commit", "negative-control-commit", "verify", "merge") and
            digest(pending["request"]) == pending["id"], "Unrecognized pending operation.")
    if kind == "model":
        require((trial.state / "receipts" / (pending["id"]+".json")).is_file(),
                "No recorded result. Cannot infer the outcome or repeat an uncertain call.")
        require(engine.store.read_receipt(pending["id"])["request"] == pending["request"],
                "Pending response does not match the request.")
    if kind == "merge":
        require(engine.task.get("approval") and
                engine.task["approval"] == pending["request"]["payload"]["approval"],
                "Merge requires the exact recorded owner approval.")
    print("Recover one local step", kind, pending["id"], "| no new model request.")
    confirm("recover " + pending["id"][:12])
    if doc["status"] != "RUNNING":
        name = "reconcile-effect" if kind == "model" else "reconcile"
        require(name in doc["actions"], "Reconciliation is unavailable. Use explain.")
        action(trial.state, name, binding=pending["id"] if kind == "model" else None,
               decision_hash=doc["decision_hash"], reason="V8 single effect recovery")
        engine = trial.engine()
    require(engine.state["pending"] == pending, "Pending effect changed.")
    if kind == "verify":
        engine.verification.preflight()

    class ReceiptOnly:
        @staticmethod
        def prepare():
            raise SystemExit("Recovery cannot dispatch a model.")

        @staticmethod
        def execute(payload):
            raise SystemExit("Recovery cannot dispatch a model.")

    engine.reasoning = ReceiptOnly()
    result = engine.tick()
    require(result["model_calls"] == state["model_calls"], "Unexpected change in call count.")
    merged_checks(trial, engine)


def retry_delivery(trial):
    """Retire exactly one unknown effect. Only a subsequent develop can send."""
    from agent_runtime.actions import action
    from agent_runtime.decisions import decision_document
    from .sessions import saved_pending
    engine = trial.engine()
    trial.cooldown.check()
    d = decision_document(engine.state)
    pending = engine.state.get("pending") or {}
    require(pending.get("kind") == "model" and pending.get("dispatch_state") == "dispatched"
            and not saved_pending(engine.store), "No unknown delivery dispatch to replace.")
    key = pending["id"]
    # Preserve the old intent when there is no plausible budget for a new one.
    from agent_runtime.reasoning import provider_request
    payload = pending["request"]["payload"]
    trial.budget.check("replacement-preview", payload["phase"],
                       provider_request(dict(payload, effect_id=key)))
    print("Previously dispatched", key, "may have been charged. Retain its reservation.")
    confirm("retry-delivery " + key[:16])
    action(trial.state, "retry-effect", binding=key, decision_hash=d["decision_hash"],
           reason="V8 owner accepted an unknown delivery outcome")
    print("No request sent. Use develop --one for a bounded continuation.")
