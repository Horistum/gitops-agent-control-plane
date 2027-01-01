"""Reopen verified dependencies from planning and the developer's own lookups."""
from __future__ import annotations

from pathlib import PurePosixPath
import re

from .context import context_revision
from .git import EXCERPT, EXCERPT_LINES
from .io import digest
from .paths import _matches, valid_path
from .project_repairs import coordinated
from .project_test_sources import SEED_BYTES, SEED_FILES
from .project_windows import developer_window, named_declaration


DEPENDENCY_BYTES = 6_000
CONTINUATION_BYTES = 8_000


def _path(query):
    match = EXCERPT.fullmatch(query)
    return match[1] if match else query


def _terms(objective):
    text = objective.casefold()
    return set(re.findall(r"\w+", text)) | set(re.findall(r"[^\W_]+", text))


def _named_imports(working, supplied, objective):
    """Rank observed Python siblings when the operation and module names differ.

    Only a priority hint. No selector is added by scanning an import line.
    """
    terms = set(re.findall(r"\b\w{4,}\b", objective))
    named = set()
    for query, source in supplied.items():
        path = PurePosixPath(_path(query))
        if path not in working or path.suffix != ".py":
            continue
        text = source.get("content", "")
        for module, names in re.findall(r"^from \.(\w+) import ([^#\r\n]+)", text, re.MULTILINE):
            if terms.intersection(re.findall(r"\w+", names)):
                named.add(path.with_name(module + ".py"))
    return named


def _dependencies(policy, task, objective, seen, supplied, design, followup, *, retain=False):
    """Prefer a module named in the objective, then nearby implementation dependencies."""
    working = {PurePosixPath(p) for p in task["working_set"]}
    suffixes = {p.suffix for p in working}
    siblings = {p.parent for p in working}
    active = {_path(q) for q in supplied}
    excluded = set(task["working_set"])
    entries = seen["entries"]
    imports = _named_imports(working, supplied, objective) if retain else set()
    seeds = set()
    if followup and retain:
        # A fresh developer session can need the original API and contract
        # alongside later lookups. Keep the first verified selectors stable.
        # An incidental file found in a search never becomes a seed.
        if entries:
            seeds.update(entries[0]["source_paths"])
    elif followup:
        # Offer each newly seen dependency for one following request. An
        # automatic carry must not renew itself on every context turn.
        excluded.update(_path(q) for entry in entries[:-1] for q in entry["source_paths"])
        entries = entries[-1:]
    else:
        excluded.update(active)
    terms = _terms(objective)
    protected = policy["protected_paths"] + policy["test_paths"]
    if retain and coordinated(policy):
        protected += policy.get("critical_paths", [])
    roots = {PurePosixPath(p).parent for p in policy["test_paths"]} - {PurePosixPath(".")}
    ranks = {}
    for entry in reversed(entries):
        selectors = entry["source_paths"]
        if followup and retain and coordinated(policy) and entry is not entries[0]:
            # A search result or an optional reread cannot promote itself to
            # a seed. Older checkpoints have only the original selector list.
            selectors = entry.get("requested_sources", selectors)
        for query in selectors:
            row = seen["sources"].get(query, {})
            path = _path(query)
            if (not row.get("observed_sha256") or not 0 < row.get("observed_bytes", 0) <= 24_000
                    or path in excluded or not valid_path(path) or query in ranks):
                continue
            name = PurePosixPath(path)
            named = name.stem.casefold() in terms or name in imports
            if followup and not named and path not in active and query not in seeds:
                continue
            # A literal owner seed may be an unselected alternative, not a dependency.
            if not named and (design or name.parent not in siblings or path in policy["allowed_paths"]):
                continue
            if (name.suffix not in suffixes or name.name.startswith("test_")
                    or any(p.startswith(".") or p == "AGENTS.md" for p in name.parts)
                    or any(name.is_relative_to(root) for root in roots)
                    or _matches(path, protected, policy["path_syntax"])):
                continue
            ranks[query] = (name not in imports, not named, query not in seeds)
    # Stable ties preserve controller-recorded read order, even after JSON key sorting.
    return sorted(ranks, key=ranks.get)


