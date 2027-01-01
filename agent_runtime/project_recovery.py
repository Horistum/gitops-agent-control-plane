"""Fresh local run with immutable tests and a rebuilt negative control.

Read only the unmerged tree and the retained test contract. No Git transport,
model receipts, approvals, mutable plans or verification results cross runtimes.
"""
from __future__ import annotations

from control_plane_core import fingerprint

from . import project_checks, project_coordination, project_evidence, project_repairs
from .contracts import normalize_role_output
from .change_review import read_draft, REVIEW_ROLES
from .git import GitRepository
from .io import Closed, digest
from .paths import edit_scope
from .project import _inputs
from .store import Store, validate_authority


def _source(repo, base, head, path):
    before, after = repo.read(base, path), repo.read(head, path)
    return dict(path=path, expected_sha256=digest(before) if before is not None else "",
                delete=after is None, content="" if after is None else after.decode())


def _retained_result(store, task, role):
    """Match the exact terminal opinion to the original request and frozen bindings."""
    state = store.state
    for identity, entry in state["receipts"].items():
        if entry.get("kind") != "model":
            continue
        receipt = store.read_receipt(identity)
        request = receipt["request"]
        payload = request["payload"]
        if (request.get("item") != task["id"] or request.get("attempt") != task["attempt"]
                or request.get("turn") != task["turn"] - 1 or payload.get("phase") != role):
            continue
        frame = payload["task"]
        if (request["kind"] != "model" or receipt["output_hash"] != entry.get("output_hash")
                or any(request[k] != state[k] for k in ("policy_hash", "runtime_hash"))
                or any(frame.get(k) != task[k] for k in ("head", "base", "attempt", "spec_hash"))
                or frame.get("proposed_tests", {}).get("proposal_hash") != fingerprint(task["frozen_tests"])):
            raise Closed("Retained coverage request differs from the frozen review.")
        return normalize_role_output(receipt["output"]["result"])
    raise Closed("Missing retained coverage review receipt.")


def _review(store, task):
    role = task.get("resume_phase")
    review = task["role_results"].get(role, {})
    if (role not in REVIEW_ROLES or review.get("verdict") not in {"ready", "fix"}
            or any(review.get(k) != task[k] for k in ("head", "base", "spec_hash"))):
        raise Closed("Recovery needs an exact retained coverage review.")
    output = _retained_result(store, task, role)
    if any(output[k] != review[k] for k in ("verdict", "summary", "acceptance_evidence", "findings", "risk")):
        raise Closed("Retained coverage review differs from its receipt.")
    checked = project_evidence.review(task, output, batch=True)
    if checked.get("guard_repairs") or checked["findings"] != output["findings"]:
        raise Closed("Retained guard obligations require fresh controls before recovery.")
    cases = project_coordination.obligations(checked, role)
    if not cases or any(r["severity"] != "medium" or r["kind"] not in {"testing", "evidence"} for r in cases):
        raise Closed("Recovery only supports outstanding independent evidence findings.")
    return cases


def prepare(project, key, defect, *, preview):
    if not defect.strip() or len(defect) > 1600:
        raise Closed("Describe a reproducible defect in 1 to 1600 characters.")
    root, state = project._run(key)
    validate_authority(state)
    prior = state["policy"]
    task = (state["archive"][-1] if state["status"] == "CANCELLED" and state["archive"]
            else state.get("task"))
    if (not task or state["status"] not in {"BLOCKED_POLICY", "CANCELLED"}
            or state.get("pending") or state.get("owner_intent") or state.get("external_budget")
            or state.get("approval_findings") or task.get("critical") or task.get("supplement")
            or not project_repairs.autonomous(prior) or not project_checks.can_extend(prior, task)):
        raise Closed("Recovery requires a settled local coverage hold with a free independent test slot.")
    # Rebuild the entire policy from today's settings. The old run chooses
    # only already authorized test names, validated against today's template.
    settings = project.configuration()
    checkout, base = project.checkout()
    goal = state["goal"]
    item, = goal["items"]
    first, *rest = item["acceptance"]
    policy, fresh, plan = _inputs(settings, checkout, base, goal["objective"], first["text"],
                                 keep=[r["text"] for r in rest], reserved=prior["test_paths"])
    if (fresh != goal or not project_repairs.autonomous(policy) or policy["test_paths"] != prior["test_paths"]
            or task["spec_hash"] != fingerprint(item) or task["goal_hash"] != fingerprint(goal)
            or task["risk"] != item["risk"] or task.get("revision_hunks")):
        raise Closed("The original goal, risk and reserved test contract must still match.")
    draft = read_draft(project, key, policy, base, preview=preview)
    head = draft["head"]
    if task["head"] != head:
        raise Closed("Source run changed during recovery. Preview again.")
    tests = task["frozen_tests"]
    # Previous red observations are not portable. A different recovery
    # protocol would have to replay each respective intermediate revision.
    if tests.get("guard_repairs"):
        raise Closed("Earlier guard repairs depend on nontransferable trial receipts.")
    if (tests.get("repair_proofs") or task.get("repair_proof")
            or any("unfixed_head" in row for row in tests["checks"])):
        raise Closed("This suite needs earlier revision controls. Do not transfer their results.")
    project_checks._validate_reproductions(policy, tests)
    repo = GitRepository(root / "product.git", policy["base_branch"])
    source = [_source(repo, base, head, path) for path in draft["paths"]]
    tree, original = repo.tree(head), repo.tree(base)
    changed = set(repo.changed(base, head))
    expected = set(draft["paths"]) | {e["path"] for e in tests["edits"]}
    if (changed != expected or any(repo.read(head, e["path"]) != e["content"].encode() for e in tests["edits"])
            or any(tree[p][0] != original.get(p, ("100644",))[0] for p in changed if p in tree)):
        raise Closed("Retained Git tree or test bytes do not match the authorized source and tests.")
    for tester, edits in ((True, tests["edits"]), (False, source)):
        repo.validate_edits(base, edits, **edit_scope(policy, tester=tester), additions_only=tester,
                            maximum=policy["limits"]["edit_bytes"])
    cases = _review(Store(root, state=state), task)
    permitted = {entry["id"] for entry in item["acceptance"]}
    if any(not set(row["criteria"]) <= permitted for row in cases):
        raise Closed("Retained coverage refers to an unknown criterion.")
    cases.insert(0, dict(id="owner", kind="correctness", role="owner", severity="medium",
                         criteria=[first["id"]], description=defect))
    recovery = dict(tests=tests, source=source, cases=cases, tree=repo.text("rev-parse", head+"^{tree}"))
    draft.pop("digest")
    draft.update(correction=defect, recovery_hash=fingerprint(recovery))
    draft["digest"] = fingerprint(draft)
    return checkout, base, policy, fresh, plan, draft, recovery


