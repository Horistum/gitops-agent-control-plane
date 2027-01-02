"""Real data-only reasoning transports. Fixture producers live only in tests."""
from __future__ import annotations

from pathlib import Path
import json
import shutil
import tempfile
from control_plane_core.schema import SchemaValidationError, validate_instance
from .contracts import PROVIDER_RESPONSE_SCHEMA, normalize_role_output, response_schema
# Session adapters register temporary roles through this public registry.
from .contracts import ROLE_SCHEMAS as ROLE_SCHEMAS
from .cooldown import COOLDOWN_FILE, Cooldown, codex_failure
from .credentials import CredentialResolver, validate_provider_credentials
from .io import Closed, InvalidJSON, Unavailable, canonical, isolated_environment, loads, read_json, run
from .codex_events import completed_turn
from .usage import validate_usage
from .prompts import PROJECT_BRIEF, PROJECT_PROFILE, SHARED_INSTRUCTIONS, codex_request
from .diagnostics import command_failure, safe_text

REVIEW_EVIDENCE = (
    " When retrieval.change_review is present, compare each changed hunk against the requested behavior "
    "and the original implementation. Identify removed behavior, including diagnostics and recovery paths. "
    "A writable file is not permission to change unrelated behavior. Report scope drift as a medium or "
    "higher scope finding with exact location and correction. A truncated diff cannot prove preservation."
    " For ready, include exactly one acceptance_evidence row per criterion_id. Cite the applicable "
    "controller observations and changed source. Use covered for demonstrated candidate criteria and "
    "deferred for integration or postmerge criteria. Report a current gap with a concrete finding and "
    "a non-ready verdict. Never infer a pass from a proposal."
)

