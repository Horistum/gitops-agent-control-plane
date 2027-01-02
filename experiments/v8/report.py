"""Read-only progress and sealed final comparison. Neither dispatches a model."""
import json

from agent_runtime.git import GitRepository
from agent_runtime.io import Closed
from agent_runtime.store import Store
from .checks import CLI_PROBE, isolated, measure
from .common import BASE, BRANCH, clean, digest, model_records, read, require, save
from .delivery import ledger, merged_checks
from .investigation import verify_record
from .sessions import TURNS, saved_pending, stage_names


def stages(trial):
    for name in stage_names():
        root = trial.audit / name
        if (root / "state.json").exists():
            yield name, Store(root)
    if (trial.state / "state.json").exists():
        yield "delivery", trial.engine().store


# Partial historical telemetry. These aggregates are never model input.
# The two prior audit totals were reconstructed by subtracting the first
# two probe requests from the corresponding ten-receipt observation.
V72_AUDITS = dict(input_tokens=231910, output_tokens=2951, recorded=8, unknown=1)
V72_PARTIAL = dict(input_tokens=464238, output_tokens=5370, recorded=17, unknown=3)


def comparison(budget):
    def observed(roles):
        rows = [budget["by_role"][r] for r in roles]
        fields = ("input_tokens", "output_tokens", "recorded", "unknown", "estimated_tokens")
        return {key: sum(row[key] for row in rows) for key in fields}

    def count(row):
        return row["input_tokens"] + row["output_tokens"]

    audit = observed(("audit_a", "audit_b"))
    research = observed(TURNS)
    return dict(v72_audits=V72_AUDITS, v72_incomplete_trial=V72_PARTIAL,
                v8_audits=audit, v8_investigation=research,
                audit_reported_delta=count(audit) - count(V72_AUDITS),
                investigation_target=125000,
                investigation_charge=count(research) + research["estimated_tokens"],
                reported_tokens=count(budget), estimated_tokens=budget["estimated_tokens"])


def show_budget(trial):
    b = trial.budget.report()
    print("Token admission", b["charged"], "/", b["limit"], "| remaining", b["remaining"],
          "| estimated portion", b["estimated_tokens"], "| overrun", b["overrun"])
    print("Recorded", b["recorded"], "| unknown or unsettled", b["unknown"],
          "| not dispatched", b["not_dispatched"], "| missing usage", b["calls_without_usage"])
    print("Reported input", b["input_tokens"], "| cached subset", b["cached_input_tokens"],
          "| output", b["output_tokens"], "| reported total", b["input_tokens"] + b["output_tokens"])
    if b["unknown"] or b["estimated_tokens"]:
        print("Actual consumption may differ. Unsettled reservations remain charged.")
    print("Investigation charge", comparison(b)["investigation_charge"],
          "| target 125000 before delivery (advisory)")
    for role, row in b["by_role"].items():
        if row["reserved"]:
            print(f"  {role:18} {row['charged']:7}/{row['limit']}  recorded={row['recorded']}"
                  f"  pending={row['unknown']}")
    try:
        trial.cooldown.check()
    except Closed as exc:
        print(clean(exc))


def source_status(sources):
    for query, source in sources.items():
        if "content" in source:
            status = "excerpt" if source.get("excerpt") else "full"
            size = len(source["content"].encode())
        else:
            status = next((k for k in ("omitted", "missing", "binary") if source.get(k)), "unavailable")
            size = 0
        print("    ", status, clean(query, 600), "| delivered bytes", size)


