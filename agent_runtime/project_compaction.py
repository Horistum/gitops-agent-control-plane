"""Rebuild a cheaper project request before reserving a model call.

Capacity decides only which deterministic view to use. A pending turn must
reconstruct the same view from Git, even after its reservation consumed room.
"""
from __future__ import annotations

from .git import EXCERPT
from .io import Closed, canonical
from .project_focus import design_repeats, focus_sources
from .project_repairs import autonomous, repaired, separate


def _file(query):
    match = EXCERPT.fullmatch(query)
    return match[1] if match else query


def _optional(engine, payload, previous):
    """Drop optional repeats only. The checkpoint remains available to the role."""
    from .project_context import _known, compact_memory

    sources = payload["sources"]
    task = engine.task
    phase = payload["phase"]
    pinned = {_file(q) for key in ("context", "requested_files") for q in task.get(key, [])}
    if phase == "developer":
        from .project_windows import remove_region_echoes
        regions = payload["retrieval"].get("editable_regions", [])
        remove_region_echoes(sources, regions, pinned, engine.policy["limits"]["context_files"])
        if regions:
            payload["memory"] = compact_memory(previous, sources)
        return
    if phase not in {"architect", "test_design", "tester"} or not sources:
        return
    if phase in {"tester", "test_design"} and any(s.get("content") for s in sources.values()):
        payload["retrieval"].pop("inventory", None)
    if not previous:
        return
    dependencies = ()
    if engine.policy["project_workflow"].get("delivery_economy") == "v1":
        if phase == "architect":
            from .project_context import planning_reads
            _, dependencies = planning_reads(engine.policy, task, engine.goal["objective"], previous)
            from .project_navigation import planning_repeats
            planning_repeats(engine, payload, previous)
            # The first read established the placement of these edit targets.
            # A planner needs the anchors again to bind its final proposal.
            pinned.update(engine.policy["allowed_paths"])
        elif phase in {"tester", "test_design"}:
            # A fresh session still needs a working fixture alongside its lookup.
            if phase == "test_design":
                design_repeats(engine, payload, previous)
                if "design_excerpts" in payload["retrieval"]:
                    from .project_handoff import design_dependency
                    dependencies = design_dependency(engine, previous, sources)
            pinned.update(_file(q) for q in sources if _file(q).rsplit("/", 1)[-1].startswith("test_"))
    pinned.update(engine.policy["test_paths"])
    pinned.update(task.get("working_set", []))
    pinned.update(payload["retrieval"].get("change_review", {}).get("changed", []))
    removed = [q for q, row in sources.items() if q not in dependencies and _file(q) not in pinned
               and row.get("content") and _known(q, row, previous["sources"])]
    if removed and any(q not in removed and row.get("content") for q, row in sources.items()):
        for q in removed:
            del sources[q]
        payload["omitted_paths"] = list(dict.fromkeys(payload.get("omitted_paths", []) + removed))
        payload["memory"] = compact_memory(previous, sources)
    elif "planning_excerpts" in payload["retrieval"] or "design_excerpts" in payload["retrieval"]:
        payload["memory"] = compact_memory(previous, sources)


def compact(engine, payload, previous, original_sources, *, same_head=True):
    """Return one smaller view or None. Never edit the original on a failed quote."""
    task = engine.task
    if (engine.policy.get("project_workflow", {}).get("quality_control") != "v2" or not task
            or task.get("risk") not in {"low", "medium"} or task.get("critical")
            or task.get("candidate_critical_paths")):
        return None
    retrieval = dict(payload["retrieval"])
    candidate = dict(payload, retrieval=retrieval, sources=dict(payload["sources"]))
    level = "optional"
    phase = payload["phase"]
    if phase == "reviewer" and original_sources and repaired(task) and not task.get("context_rounds"):
        # All original windows are reconstructed before applying the narrower
        # view. The complete patch, frozen tests and every changed function
        # remain visible, including the code inside unrelated dispatch arms.
        level = "repair"
        candidate["sources"] = dict(original_sources)
        review = retrieval["change_review"] = dict(retrieval["change_review"])
        focus_sources(engine, candidate, targeted=True)
        review["source_note"] = ("Only unchanged functions in reviewed files may be omitted. "
                                 "Check the complete patch and all tests. Block if evidence is missing.")
        if separate(engine.policy):
            from .project_incremental import narrow_review
            narrow_review(engine, candidate, original_sources)
    elif (phase == "reviewer" and original_sources and repaired(task) and separate(engine.policy)
          and "change_review" in retrieval):
        # A lookup about a dependency must not inflate an already focused
        # test-only review back to whole, unrelated production modules.
        from .project_incremental import narrow_review
        retrieval["change_review"] = dict(retrieval["change_review"])
        narrow_review(engine, candidate, original_sources)
    elif phase != "reviewer":
        _optional(engine, candidate, previous)
        if (same_head and phase in {"tester", "architect_accept"} and original_sources and separate(engine.policy)
                and task.get("review_checkpoint") and "change_review" in retrieval):
            from .project_incremental import narrow_review
            retrieval["change_review"] = dict(retrieval["change_review"])
            narrow_review(engine, candidate, original_sources)
    repair = (phase == "developer" and autonomous(engine.policy) and task.get("repairs")
              and not task.get("revision_hunks") and retrieval.get("editable_regions"))
    if ((phase in {"tester", "reviewer", "architect_accept"} or repair) and separate(engine.policy)
            and engine.policy["reasoning"]["kind"] == "codex" and engine.policy["reasoning"].get("worker") is None):
        from .project_patch_view import share_additions
        share_additions(task, candidate)
    saved = len(canonical(payload)) - len(canonical(candidate))
    if saved <= 128:
        return None
    retrieval["delivery_compaction"] = {"level": level, "saved_bytes": saved}
    if retrieval.get("change_review", {}).get("incremental", {}).get("same_head"):
        retrieval["delivery_compaction"]["same_head"] = True
    return candidate


def restore(engine, payload, previous, original_sources, tag):
    """The saved tag requests a view, never supplies replacement content."""
    # Older pending inputs may already have a different optional reduction.
    # Never narrow one during replay just because today's view supports it.
    candidate = compact(engine, payload, previous, original_sources, same_head=tag.get("same_head") is True)
    if not candidate or candidate["retrieval"]["delivery_compaction"] != tag:
        raise Closed("Cannot reproduce the pending model context reduction.")
    payload.update(candidate)