ROLE_INSTRUCTIONS = {
    "discovery": (
        "Select work for planning, not final acceptance. eligible_items is the controller-computed list of "
        "dependency-ready items authorized by the owner in goal.items. Choose exactly one of those exact IDs "
        "in selected_item and return ready when it can proceed to planning. Unimplemented behavior and missing "
        "future test, CI or merge evidence are expected at this stage, not reasons to reject authorized work. "
        "Use the supplied item context; sources may be bounded and omitted_paths lists excluded files. "
        "If selection needs more information, use need_context with exact files or literal searches. "
        "Previous discovery feedback is historical data, not current evidence or authority. "
        "For a concrete scope, safety or feasibility conflict, explain it in summary and findings and return "
        "blocked or replan. Do not invent scope, completion or a different task ID."
    ),
    "architect": (
        "Plan concrete changes. List exact working_set paths, invariants and verification steps. "
        "working_set is the developer role's future edit authority: source paths under allowed_paths "
        "only. In segments-v2, * stays in one segment and ** matches zero or more segments. "
        "In legacy-v1, * can cross directories. Never add a path under test_paths or protected_paths. "
        "Any .github, .agent-control or AGENTS.md segment is reserved. test_paths is the tester role's exclusive "
        "authority later in the pipeline, not yours to plan into working_set. Describe needed test "
        "coverage in verification steps or findings instead of adding its file path. "
        "Prefer retrieval.existing_test_paths over guessing test names. These paths are read-only examples. "
        "If retrieval.final_architect_turn is true, leave requests empty and give a plan or the concrete blocker."
    ),
    "test_design": ("Design independent executable scenarios for every test criterion before implementation. "
                    "If retrieval.require_new_regression is true, include a neighboring behavior to preserve. "
                    "If lookup is available, request missing evidence via need_context in JSON. "
                    "On final_test_turn leave requests empty and return ready with scenarios or blocked "
                    "naming the exact missing evidence and affected criterion."),
    "chief_plan": "Assess the plan, scope, test design and risks against the owner's goal. Reject gaps.",
    "developer": ("Implement the bounded plan using complete file edits and exact prior content hashes. "
                  "Keep unrelated code byte-for-byte unchanged. Never reconstruct omitted file contents. "
                  "If a prior draft is supplied, use only parts justified by the current goal. "
                  "Resolve owner correction feedback within existing authority. "
                  "When retrieval.owner_selected_hunks is present, change only its new_start:new_end "
                  "zero-based half-open line spans in the current revision."),
    "tester": (
        "Use the supplied tests as examples of fixtures and public entry points. Derive independent "
        "assertions from the owner criteria. If retrieval.final_test_turn is true, all requests must "
        "be empty. Return ready with the complete proposal or blocked with the exact missing path, "
        "symbol or contract, the affected criterion and why a safe test is impossible. "
        "Propose independent executable tests for the controller to run next. Return ready with complete "
        "new files under authority.test_paths and bindings when the proposal is ready to execute. "
        "Never edit production or existing tests. For direct JSON edits use expected_sha256='' and delete=false "
        "for new files. Derive each test_id from the proposed test and runner's JUnit classname:name convention. "
        "Supply bindings now, before execution. They declare expected test identities and do not certify a result. "
        "The controller checks them against actual execution on base and candidate "
        "after apply_tester. Pending execution is expected. Do not request it as context, flag it as a finding, "
        "or claim coverage. Leave acceptance_evidence empty. "
        "Bind each behavior criterion to at least one new_behavior test. Bind every intended assertion failure "
        "on base as new_behavior. Those tests must pass on candidate. A regression must pass on both. "
        "Use only regression for compatibility and no bindings for other criterion kinds. "
        "When retrieval.require_new_regression is true, add a separate test of existing behavior most "
        "at risk from the changed hunks, bound as regression even if the only criterion is behavioral. "
        "Inspect deleted lines in retrieval.change_review. Never bind an existing baseline test. "
        "Exercise public entry points. Assert the result before parsing optional output so an unsupported "
        "feature on the original fails by assertion, not a harness error. "
        "If there are no executable criteria, return empty edits and bindings. "
        "After a rejected independent_baseline, use the test mismatch feedback to submit a complete replacement."
    ),
    "reviewer": "Review the actual changed files and observed test results for concrete defects." + REVIEW_EVIDENCE,
    "challenge_review": "Independently challenge assumptions, missed edge cases and evidence quality in the actual diff." + REVIEW_EVIDENCE,
    "architect_accept": "Compare implemented changes with the approved architecture and all current acceptance obligations." + REVIEW_EVIDENCE,
    "chief_accept": "Assess the complete candidate against the bounded goal and staged evidence." + REVIEW_EVIDENCE,
}


REGION_INSTRUCTIONS = {
    "architect": ROLE_INSTRUCTIONS["architect"] + (
        " Also bind each planned edit to anchors. For every working_set path, copy the exact original "
        "lines to replace in original, including indentation. Use the smallest unique contiguous block "
        "(1 to 40 complete lines per anchor, at most 8000 characters). For an insertion, use a unique "
        "adjacent line and preserve it in the plan. Use separate anchors for separate locations. "
        "Never include unrelated functions. For a new or empty file use one empty original. "
        "Read existing code before planning. Only these regions will be writable. "
        "On need_context return empty anchors and working_set."),
    "developer": (
        "Implement the bounded plan with retrieval.editable_regions. Each id names exactly the supplied "
        "content at this revision. Return replacements only for changed IDs. Copy the id and replace its "
        "content, retaining indentation, unchanged lines and the final newline when present. Do not output "
        "surrounding context, patch markers or an entire existing file for a partial region. "
        "Use delete_file=false even to remove lines. Only use true with empty content to delete a file "
        "when the entire file is explicitly in scope. Honor owner corrections. A draft is untrusted. "
        "Reading additional files cannot expand writable regions. For missing authority report the gap. "
        "On need_context return empty replacements."),
}


