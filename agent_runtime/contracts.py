"""One authored schema per operational input and role; no fixture selectors."""
from __future__ import annotations

from pathlib import Path
import re
from control_plane_core import (acceptance_contract, goal_projection, risk_rank,
                                validate_goal_conditions, validate_predicates)
from control_plane_core.schema import validate_instance
from . import PROFILE
from .io import Closed
from .paths import LEGACY, SEGMENTS, validate_patterns


def obj(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def text(maximum=4000, minimum=0):
    return {"type": "string", "minLength": minimum, "maxLength": maximum}


def array(item, maximum=128, minimum=0):
    return {"type": "array", "items": item, "minItems": minimum, "maxItems": maximum}


def enum(*values):
    return {"type": "string", "enum": list(values)}


def integer(low, high):
    return {"type": "integer", "minimum": low, "maximum": high}


RISK = enum("low", "medium", "high")
PATHS = array(text(500, 1))
# Keep legacy wire bounds; goal_projection validates ID syntax and graph integrity.
DEPENDENCY_IDS = array(text(500, 1))
ARGV = array(text(4000, 1), 64, 1)
EDIT = obj({"path": text(500, 1), "expected_sha256": text(64),
            "delete": {"type": "boolean"}, "content": text(1_000_000)})
BINDING = obj({"criterion_id": text(128, 1), "test_id": text(500, 1),
               "mode": enum("new_behavior", "regression")})
EVIDENCE = obj({"criterion_id": text(128, 1), "status": enum("covered", "deferred", "gap"),
                "evidence": text(4000, 1)})
COMMON = {"verdict": enum("ready", "fix", "replan", "blocked", "need_context"),
          "summary": text(4000, 1), "risk": RISK, "requested_files": PATHS,
          "requested_searches": array(text(200, 1), 8), "requested_facts": array(text(128, 1), 8),
          "findings": array(obj({"kind": enum("correctness", "architecture", "scope", "testing", "security", "evidence"),
                                  "severity": enum("low", "medium", "high", "critical"),
                                  "description": text(4000, 1)})),
          "acceptance_evidence": array(EVIDENCE)}
ROLE_SCHEMAS = {
    "discovery": obj({**COMMON, "selected_item": text(128)}),
    "architect": obj({**COMMON, "working_set": PATHS, "steps": array(text(2000, 1), 32)}),
    "test_design": obj({**COMMON, "scenarios": array(obj({"criterion_id": text(128, 1), "description": text(2000, 1)}))}),
    "developer": obj({**COMMON, "edits": array(EDIT, 32)}),
    "tester": obj({**COMMON, "edits": array(EDIT, 32), "bindings": array(BINDING, 256)}),
    **{name: obj(COMMON) for name in ("chief_plan", "reviewer", "challenge_review", "architect_accept", "chief_accept")},
}

# Local direct providers can use narrower proposals. The independent tester
# still creates complete files. Do not overload the legacy 'content' string.
SCOPED_SCHEMAS = {
    "architect": obj({**ROLE_SCHEMAS["architect"]["properties"],
                      "anchors": array(obj({"path": text(500, 1), "original": text(8000)}), 64)}),
    "developer": obj({**COMMON, "replacements": array(obj({
        "id": text(16, 16), "content": text(1_000_000), "delete_file": {"type": "boolean"}}), 64)}),
}


def response_schema(payload):
    phase = payload["phase"]
    retrieval = payload.get("retrieval", {})
    if phase == "chief_plan" and "architect_consultation" in retrieval:
        routes = retrieval["architect_consultation"]["routes"]
        return obj(dict(verdict=enum("blocked", *sorted(routes)), summary=text(1200, 1), risk=RISK,
                        requested_files=array(text(500, 1), 3),
                        requested_searches=array(text(1), 0), requested_facts=array(text(1), 0)))
    schemas = SCOPED_SCHEMAS if retrieval.get("edit_protocol") == "regions/v1" else ROLE_SCHEMAS
    fields = dict(schemas[phase]["properties"])
    if retrieval.get("independent_checks"):
        fields["data_boundary"] = enum("internal", "external", "stored")
        if phase == "tester":
            from .project_checks import VARIANTS
            check = retrieval["independent_checks"]
            strict = check.get("quality_control") == "v2"
            choices = dict(VARIANTS)
            if strict and "malformed_variants" in check:
                choices["malformed"] = check["malformed_variants"]
            kinds = tuple(choices)
            if (strict or "supplement" in check) and check.get("required"):
                available = check["required"] + check.get("additional_if_data", [])
                kinds = sorted({entry["kind"] for entry in available})
                choices["revision"] = check.get("revision_variants", VARIANTS["revision"])
            variants = [v for k in kinds for v in choices[k]]
            # A feature missing from the base may fail every variant. Keep
            # the previous request shape for existing and pending v1 turns.
            maximum = max(len(choices[k]) for k in kinds) if strict else 3
            # One helper per required pair, even for a multi-criterion
            # supplement. The total binding contract still caps the suite.
            count = 32
            if check.get("evidence_review"):
                count = max(count, len(check.get("required", [])) + len(check.get("additional_if_data", [])))
            fields["probes"] = array(obj({"criterion_id": text(128, 1),
                "kind": enum(*kinds),
                "helper": text(100, 1), "base_failures": array(enum(*variants), maximum)}), min(count, 256))
            if check.get("cases"):
                ids = [row["id"] for row in check["cases"]]
                fields["coverage_links"] = array(obj(dict(id=enum(*ids), test=text(500, 1))), len(ids))
            if "test_correction" in retrieval:
                # The controller owns the single draft path and appends the generated probes.
                del fields["edits"]
                fields["corrections"] = array(obj({"original": text(4000, 1),
                                                    "replacement": text(8000)}), 16)
        elif phase not in {"architect", "test_design"}:
            check = retrieval["independent_checks"]
            count = len(check.get("observed", [])) if check.get("evidence_review") else 0
            fields["checked_probes"] = array(text(500, 1), min(256, max(128, count)))
            guards = check.get("guard_checks", [])
            pending = [row["id"] for row in guards if row["status"] != "detected"]
            if pending:
                statuses = ["gap", "covered"]
                if any(row.get("repair_module") and row["id"] in pending for row in guards):
                    statuses.append("equivalent")
                fields["guard_assessments"] = array(obj({"id": enum(*pending), "status": enum(*statuses),
                    "test_id": text(500), "reason": text(500, 1)}), len(pending))
    final = ((phase in {"test_design", "tester"} and retrieval.get("final_test_turn"))
             or (phase == "architect" and retrieval.get("final_architect_turn")))
    if final or (retrieval.get("delivery_economy") == "v1" and retrieval.get("context_followups_remaining") == 0):
        # A final review must still be able to require a repair or replan.
        fields["verdict"] = enum("ready", "blocked") if final else enum("ready", "fix", "replan", "blocked")
        for key in ("requested_files", "requested_searches", "requested_facts"):
            # A blocked correction can refer specific missing evidence for one
            # controller decision. This never reopens ordinary retrieval.
            allow = phase == "developer" and key == "requested_files" and retrieval.get("can_request_evidence")
            fields[key] = dict(fields[key], maxItems=3 if allow else 0)
    return obj(fields)


PROVIDER_RESPONSE_SCHEMA = obj({
    "schema": {"type": "string", "const": "command-reasoning/v2"},
    "result": {"type": "object"},
    "usage": {"type": "object", "properties": {
        name: integer(0, 10**12) for name in ("input_tokens", "output_tokens", "cached_input_tokens")},
        "additionalProperties": False},
    "provider": obj({"id": text(200, 1), "model": text(200, 1), "request_id": text(500)})})


def normalize_role_output(value):
    # v1 command providers remain compatible; absence cannot grant a fact or
    # search. New structured providers receive the complete advertised schema.
    if isinstance(value, dict):
        value = {"requested_searches": [], "requested_facts": [], **value}
    return value
# Predicates and machine conditions are additionally validated by the portable core.
POLICY_SCHEMA = obj({
    "schema": {"type": "integer", "const": 1}, "profile": {"type": "string", "const": PROFILE},
    "product": text(4000, 1), "base_branch": text(128, 1),
    "allowed_paths": PATHS, "test_paths": PATHS, "protected_paths": PATHS, "critical_paths": PATHS,
    "risk_ceiling": RISK, "auto_merge_ceiling": enum("none", "low", "medium", "high"),
    "challenge": {"type": "boolean"},
    "limits": obj({"model_calls": integer(1, 256), "repairs": integer(0, 16),
                   "context_rounds": integer(1, 16), "context_files": integer(1, 128),
                   "context_bytes": integer(1000, 1_000_000), "edit_bytes": integer(1, 2_000_000)}),
    "reasoning": obj({"kind": enum("codex", "command"), "argv": ARGV, "model": text(200),
                       "codex_home": text(4000), "timeout": integer(1, 3600)}),
    "execution": obj({"kind": enum("podman", "trusted-local"), "image": text(1000),
                       "commands": array(ARGV, 32, 1), "junit": PATHS,
                       "min_tests": integer(1, 1_000_000), "timeout": integer(1, 7200),
                       "memory_mb": integer(128, 65536), "cpus": integer(1, 64),
                       "cases": array(obj({"id": text(128, 1), "argv": ARGV,
                           "predicates": array({"type": "object"}, 256, 1)}), 64)}),
    "publication": obj({"kind": enum("local", "github"), "repository": text(200),
                         "token_env": text(128), "required_checks": array(obj({"name": text(200, 1), "app_id": integer(1, 2**31)}), 32)}),
})
POLICY_SCHEMA["properties"]["adaptive_agent_graph"] = {"type": "boolean"}
POLICY_SCHEMA["properties"]["path_syntax"] = enum(LEGACY, SEGMENTS)
TOKEN_SCHEMA = obj({
    "total": integer(0, 10**12),
    "limits": {"type": "object", "properties": {role: integer(0, 10**12) for role in ROLE_SCHEMAS},
               "additionalProperties": False},
    "overhead": integer(0, 10**12),
    "output_reserve": integer(1, 10**12),
})
POLICY_SCHEMA["properties"]["limits"]["properties"]["tokens"] = TOKEN_SCHEMA
POLICY_SCHEMA["properties"]["context_mode"] = enum("indexed")
# Project CLI options are bound to the reviewed policy. An indexed advanced
# run need not adopt project-specific test rules or prompt layout.
PROJECT_WORKFLOW = obj({"review_code": {"type": "boolean"}})
PROJECT_WORKFLOW["properties"]["draft_digest"] = text(64, 64)
PROJECT_WORKFLOW["properties"]["independent_checks"] = enum("unittest/v1")
PROJECT_WORKFLOW["properties"]["architect_consultation"] = enum("v1")
PROJECT_WORKFLOW["properties"]["quality_control"] = enum("v2")
PROJECT_WORKFLOW["properties"]["delivery_economy"] = enum("v1")
PROJECT_WORKFLOW["properties"]["evidence_review"] = enum("v1")
PROJECT_WORKFLOW["properties"]["autonomous_repair"] = enum("v1")
PROJECT_WORKFLOW["properties"]["coordinated_review"] = enum("v1")
PROJECT_WORKFLOW["properties"]["production_checks"] = text(64, 64)
POLICY_SCHEMA["properties"]["project_workflow"] = PROJECT_WORKFLOW
CREDENTIAL_SCHEMA = {"type": "object", "properties": {
    "kind": enum("env", "command"), "name": text(128, 1), "argv": ARGV,
    "reference": text(1000, 1), "timeout": integer(1, 60)},
    "required": ["kind"], "additionalProperties": False}
# Optional additions preserve existing v1 policies. Cross-field constraints are
# enforced by validate_configuration and again at credential resolution.
POLICY_SCHEMA["properties"]["reasoning"]["properties"].update({
    "protocol": integer(1, 2),
    "check_argv": ARGV,
    "credentials": {"type": "object", "maxProperties": 16, "additionalProperties": CREDENTIAL_SCHEMA}})
from agent_worker.protocol import PROFILE_SCHEMA
POLICY_SCHEMA["properties"]["reasoning"]["properties"]["worker"] = PROFILE_SCHEMA
POLICY_SCHEMA["properties"]["publication"]["properties"]["credential"] = CREDENTIAL_SCHEMA
CRITERION = obj({"id": text(128, 1), "text": text(4000, 1),
                 "kind": enum("behavior", "compatibility", "documentation", "ci", "delivery"),
                 "paths": PATHS, "targets": array(enum("candidate", "integration"), 2)})
GOAL_SCHEMA = obj({"schema": {"type": "integer", "const": 1}, "id": text(128, 1),
                   "objective": text(4000, 1), "risk_ceiling": RISK,
                   "auto_merge_ceiling": enum("none", "low", "medium", "high"),
                   "items": array(obj({"id": text(128, 1), "dependencies": DEPENDENCY_IDS,
                                       "ready": {"type": "boolean"}, "risk": RISK,
                                       "description": text(8000, 1), "context": PATHS,
                                       "acceptance": array(CRITERION, 128, 1)}), 256, 1),
                   "machine_conditions": array({"type": "object"}, 256)})


def supplement_slots(policy):
    """Reserve literal paths up front. A path never increases the repair allowance."""
    factor = 2 if policy.get("project_workflow", {}).get("evidence_review") else 1
    return max(1, min(4, factor * policy["limits"]["repairs"]))


def validate_configuration(policy, goal):
    validate_instance(policy, POLICY_SCHEMA)
    validate_instance(goal, GOAL_SCHEMA)
    if "tokens" in policy["limits"]:
        # JSON Schema also admits integral floats. Durable ledger counters
        # require the same exact integer representation as provider usage.
        tokens = policy["limits"]["tokens"]
        counts = (tokens["total"], tokens["overhead"], tokens["output_reserve"], *tokens["limits"].values())
        if any(type(n) is not int for n in counts):
            raise Closed("Token limits must use integer counters")
    validate_patterns(policy)
    workflow = policy.get("project_workflow", {})
    quality = workflow.get("quality_control") == "v2"
    if "production_checks" in workflow and (workflow.get("autonomous_repair") != "v1"
            or policy["publication"]["kind"] != "local"
            or any(c not in "0123456789abcdef" for c in workflow["production_checks"])):
        raise Closed("Production checks require a pinned local autonomous project.")
    if "coordinated_review" in workflow and workflow.get("autonomous_repair") != "v1":
        raise Closed("Coordinated review requires autonomous repair.")
    if "autonomous_repair" in workflow and workflow.get("evidence_review") != "v1":
        raise Closed("Autonomous repair requires evidence review.")
    if "evidence_review" in workflow and (workflow.get("delivery_economy") != "v1"
            or policy["reasoning"]["kind"] != "codex" or policy["reasoning"].get("worker") is not None
            or policy["execution"]["kind"] != "podman"):
        raise Closed("Evidence review requires direct Codex, Podman and delivery economy.")
    if "delivery_economy" in workflow and not quality:
        raise Closed("Delivery economy requires quality control v2.")
    if quality and workflow.get("architect_consultation") != "v1":
        raise Closed("Quality control requires bounded chief consultation.")
    if workflow.get("architect_consultation") and not workflow.get("independent_checks"):
        raise Closed("Chief consultation requires independent project checks.")
    if workflow.get("independent_checks"):
        from .project_context import is_project
        from .project_edits import scoped_provider
        tests = policy["test_paths"]
        maximum = 1 + supplement_slots(policy) if quality else 2
        if (not is_project({"policy": policy, "goal": goal}) or not scoped_provider(policy)
                or not 2 <= len(tests) <= maximum or len(set(tests)) != len(tests)
                or (quality and len({Path(p).stem for p in tests}) != len(tests))
                or any(not Path(p).stem.isidentifier() or not p.endswith(".py") for p in tests)):
            if quality:
                raise Closed(f"Independent checks need 2 to {maximum} distinct local test modules.")
            raise Closed("Independent unittest checks need two distinct local project test paths.")
    from .credentials import validate_provider_credentials, validate_reference
    validate_provider_credentials(policy["reasoning"])
    if "worker" in policy["reasoning"]:
        from agent_worker.protocol import WorkerError, validate_profile
        if policy["reasoning"]["kind"] != "codex":
            raise Closed("Brokered app-server worker requires official Codex reasoning")
        try:
            validate_profile(policy["reasoning"]["worker"])
        except WorkerError as exc:
            raise Closed(str(exc)) from exc
    if policy["reasoning"]["kind"] != "command" and policy["reasoning"].get("protocol", 1) != 1:
        raise Closed("Versioned command protocol is only available for command reasoning")
    if policy["reasoning"]["kind"] != "command" and "check_argv" in policy["reasoning"]:
        raise Closed("Custom readiness handshake is only available for command reasoning")
    if "credential" in policy["publication"]:
        validate_reference(policy["publication"]["credential"])
        if policy["publication"]["kind"] != "github" or policy["publication"]["token_env"]:
            raise Closed("Use one GitHub credential source; set token_env to empty for a reference")
    if not Path(policy["product"]).is_absolute():
        raise Closed("Product checkout must be an absolute path")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", policy["base_branch"]):
        raise Closed("Invalid base branch")
    if risk_rank(goal["risk_ceiling"]) > risk_rank(policy["risk_ceiling"]):
        raise Closed("Goal exceeds operator risk authority")
    rank = lambda value: -1 if value == "none" else risk_rank(value)
    if rank(goal["auto_merge_ceiling"]) > rank(policy["auto_merge_ceiling"]):
        raise Closed("Goal exceeds operator merge authority")
    if not policy["allowed_paths"] or not policy["test_paths"] or not policy["execution"]["junit"]:
        raise Closed("Explicit source, test and JUnit envelopes required")
    if policy["execution"]["kind"] == "podman" and not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", policy["execution"]["image"]):
        raise Closed("Podman requires a locally available image pinned by digest")
    if policy["publication"]["kind"] == "github":
        pub = policy["publication"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", pub["repository"]) or not pub["required_checks"]:
            raise Closed("GitHub requires a repository identity and trusted named checks")
        if policy["execution"]["kind"] != "podman":
            raise Closed("GitHub publication requires isolated Podman execution")
        if "credential" not in pub and not re.fullmatch(r"[A-Z_][A-Z0-9_]*", pub["token_env"]):
            raise Closed("Invalid token environment variable")
    if policy["reasoning"]["kind"] == "codex" and not Path(policy["reasoning"]["codex_home"]).is_absolute():
        raise Closed("Codex requires an explicit absolute authenticated home")
    ids = [item["id"] for item in goal["items"]]
    goal_projection(ids, [], goal["items"])
    for item in goal["items"]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", item["id"]):
            raise Closed("Operational item IDs must be safe branch path components")
        if risk_rank(item["risk"]) > risk_rank(goal["risk_ceiling"]):
            raise Closed("Item exceeds goal risk authority")
        criteria(item)
        if policy["publication"]["kind"] == "local" and any(row["kind"] == "ci" for row in item["acceptance"]):
            raise Closed("CI obligations require a configured GitHub provider")
    cases = policy["execution"]["cases"]
    if len({case["id"] for case in cases}) != len(cases):
        raise Closed("CLI case identities must be unique")
    for case in cases:
        validate_predicates(case["predicates"])
    validate_goal_conditions(goal["machine_conditions"], ids, [case["id"] for case in cases])
    for condition in goal["machine_conditions"]:
        if condition["kind"] == "criterion":
            item = next(item for item in goal["items"] if item["id"] == condition["item"])
            if condition["criterion"] not in {row["id"] for row in item["acceptance"]}:
                raise Closed("Unknown goal acceptance criterion")


def criteria(item):
    return acceptance_contract([{"id": row["id"], "text": row["text"]} for row in item["acceptance"]],
                               [{"criterion_id": row["id"], "kind": row["kind"],
                                 "paths": row["paths"], "targets": row["targets"]} for row in item["acceptance"]])
