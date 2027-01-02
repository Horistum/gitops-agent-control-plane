"""One evidence-only return to an already charged project correction.

The model can identify missing lines, never a command, a revision, an edit
region or a budget grant. The controller resolves selectors against a closed
set of read-only Git siblings and binds the return to the refusal receipt.
"""
from __future__ import annotations

from control_plane_core import fingerprint

from .context import observed_lines
from .git import EXCERPT, EXCERPT_LINES
from .io import Closed
from .paths import _matches
from .project_navigation import eligible_navigation
from .project_repair_sources import sibling_paths
from .project_repairs import autonomous, coordinated
from .project_windows import blank_extension, read_windows

MAX_BYTES = 24_000


def _selectors(engine, names):
    """Only explicit final-turn requests count. A source citation is never a request."""
    if not isinstance(names, list) or not 1 <= len(names) <= 3:
        return []
    policy, task = engine.policy, engine.task
    allowed = set(sibling_paths(engine, task["working_set"]))
    excluded = policy["allowed_paths"] + policy.get("critical_paths", [])
    used = set(task["working_set"]) | {q.rsplit("#L", 1)[0] for q in task.get("context", [])}
    for name in names:
        part = isinstance(name, str) and EXCERPT.fullmatch(name)
        if not part:
            return []
        path, first, last = part.groups()
        if (not path.endswith(".py") or path not in allowed or path in used
                or _matches(path, excluded, policy["path_syntax"])
                or not 0 <= int(last) - int(first) < EXCERPT_LINES):
            return []
        used.add(path)
    return names


def _binding(task):
    return fingerprint([task["id"], task["attempt"], task["turn"], task["head"], task["base"],
                        task["spec_hash"], task["repairs"], task["working_set"], task.get("supplement"),
                        task.get("current_regions") or task["edit_regions"], task["feedback"]])


def _eligible_repair(engine):
    return eligible_scope(engine.policy, engine.task)


def direct_credit(task):
    """One direct return per attempt, and never after chief advice on this head."""
    return (not task.get("repair_read")
            and not any(c["role"] == "developer" and c.get("head") == task.get("head")
                        for c in task.get("consultations", [])))


def can_offer(policy, task):
    return direct_credit(task) and eligible_scope(policy, task)


def eligible_scope(policy, task):
    from .project_consult import _resume_repair, enabled
    if (not enabled(policy) or not coordinated(policy) or not autonomous(policy)
            or not eligible_navigation(policy, task)
            or not task.get("working_set") or not task.get("edit_regions") or task.get("merge_sha")
            or task.get("proposal") or task.get("context_retrieval") or task.get("consultation")
            or task.get("coverage_review") or not 0 < task.get("repairs", 0) <= policy["limits"]["repairs"]):
        return False
    if _resume_repair(policy, task, "developer"):
        return True
    # Early owner-supplied checks precede the first independent proposal.
    last = (task.get("feedback") or [{}])[-1]
    observed = (task.get("production_checks") or [{}])[-1]
    return (not task.get("frozen_tests") and not task.get("supplement")
            and last.get("kind") == "production_checks" and last.get("repair_counter") == "repairs"
            and last.get("repair_target") == "developer" and last.get("head") == task["head"]
            and observed.get("head") == task["head"] and bool(observed.get("failed")))


def _blocked(engine, identity):
    state, task = engine.state, engine.task
    receipt = engine.store.read_receipt(identity)
    request = receipt["request"]
    payload = request["payload"]
    result = receipt["output"]["result"]
    original = payload["task"]
    if (state["receipts"].get(identity) != dict(kind="model", output_hash=receipt["output_hash"])
            or request["kind"] != "model" or payload["phase"] != "developer"
            or any(request[k] != state[k] for k in ("runtime_hash", "policy_hash"))
            or request["item"] != task["id"] or request["attempt"] != task["attempt"]
            or request["turn"] + 1 != task["turn"]
            or any(original[k] != task[k] for k in ("head", "base", "spec_hash", "repairs"))
            or result["verdict"] != "blocked" or result.get("edits") or result.get("replacements")
            or any(f["kind"] not in {"correctness", "evidence"} or f["severity"] not in {"low", "medium"}
                   for f in result["findings"])
            or not payload["retrieval"].get("editable_regions")
            or not payload["retrieval"].get("can_request_evidence")
            or payload["retrieval"].get("context_followups_remaining") != 0
            or payload["retrieval"].get("lookup_limit") == "chief"):
        return []
    return _selectors(engine, result.get("requested_files"))


def offer(engine, output):
    """Schedule an ordinary priced developer turn in place of asking a chief to locate files."""
    from .project_edits import edit_context_for
    task, state = engine.task, engine.state
    if (task["phase"] != "developer" or state.get("pending") or not output.get("requested_files")
            or not can_offer(engine.policy, task)):
        return False
    identity = engine.store.last_effect_id
    reads = _blocked(engine, identity)
    if not reads or len(reads) + len(task.get("context", [])) > engine.policy["limits"]["context_files"]:
        return False
    # Required owner context and the exact edit regions have first claim on
    # bytes. Never turn a partial optional read into a broken mandatory input.
    head, limits = task["head"], engine.policy["limits"]
    tree = engine.repo.tree(head)
    if any(int(engine.repo.text("cat-file", "-s", tree[q.rsplit("#L", 1)[0]][1])) > 384_000 for q in reads):
        return False
    _, _, remaining = edit_context_for(engine, "developer", [], limits["context_bytes"])
    delivered, _ = read_windows(engine.repo, head, task.get("context", []) + reads, [], remaining)
    rows = {name: delivered.get(name, {}) for name in reads}
    if sum(len(r.get("content", "").encode()) for r in rows.values()) > MAX_BYTES:
        return False
    seen = task["memory"]["developer"]["sources"]
    new = False
    for name in reads:
        row = rows[name]
        if not row.get("content", "").strip() or "\0" in row["content"]:
            return False
        part = row["excerpt"]
        if (not observed_lines(seen, name.rsplit("#L", 1)[0], row["sha256"], part["start"], part["end"])
                and not blank_extension(engine.repo, task["head"], name, row, seen)):
            new = True
    if not new:
        return False
    task["repair_read"] = dict(effect_id=identity, turn=task["turn"], head=task["head"],
                               binding=_binding(task), evidence=fingerprint(rows))
    task["requested_files"] = reads
    task["role_results"].pop("developer", None)
    return True


def attach(engine, payload):
    """Recheck the original refusal and the delivered bytes, also on interrupted dispatch."""
    task = engine.task
    row = task.get("repair_read")
    if not row or row.get("consumed") or payload["phase"] != "developer":
        return False
    if (row["turn"] != task["turn"] or not _eligible_repair(engine)
            or row["binding"] != _binding(task)
            or row["head"] != task["head"] or not task.get("requested_files")
            or _blocked(engine, row["effect_id"]) != task["requested_files"]
            or fingerprint({q: payload["sources"].get(q) for q in task["requested_files"]}) != row["evidence"]):
        raise Closed("The correction no longer matches the blocked turn or its Git evidence.")
    retrieval = payload["retrieval"]
    retrieval.pop("can_consult", None)
    retrieval.update(context_followups_remaining=0, lookup_limit="repair_read")
    return True
