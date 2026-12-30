"""Join only closed audits. Keep claims, observations and authorization distinct."""
import re

from agent_runtime.findings import group_findings
from agent_runtime.git import GitRepository
from .common import (BASE, BRANCH, MAX_ITEMS, PROTECTED, clean, confirm, digest,
                     read, require, save)
from .probes import classify, print_measurement, run_probe, validate_probe
from .sessions import AUDITS, final, investigate


def cited(rows, path, quote):
    fragment = quote.strip()
    return len(fragment) >= 4 and any(
        fragment in line
        for _, request, _ in rows
        for query, source in request["payload"]["sources"].items()
        if query.split("#L", 1)[0] == path
        for line in source.get("content", "").splitlines())


def audits(trial):
    claims = {}
    for letter, role in zip("AB", AUDITS):
        rows = investigate(trial, role, {})
        output = final(rows, role)
        require(output["verdict"] in ("ready", "no_findings") and
                bool(output["hypotheses"]) == (output["verdict"] == "ready") and
                any("content" in s for _, q, _ in rows for s in q["payload"]["sources"].values()),
                f"{role} did not finish a source-backed audit. No promotion.")
        for n, case in enumerate(output["hypotheses"], 1):
            key = letter + str(n)
            # Retain bad anchors for opposition without granting them a probe
            # or allowing an invented path to drive Git reads.
            valid = (bool(re.fullmatch(r"agent_runtime/[A-Za-z0-9_]+[.]py", case["source"]))
                     and case["source"] not in PROTECTED and all(x.strip() for x in case.values())
                     and cited(rows, case["source"], case["anchor"]))
            claims[key] = dict(case, source_verified=valid)
    groups = group_findings({k: row for k, row in claims.items() if row["source_verified"]})
    groups.update({k: [k] for k, row in claims.items() if not row["source_verified"]})
    return claims, groups


def draft(trial, **mode):
    claims, groups = audits(trial)
    if not groups:
        return {}
    # A single measurement request per group. Preserve all original arguments.
    fixed = {key: dict(claims[key], related={k: claims[k] for k in members if k != key})
             for key, members in groups.items() if claims[key]["source_verified"]}
    rejected = {key: dict(verdict="blocked", kind="unclassified",
                          summary="Invalid source anchor or outside writable scope.")
                for key in groups if key not in fixed}
    if not fixed:
        return rejected
    rows = investigate(trial, "probe", fixed, **mode)
    if rows is None:
        return None
    proposal = final(rows, "probe")
    results = dict(rejected)
    for key in fixed:
        matches = [r for r in proposal.get("checks", []) if r["id"] == key]
        if proposal["verdict"] == "ready" and len(matches) == 1:
            results[key] = checked_spec(matches[0])
        else:
            results[key] = dict(verdict="blocked", kind="unclassified",
                                summary="Missing or ambiguous check. " + proposal["summary"])
    return results


def checked_spec(spec):
    """An invalid program never prevents independent measurements."""
    if spec["verdict"] == "ready":
        issue = validate_probe(spec)
        if issue:
            return dict(verdict="blocked", kind=spec["kind"], summary=issue)
    return spec


def measurements(trial, specs, stage, *, execute=False):
    """Persist each completed pair separately. Recompute verdicts on every read."""
    folder = trial.home / stage
    if execute:
        folder.mkdir(exist_ok=True, mode=0o700)
    outcomes = {}
    for key, spec in specs.items():
        path = folder / (key + ".json")
        if not path.exists():
            require(execute and not trial.plan.exists() and not trial.seal.exists(),
                    f"Missing {stage} evidence for {key}.")
            save(path, run_probe(trial, GitRepository(trial.product, BRANCH), BASE, key, spec))
        row = read(path)
        require(row["case"] == key and row["revision"] == BASE and row["spec"] == digest(spec) and
                row["status"] == classify(spec, row["observations"]), f"Invalid {stage} record for {key}.")
        outcomes[key] = row
        if execute:
            print_measurement(row)
    return outcomes


def verify(trial):
    return measurements(trial, draft(trial), "primary", execute=True)


def provisional(spec, measurement):
    if measurement["status"] != "CONFIRMED":
        return "defer"
    return "include" if spec["kind"] == "bug" else "owner"


