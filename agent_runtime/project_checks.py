"""Generate and validate independent negative controls for local unittest projects.

The controller owns discovery identities and the corruption matrix. Only the
isolated runner executes the tester's domain-specific fixture and oracle.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath
import re

from control_plane_core import fingerprint

from .change_review import REVIEW_ROLES
from .io import Closed
from .project_probe_runner import PREAMBLE

VERSION = "unittest/v1"
VARIANTS = {"boundary": ("boundary",), "malformed": ("missing", "wrong_type", "invalid_value"),
            "revision": ("revision",)}
GENERATED = "AgentctlNegativeControls"
CHECK_ROLES = REVIEW_ROLES | {"architect", "test_design", "tester"}


def enabled(policy):
    return policy.get("project_workflow", {}).get("independent_checks") == VERSION


def _variants(policy, kind):
    # Old runs may already contain a frozen revision with just one identity.
    if kind == "revision" and policy.get("project_workflow", {}).get("architect_consultation") == "v1":
        return ("revision", "neighbor")
    return VARIANTS[kind]


def data_required(task):
    return (any(value in {"external", "stored"} for value in task.get("check_boundaries", {}).values())
            or any(row["kind"] == "malformed" for row in (task.get("frozen_tests") or {}).get("checks", [])))


def _requirements(criteria, data):
    return {(row["id"], kind) for row in criteria if row["kind"] == "behavior"
            for kind in (("boundary", "malformed") if data else ("boundary",))}


def probe_keys(tests):
    return {(row["criterion_id"], row["kind"]) for row in tests.get("checks", [])}


def can_extend(policy, task):
    frozen = task.get("frozen_tests")
    return (enabled(policy) and bool(frozen) and not task.get("supplement")
            and [e["path"] for e in frozen["edits"]] == policy["test_paths"][:1])


def request_extension(policy, task, reason, criteria):
    if not can_extend(policy, task):
        raise Closed("Independent coverage gap remains. Frozen tests cannot be replaced.")
    # No test, approval or review transfers to a different candidate. Only
    # the exact first module and its bindings are reused, then rerun together.
    task["supplement"] = {"frozen_hash": fingerprint(task["frozen_tests"]),
                          "reason": reason[:2000], "criteria": sorted(set(criteria))}
    task.get("memory", {}).pop("tester", None)
    task.get("role_results", {}).pop("tester", None)


def requirements(task, criteria, *, data=None):
    required = _requirements(criteria, data_required(task) if data is None else data)
    extra = task.get("supplement")
    if extra:
        required -= probe_keys(task["frozen_tests"])
        # A specific counterexample is independent of the general corruption
        # matrix. A boundary upgrade alone has no counterexample to reproduce.
        required.update((key, "revision") for key in extra["criteria"])
    return required


def supplement_goal(policy, goal):
    """Redirect only the generated instructions. Keep the owner's goal immutable."""
    original, path = policy["test_paths"]
    item, = goal["items"]
    before, separator, generated = item["description"].rpartition("\nIndependent tests use ")
    if not separator:
        return goal
    description = before + separator + generated.replace(original, path).replace(
        PurePosixPath(original).stem + ".", PurePosixPath(path).stem + ".")
    return dict(goal, items=[dict(item, description=description)])


def add_contract(state, payload):
    policy, phase = state["policy"], payload["phase"]
    if not enabled(policy) or phase not in CHECK_ROLES:
        return
    task = state.get("task") or {}
    criteria = state["goal"]["items"][0]["acceptance"]
    check = {"version": VERSION}
    payload.setdefault("retrieval", {})["independent_checks"] = check
    if phase == "tester":
        extra = task.get("supplement")
        path = policy["test_paths"][int(bool(extra))]
        if "authority" in payload:
            payload["authority"]["test_paths"] = [path]
        required = requirements(task, criteria)
        check["required"] = [dict(criterion_id=c, kind=k) for c, k in sorted(required)]
        if_data = requirements(task, criteria, data=True) - required
        if if_data:
            check["additional_if_data"] = [dict(criterion_id=c, kind=k) for c, k in sorted(if_data)]
        if extra:
            check.update(supplement=extra["reason"], frozen=task["frozen_tests"]["edits"][0]["path"])
            if any(k == "revision" for _, k in required):
                check["revision_variants"] = list(_variants(policy, "revision"))
            if "unfixed_head" in extra:
                check["unfixed_head"] = extra["unfixed_head"]
            payload["goal"] = supplement_goal(policy, payload["goal"])
            payload["retrieval"]["require_new_regression"] = False
    elif phase in REVIEW_ROLES:
        frozen = task.get("frozen_tests") or {}
        # A forecast has no sources. A real request must carry the complete
        # reviewed test bytes, even when large production modules compete.
        if "sources" in payload and any(payload["sources"].get(edit["path"], {}).get("content")
                                        != edit["content"] for edit in frozen.get("edits", [])):
            raise Closed("Independent review needs the complete frozen tests.", code="CONTEXT_LIMIT")
        check["observed"] = frozen.get("checks", [])
        proof = task.get("repair_proof")
        if proof and proof["test_hash"] == frozen.get("hash"):
            # Include only IDs already bound in the suite under review. Do
            # not transfer the former reviewer's conclusions or runner logs.
            failed = set(proof["failed"])
            ids = [row["test_id"] for row in check["observed"] if row["test_id"] in failed]
            check["reproduced"] = dict(unfixed_head=proof["unfixed_head"], failed=ids[:8],
                                       omitted=max(0, len(ids) - 8))