def planning_dependencies(policy, task, objective, previous, targets):
    """Keep up to two implementation reads together with the planner's anchors.

    Reopen only this planner's observations on this revision. An incidental
    read lasts one follow-up. Retain owner-named APIs across that boundary.
    The returned selectors still pass through Git, window and admission checks.
    """
    entries = previous.get("entries", [])
    if not targets or not entries:
        return []
    fresh = task.get("context", []) + task.get("requested_files", [])
    candidates = _dependencies(policy, {"working_set": targets}, objective,
                               previous, fresh, design=False, followup=False)
    earlier = {_path(q) for entry in entries[:-1] for q in entry["source_paths"]}
    names = _terms(objective)
    # A full read and one of its excerpts cannot displace a second
    # dependency. Prefer the verified whole read within the shared cap.
    remaining = 24_000
    chosen = []
    whole = set(candidates)
    for query in candidates:
        path = _path(query)
        if path in earlier and PurePosixPath(path).stem.casefold() not in names:
            continue
        if path in whole and previous["sources"][path]["observed_bytes"] <= remaining:
            query = path
        if any(_path(selected) == path for selected in chosen):
            continue
        size = previous["sources"][query]["observed_bytes"]
        if size <= remaining:
            chosen.append(query)
            remaining -= size
            if len(chosen) == 2:
                break
    return chosen


def design_dependency(engine, previous, sources):
    """Keep the one small, named contract from this designer's initial view."""
    entries = previous.get("entries")
    if not entries:
        return ()
    initial = dict(previous, entries=entries[:1])
    queries = _dependencies(engine.policy, engine.task, engine.goal["objective"], initial, [],
                            design=True, followup=False)
    for query in queries:
        source = sources.get(query, {})
        seen = previous["sources"][query]
        text = source.get("content", "")
        if (text and source.get("sha256") == seen.get("sha256")
                and source.get("excerpt") == seen.get("excerpt")
                and len(text.encode()) == seen["observed_bytes"] <= DEPENDENCY_BYTES
                and digest(text.encode()) == seen["observed_sha256"]):
            return (query,)
    return ()


def _verified(repo, head, query, observed, *, objective=None):
    """Check both the entire blob and the precise range the role actually saw."""
    row = repo.context(head, [query], observed["observed_bytes"])[query]
    text = row.get("content")
    if (not text or "\0" in text or row["sha256"] != observed.get("sha256")
            or row.get("excerpt") != observed.get("excerpt")
            or len(text.encode()) != observed["observed_bytes"]
            or digest(text.encode()) != observed["observed_sha256"]):
        return None
    if observed["observed_bytes"] <= DEPENDENCY_BYTES:
        return query, row
    # For larger dependencies give a bounded slice of the observed range.
    # Keep one-based absolute positions and the blob hash, as GitRepository.context does.
    lines = text.splitlines(keepends=True)
    part = row.get("excerpt", {})
    first = part.get("start", 1)
    offset, maximum = 0, 100
    if objective and _path(query).endswith(".py"):
        # A declaration near the end of a dependency can be outside the
        # old 100-line prefix. Slice only within the verified observation.
        offset = named_declaration(lines, objective) or 0
        maximum = EXCERPT_LINES
    sample = []
    remaining = DEPENDENCY_BYTES
    for line in lines[offset:offset + maximum]:
        remaining -= len(line.encode())
        if remaining < 0:
            break
        sample.append(line)
    if not sample:
        return None
    first += offset
    last = first + len(sample) - 1
    row["content"] = "".join(sample)
    row["excerpt"] = dict(start=first, end=last, total_lines=part.get("total_lines", len(lines)))
    return f"{_path(query)}#L{first}-L{last}", row


def _continuations(repo, task, sources, observed, budget):
    """Extend the last visible window only where a full observation covers the next lines."""
    ends = {}
    for query, source in sources.items():
        path, part = _path(query), source.get("excerpt")
        prior = observed.get(path, {})
        if (part and "content" in source and path in task["working_set"] and path not in sources
                and prior.get("observed_bytes") and not prior.get("excerpt")
                and prior.get("observed_sha256") == prior.get("sha256") == source["sha256"]):
            ends[path] = max(ends.get(path, 0), part["end"])
    # A large region may have no window at all. Never run into its original lines.
    edits = task["edit_regions"]["spans"]
    for span in edits:
        if span["end"] > ends.get(span["path"], 0):
            ends.pop(span["path"], None)
    # Favor files with multiple edits, then windows nearer the start of the file.
    order = sorted(ends, key=lambda p: (-sum(r["path"] == p for r in edits), ends[p], p))
    queries = [f"{p}#L{ends[p] + 1}-L{ends[p] + 72}" for p in order[:2]]
    if not queries:
        return {}
    return {q: row for q, row in repo.context(task["head"], queries, min(CONTINUATION_BYTES, budget)).items()
            if row.get("content") and row["sha256"] == observed[_path(q)]["sha256"]}


