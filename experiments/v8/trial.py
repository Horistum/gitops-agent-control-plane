"""Prepare the immutable V5 baseline, policy and verified local delivery."""
from pathlib import Path
import re
import secrets
import shutil
import subprocess as sp

from agent_runtime.cooldown import Cooldown
from agent_runtime.token_budget import TokenBudget
from .checks import CLI_PROBE, RUNNER
from .common import (BASE, BASE_COUNT, BRANCH, DELIVERY_LIMIT, FIRST_PARENT, IMAGE, LOGIN,
                     OBJECTIVE, PARENT, PREVIOUS, PROTECTED, TEST_PREFIX, TEST_SCOPE,
                     check_test_scope, command, digest, fresh_copy, git, read,
                     require, save, test_prefix, verify_copy)
from .investigation import verify_record

DELIVERY = f"""Independently verify each approved item against current source. Treat
claims as hypotheses. Request exact full files before editing. Batch retrieval.
Only local sources and literal searches are available. No tools or network.
Architect must specify a precise production working_set. Test design must challenge
assumptions. Tester must read updated implementation, add importable stdlib unittest
files only under {TEST_PREFIX}N_*.py (N = task number), with unique class names.
Use Python 3.12 -B -S. No external packages, Git or credentials. Include generated
cases, exercise public behavior and avoid special-casing. Bind every intended base
assertion failure and include fresh passing compatibility tests. Avoid import errors.
Retain existing changed paths during repairs. No deletions. Review actual evidence."""


def configuration(product, codex, image, limit):
    case = {"id": "role-audit", "argv": ["python3", "-B", "-S", "-c", CLI_PROBE],
            "predicates": [{"id": "exit", "op": "exit_code", "expected": 0},
                           {"id": "ok", "op": "stdout_equals", "expected": "ROLE_AUDIT_OK\n"}]}
    policy = {
        "schema": 1, "profile": "operational-git/v1", "product": str(product),
        "base_branch": "codex-trial", "path_syntax": "segments-v2",
        "allowed_paths": ["agent_runtime/*.py"], "test_paths": [TEST_SCOPE],
        "protected_paths": PROTECTED, "critical_paths": [],
        "risk_ceiling": "medium", "auto_merge_ceiling": "none",
        "adaptive_agent_graph": True, "challenge": True, "context_mode": "indexed",
        "limits": {"model_calls": limit, "repairs": 2, "context_rounds": 4,
                   "context_files": 8, "context_bytes": 40000, "edit_bytes": 100000},
        "reasoning": {"kind": "codex", "argv": [codex], "model": "",
                      "codex_home": str(LOGIN.absolute()), "timeout": 1200},
        "execution": {"kind": "podman", "image": image,
                      "commands": [["python3", "-B", "-S", "-c", RUNNER]],
                      "junit": ["results/codex49-v8.xml"], "min_tests": BASE_COUNT,
                      "timeout": 180, "memory_mb": 1024, "cpus": 1, "cases": [case]},
        "publication": {"kind": "local", "repository": "", "token_env": "", "required_checks": []},
    }
    return policy


# All caps include cached input, expected output and uncertain dispatches.
ROLE_LIMITS = {"audit_a": 61000, "audit_b": 61000, "probe": 50000, "opponent": 46000,
               "discovery": 60000, "architect": 48000, "test_design": 45000,
               "developer": 64000, "tester": 70000, "reviewer": 44000,
               "challenge_review": 44000, "architect_accept": 44000}
DEFAULT_TOTAL = 320000