def _tester_instructions(check):
    kinds = {row["kind"] for row in check.get("required", [])}
    text = " Submit exactly one probe per retrieval.independent_checks.required entry."
    if "additional_if_data" in check:
        text += " Add exactly additional_if_data as well if your data_boundary is stored or external."
        kinds.add("malformed")
    if "supplement" in check:
        text += (" Supplement only. The frozen primary tests and their bindings are retained. Write one "
                 "self-contained new file under authority.test_paths using expected_sha256='' and delete=false. "
                 "Read the supplied fixtures as examples. Do not copy the suite or assume its helpers exist in "
                 "this module. Never edit production or bind old methods. Bindings may be empty when all new "
                 "methods are generated. Derive tests independently from owner criteria and the reported gap. "
                 "Leave acceptance_evidence empty. On the final turn propose tests or explain the blocker.")
    else:
        text += " Also supply ordinary positive test methods and their bindings separately."
    text += (" Each probe supplies criterion_id, kind, base_failures and a unique top-level helper name "
             "check_*. In def check_name(case, variant) call case.assert* directly on the public outcome "
             "for each input. The controller binds a distinct unittest method per variant. Leave these "
             "helpers out of bindings.")
    if "boundary" in kinds:
        text += " For boundary use variant='boundary' on a negative or limiting case."
    if "malformed" in kinds:
        text += (" For malformed branch on 'missing', 'wrong_type', 'invalid_value' to corrupt real inputs "
                 "including metadata.")
    if "revision" in kinds:
        text += " For revision reproduce the exact reported gap with variant='revision'."
        if "neighbor" in check.get("revision_variants", ()):
            text += (" In that same helper branch on variant='neighbor' to test a distinct adjacent case "
                     "that would catch a fix tailored to the example.")
        if "unfixed_head" in check:
            text += (" On unfixed_head at least one revision case must fail by assertion before the fix. "
                     "Only new probes may fail there. All must pass on the repaired candidate.")
    return text + (" Assert safe output and errors. For CLI tests capture SystemExit and distinguish unsupported "
                   "options from product errors. In base_failures list only variants expected to fail by "
                   "assertion on the original project base, even when a feature was absent. Other variants "
                   "must pass on both base and candidate. Compatibility requires base_failures=[]. "
                   "On context requests return empty probes, bindings and edits.")


def instructions(payload):
    check = payload.get("retrieval", {}).get("independent_checks")
    if not check:
        return ""
    text = ("\nClassify the changed behavior in data_boundary. Use stored for historical or persisted "
            "data, external for incoming records, files or API data, internal otherwise. Consider malformed "
            "envelopes, metadata and nested values separately. Respect documented compatibility.")
    phase = payload["phase"]
    if phase == "tester":
        text += _tester_instructions(check)
    elif phase in REVIEW_ROLES:
        text += (" Independently inspect each observed probe and its actual assertions against the criteria. "
                 "Return checked_probes with every observed test_id once on ready. If a counterexample is "
                 "untested, report a medium testing finding, the affected criterion gap and how to reproduce it. "
                 "Distinguish an inherited defect from behavior introduced or newly exposed by the change.")
        if any(row.get("variant") == "neighbor" for row in check.get("observed", [])):
            text += (" Verify revision and neighbor exercise distinct inputs against the reported flaw. "
                     "Missing features on the original base alone cannot demonstrate a later repair.")
        if "reproduced" in check:
            text += " Compare the reproduced assertion failures on unfixed_head to current observations."
    else:
        text += " Plan both ordinary and negative cases, including corrupt data for stored/external inputs."
    return text