def install(engine, draft, recovery):
    """Build the old tree from validated bytes in the new private repository."""
    policy, repo = engine.policy, engine.repo
    workflow = policy["project_workflow"]
    if (not project_repairs.coordinated(policy) or draft["base"] != engine.state["base"]
            or workflow["draft_digest"] != fingerprint({k: v for k, v in draft.items() if k != "digest"})
            or draft["recovery_hash"] != fingerprint(recovery)):
        raise Closed("Recovery inputs changed after owner confirmation.")
    tests = recovery["tests"]
    head = draft["base"]
    for role, edits in (("developer", recovery["source"]), ("tester", tests["edits"])):
        tester = role == "tester"
        head = repo.commit(head, edits, fingerprint([workflow["draft_digest"], role]),
                           **edit_scope(policy, tester=tester), additions_only=tester,
                           maximum=policy["limits"]["edit_bytes"])
    if repo.text("rev-parse", head+"^{tree}") != recovery["tree"]:
        raise Closed("The retained tree was not reconstructed exactly.")
    engine.state.update(carried(engine.goal, policy, recovery, head))
    # The new negative-control commit is different from both the old
    # candidate and this run's base. Bind it after the exact tree check.
    item, = engine.goal["items"]
    supplement = engine.state["carried_checks"][item["id"]]["supplement"]
    engine.state["recovery_binding"] = fingerprint([draft["digest"], engine.state["policy_hash"], supplement])


def is_recovered_developer(state):
    """True only while implementing the authorized recovery on the clean base."""
    task, policy = state.get("task") or {}, state.get("policy", {})
    draft = state.get("project_draft")
    extra, tests = task.get("supplement"), task.get("frozen_tests")
    if (not state.get("recovery_binding") or not project_repairs.coordinated(policy)
            or not project_repairs.autonomous(policy) or not isinstance(draft, dict)
            or not extra or not tests or task.get("merge_sha") or task.get("revision_hunks")):
        return False
    expected = policy["project_workflow"].get("draft_digest")
    return (task.get("head") == task.get("base") == draft.get("base") == state["base"]
            and draft.get("digest") == expected == fingerprint({k: v for k, v in draft.items() if k != "digest"})
            and state["recovery_binding"] == fingerprint([expected, state["policy_hash"], extra])
            and tests == state.get("carried_tests", {}).get(task["id"])
            and fingerprint(tests) == extra.get("frozen_hash"))


def carried(goal, policy, recovery, head):
    """Use the same mandatory retained tests for preflight quotes and actual admission."""
    tests = recovery["tests"]
    projected = dict(frozen_tests=tests)
    affected = {key for row in recovery["cases"] for key in row["criteria"]}
    project_checks.request_extension(policy, projected, recovery["cases"][0]["description"], affected)
    supplement = projected["supplement"]
    supplement["unfixed_head"] = head
    # Owner input identifies a production defect in the requested behavior.
    # An inherited proof gap on a compatibility criterion may already pass.
    supplement["reproduce_criteria"] = recovery["cases"][0]["criteria"]
    project_coordination.attach(supplement, recovery["cases"])
    item, = goal["items"]
    return dict(carried_tests={item["id"]: tests}, carried_checks={item["id"]: dict(supplement=supplement)})
