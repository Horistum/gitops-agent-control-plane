"""Explain repair charges without printing model text in the status summary."""
from .contracts import ROLE_SCHEMAS
from .project_repairs import autonomous, remaining, separate


_COUNTERS = {"baseline_repairs": "initial tests", "test_repairs": "independent tests", "repairs": "production"}
_REASONS = {"production_checks": "early production checks",
            "anchor": "plan anchor rejected", "test_binding": "invalid test proposal",
            "guard_survived": "added tests missed an isolated rejection",
            "revision_not_reproduced": "new assertions failed to isolate the original defect",
            "coverage": "coverage review", "revision": "owner correction", "chief_guidance": "chief advice"}
_PHASES = set(ROLE_SCHEMAS) | {"owner", "independent_baseline", "independent_verify", "verify", "ci"}
_MISMATCHES = {"bindings_not_executed": "unexecuted bindings",
               "expected_assertions_missing": "missing expected failures",
               "unexpected_failures": "unexpected failures", "baseline_failures": "original regressions",
               "baseline_not_executed": "missing original tests", "bound_skipped": "skipped bindings",
               "execution_errors": "test errors"}


def allowances(policy, task):
    """Use the same attempt-local limits as dispatch, including a spent proof reserve."""
    limit = policy["limits"]["repairs"]
    if not separate(policy):
        yield "Repairs", f"{task['repairs']} / {limit}"
        return
    if autonomous(policy):
        yield "Initial test repair", f"{task.get('baseline_repairs', 0)} / {int(limit > 0)}"
    for label, key, target in (("Production repairs", "repairs", "developer"),
                               ("Test repairs", "test_repairs", "tester")):
        used = task.get(key, 0)
        left = remaining(policy, task, target)
        yield label, f"{used} / {used + left}" + (" (exhausted)" if not left else "")
    if task.get("proof_reserve_used"):
        yield "Proof reserve", "One production repair used for independent tests."


def _entries(task):
    for row in task.get("feedback", []):
        if not isinstance(row, dict):
            continue
        counter = row.get("repair_counter")
        phase = row.get("phase")
        mismatch = row.get("test_mismatch")
        if isinstance(counter, str) and counter in _COUNTERS:
            scope = _COUNTERS[counter]
        elif phase == "independent_baseline" and isinstance(mismatch, dict):
            scope = "negative control"  # Earlier runs have no separate counter.
        else:
            continue
        target = row.get("repair_target")
        source = phase if isinstance(phase, str) and phase in _PHASES else "verification"
        if isinstance(target, str) and target in ROLE_SCHEMAS:
            source += " -> " + target
        reason = _REASONS.get(str(row.get("kind")), "verification or review")
        if isinstance(mismatch, dict):
            counts = []
            for key, label in _MISMATCHES.items():
                sample = mismatch.get(key)
                total = sample.get("total") if isinstance(sample, dict) else None
                if type(total) is int and total > 0:
                    counts.append(f"{label} {total}")
            reason = ", ".join(counts) or "negative control mismatch"
        findings = row.get("findings")
        if isinstance(findings, list) and findings:
            reason += f" | findings {len(findings)}"
        yield f"{scope} | {source} | {reason}", row


def summaries(task):
    for summary, _ in _entries(task):
        yield summary


def details(task):
    """Only for the private full diff. The terminal must escape each entry."""
    for summary, row in _entries(task):
        text = row.get("detail") or row.get("summary")
        yield summary + (" | untrusted " + text[:600] if isinstance(text, str) and text else "")
        mismatch = row.get("test_mismatch")
        for key, label in _MISMATCHES.items():
            group = mismatch.get(key) if isinstance(mismatch, dict) else None
            if isinstance(group, dict) and isinstance(group.get("sample"), list):
                for name in group["sample"][:3]:
                    if isinstance(name, str):
                        yield f"{label} | untrusted {name[:250]}"
        findings = row.get("findings")
        for finding in findings[:6] if isinstance(findings, list) else ():
            if isinstance(finding, dict) and isinstance(finding.get("description"), str):
                yield "untrusted finding | " + finding["description"][:600]