def _guided_recovery(engine, phase):
    """Only reopen an initial window on the exact referral and original head."""
    task = engine.task
    if phase != "developer" or not task.get("consultations"):
        return False
    advice = task["consultations"][-1]
    if (advice.get("role") != phase or advice.get("target") != phase or advice.get("head") != task["head"]
            or advice.get("turn") != task.get("turn") or task.get("context_rounds")):
        return False
    if advice.get("fresh_evidence"):
        return (task.get("repairs", 0) > 0 and task["head"] == task["base"]
                and not task.get("frozen_tests") and not task.get("supplement"))
    from .project_recovery import is_recovered_developer
    return (task.get("repairs") == 1 and advice.get("recovered_draft") and advice.get("resume_repair")
            and is_recovered_developer(engine.state))


def _planning_reads(task, seen):
    """Offer technical reads from the designer without mixing model text or tests."""
    design = task["memory"].get("test_design", {})
    result = task["role_results"].get("test_design", {})
    if (result.get("verdict") != "ready" or design.get("revision") != seen.get("revision")
            or any(result.get(key) != task[key] for key in ("base", "head", "spec_hash"))):
        return seen
    # No extra working windows, test paths or summaries cross this boundary.
    # Configured test roots and protected paths are checked again by _dependencies.
    extra = {}
    for q, row in design["sources"].items():
        name = PurePosixPath(_path(q))
        if (str(name) not in task["working_set"] and not name.name.startswith("test_")
                and not {"test", "tests"}.intersection(name.parts)):
            extra[q] = row
    entries = [dict(source_paths=[q for q in entry["source_paths"] if q in extra])
               for entry in design["entries"]]
    return dict(seen, sources={**extra, **seen["sources"]}, entries=entries + seen["entries"])


def developer_evidence(engine, payload, optional):
    """Fit read-only producer declarations before optional working-file continuations."""
    from .project_navigation import _eligible

    task, policy = engine.task, engine.policy
    if (payload["phase"] != "developer" or not optional or not coordinated(policy)
            or not _eligible(engine) or task.get("context_rounds") or task.get("frozen_tests")
            or task.get("supplement") or task.get("head") != task.get("base")
            or not payload["retrieval"].get("editable_regions")):
        return optional
    guided = _guided_recovery(engine, "developer")
    if not developer_window(policy, dict(task, repairs=0) if guided else task, "developer"):
        return optional
    seen = task.get("memory", {}).get("architect", {})
    if seen.get("revision") != context_revision(task, engine.state["policy_hash"]):
        return optional
    sources = payload["sources"]
    prior = {q: r for q, r in optional.items() if _path(q) not in task["working_set"]}
    slots = policy["limits"]["context_files"] - len(sources)
    if len(prior) >= slots:
        return optional
    from .project_contract_sources import contract_rows
    extra = contract_rows(engine, sources, optional, _planning_reads(task, seen)["sources"])
    if not extra:
        return optional
    occupied = [*sources.values(), *payload["retrieval"]["editable_regions"]]
    remaining = min(CONTINUATION_BYTES + 2 * DEPENDENCY_BYTES, policy["limits"]["context_bytes"]
                    - sum(len(r.get("content", "").encode()) for r in occupied))
    # Keep the CLI error boundary ahead of the optional sites. The next
    # step cannot safely infer how malformed inputs are handled from a parser.
    boundary = {q: r for q, r in optional.items() if re.search(r"^def main\(", r["content"], re.M)}
    ordered = {}
    for q, row in {**prior, **boundary, **extra, **optional}.items():
        size = len(row["content"].encode())
        if size <= remaining and len(ordered) < slots:
            ordered[q] = row
            remaining -= size
    return ordered


