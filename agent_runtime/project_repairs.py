"""Attempt-local repair allowances. Neither can extend a run's call or token limits."""
from .io import Closed


def separate(policy):
    return policy.get("project_workflow", {}).get("evidence_review") == "v1"


def autonomous(policy):
    return policy.get("project_workflow", {}).get("autonomous_repair") == "v1"


def baseline_available(policy, task):
    """Allow one initial harness correction before any independent suite is accepted."""
    return (autonomous(policy) and separate(policy) and policy["limits"]["repairs"] > 0
            and not task.get("baseline_repairs") and task.get("frozen_tests") is None
            and not task.get("supplement"))


def repaired(task):
    return bool(task.get("repairs") or task.get("test_repairs"))


def counter(policy, target):
    # Only the independent tester can correct proof without reopening production.
    # Replanning and revising the design can change code and use the main limit.
    return "test_repairs" if target == "tester" and separate(policy) else "repairs"


def remaining(policy, task, target):
    key = counter(policy, target)
    shift = int(coordinated(policy) and task.get("proof_reserve_used") is True)
    limit = policy["limits"]["repairs"] + (shift if key == "test_repairs" else -shift)
    return max(0, limit - task.get(key, 0))


def available(policy, task, target):
    return remaining(policy, task, target) > 0


def charge(policy, task, target, *, initial=False):
    if initial and target == "tester" and baseline_available(policy, task):
        task["baseline_repairs"] = 1
        return "baseline_repairs"
    if not available(policy, task, target):
        if separate(policy):
            scope = "Independent test" if target == "tester" else "Production"
            raise Closed(f"{scope} repair budget exhausted")
        raise Closed("Bounded repair budget exhausted")
    key = counter(policy, target)
    task[key] = task.get(key, 0) + 1
    return key


def coordinated(policy):
    return policy.get("project_workflow", {}).get("coordinated_review") == "v1"


def may_exchange(policy, task):
    """One owner-authorized exchange. Only a chief decision can commit it."""
    return (coordinated(policy) and separate(policy) and not task.get("proof_reserve_used")
            and not task.get("supplement") and not task.get("revision_hunks")
            and not task.get("merge_sha") and not available(policy, task, "tester")
            and available(policy, task, "developer"))