def opposition(trial, **mode):
    claims, groups = audits(trial)
    if not groups:
        return {}, {}
    specs = draft(trial)
    observations = measurements(trial, specs, "primary")
    fixed = {}
    for key, members in groups.items():
        spec, result = specs[key], observations[key]
        for alias in members:
            fixed[alias] = dict(claims[alias], representative=key, disposition="grouped")
        position = provisional(spec, result) if claims[key]["audit_decision"] == "propose" else "defer"
        fixed[key].update(disposition=position, assessment=spec,
                          status=result["status"], sample={name: runs[0].get("value")
                          for name, runs in result["observations"].items()})
    rows = investigate(trial, "opponent", fixed, **mode)
    if rows is None:
        return None
    answer = final(rows, "opponent")
    reviews = {v["id"]: v for v in answer.get("reviews", [])}
    require(answer["verdict"] == "ready" and set(reviews) == set(claims) and
            len(reviews) == len(answer["reviews"]), "Every original finding requires one independent review.")
    for key, review in reviews.items():
        require(cited(rows, review["source"], review["quote"]), f"Unverified opponent citation for {key}.")
    counters = {v["id"]: checked_spec(v) for v in answer["counterchecks"]}
    require(len(counters) == len(answer["counterchecks"]) and counters.keys() <= claims.keys(),
            "Invalid countercheck ids.")
    return reviews, {k: v for k, v in counters.items() if claims[k]["source_verified"]}


def assessment(trial, execute=False):
    claims, groups = audits(trial)
    specs = draft(trial)
    primary = measurements(trial, specs, "primary")
    reviews, counters = opposition(trial)
    secondary = measurements(trial, counters, "counter", execute=execute)
    cases = {}
    for key, members in groups.items():
        for label in members:
            # Never transfer a shared observation into authority for an alias.
            original = primary.get(label)
            alternative = secondary.get(label)
            selected = original
            spec = specs.get(label)
            if alternative and alternative["status"] == "CONFIRMED" and (
                    not original or original["status"] == "UNVERIFIED"):
                selected, spec = alternative, counters[label]
            eligible = bool(selected and selected["status"] == "CONFIRMED")
            recommended = bool(eligible and spec["kind"] == "bug" and not alternative and
                               all(reviews[k]["recommendation"] == "uphold" and
                                   claims[k]["audit_decision"] == "propose" for k in members))
            cases[label] = dict(hypothesis=claims[label], representative=key, review=reviews[label],
                                primary=original, counter=alternative, probe=dict(result=spec),
                                eligible=eligible, recommended=recommended)
    return cases


def display(cases):
    print("Private proposals. Treat all claims as untrusted.")
    for key, case in cases.items():
        review = case["review"]
        spec = case["probe"]["result"]
        print(key, clean(case["hypothesis"]["title"]), "| audit", case["hypothesis"]["audit_decision"],
              "| group", case["representative"],
              "| primary", (case["primary"] or {}).get("status", "grouped"),
              "| counter", (case["counter"] or {}).get("status", "-"))
        if spec:
            print("  ", spec["kind"], clean(spec["summary"]))
        print("  Opponent", review["recommendation"], clean(review["analysis"]))
        print("  ", clean(review["source"]), clean(review["quote"]))
    print("Recommended", [k for k, v in cases.items() if v["recommended"]])
    print("Measured and selectable", [k for k, v in cases.items() if v["eligible"]])


def build_record(cases, ids, reason):
    require(len(ids) <= MAX_ITEMS and len(ids) == len(set(ids)) and
            all(k in cases and cases[k]["eligible"] for k in ids),
            "Select up to three distinct, independently measured targets.")
    require(isinstance(reason, str) and len(reason) <= 500 and
            (ids == [k for k in sorted(cases) if cases[k]["recommended"]] or reason.strip()),
            "Use --reason to record a local explanation for a custom decision.")
    # One bounded change set shares the delivery graph. The owner chooses which
    # targets belong together. Distinct behaviors still have separate criteria.
    items = [dict(title="Verified reporting improvements", ids=ids, depends_on=[])] if ids else []
    return dict(base=BASE, cases=cases, ids=ids, reason=reason,
                result=dict(items=items, verdict="ready" if ids else "no_work"))


def verify_record(trial, record):
    require(record == build_record(assessment(trial), record["ids"], record["reason"]),
            "Selection, audit evidence or measurements changed.")


def decide(trial, args):
    require(not trial.accept.exists() and not trial.seal.exists(), "Selection locked.")
    cases = assessment(trial)
    display(cases)
    ids = sorted(k for k, case in cases.items() if case["recommended"]) if args.as_planned else args.ids or []
    record = build_record(cases, ids, args.reason)
    print("Local selection", ids or "no work", "| reason", clean(args.reason))
    confirm("select " + digest(record)[:12])
    verify_record(trial, record)
    save(trial.plan, record)
    print("Next: approve-plan" if ids else "No delivery selected. Next: report")


def show_plan(trial):
    record = read(trial.plan)
    verify_record(trial, record)
    for key in record["ids"]:
        case = record["cases"][key]
        print(key, clean(case["hypothesis"], 4000))
        print("  Invariant", clean(case["probe"]["result"]["invariant"]))
        print("  Opponent", clean(case["review"], 1800))