class Trial:
    def __init__(self, work, controller, revision):
        self.revision = revision
        self.controller = controller
        self.program = digest(dict(controller=revision, base=BASE, roles=ROLE_LIMITS))
        self.cooldown = Cooldown(work / "cooldown.json")
        self.home = work
        self.seal = work / "final-selection.json"
        self.product = work / "product"
        self.inputs = work / "inputs"
        self.audit = work / "investigation"
        self.state = work / "state"
        self.ready = work / "ready.json"
        self.plan = self.inputs / "backlog.json"
        self.accept = work / "plan-approval.json"
        self.seen = work / "reviewed.json"

    def bootstrap(self, prepare, total=DEFAULT_TOTAL):
        if prepare:
            require(not self.ready.exists() and not self.state.exists() and not self.audit.exists(),
                    "V8 already prepared. Use inspect. No previous run was overwritten.")
            repo = PREVIOUS / "state/product.git"
            require(git(repo, "rev-parse", "--is-bare-repository") == "true" and
                    git(repo, "rev-parse", "refs/heads/" + BRANCH) == BASE and
                    git(repo, "show", "-s", "--format=%P", BASE).split() == [FIRST_PARENT, PARENT] and
                    git(repo, "rev-parse", BASE + "^{tree}") == git(repo, "rev-parse", PARENT + "^{tree}"),
                    "V5 does not match the reviewed local merge. Stop and inspect the V5 repository.")
            print("Verified local V5 base", BASE, flush=True)
            fresh_copy(repo, self.product, BASE)
        else:
            require(self.ready.is_file(), "Run prepare first.")
            verify_copy(self.product, BASE)
        if prepare:
            self.prepare(total)
        self.meta = read(self.ready)
        require(self.meta["program"] == self.program and self.meta["base"] == BASE and
                self.meta["objective"] == OBJECTIVE, "Launcher or prepared input changed.")
        self.policy = configuration(self.product, self.meta["codex"], self.meta["image"], DELIVERY_LIMIT)
        require(self.meta["policy"] == digest(self.policy), "Different trial location or policy.")
        require(digest(read(self.home / "baseline.json")) == self.meta["baseline"],
                "Baseline evidence differs from preparation.")

        self.budget = TokenBudget(self.home / "budget.json", self.meta["total"], ROLE_LIMITS,
                                  overhead=10000, output_reserve=2000, scope=digest(self.meta),
                                  require_existing=not prepare)
        self.check_accounting()
        if self.accept.exists():
            approved = read(self.accept)
            self.policy = read(self.inputs / "policy.json")
            self.goal = read(self.inputs / "goal.json")
            expected = self.proposal()
            require((self.policy, self.goal) == expected and
                    approved == self.binding(*expected), "Approved plan, controller or inputs changed.")

    def check_accounting(self):
        """Detect rollbacks even across stages, including abandoned unknowns."""
        from agent_runtime.store import Store
        from .sessions import stage_names
        receipts, intents, calls = {}, [], 0
        for root in [*(self.audit / role for role in stage_names()), self.state]:
            if (root / "state.json").exists():
                state = Store(root).state
                calls += state["model_calls"]
                receipts.update(state.get("receipts", {}))
                intents.extend(state.get("abandoned_effects", []))
                if state["pending"]:
                    intents.append(state["pending"])
        self.budget.check_run(dict(receipts=receipts, abandoned_effects=intents, model_calls=calls))

    def prepare(self, total):
        from agent_runtime.git import GitRepository
        from agent_runtime.reasoning import Reasoning
        from agent_runtime.verification import Verification
        check_test_scope(self.product)
        for tool in ("git", "codex", "podman", "python3"):
            require(shutil.which(tool), f"Missing {tool} in Linux/WSL.")
        codex = str(Path(shutil.which("codex")).absolute())
        require(LOGIN.is_dir() and not codex.startswith("/mnt/") and not codex.lower().endswith(".exe"),
                "Use the Linux Codex CLI and the V5 login in ~/.codex-gitops49.")
        require(sp.run(["podman", "image", "exists", IMAGE]).returncode == 0,
                f"Image unavailable. Check rootless Podman and run podman pull {IMAGE} if missing.")
        image = command("podman", "image", "inspect", IMAGE, "--format", "{{index .RepoDigests 0}}")
        require(re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", image), "Local Python image lacks a digest.")
        policy = configuration(self.product, codex, image, DELIVERY_LIMIT)
        self.policy = policy
        print("Controller", self.revision, "| CLI", command(codex, "--version"), flush=True)
        print("Image", image, flush=True)
        Reasoning(policy["reasoning"]).preflight(readiness=True)
        runner = Verification(policy["execution"])
        runner.preflight()
        repo = GitRepository(self.product, BRANCH)
        proof = runner.observe(repo, BASE, BASE, "0"*64, cases=True)
        count = len(proof["junit"]["executed_identities"])
        self.inputs.mkdir(exist_ok=True, mode=0o700)
        save(self.home / "baseline.json", proof)
        require(proof["passed"] and count == BASE_COUNT and not proof["junit"]["skipped_identities"],
                "V5 baseline or CLI check differs. See private baseline.json.")
        save(self.ready, dict(total=total, program=self.program, base=BASE, objective=OBJECTIVE, policy=digest(policy),
                              image=image, codex=codex, seed=secrets.token_hex(16), baseline=digest(proof)))
        print("READY | 79 tests + CLI passed in rootless Podman | No generation requested.")

        print("Budget", total, "| Live commands: audit, supplement --send, draft, oppose, develop.")
        print("Local Git only. Independent fresh sessions. No earlier audit or benchmark input.")
        print(OBJECTIVE)

    def proposal(self):
        from agent_runtime.contracts import validate_configuration
        record = read(self.plan)
        verify_record(self, record)
        tasks = record["result"]["items"]
        require(record["result"]["verdict"] == "ready" and tasks, "No supported work to authorize.")
        policy = configuration(self.product, self.meta["codex"], self.meta["image"], DELIVERY_LIMIT)
        goal = dict(schema=1, id="V8", objective=OBJECTIVE + "\n" + DELIVERY, risk_ceiling="medium",
                    auto_merge_ceiling="none", items=[], machine_conditions=[])
        for n, task in enumerate(tasks, 1):
            key = f"TASK-{n}"
            criteria = []
            notes = [task["title"]]
            for j, case in enumerate(task["ids"], 1):
                finding = record["cases"][case]["hypothesis"]
                notes.append(f"{case} | {finding['failure']}\nReproduction: {finding['reproduction'][:360]}")
                for kind in ("behavior", "compatibility"):
                    cid = f"AC-{n}-{j}-" + ("1" if kind == "behavior" else "2")
                    statement = f"{case}: " + finding[kind]
                    if kind == "behavior":
                        statement += " Required measurable property: " + record["cases"][case]["probe"]["result"]["invariant"]
                        statement += " Operational meaning: " + record["cases"][case]["probe"]["result"]["semantic"]
                    criteria.append(dict(id=cid, kind=kind, text=statement, paths=[], targets=[]))
            notes.append(f"Use fresh {test_prefix(key)}*.py and unique JUnit classes. "
                         "One test can support related criteria if bound to each.")
            desc = "\n".join(notes)
            goal["items"].append(dict(id=key, dependencies=[f"TASK-{d}" for d in task["depends_on"]],
                ready=True, risk="medium", description=desc, context=list(dict.fromkeys(record["cases"][i]["hypothesis"]["source"] for i in task["ids"])),
                acceptance=criteria))
            for row in criteria:
                goal["machine_conditions"].append(dict(id=row["id"], kind="criterion",
                                                        item=key, criterion=row["id"]))
        goal["machine_conditions"].append(dict(id="BASE-CLI", kind="cli_case", case="role-audit"))
        validate_configuration(policy, goal)
        return policy, goal

    def binding(self, policy, goal):
        return dict(plan=digest(read(self.plan)), config=digest(dict(policy=policy, goal=goal, plan=read(self.plan))),
                    program=self.program, base=BASE)

    def engine(self):
        from agent_runtime.controller import Controller
        require(self.accept.exists(), "Complete audit, draft, verify, oppose, decide and approve-plan first.")
        engine = Controller(self.state)
        require(engine.external_budget and engine.policy == self.policy and engine.goal == self.goal,
                "This state does not belong to the approved plan.")
        engine.store.token_budget = self.budget
        engine.reasoning.cooldown = self.cooldown
        return engine