def shared_sources(engine, payload):
    """Return optional Git rows only. Scope, independent evidence and role memory stay separate."""
    task, policy = engine.task, engine.policy
    if payload["phase"] in {"architect", "tester"}:
        from .project_navigation import named_dependency
        return named_dependency(engine, payload)
    result = task.get("role_results", {}).get("architect", {})
    sources = payload["sources"]
    guided = _guided_recovery(engine, payload["phase"])
    followup = guided or bool(task.get("context_rounds"))
    # A referral consumes repair capacity. Only its source view can reuse the
    # initial window rules. Neither the live counter nor edit authority changes.
    retain = developer_window(policy, dict(task, repairs=0) if guided else task, payload["phase"])
    if followup:
        # Keep dependencies on implementation lookups, not on unrelated reads.
        # Reopen only this developer's own observed Git rows on this revision.
        suffixes = {PurePosixPath(p).suffix for p in task.get("working_set", [])}
        requests = task.get("requested_files", [])
        missed = retain and not requests and task.get("search_results")
        if (payload["phase"] != "developer" or not payload["retrieval"].get("editable_regions")
                or (guided and not retain)
                or not (guided or missed or any(PurePosixPath(_path(q)).suffix in suffixes for q in requests))):
            return {}
    seen = task.get("memory", {}).get("developer" if followup else "architect", {})
    if (payload["phase"] not in {"developer", "test_design"} or result.get("verdict") != "ready"
            or (not followup and task.get("requested_files")) or (task.get("repairs") and not guided)
            or not task.get("working_set") or task.get("revision_hunks") or payload.get("omitted_paths")
            or any(row.get("omitted") for row in sources.values())
            or any(result.get(key) != task[key] for key in ("base", "head", "spec_hash"))
            or seen.get("revision") != context_revision(task, engine.state["policy_hash"])):
        return {}
    limits = policy["limits"]
    slots = limits["context_files"] - len(sources)
    editable = payload["retrieval"].get("editable_regions", [])
    remaining = limits["context_bytes"] - sum(len(row.get("content", "").encode())
                                               for row in [*sources.values(), *editable])
    design = payload["phase"] == "test_design"
    if design:
        # Stay inside the test-reference allowance, after actual fixtures.
        fixtures = [row for q, row in sources.items() if _path(q) not in task["working_set"]]
        slots = min(slots, SEED_FILES - len(fixtures))
        remaining = min(remaining, SEED_BYTES - sum(len(row.get("content", "").encode()) for row in fixtures))
    if slots <= 0 or remaining <= 0:
        return {}
    if retain and not followup and coordinated(policy) and not task.get("frozen_tests"):
        from .project_navigation import _eligible
        if _eligible(engine):
            seen = _planning_reads(task, seen)
    queries = _dependencies(policy, task, engine.goal["objective"], seen, sources, design, followup,
                            retain=retain)
    search_only = set()
    if retain and followup and task.get("context_activity"):
        last = task["context_activity"][-1]
        # resolve_context appends the first literal-search hits after explicit
        # files. Split or rejected selectors make that partition uncertain.
        if last.get("searches") and not last.get("split") and not last.get("rejected"):
            count = last["files"]
            search_only = {_path(q) for q in requests[count:]} - {_path(q) for q in requests[:count]}
    chosen = {}
    paths = set()
    for query in queries[:4]:
        if len(chosen) == min(slots, 1 if design else 2):
            break
        if _path(query) in paths or _path(query) in sources or query in sources:
            continue
        candidate = _verified(engine.repo, task["head"], query, seen["sources"][query],
                              objective=engine.goal["objective"] if retain else None)
        if not candidate:
            continue
        name, row = candidate
        if followup:
            from .project_windows import complementary_excerpt
            operation = engine.goal["objective"] if retain and name in search_only else None
            addition = complementary_excerpt(name, row, sources, objective=operation)
            if not addition:
                continue
            name, row = addition
        size = len(row["content"].encode())
        if size <= min(remaining, DEPENDENCY_BYTES):
            chosen[name] = row
            paths.add(_path(name))
            remaining -= size
    if retain and editable and coordinated(policy) and _initial_development(engine):
        from .project_dependency_windows import developer_dependencies
        # A dependency may consist of several methods. Share the same two
        # dependency allowances across them, plus the usual continuations.
        used = sum(len(row["content"].encode()) for row in chosen.values())
        room = CONTINUATION_BYTES + len(chosen) * DEPENDENCY_BYTES - used
        return developer_dependencies(engine, seen, sources, chosen, slots, min(room, remaining), followup=followup,
                                      examples=payload["retrieval"].get("existing_test_paths", ()))
    if not followup and chosen and editable and len(task["working_set"]) > 1 and len(chosen) < slots and remaining:
        extra = _continuations(engine.repo, task, sources, seen["sources"], remaining)
        for name, row in extra.items():
            if len(chosen) < slots:
                chosen[name] = row
    return chosen


