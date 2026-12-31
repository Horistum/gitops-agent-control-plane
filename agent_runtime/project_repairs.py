"""Attempt-local repair allowances. Neither can extend a run's call or token limits."""
from .io import Closed


def separate(policy):
    return policy.get("project_workflow", {}).get("evidence_review") == "v1"


def repaired(task):
    return bool(task.get("repairs") or task.get("test_repairs"))


def counter(policy, target):
    # Only the independent tester can correct proof without reopening production.
    # Replanning and revising the design can change code and use the main limit.
    return "test_repairs" if target == "tester" and separate(policy) else "repairs"


def remaining(policy, task, target):
    return max(0, policy["limits"]["repairs"] - task.get(counter(policy, target), 0))


def available(policy, task, target):
    return remaining(policy, task, target) > 0


def charge(policy, task, target):
    if not available(policy, task, target):
        if separate(policy):
            scope = "Independent test" if target == "tester" else "Production"
            raise Closed(f"{scope} repair budget exhausted")
        raise Closed("Bounded repair budget exhausted")
    key = counter(policy, target)
    task[key] = task.get(key, 0) + 1
