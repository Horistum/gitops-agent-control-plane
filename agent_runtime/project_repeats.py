"""Reopen unchanged evidence by exact blob, never by a previous role's verdict."""
from __future__ import annotations

import ast
from collections import Counter
from pathlib import PurePosixPath
import re
import warnings

from control_plane_core import fingerprint

from .context import context_revision
from .git import EXCERPT, EXCERPT_LINES
from .io import canonical, digest
from .project_probe_runner import preamble
from .project_repairs import repaired, separate


def reviewer_reads(state, task, phase):
    """Match the current revision or the exact head that prompted this repair."""
    policy = state["policy"]
    workflow = policy.get("project_workflow", {})
    reasoning = policy.get("reasoning", {})
    if (workflow.get("delivery_economy") != "v1" or workflow.get("quality_control") != "v2"
            or reasoning.get("kind") != "codex" or reasoning.get("worker") is not None
            or task.get("risk") not in {"low", "medium"} or task.get("critical")
            or task.get("candidate_critical_paths") or phase not in {"reviewer", "tester", "architect_accept"}
            or not state.get("policy_hash")):
        return {}
    prior = task.get("memory", {}).get("reviewer", {})
    tests = task.get("frozen_tests") or {}
    edits = tests.get("edits", [])
    if (not prior or not edits or tests.get("hash") != fingerprint(edits)
            or [e["path"] for e in edits] != policy["test_paths"][:len(edits)]):
        return {}
    head = task["head"]
    if phase == "tester":
        extra = task.get("supplement") or {}
        if extra.get("frozen_hash") != fingerprint(tests):
            return {}
        # A testing-only finding retains the same production tree. There is
        # no distinct unfixed revision or prior red/green claim to transfer.
        head = extra.get("unfixed_head", head if separate(policy) else None)
    elif phase == "reviewer" and not task.get("context_rounds"):
        proof = task.get("repair_proof") or {}
        if not repaired(task):
            return {}
        if proof.get("test_hash") == tests["hash"]:
            head = proof.get("unfixed_head")
        elif separate(policy) and task.get("test_repairs") and len(edits) > 1:
            # apply_tester records the exact parent of the append-only
            # supplement. Reuse only observations on that exact revision.
            head = task.get("production_head")
        else:
            return {}
    if not head or prior.get("revision") != context_revision(dict(task, head=head), state["policy_hash"]):
        return {}
    return {path: row for path, row in prior.get("sources", {}).items()
            if row.get("sha256") and row.get("observed_sha256") and not row.get("truncated")
            and (not row.get("excerpt") or separate(policy))}


def reviewed(seen, path, sha, parts=None):
    """A complete read or every exact current excerpt, never a partial overlap."""
    row = seen.get(path, {})
    if sha and not row.get("excerpt") and sha == row.get("sha256") == row.get("observed_sha256"):
        return True
    return bool(sha and parts and all(
        seen.get(query, {}).get("sha256") == sha == part["sha256"]
        and seen[query].get("excerpt") == part["excerpt"]
        and seen[query]["observed_sha256"] == digest(part["content"].encode())
        for query, part in parts.items()))


def explicit(task):
    return {match[1] if (match := EXCERPT.fullmatch(q)) else q
            for key in ("context", "requested_files") for q in task.get(key, [])}


def _other_regressions(task, path, text):
    """On a supplement only, index simple unrelated unittest cases by exact range."""
    gap = task["supplement"]
    if not gap.get("criteria"):
        return
    bound = {b["test_id"] for b in task["frozen_tests"]["bindings"]
             if b["mode"] == "regression" and b["criterion_id"] not in gap["criteria"]}
    counts = Counter(re.findall(r"\w+", text))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(text)
    for cls in tree.body:
        if (not isinstance(cls, ast.ClassDef) or cls.decorator_list or cls.keywords or len(cls.bases) != 1
                or not isinstance(cls.bases[0], ast.Attribute) or cls.bases[0].attr != "TestCase"
                or not isinstance(cls.bases[0].value, ast.Name) or cls.bases[0].value.id != "unittest"):
            continue
        for node in cls.body:
            if (not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_")
                    or node.decorator_list or counts[node.name] != 1 or node.name in gap["reason"]):
                continue
            args = node.args
            if (node.returns or args.defaults or args.vararg or args.kwarg or args.kwonlyargs or args.posonlyargs
                    or len(args.args) != 1 or args.args[0].arg != "self" or args.args[0].annotation):
                continue
            identity = f"{PurePosixPath(path).stem}.{cls.name}:{node.name}"
            if identity in bound:
                yield node.lineno - 1, node.end_lineno, identity