def _initial_development(engine):
    """Recovered work also starts on the base, with earlier tests kept separate."""
    if not engine.task.get("frozen_tests") and not engine.task.get("supplement"):
        return True
    from .project_recovery import is_recovered_developer
    return is_recovered_developer(engine.state)


def quality_facts(task):
    """Controller observations only. Do not copy model summaries or hidden fixture data."""
    from collections import Counter

    frozen = task.get("frozen_tests") or {}
    proofs = frozen.get("repair_proofs") or ([task["repair_proof"]] if task.get("repair_proof") else [])
    facts = dict(boundaries=sorted({boundary for role, boundary in task.get("check_boundaries", {}).items()
                                    if role in {"architect", "test_design", "tester"}}),
                 frozen_modules=len(frozen.get("edits", [])), reproduced_repairs=len(proofs))
    if frozen.get("bindings"):
        facts["bound_cases"] = dict(sorted(Counter(
            r["criterion_id"] for r in frozen["bindings"]).items())[:16])
    evidence = task.get("candidate_evidence") or {}
    if (evidence and all(task.get(k) and evidence.get(k) == task[k] for k in ("head", "base", "spec_hash"))
            and evidence.get("passed") is True):
        facts["passed_on_current_head"] = len(evidence["junit"]["executed_identities"])
    return facts


def _repair_locations(repo, task, previous):
    """An index into the full change review, never a substitute for its patch."""
    from .io import Closed, canonical
    from .project_restore import line_hunks

    head = task["head"]
    paths = sorted(set(repo.changed(previous, head)).intersection(task["working_set"]))
    index = {}
    for path in paths:
        before, after = repo.read(previous, path), repo.read(head, path)
        if max(len(before or b""), len(after or b"")) > 100_000:
            return None
        try:
            spans = line_hunks(path, None if before is None else before.decode(),
                               None if after is None else after.decode())
        except (UnicodeError, Closed):
            return None
        index[path] = [[h.new_start + 1, h.new_end - h.new_start, h.old_end - h.old_start] for h in spans]
        if len(canonical(index)) > 1500:
            return None
    return dict(since=previous, first_line_added_removed=index) if index else None


def _compact_criteria(payload):
    # Keep the canonical goal intact for replay. Direct Codex can read the
    # authored text there once, while retaining the derived stage for each ID.
    # External peers have an existing contract for criteria[i].text.
    from .prompts import PROJECT_PROFILE
    if payload["retrieval"].get("codex_profile") == PROJECT_PROFILE and payload.get("criteria"):
        authored = payload["goal"]["items"][0]["acceptance"]
        rows = payload["criteria"]
        if (len(rows) == len(authored) and sum(len(r["text"]) for r in rows) > 160
                and all(r["id"] == a["id"] and r["text"] == a["text"] for r, a in zip(rows, authored))):
            payload["criteria"] = [{k: v for k, v in r.items() if k != "text"} for r in rows]
            payload["retrieval"]["criterion_text"] = "goal.items[0].acceptance by id"