def _validate_helper(tree, name, variants):
    matches = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name]
    if not re.fullmatch(r"check_[A-Za-z0-9_]+", name) or len(matches) != 1:
        raise Closed("Each probe needs its own top-level check_* function.")
    node, = matches
    args = node.args
    if (node.decorator_list or args.vararg or args.kwarg or args.kwonlyargs or args.defaults
            or [a.arg for a in args.posonlyargs + args.args] != ["case", "variant"]):
        raise Closed("Use an undecorated def check_name(case, variant) for each probe.")
    nodes = list(ast.walk(node))
    if (any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in nodes)
            or not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                       and isinstance(n.func.value, ast.Name) and n.func.value.id == "case"
                       and n.func.attr.startswith("assert") for n in nodes)):
        raise Closed("Each check must directly assert the public outcome with case.assert*.")
    if len(variants) > 1 and not any(isinstance(n, ast.Name) and n.id == "variant"
                                     and isinstance(n.ctx, ast.Load) for n in nodes):
        raise Closed("Exercise distinct inputs according to variant: " + ", ".join(variants))


def assemble(policy, task, criteria, output):
    """Compile a tester proposal without evaluating any proposed Python."""
    extra = task.get("supplement")
    path = policy["test_paths"][int(bool(extra))]
    edits = output["edits"]
    if (len(edits) != 1 or edits[0]["path"] != path or edits[0]["delete"] or edits[0]["expected_sha256"]):
        raise Closed("Create exactly the current independent test file " + path)
    old = task["frozen_tests"] if extra else {}
    if extra and fingerprint(old) != extra["frozen_hash"]:
        raise Closed("The frozen independent tests changed before the supplement.")
    source = edits[0]["content"]
    maximum = policy["limits"]["edit_bytes"]
    if len(source.encode()) > maximum:
        raise Closed("Independent tests exceed the edit budget.")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise Closed("Invalid unittest source. Correct the syntax before proposing tests.") from exc
    if any(isinstance(n, ast.ClassDef) and n.name == GENERATED for n in tree.body):
        raise Closed("The controller owns the negative control test class.")
    prefix = PurePosixPath(path).stem + "."
    if any(not row["test_id"].startswith(prefix) for row in output["bindings"]):
        raise Closed(f"Bind only new unittest methods in {prefix}ClassName:test_method form.")
    bindings = [*old.get("bindings", []), *output["bindings"]]
    if not extra:
        for row in criteria:
            if row["kind"] == "behavior" and not any(b["criterion_id"] == row["id"] and b["mode"] == "new_behavior"
                                                     for b in bindings):
                raise Closed("Bind a separate positive new_behavior test for " + row["id"])
    checks = list(old.get("checks", []))
    helpers, keys = set(), set()
    lines = ["", "", PREAMBLE]
    for index, probe in enumerate(output["probes"], 1):
        key = probe["criterion_id"], probe["kind"]
        name = probe["helper"]
        if key in keys or name in helpers:
            raise Closed("Each criterion and probe kind needs a distinct helper, specified once.")
        keys.add(key)
        helpers.add(name)
        variants = _variants(policy, probe["kind"])
        _validate_helper(tree, name, variants)
        failures = set(probe["base_failures"])
        if not failures.issubset(variants) or len(failures) != len(probe["base_failures"]):
            raise Closed("List only distinct variants expected to fail by assertion on the base.")
        for variant in variants:
            method = f"test_{index}_{variant}"
            identity = f"{PurePosixPath(path).stem}.{GENERATED}:{method}"
            lines += [f"    def {method}(self):", f"        self._run_probe({name}, {variant!r})", ""]
            mode = "new_behavior" if variant in failures else "regression"
            binding = dict(criterion_id=key[0], mode=mode, test_id=identity)
            bindings.append(binding)
            checks.append(dict(binding, kind=key[1], variant=variant))
    required = requirements(task, criteria)
    if any(kind == "malformed" for _, kind in keys):
        required.update(_requirements(criteria, True) - probe_keys(old))
    if not required or keys != required:
        raise Closed(f"Supply exactly these independent probes: {sorted(required)}.")
    content = source + "\n".join(lines)
    combined_size = sum(len(e["content"].encode()) for e in old.get("edits", [])) + len(content.encode())
    if combined_size > min(maximum, policy["limits"].get("context_bytes", maximum)):
        raise Closed("Shorten independent tests to fit both the edit and review context budgets.")
    if len({b["test_id"] for b in bindings}) != len(bindings):
        raise Closed("Do not reuse independent method identities across criteria or probes.")
    return dict(output, edits=[dict(edits[0], content=content)], bindings=bindings, checks=checks)


