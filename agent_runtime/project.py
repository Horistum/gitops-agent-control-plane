"""Private per-checkout settings and immutable, independently resumable local runs."""
from __future__ import annotations

from heapq import nlargest
import os
from pathlib import Path
import re
import tempfile
import uuid

from . import unittest_runner
from .contracts import ROLE_SCHEMAS, supplement_slots
from .controller import Controller
from .io import Closed, atomic_json, digest, locked, read_json, run
from .onboarding import _Checkout, _validate_scope, behavior_goal, local_policy
from .paths import SEGMENTS, edit_scope, may_write
from .planning import delivery_plan
from .profiles import read_provider_profile
from .project_regressions import related_tests
from .recovery import TERMINAL
from .store import Store, validate_authority
from .verification import validate_selectors

DEFAULT_IMAGE = "docker.io/library/python:3.15-slim"
REPORT = ".agent-control-junit.xml"
TOKEN_ALLOWANCES = {"overhead": 10000, "output_reserve": 2000}


def _private(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if path.is_symlink() or not path.is_dir() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Closed(f"Use a private directory owned by this user (0700): {path}")
    return path


def _provider(args):
    if args.provider_policy:
        if args.image or args.model or args.codex_home:
            raise Closed("Use either --provider-policy or Codex and image settings.")
        return read_provider_profile(args.provider_policy.expanduser().resolve(strict=True))
    home = args.codex_home or Path(os.environ.get("CODEX_HOME") or "~/.codex")
    image = args.image or DEFAULT_IMAGE
    if image.startswith("-") or not image.strip() or any(ch.isspace() for ch in image):
        raise Closed("Choose a local Podman image name or repository digest.")
    if "@sha256:" not in image:
        result = run(["podman", "image", "inspect", image, "--format", "{{index .RepoDigests 0}}"],
                     check=False, limit=4096)
        if result.returncode or b"@sha256:" not in result.stdout:
            raise Closed(f"Prepare {image} with podman pull or supply a local --image pinned by digest.")
        image = result.stdout.decode().strip()
    if image.endswith("@sha256:" + "0" * 64):
        raise Closed("Replace the placeholder image with a real repository digest.")
    return {"kind": "codex", "argv": ["codex"], "model": args.model or "",
            "codex_home": str(home.expanduser().resolve()), "timeout": 1200}, image


def _token_settings(total, entries):
    if total is None:
        if entries:
            raise Closed("--role-tokens requires --tokens for the whole run.")
        return None
    settings = {"total": total, "limits": {}, **TOKEN_ALLOWANCES}
    minimum = settings["overhead"] + settings["output_reserve"]
    for entry in entries:
        role, _, amount = entry.partition("=")
        if role not in ROLE_SCHEMAS or not re.fullmatch(r"[0-9]{1,13}", amount):
            raise Closed("Use --role-tokens ROLE=N with a decimal token count. Roles include "
                         + ", ".join(sorted(ROLE_SCHEMAS)) + ".")
        if role in settings["limits"]:
            raise Closed(f"Supply --role-tokens only once for {role}.")
        cap = int(amount)
        if not minimum < cap <= total:
            raise Closed(f"The {role} cap must exceed {minimum} for overhead and output reserve "
                         "and cannot exceed --tokens.")
        settings["limits"][role] = cap
    return settings


def _settings(args, checkout, head):
    tokens = _token_settings(args.tokens, args.role_tokens)
    if not args.allow:
        print("Authorize a source directory, file or segment pattern (e.g. src/**).")
        args.allow = [input("Editable scope > ").strip()]
    if args.test_pattern and (args.command or args.junit):
        raise Closed("--test-pattern selects built-in unittest files and cannot be used with --command or --junit.")
    if bool(args.command) != bool(args.junit):
        raise Closed("Supply both --command and --junit, or omit both for Python unittest.")
    builtin = not args.command
    if args.no_related_tests and not args.test_pattern:
        raise Closed("--no-related-tests requires a focused --test-pattern selection.")
    if not builtin and not args.test_file:
        raise Closed("Supply --test-file for the independent test discovered by your command.")
    names = checkout.tree(head)
    def expand(pattern):
        folder = pattern.rstrip("/")
        if any(path.startswith(folder + "/") for path in names):
            return folder + "/**"
        return pattern
    sources = list(dict.fromkeys(map(expand, args.allow)))
    args.protect = list(map(expand, args.protect))
    if builtin:
        args.junit = [REPORT]
    filename = args.test_file or str(Path(args.tests) / "test_agentctl_{id}.py")
    reasoning, image = _provider(args)
    policy = local_policy(checkout, reasoning, image, sources, filename, args)
    policy["context_mode"] = "indexed"
    if builtin:
        policy["execution"]["commands"] = [unittest_runner.command(args.tests, REPORT, args.test_pattern)]
    policy["limits"]["context_rounds"] = 6
    policy["execution"]["timeout"] = args.timeout
    if tokens is not None:
        policy["limits"]["tokens"] = tokens
    return {"schema": 1, "policy": policy, "unittest": args.tests if builtin else None,
            "test_patterns": list(dict.fromkeys(args.test_pattern)),
            "related_tests": bool(args.test_pattern and not args.no_related_tests)}


def _local(policy, product):
    if (policy["product"] != str(product) or policy["publication"]["kind"] != "local"
            or policy["execution"]["kind"] != "podman" or policy["auto_merge_ceiling"] != "none"
            or policy.get("path_syntax") != SEGMENTS):
        raise Closed("Project settings require this checkout, isolated tests and owner-approved local Git.")


def _inputs(settings, checkout, head, objective, acceptance=None, *, keep=(), reserved=()):
    """Expand a fresh test name and bind only explicit authority to the selected branch."""
    policy = dict(settings["policy"], base_branch=checkout.branch, project_workflow={"review_code": False})
    _local(policy, checkout.directory)
    if not objective.strip() or (acceptance is not None and not acceptance.strip()):
        raise Closed("Describe a concrete behavior and its expected outcome.")
    template, = policy["test_paths"]
    def next_test(pattern, index):
        if not reserved:
            return pattern.replace("{id}", uuid.uuid4().hex[:12])
        expected = re.escape(pattern).replace(re.escape("{id}"), "[0-9a-f]{12}")
        if index >= len(reserved) or not re.fullmatch(expected, reserved[index]):
            raise Closed("Retained test name does not match the current project template.")
        return reserved[index]

    test = next_test(template, 0)
    policy["test_paths"] = [test]
    directory = settings["unittest"]
    patterns = settings.get("test_patterns", [])
    if patterns and directory is None:
        raise Closed("--test-pattern requires built-in unittest discovery.")
    tree = checkout.tree(head)
    selected = set()
    related = None
    goal = behavior_goal(objective, acceptance or objective, policy["risk_ceiling"], [])
    for number, requirement in enumerate(dict.fromkeys(keep), start=2):
        if not requirement.strip():
            raise Closed("Describe existing behavior to preserve with --keep.")
        key = f"AC-{number}"
        goal["items"][0]["acceptance"].append({
            "id": key, "text": requirement, "kind": "compatibility", "paths": [], "targets": []})
        goal["machine_conditions"].append({
            "id": f"preserve-{number}", "kind": "criterion", "item": "TASK-1", "criterion": key})
    if directory is not None:
        from .project_edits import scoped_provider
        from .project_checks import VERSION
        path = Path(test)
        if (path.parent != Path(directory) or not path.name.startswith("test_")
                or path.suffix != ".py" or not path.stem.isidentifier()):
            raise Closed("Use a new importable test_*.py file directly inside the discovery directory.")
        if scoped_provider(policy):
            policy["project_workflow"].update(independent_checks=VERSION, architect_consultation="v1",
                                              quality_control="v2", delivery_economy="v1")
            if policy["reasoning"]["kind"] == "codex" and policy["reasoning"].get("worker") is None:
                policy["project_workflow"].update(evidence_review="v1", autonomous_repair="v1")
            # Bind every possible supplement to the original policy and test
            # command. A new review can never grant another write location.
            for index in range(1, supplement_slots(policy) + 1):
                pattern = template if "{id}" in template else str(path.with_name(path.stem + "_extra_{id}.py"))
                policy["test_paths"].append(next_test(pattern, index))
        if not patterns and policy["project_workflow"].get("evidence_review"):
            # A saved project can predate the paired failure marker. Only
            # refresh built-in discovery for fresh runs, never a bound run.
            policy["execution"] = dict(policy["execution"], commands=[unittest_runner.command(directory, REPORT)])
        if patterns:
            selected = unittest_runner.selected_files(directory, patterns, tree)
            # Preserve the exact selectors of projects initialized before this
            # feature. The owner can reinitialize to opt into automatic additions.
            if settings.get("related_tests"):
                related = related_tests(checkout, tree, policy, directory, selected)
                selected.update(related)
            command = unittest_runner.command(directory, REPORT, patterns, independent=test,
                                              related=[*(related or []), *policy["test_paths"][1:]])
            policy["execution"] = dict(policy["execution"], commands=[command])
        goal["items"][0]["description"] += (
            f"\nIndependent tests use Python unittest discovery under {directory}. "
            f"Write {test}. Bind each method as {path.stem}.ClassName:test_method, "
            "with the actual class and method names. Each subTest shares its method identity.")
    plan = delivery_plan(policy, goal)
    plan["test_patterns"] = patterns
    plan["related_tests"] = related
    tokens = policy["limits"].get("tokens")
    if tokens and tokens["total"] <= tokens["overhead"] + tokens["output_reserve"]:
        raise Closed("Token budget cannot admit even one call with the configured overhead and output reserve.")
    if not plan["fits_budget"]:
        raise Closed(f"This route needs at least {plan['minimum_calls']} model calls. Review --model-calls.")
    validate_selectors(policy["execution"]["junit"])
    _validate_scope(checkout, head, policy, [], patterns=True)
    # A broad edit grant must not silently include the existing verification suite.
    scope = edit_scope(policy, tester=False)
    for name in tree:
        p = Path(name)
        is_suite = (name in selected or (directory not in (None, ".") and p.is_relative_to(directory))
                    or "tests" in p.parts[:-1] or "test" in p.parts[:-1]
                    or p.match("test_*.py") or p.match("*_test.py"))
        if is_suite and may_write(name, **scope):
            raise Closed("Developer scope includes existing tests. Narrow --allow or --protect " + name)
    return policy, goal, plan


class Project:
    """Resolve state outside the repository. Never execute configuration from a clone."""

    def __init__(self, product):
        self.product = Path(product).expanduser().resolve(strict=True)
        base = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser()
        if not base.is_absolute():
            raise Closed("Set XDG_STATE_HOME to an absolute private location.")
        self.home = base.resolve() / "agentctl" / digest(os.fsencode(self.product))
        if self.home.resolve().is_relative_to(self.product) or self.product.is_relative_to(self.home.resolve()):
            raise Closed("Choose an XDG_STATE_HOME outside the checkout.")
        self.settings = self.home / "project.json"
        self.current = self.home / "current.json"

    def checkout(self):
        repo = _Checkout(self.product, "")
        return repo, repo.inspect()

    def configure(self, args):
        checkout, head = self.checkout()
        settings = _settings(args, checkout, head)
        _inputs(settings, checkout, head, "Check project setup")
        _private(self.home.parent, create=True)
        _private(self.home, create=True)
        with locked(self.home):
            if self.settings.exists() and not args.replace:
                raise Closed("Project already initialized. Use init --replace to change future runs.")
            atomic_json(self.settings, settings)
        return settings["policy"]

    def ready(self):
        if not self.settings.exists():
            raise Closed("No project here. Run agentctl init from the checkout root or use --product PATH.")
        _private(self.home.parent)
        _private(self.home)

    def configuration(self):
        self.ready()
        settings = read_json(self.settings)
        if settings["schema"] != 1:
            raise Closed("Unsupported project file. Run agentctl init --replace.")
        _local(settings["policy"], self.product)
        return settings

    def inputs(self, objective, acceptance=None, *, keep=()):
        settings = self.configuration()
        checkout, head = self.checkout()
        return checkout, head, *_inputs(settings, checkout, head, objective, acceptance, keep=keep)

    def _run(self, key=None):
        self.ready()
        if key is None:
            if not self.current.exists():
                raise Closed("No run yet. Start with agentctl run 'Describe the desired behavior'.")
            key = read_json(self.current)["run"]
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
            raise Closed("Use the full local run key shown by agentctl history.")
        root = _private(_private(self.home / "runs") / key)
        state = Store(root).state
        _local(state["policy"], self.product)
        if state["run_id"] != key:
            raise Closed("Run identity differs from its private directory.")
        return root, state

    def root(self, key=None):
        return self._run(key)[0]

    def _history_rows(self, entries, statuses, usage):
        for entry in entries:
            if not (Path(entry.path) / "state.json").exists():
                continue
            # Always check identity, even for filtered and older runs.
            root, state = self._run(entry.name)
            if statuses is not None and state["status"] not in statuses:
                continue
            row = {key: state[key] for key in ("run_id", "updated_at", "status")}
            if usage:
                # The selected snapshot is the one we just authenticated.
                row["snapshot"] = Store(root, state=state)
            else:
                row["objective"] = state["goal"]["objective"]
            yield row

    def history(self, *, status=None, limit=None, usage=False):
        """Check all identities, then read receipts only for the selected rows."""
        from .project_usage import history_row, history_time_key

        if limit is not None and (type(limit) is not int or limit <= 0):
            raise Closed("History limit must be a positive integer.")
        statuses = None if status is None else {status} if isinstance(status, str) else set(status)
        self.ready()
        runs = self.home / "runs"
        if not runs.exists() and not runs.is_symlink():
            return []

        def rank(row):
            # _run validated a fixed-width lowercase hex ID. Smaller IDs win ties.
            return history_time_key(row["updated_at"]), -int(row["run_id"], 16)

        with os.scandir(_private(runs)) as entries:
            rows = self._history_rows(entries, statuses, usage)
            selected = sorted(rows, key=rank, reverse=True) if limit is None else nlargest(limit, rows, key=rank)
        if usage:
            return [history_row(row["snapshot"]) for row in selected]
        return selected

    def available(self):
        if self.current.exists() and self._run()[1]["status"] not in TERMINAL:
            raise Closed("The current run is unfinished. Use agentctl status, resume or cancel first.")

    def start(self, policy, goal, head, *, draft=None, recovery=None):
        """Publish the pointer only after initialization and before the first model call."""
        with locked(self.home):
            self.available()
            checkout, observed = self.checkout()
            if head != observed or policy["base_branch"] != checkout.branch:
                raise Closed("Checkout changed after review. Start again from the intended revision.")
            runs = _private(self.home / "runs", create=True)
            with tempfile.TemporaryDirectory(dir=self.home) as stage:
                engine = Controller.start(Path(stage) / "run", policy, goal)
                if engine.state["base"] != head:
                    raise Closed("Product moved during setup. No request was sent.")
                if recovery is not None:
                    from .project_recovery import install
                    install(engine, draft, recovery)
                if draft is not None:
                    engine.state["project_draft"] = draft
                    engine.store.save()
                root = runs / engine.state["run_id"]
                engine.root.rename(root)
            atomic_json(self.current, {"run": root.name})
            return Controller.resume(root)


def export_result(project, root, name):
    """Copy the exact verified object, then create a new branch by compare-and-swap."""
    from .git import GitRepository, sha
    state = Store(root).state
    validate_authority(state)
    _local(state["policy"], project.product)
    if state["status"] != "COMPLETED" or not state.get("goal_evidence", {}).get("passed"):
        raise Closed("Export requires a completed and verified local run.")
    merge = sha(state["base"])
    from .observations import latest_completed
    task = latest_completed(state)
    proof = (task or {}).get("postmerge_evidence") or {}
    repo = GitRepository(root / "product.git", state["policy"]["base_branch"])
    if (not task or task["merge_sha"] != merge or proof.get("head") != merge or not proof.get("passed")
            or repo.parents(merge) != [task["base"], task["head"]]
            or repo.resolve("refs/heads/" + repo.branch) != merge):
        raise Closed("Final ref, merge parents or verification evidence changed. Export refused.")
    checkout = _Checkout(project.product, "")
    if checkout.text("rev-parse", "--show-toplevel") != str(project.product):
        raise Closed("Export requires the original product checkout.")
    ref = "refs/heads/" + name
    if (name.startswith("-") or checkout.command("check-ref-format", ref, check=False).returncode
            or checkout.command("show-ref", "--verify", "--quiet", ref, check=False).returncode == 0):
        raise Closed("Choose a new, valid local branch name. Existing refs are never overwritten.")
    if checkout.command("cat-file", "-e", task["base"] + "^{commit}", check=False).returncode:
        raise Closed("The original base is absent from the destination checkout.")
    checkout.command("-c", "protocol.file.allow=always", "fetch", "--no-tags", "--no-write-fetch-head",
                     "--no-recurse-submodules", "--no-auto-gc", "--", str(repo.directory), merge,
                     file_transport=True)
    checkout.command("update-ref", "--no-deref", ref, merge, "0" * 40)
    return merge