def quality_handoff(engine, payload):
    """Guide the next role to repaired lines, preserving separation of independent reviews."""
    from .change_review import REVIEW_ROLES
    from .prompts import PROJECT_PROFILE

    task, role = engine.task, payload["phase"]
    if task and role == "architect" and coordinated(engine.policy):
        pending = engine.state.get("pending")
        # A previous dispatch can predate the reference to the canonical goal.
        if not pending or pending["kind"] != "model" or "criterion_text" in pending["request"]["payload"]["retrieval"]:
            _compact_criteria(payload)
        return
    if not task or role not in {"test_design", "developer", "tester", *REVIEW_ROLES}:
        return
    economy = engine.policy["project_workflow"].get("delivery_economy") == "v1"
    initial = not task.get("repairs") and not task.get("supplement") and not task.get("frozen_tests")
    if (coordinated(engine.policy) and role in {"developer", "test_design", "tester"}
            and (initial or _guided_recovery(engine, role)
                 or (role == "developer" and not task.get("repairs") and _initial_development(engine)))):
        from .project_navigation import _eligible
        from .project_test_sources import planning_test_paths
        if _eligible(engine):
            examples = planning_test_paths(engine.repo.tree(task["base"]), engine.policy, engine.goal["objective"])
            if examples:
                payload["retrieval"]["existing_test_paths"] = examples
    if economy and role == "developer" and task.get("supplement"):
        from .project_checks import FAMILY_GUIDANCE
        payload["retrieval"]["repair_scope"] = FAMILY_GUIDANCE
    _compact_criteria(payload)
    facts = quality_facts(task)
    if not facts["boundaries"] and not facts["frozen_modules"]:
        return
    retrieval = payload["retrieval"]
    frozen = task.get("frozen_tests") or {}
    if (economy and role in REVIEW_ROLES and retrieval.get("codex_profile") == PROJECT_PROFILE
            and "passed_on_current_head" in facts):
        _group_observations(task, payload["task"])
        check = retrieval.get("independent_checks", {})
        if check.get("evidence_review"):
            refs = {r["test_id"]: r["ref"] for r in check["observed"]}
            # One complete identity per generated probe is in the observed
            # catalog. Ordinary tests and durable evidence keep their names.
            accepted = payload["task"].get("acceptance", {})
            for modes in accepted.get("passed_by_criterion_and_mode", {}).values():
                for mode, ids in modes.items():
                    modes[mode] = [refs.get(key, key) for key in ids]
    previous = None
    if role == "tester":
        previous = (task.get("supplement") or {}).get("unfixed_head")
    elif role in REVIEW_ROLES and "passed_on_current_head" in facts:
        proof = (frozen.get("repair_proofs") or [task.get("repair_proof") or {}])[-1]
        if proof and proof["test_hash"] == frozen.get("hash"):
            previous = proof["unfixed_head"]
    review = retrieval.get("change_review", {})
    if (previous and previous != task["head"] and review.get("head") == task["head"]
            and review.get("base") == task["base"] and not review.get("truncated")):
        locations = _repair_locations(engine.repo, task, previous)
        if locations:
            facts["repair_delta"] = locations
    retrieval["quality_handoff"] = facts


def _group_observations(task, view):
    """Share repeated receipt identities once, retaining every test and its criterion.

    Only the direct Codex view can use this layout. A stale, incomplete or
    unfamiliar observation keeps the original view, including every diagnostic.
    """
    from control_plane_core import fingerprint
    from .io import canonical

    suite = task.get("frozen_tests") or {}
    old, new = task.get("independent_baseline") or {}, task.get("candidate_evidence") or {}
    result = task.get("acceptance") or {}
    bindings = suite.get("bindings")
    if (not bindings or result.get("passed") is not True or not view.get("acceptance")
            or suite.get("hash") != fingerprint(suite.get("edits"))
            or new.get("passed") is not True or new.get("head") != task.get("head")
            or not old.get("head") or not new.get("head")
            or not all(task.get(k) and old.get(k) == new.get(k) == task[k] for k in ("base", "spec_hash"))
            or result.get("baseline_receipt_hash") != fingerprint(old)
            or result.get("candidate_receipt_hash") != fingerprint(new)
            or view["acceptance"].get("evidence_hash") != fingerprint(result)):
        return
    rows = result.get("rows", [])
    groups = {}
    if len(rows) != len(bindings):
        return
    for row, binding in zip(rows, bindings):
        if (row.get("passed") is not True or set(binding) != {"criterion_id", "mode", "test_id"}
                or row != dict(binding, passed=True, baseline_head=old["head"], candidate_head=new["head"])):
            return
        groups.setdefault(binding["criterion_id"], {}).setdefault(binding["mode"], []).append(binding["test_id"])
    accepted = {k: v for k, v in view["acceptance"].items() if k != "rows"}
    accepted.update(baseline_head=old["head"], candidate_head=new["head"], frozen_hash=suite["hash"],
                    passed_by_criterion_and_mode=groups)
    updated = dict(view, acceptance=accepted)
    proposal = view.get("proposed_tests", {})
    if (proposal.get("proposal_hash") == fingerprint(suite)
            and task.get("proposed_tests") == suite):
        updated["proposed_tests"] = {k: v for k, v in proposal.items() if k != "bindings"}
    if len(canonical(updated)) < len(canonical(view)):
        view.update(updated)