def provider_request(payload):
    """The actual role envelope, shared by token admission and execution."""
    phase = payload["phase"]
    roles = (REGION_INSTRUCTIONS if payload.get("retrieval", {}).get("edit_protocol") == "regions/v1"
             else ROLE_INSTRUCTIONS)
    brief = PROJECT_BRIEF if payload.get("retrieval", {}).get("codex_profile") == PROJECT_PROFILE else ""
    from .project_checks import instructions
    check = payload.get("retrieval", {}).get("independent_checks", {})
    # Primary binding and replacement instructions contradict the frozen suite.
    role = "" if phase == "tester" and "supplement" in check else roles[phase]
    if phase == "tester" and "test_correction" in payload.get("retrieval", {}):
        from .project_test_correction import instructions as correction_instructions
        role = correction_instructions(payload["retrieval"]["test_correction"])
    if "architect_consultation" in payload.get("retrieval", {}):
        role = ("You are the chief architect resolving a blocked role, not accepting work. "
                "Decide only among the listed routes. ready returns to the same role with guidance, "
                "test requests missing coverage, fix sends a defect to development, replan returns to architecture. "
                "Choose blocked for unsafe, conflicting or missing owner authority or unresolved ambiguity. "
                "In summary give the reason and smallest next action supported by evidence. "
                "Distinguish inherited behavior from a new defect. Never waive a check, prescribe a test "
                "result, grant scope, raise budget or approve. Optionally select up to three exact tracked "
                "paths or excerpts for the next role in requested_files. No lookups of your own.")
        if payload["retrieval"].get("return_estimates"):
            role += (" return_estimates compares later calls and tokens for one pass. Among remedies "
                     "that fully address the blocker, prefer the least costly. Estimates cannot waive evidence.")
    elif payload.get("retrieval", {}).get("can_consult"):
        role += (" If genuinely blocked, describe the exact obstacle, evidence and decision needed in "
                 "the blocked summary for the chief architect. Use normal retrieval for simple reads.")
        if phase in {"architect", "developer"} and payload["retrieval"].get("delivery_economy") == "v1":
            role += (" Name missing files and line ranges in the summary. Missing context alone is a "
                     "retrieval obstacle. Base finding severities on actual defects and risks.")
    if (phase == "developer" and payload.get("retrieval", {}).get("can_request_evidence")
            and payload["retrieval"].get("context_followups_remaining") == 0):
        role += (" If missing declarations alone block this correction, return blocked and list up to "
                 "three exact sibling file.py#L1-L40 excerpts in requested_files, one per file, for a "
                 "separate evidence decision. For conflicts, missing authority or any other verdict "
                 "leave requested_files empty. Citations in summary never request another read.")
    if payload.get("retrieval", {}).get("symbol_locations"):
        role += (" symbol_locations lists possible declarations [name,first,last] at this revision. "
                 "Use as navigation only. Batch essential missing declarations in one lookup.")
        if phase == "architect":
            role += (" Bind exact edit anchors. Leave detailed implementation and test fixture choices "
                     "to downstream roles. Avoid exploratory reads once the interfaces are clear.")
    handoff = payload.get("retrieval", {}).get("quality_handoff", {})
    if "repair_delta" in handoff:
        role += (" Use repair_delta [first line, added count, removed count] to check the correction and "
                 "its callers for regressions. Independently check the full change against all criteria.")
    if handoff and "architect_consultation" in payload["retrieval"]:
        role += (" For a repeated defect explain which assumption failed and how to verify the correction. "
                 "Prior passing checks do not resolve a new finding. Use the narrowest sufficient route.")
    from .project_efficiency import prompt_view
    if brief and payload.get("retrieval", {}).get("final_correction"):
        role += (" Your previous response was discarded for a tool attempt. This is the only correction. "
                 "Use supplied data only. Return JSON directly without tool calls or further lookups.")
    return {"instructions": brief + SHARED_INSTRUCTIONS + "\n" + role + instructions(payload),
            "input": prompt_view(payload), "output_schema": response_schema(payload)}


