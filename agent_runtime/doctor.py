"""Explicit non-writing readiness checks; model access remains untested."""
from pathlib import Path

from .paths import path_report
from .planning import delivery_plan
from .git import GitRepository
from .github import GitHub
from .io import Closed
from .reasoning import Reasoning
from .verification import Verification, junit
from .diagnostics import describe


def _sample(config, root):
    root = Path(root).resolve()
    if not root.is_dir():
        raise Closed("JUnit sample directory does not exist")
    report = junit(root, config["junit"])
    count = len(report["executed_identities"])
    if count < config["min_tests"] or report["assertion_failures"] or report["errors"]:
        raise Closed("Sample does not meet the JUnit pass and execution requirements", code="JUNIT_SAMPLE_FAILED")
    return {"executed": count, "skipped": len(report["skipped_identities"]), "sample_only": True}


def diagnose(policy, goal, *, junit_root=None):
    plan = delivery_plan(policy, goal)
    result = {"model_called": False, "checks": {}, "ready": False,
              "budget": {key: plan[key] for key in ("minimum_calls", "model_calls", "remaining", "fits_budget")},
              "path_policy": path_report(policy)}
    result["checks"]["budget"] = "passed" if plan["fits_budget"] else "failed"
    probes = {"reasoning": lambda: Reasoning(policy["reasoning"]).preflight(readiness=True),
              "execution": lambda: Verification(policy["execution"]).preflight()}
    if junit_root is not None:
        probes["junit_sample"] = lambda: _sample(policy["execution"], junit_root)
    if policy["publication"]["kind"] == "github":
        probes["github_governance"] = lambda: GitHub(policy["publication"], policy["base_branch"]).preflight()
        def git_read():
            repo = GitRepository(policy["product"], policy["base_branch"])
            slug = policy["publication"]["repository"]
            if repo.text("remote", "get-url", "origin") not in {
                    f"https://github.com/{slug}", f"https://github.com/{slug}.git", f"git@github.com:{slug}.git"}:
                raise Closed("Git origin differs from authorized repository")
            repo.text("ls-remote", "--exit-code", "origin", "refs/heads/" + policy["base_branch"])
            return {"read": "passed", "write": "not_checked", "credentials": "git-transport"}
        probes["git_transport"] = git_read
    for name, probe in probes.items():
        try:
            result[name] = probe()
            subchecks = (result[name] or {}).get("checks", {})
            result["checks"][name] = "passed" if all(v == "passed" for v in subchecks.values()) else "not_checked"
        except Exception as exc:
            result["checks"][name] = "failed"
            diagnostic = describe(exc=exc, operation="doctor:" + name)
            result[name] = {"reason": diagnostic["message"], "diagnostic": diagnostic}
    result["checks"]["live_model"] = "not_checked"
    result["ready"] = plan["fits_budget"] and all(result["checks"][name] == "passed" for name in probes)
    return result