def _parts(path, text, spans, sha, *, retain_blank=False):
    lines = text.splitlines(keepends=True)
    parts = {}
    start = 0
    for end, after, _ in [*spans, (len(lines), len(lines), "")]:
        for first in range(start, end, EXCERPT_LINES):
            last = min(first + EXCERPT_LINES, end)
            part = "".join(lines[first:last])
            if retain_blank or part.strip():
                parts[f"{path}#L{first + 1}-L{last}"] = dict(
                    sha256=sha, content=part, excerpt=dict(start=first + 1, end=last, total_lines=len(lines)))
        start = after
    return parts


def focus_frozen(policy, task, payload, seen, *, forecast=False):
    """Keep all authored checks on v1 and every generated probe dispatch."""
    if not seen:
        return
    sources = payload["sources"]
    pinned = explicit(task)
    index = {}
    wrapper = preamble(policy)
    edits = task["frozen_tests"]["edits"]
    # V1 supplements import the adapter from the primary. A copy of its
    # template inside a supplement can only be authored content.
    for edit in edits[:1] if separate(policy) else edits:
        path, text = edit["path"], edit["content"]
        source = sources.get(path, {})
        if (path in pinned or not 8000 <= len(text.encode()) <= 100_000
                or source.get("content") != text
                or text.count(wrapper) != 1 or re.search(r"[\r\v\f\x1c-\x1e\x85\u2028\u2029]", text)):
            continue
        sha = digest(text.encode())
        if not forecast and source.get("sha256") != sha:
            continue
        # The controller appends this exact block. Keep all tester-authored
        # setup, assertions and the generated calls mapping methods to probes.
        before, _, after = text.partition(wrapper)
        if not before.endswith("\n\n") or not after.startswith("\n    def test_1_"):
            continue
        first = before.count("\n")
        spans = []
        if payload["phase"] == "tester" and not separate(policy):
            try:
                spans = list(_other_regressions(task, path, before))
            except (SyntaxError, RecursionError, ValueError, OverflowError, MemoryError):
                continue
        spans.append((first, first + wrapper.count("\n"), "generated assertion adapter"))
        parts = _parts(path, text, spans, sha, retain_blank=separate(policy))
        lines = [[start + 1, end, label] for start, end, label in spans]
        if (not parts or not reviewed(seen, path, sha, parts)
                or len(sources) + len(parts) - 1 > policy["limits"]["context_files"]
                or not parts.keys().isdisjoint(sources)
                or len(canonical(parts)) + len(canonical(lines)) + 400 >= len(canonical(source))):
            continue
        del sources[path]
        sources.update(parts)
        index[path] = lines
    if index:
        payload["retrieval"]["frozen_excerpts"] = dict(
            omitted_lines=index,
            note="Frozen Git excerpts. Omitted lines give first, last and name. The generated adapter "
                 "requires case.assert* per probe. Request the full path if needed or block.")
        if separate(policy):
            payload["retrieval"]["frozen_excerpts"]["note"] = (
                "Only the generated adapter is omitted. Paired probes require a successful case.control "
                "and a subsequent case.assert*. All authored tests and dispatches are present. "
                "Request full paths if needed or block.")


def reserve_frozen(state, task, payload):
    """Price the same frozen excerpt view without reading Git or claiming future observations."""
    seen = reviewer_reads(state, task, payload["phase"])
    focus_frozen(state["policy"], task, payload, seen, forecast=True)