class Reasoning:
    def __init__(self, configuration, *, credentials=None):
        self.config = configuration
        self.cooldown = None
        self.credentials = credentials or CredentialResolver()
        self._prepared_environment = None
        self.worker = None

    def bind_controller(self, engine):
        if self.config.get("worker") is not None:
            from .worker import ReferenceWorker
            self.worker = ReferenceWorker(self, engine)
        elif self.config["kind"] == "codex" and not engine.external_budget:
            self.cooldown = Cooldown(engine.root / COOLDOWN_FILE, clock=lambda: engine.clock())

    def recover_completed(self, payload):
        if self.worker is None:
            return None
        from agent_worker import WorkerError
        phase = payload["phase"]
        try:
            schema = response_schema(payload)
            value = self.worker.execute(payload, schema, ROLE_INSTRUCTIONS[phase], recover_only=True)
            if value is not None:
                value["result"] = normalize_role_output(value["result"])
                validate_instance(value["result"], schema)
            return value
        except WorkerError as exc:
            raise Closed(str(exc)) from exc

    def prepare(self):
        """Local/broker preparation only; no model dispatch or persisted secrets."""
        self._prepared_environment = None
        if self.cooldown is not None:
            self.cooldown.check()
        if not shutil.which(self.config["argv"][0]):
            raise Unavailable("Reasoning executable is unavailable before dispatch", code="REASONING_EXECUTABLE_UNAVAILABLE",
                              details={"executable": self.config["argv"][0]})
        if self.config.get("worker") is not None:
            if self.worker is None:
                raise Closed("Worker reasoning is not bound to a controller")
            from agent_worker import WorkerError
            try:
                self.worker.transport.preflight()
            except WorkerError as exc:
                raise Closed(str(exc)) from exc
        if self.config["kind"] == "command":
            try:
                self._prepared_environment = self.credentials.provider_environment(self.config)
            except (Closed, Unavailable, OSError) as exc:
                raise Unavailable("Reasoning credentials unavailable before dispatch", code="CREDENTIALS_UNAVAILABLE",
                                  details={"cause": safe_text(exc), "environment_targets": sorted(self.config.get("credentials", {}))}) from None

    def discard_preparation(self):
        self._prepared_environment = None

    def preflight(self, *, readiness=False):
        validate_provider_credentials(self.config)
        if not shutil.which(self.config["argv"][0]):
            raise Closed("Reasoning executable is unavailable", code="REASONING_EXECUTABLE_UNAVAILABLE",
                         details={"executable": self.config["argv"][0]})
        if self.config["kind"] != "codex":
            report = {"kind": "command", "protocol": self.config.get("protocol", 1),
                    "authentication": "not-checked", "model_called": False,
                    "credential_targets": sorted(self.config.get("credentials", {})),
                    "checks": {"executable": "passed", "credentials": "not_checked", "adapter": "not_checked"}}
            if readiness:
                with tempfile.TemporaryDirectory(prefix="agent-preflight-") as directory:
                    env = isolated_environment(directory)
                    env.update(self.credentials.provider_environment(self.config))
                    report["checks"]["credentials"] = "passed"
                    if self.config.get("check_argv"):
                        result = run(self.config["check_argv"], cwd=directory, env=env,
                            data=canonical({"schema": "command-reasoning/check/v1", "model": self.config["model"]}),
                            timeout=min(60, self.config["timeout"]), limit=32_000, check=False)
                        if result.returncode:
                            raise Closed("Provider adapter readiness check failed")
                        value = loads(result.stdout)
                        if value != {"schema": "command-reasoning/check/v1", "ready": True,
                                    "protocol": self.config.get("protocol", 1), "model_called": False}:
                            raise Closed("Invalid provider readiness handshake")
                        report["checks"]["adapter"] = "passed"
            return report
        if self.config.get("worker") is not None:
            from agent_worker import AppServerWorker, WorkerError
            from .worker import authority_identity
            try:
                return AppServerWorker(self.config["worker"], self.config["codex_home"],
                    Path(self.config["codex_home"]) / "worker-preflight", argv=self.config["argv"],
                    adapter_identity=authority_identity()).preflight(model=self.config["model"])
            except WorkerError as exc:
                raise Closed(str(exc)) from exc
        help_text = run(self.config["argv"] + ["exec", "--help"], limit=200_000).stdout.decode()
        for flag in ("--ignore-user-config", "--ignore-rules", "--output-schema", "--ephemeral"):
            if flag not in help_text:
                raise Closed("Installed Codex lacks required capability: " + flag)
        report = {"kind": "codex", "capabilities": "verified", "model_called": False,
                  "authentication": "not-checked", "checks": {"adapter": "passed", "credentials": "not_checked"}}
        if readiness:
            with tempfile.TemporaryDirectory(prefix="agent-login-check-") as directory:
                env = isolated_environment(directory); env["CODEX_HOME"] = self.config["codex_home"]
                result = run(self.config["argv"] + ["login", "status"], env=env, cwd=directory, check=False, limit=32_000)
                if result.returncode:
                    raise Closed("Codex login readiness check failed")
                report["checks"]["credentials"] = "passed"
                report["authentication"] = "login-status-verified"
        return report

    def execute(self, payload):
        try:
            return self._execute(payload)
        except (InvalidJSON, SchemaValidationError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return {"protocol_error": "Provider response violates the JSON contract", "protocol_detail": safe_text(exc)}
        finally:
            self.discard_preparation()

    def _execute(self, payload):
        phase = payload["phase"]
        request = provider_request(payload)
        schema = request["output_schema"]
        if self.config.get("worker") is not None:
            if self.worker is None:
                raise Closed("Worker reasoning is not bound to a controller")
            from agent_worker import WorkerError
            try:
                value = self.worker.execute(payload, schema, ROLE_INSTRUCTIONS[phase])
                value["result"] = normalize_role_output(value["result"])
                validate_instance(value["result"], schema)
                return value
            except WorkerError as exc:
                raise Unavailable(str(exc)) from exc
        with tempfile.TemporaryDirectory(prefix="agent-reasoning-") as directory:
            root = Path(directory)
            environment = isolated_environment(root)
            provider = {}
            if self.config["kind"] == "command":
                environment.update(self._prepared_environment if self._prepared_environment is not None
                                   else self.credentials.provider_environment(self.config))
                if self.config.get("protocol", 1) == 2:
                    request.update(schema="command-reasoning/v2", model=self.config["model"],
                        effect_id=payload.get("effect_id"), response_schema={**PROVIDER_RESPONSE_SCHEMA,
                            "properties": {**PROVIDER_RESPONSE_SCHEMA["properties"], "result": schema}})
                result = run(self.config["argv"], cwd=root, env=environment, data=canonical(request),
                             timeout=self.config["timeout"], check=False)
                if result.returncode:
                    secrets = [environment[name] for name in self.config.get("credentials", {}) if name in environment]
                    raise command_failure(result, executable=self.config["argv"][0], secrets=secrets)
                value = loads(result.stdout)
                usage = {}
                if self.config.get("protocol", 1) == 2:
                    validate_instance(value, PROVIDER_RESPONSE_SCHEMA)
                    try:
                        usage = validate_usage(value["usage"])
                    except Closed:
                        return {"protocol_error": "Provider usage violates the token contract"}
                    provider, value = value["provider"], value["result"]
            else:
                environment["CODEX_HOME"] = self.config["codex_home"]
                schema_path, output_path = root / "schema.json", root / "result.json"
                schema_path.write_bytes(canonical(schema))
                argv = self.config["argv"] + ["exec", "--ignore-user-config", "--ignore-rules",
                    "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only", "--json",
                    "--output-schema", str(schema_path), "--output-last-message", str(output_path),
                    "-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"',
                    "-c", 'approval_policy="never"', "-c", "project_doc_max_bytes=0",
                    "-c", "features.shell_tool=false", "-c", "features.view_image=false",
                    "-c", "features.image_generation=false", "-c", "features.goals=false",
                    "-c", "features.sleep_tool=false",
                    "-c", "features.unified_exec=false", "-c", "features.multi_agent=false",
                    "-c", 'web_search="disabled"', "-c", "hide_agent_reasoning=true"]
                project_role = payload.get("retrieval", {}).get("codex_profile") == PROJECT_PROFILE
                if project_role:
                    # Keep extra tool surfaces disabled even when a CLI release
                    # changes its defaults. The event check remains mandatory.
                    from agent_worker.capabilities import DISABLED_FEATURES
                    argv += ["-c", "mcp_servers={}", "-c", "features.code_mode.enabled=false"]
                    for feature in DISABLED_FEATURES:
                        setting = f"features.{feature}=false"
                        if setting not in argv:
                            argv += ["-c", setting]
                    # Only controller constants go in the privileged instructions.
                    # Neither project data nor an owner path can supply this file.
                    instructions = root / "role.txt"
                    instructions.write_bytes(request["instructions"].encode())
                    argv += ["-c", "model_instructions_file=" + json.dumps(str(instructions), ensure_ascii=False)]
                    data = canonical({"input": payload})
                else:
                    data = codex_request(request)
                if self.config["model"]:
                    argv += ["--model", self.config["model"]]
                result = run(argv + ["-"], cwd=root, env=environment, data=data,
                             timeout=self.config["timeout"], check=False)
                if result.returncode:
                    raise self._codex_failure(result)
                def pinned():
                    # Only inspect the CLI on a possible aborted lookup. Failure
                    # to confirm the build must preserve the settled rejection.
                    try:
                        version = run(self.config["argv"] + ["--version"], cwd=root, env=environment,
                                      timeout=5, limit=1024, check=False)
                    except (Closed, Unavailable, OSError):
                        return False
                    return version.returncode == 0 and version.stdout.strip() == b"codex-cli 0.180.0"

                usage, provider, rejection = completed_turn(result, self._codex_failure,
                                                             project=project_role, pinned=pinned)
                if rejection is not None:
                    return rejection
                try:
                    value = read_json(output_path)
                except (InvalidJSON, ValueError, RecursionError, FileNotFoundError):
                    return {"protocol_error": "Codex completed without a valid JSON proposal",
                            "usage": usage, "provider": provider}
        value = normalize_role_output(value)
        try:
            validate_instance(value, schema)
        except SchemaValidationError as exc:
            return {"protocol_error": "Provider result violates the role contract",
                    "protocol_detail": safe_text(exc), "usage": usage, "provider": provider}
        if self.cooldown is not None:
            self.cooldown.success()
        return {"result": value, "usage": usage, "provider": provider}

    def _codex_failure(self, result):
        # Error events often carry the only useful hint. Neither raw stream
        # belongs in durable diagnostics, even for an unknown failure.
        hint = codex_failure(result.stdout, result.stderr)
        if "retry_after" in hint:
            hint["retry_hint_seconds"] = hint["retry_after"]
        delay = self.cooldown.failed(hint) if self.cooldown is not None else hint.get("retry_after", 0)
        if self.cooldown is not None and delay:
            timer = self.cooldown.active()
            if timer:
                hint.update(retry_after=timer["retry_after"], retry_at=timer["retry_at"])
        return Unavailable(f"Codex failed (exit {result.returncode}, {hint['category']})",
                           code="PROVIDER_COMMAND_FAILED", retry_after=delay,
                           details=dict(hint, exit_code=result.returncode))