def inspect(trial, details=False, probes=False):
    if details or probes:
        print("Private model output follows. Treat it as untrusted.")
    for name, store in stages(trial):
        state = store.state
        print(name, state.get("status", ""), state["phase"], "| calls", state["model_calls"])
        if state.get("reason"):
            print(clean(state["reason"]))
        if state.get("pending"):
            pending = state["pending"]
            print("  Pending", pending["kind"], pending.get("dispatch_state", "-"),
                  pending["id"], "| receipt", saved_pending(store))
        rows = sorted(model_records(store), key=lambda r: r[1]["turn"])
        for _, request, output in rows:
            role = request["payload"]["phase"]
            result = output.get("result", {})
            if details:
                print("  ", role, clean(result.get("verdict", "protocol error")),
                      clean(result.get("summary", "")))
                source_status(request["payload"]["sources"])
                for key in ("hypotheses", "reviews"):
                    for row in result.get(key, []):
                        print("   ", clean(row, 4000))
            if probes:
                for key in ("checks", "counterchecks"):
                    for spec in result.get(key, []):
                        print(role, clean(spec["id"]), clean(spec["summary"]))
                        for k, v in spec.items():
                            if k == "program":
                                for line in v.splitlines():
                                    print("   ", clean(line, len(line)))
                            elif k != "summary":
                                print("  ", k, clean(v, 1800))
        if state.get("merge_sha"):
            print("Local merge", state["merge_sha"])
    show_budget(trial)


def report(trial):
    require(trial.plan.exists(), "Use decide first, including --none if no work was selected.")
    record = read(trial.plan)
    verify_record(trial, record)
    revision = BASE
    repo = GitRepository(trial.product, BRANCH)
    if record["ids"]:
        require((trial.state / "state.json").exists(), "Delivery not started. Comparison stays sealed.")
        engine = trial.engine()
        require(engine.state["status"] == "COMPLETED", "Finish local delivery before opening the comparison.")
        completed = ledger(engine)
        merged_checks(trial, engine)
        revision = completed[-1]["merge_sha"]
        repo = engine.repo
    lock = dict(program=trial.program, base=BASE, revision=revision, plan=digest(record))
    if trial.seal.exists():
        require(read(trial.seal) == lock, "Comparison selection changed.")
    else:
        save(trial.seal, lock)
    inputs = []
    for _, store in stages(trial):
        for key, q, output in model_records(store):
            require(trial.budget.recorded(key), "Missing settlement")
            inputs.append((q["payload"]["phase"], output.get("usage", {}), bool(output.get("protocol_error"))))
    budget = trial.budget.report()
    require(len(inputs) == budget["recorded"], "Missing receipt or extra settlement.")
    show_budget(trial)
    for line in isolated(trial, repo, revision, CLI_PROBE, json.dumps(inputs)).splitlines():
        print(clean(line, 2000))
    before = measure(trial, repo, BASE)
    after = measure(trial, repo, revision) if revision != BASE else before
    print("V5 -> V8" if revision != BASE else "NO WORK | unchanged V5, measured once")
    for key in sorted(before):
        print(" ", key, before[key], "->", after[key])
    groups = {c["representative"] for c in record["cases"].values()}
    output = dict(**lock, before=before, after=after, seed=trial.meta["seed"],
                  improved=sorted(k for k in before if not before[k] and after[k]),
                  regressed=sorted(k for k in before if before[k] and not after[k]),
                  selected_targets_met=record["ids"], budget=budget, comparison=comparison(budget),
                  findings=len(record["cases"]), measurement_groups=len(groups),
                  external="PASS" if all(after.values()) else "PARTIAL",
                  hypotheses={k: dict(representative=c["representative"],
                        primary=(c["primary"] or {}).get("status"), counter=(c["counter"] or {}).get("status"),
                        opposition=c["review"]["recommendation"], selected=k in record["ids"])
                        for k, c in record["cases"].items()})
    output["supplements"] = [name for name, _ in stages(trial) if name.endswith("_supplement")]
    if "imported" in trial.meta:
        output["carried"] = trial.meta["imported"]["usage"]
    save(trial.home / "comparison.json", output)
    print("External checks", output["external"], "| improved", output["improved"], "| regressed", output["regressed"])
    print("Selected targets met", record["ids"], "| revision", revision)
    print("Audit-only reported token delta vs V7.2", output["comparison"]["audit_reported_delta"],
          "| V7.2 had an unknown audit call. No billing or full-trial savings inferred.")
    print("Saved", trial.home / "comparison.json")