def check_observations(task, criteria, receipt, *, policy=None):
    """Validate generated identities against runner observations, never a model's summary."""
    tests = task["frozen_tests"]
    checks = tests.get("checks", [])
    if not _requirements(criteria, data_required(task)) <= probe_keys(tests):
        raise Closed("Required independent negative controls are absent.")
    actual = {(r["criterion_id"], r["kind"], r["variant"]) for r in checks}
    expected = {(c, k, v) for c, k in probe_keys(tests) for v in _variants(policy or {}, k)}
    if actual != expected or len(checks) != len(expected):
        raise Closed("Incomplete or duplicate independent negative controls.")
    bound = {b["test_id"]: (b["criterion_id"], b["mode"]) for b in tests["bindings"]}
    ids = set(bound)
    if (len(ids) != len(tests["bindings"]) or len({r["test_id"] for r in checks}) != len(checks)
            or any(bound.get(r["test_id"]) != (r["criterion_id"], r["mode"]) for r in checks)):
        raise Closed("Independent assertions lack unique bindings.")
    for proof in (task["independent_baseline"], receipt):
        junit = proof["junit"]
        if not ids <= set(junit["executed_identities"]) or ids.intersection(junit.get("skipped_identities", [])):
            raise Closed("A bound independent check did not execute.")
    expected_failures = {key for key, (_, mode) in bound.items() if mode == "new_behavior"}
    if (set(task["independent_baseline"]["junit"]["failed_identities"]) != expected_failures
            or receipt["junit"]["failed_identities"] or not receipt["passed"]):
        raise Closed("Independent controls no longer distinguish original and candidate outcomes.")


def reviewed(task, output):
    expected = {r["test_id"] for r in task["frozen_tests"]["checks"]}
    checked = output.get("checked_probes", [])
    return len(checked) == len(expected) and set(checked) == expected


def route_gap(engine, output, blocking):
    """Route missing tests to their author, not through an unnecessary production edit."""
    task = engine.task
    criteria = engine.item()["acceptance"]
    missing = _requirements(criteria, data_required(task)) - probe_keys(task["frozen_tests"])
    gaps = {r["criterion_id"] for r in output["acceptance_evidence"] if r["status"] == "gap"}
    gap_findings = [f for f in blocking if f["kind"] in {"testing", "evidence"}]
    paired = engine.policy["project_workflow"].get("architect_consultation") == "v1"
    reproduce = ((paired or (data_required(task) and can_extend(engine.policy, task)))
                 and any(f["kind"] in {"correctness", "security"} for f in blocking))
    if not (missing or gap_findings or reproduce or (gaps and output["verdict"] == "ready" and not blocking)):
        return None
    replan = output["verdict"] == "replan" or any(f["kind"] in {"architecture", "scope"} for f in blocking)
    if replan and not paired:
        return None
    if replan and task.get("revision_hunks"):
        raise Closed("Selected correction cannot change planning scope. Review the current diff.")
    affected = {r["id"] for r in criteria if r["id"] in gaps and r["kind"] in {"behavior", "compatibility"}}
    if not affected and (blocking or not missing):
        affected = {r["id"] for r in criteria if r["kind"] == "behavior"}
    # Keep both the defect and the requested test even if the first finding
    # alone would have consumed the entire handoff.
    by_kind = {}
    for finding in blocking:
        by_kind.setdefault(finding["kind"], []).append(finding["description"])
    details = [" ".join(rows) for rows in by_kind.values()] + [output["summary"]]
    reason = "\n".join(details)
    if len(reason) > 2000:
        share = 2000 // len(details) - 1
        reason = "\n".join(row[:share - 3] + "..." if len(row) > share else row for row in details)
    target = "developer" if (len(blocking) > len(gap_findings)
                             or (output["verdict"] == "fix" and not gap_findings)) else "tester"
    if task["repairs"] >= engine.policy["limits"]["repairs"]:
        raise Closed("Independent coverage gap remains and the repair budget is exhausted.")
    request_extension(engine.policy, task, reason, affected)
    if reproduce and paired:
        task["supplement"]["unfixed_head"] = task["head"]
    return "architect" if replan else target
