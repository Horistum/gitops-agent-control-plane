"""Prepare a private policy and goal for one change in an existing Git product."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import sys

from . import PROFILE
from .explain import launcher
from .git import GitRepository
from .io import Closed, atomic_json, run
from .paths import SEGMENTS, _matches, _validate_group, edit_scope, may_write, valid_path
from .planning import delivery_plan, plan_table
from .profiles import read_provider_profile


class _Checkout(GitRepository):
    """Observe the selected checkout independently of the caller's Git environment."""

    def command(self, *args, data=b"", check=True, limit=8_000_000, file_transport=False):
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL") if k in os.environ}
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file" if file_transport else "",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        return run(["git", "-C", str(self.directory), "-c", "core.hooksPath=/dev/null",
                    "-c", "core.fsmonitor=false", *args], data=data, env=env, check=check, limit=limit)

    def inspect(self):
        top = self.command("rev-parse", "--show-toplevel", check=False)
        if top.returncode or Path(os.fsdecode(top.stdout.removesuffix(b"\n"))) != self.directory:
            raise Closed("Choose the root directory of an existing Git checkout.")
        ref = self.text("symbolic-ref", "--quiet", "HEAD", check=False)
        if not ref.startswith("refs/heads/"):
            raise Closed("Check out a local branch before setup. HEAD is detached.")
        self.branch = ref.removeprefix("refs/heads/")
        if self.command("rev-parse", "--verify", ref, check=False).returncode:
            raise Closed("The selected branch needs an initial commit.")
        if self.text("status", "--porcelain", "--untracked-files=all"):
            raise Closed("Use a clean checkout. Commit or set aside local changes and untracked files.")
        head = self.resolve(ref)
        if self.resolve(self.branch) != head:
            raise Closed("The short branch name resolves to another revision. Use an unambiguous branch.")
        return head


def _configure(args, checkout, head):
    reasoning, image = read_provider_profile(Path(args.provider_policy).expanduser())
    sources = list(dict.fromkeys(args.source))
    context = list(dict.fromkeys(sources + args.context))
    test = args.test_file
    policy = local_policy(checkout, reasoning, image, sources, test, args)
    goal = behavior_goal(args.objective, args.acceptance, args.risk, context)
    plan = delivery_plan(policy, goal)
    if not plan["fits_budget"]:
        raise Closed(f"The selected route needs at least {plan['minimum_calls']} model calls.")
    _validate_scope(checkout, head, policy, context)
    return policy, goal, plan


def local_policy(checkout, reasoning, image, sources, test, args):
    commands = [shlex.split(line) for line in args.command]
    if any(not command or any("\0" in token for token in command) for command in commands):
        raise Closed("Supply a nonempty test command with valid arguments.")
    return {
        "schema": 1, "profile": PROFILE, "product": str(checkout.directory), "base_branch": checkout.branch,
        "path_syntax": SEGMENTS, "allowed_paths": sources, "test_paths": [test],
        "protected_paths": list(dict.fromkeys(args.protect)), "critical_paths": [],
        "risk_ceiling": args.risk, "auto_merge_ceiling": "none", "adaptive_agent_graph": True,
        "challenge": False, "reasoning": reasoning,
        "limits": {"model_calls": args.model_calls, "repairs": 2, "context_rounds": 4,
                   "context_files": 24, "context_bytes": 100000, "edit_bytes": 100000},
        "execution": {"kind": "podman", "image": image, "commands": commands,
                      "junit": args.junit, "min_tests": args.min_tests, "timeout": 120,
                      "memory_mb": 1024, "cpus": 1, "cases": []},
        "publication": {"kind": "local", "repository": "", "token_env": "", "required_checks": []},
    }


def behavior_goal(objective, acceptance, risk, context):
    return {
        "schema": 1, "id": "GOAL-1", "objective": objective,
        "risk_ceiling": risk, "auto_merge_ceiling": "none",
        "items": [{"id": "TASK-1", "dependencies": [], "ready": True, "risk": risk,
                   "description": objective, "context": context,
                   "acceptance": [{"id": "AC-1", "text": acceptance, "kind": "behavior",
                                   "paths": [], "targets": []}]}],
        "machine_conditions": [{"id": "behavior", "kind": "criterion", "item": "TASK-1", "criterion": "AC-1"}],
    }


def _validate_scope(checkout, head, policy, context, *, patterns=False):
    tests = policy["test_paths"]
    if len(context) + len(tests) > policy["limits"]["context_files"]:
        raise Closed("Select at most 23 initial files to leave room for the independent test.")
    tree = checkout.tree(head)
    for path in [*context, *tests]:
        if not valid_path(path) or any(c in path for c in "*?["):
            raise Closed("Source, context and test paths must be literal repository-relative file names.")
    sources = policy["allowed_paths"]
    if patterns:
        scope = edit_scope(policy, tester=False)
        for pattern in sources:
            if not any(_matches(path, [pattern], SEGMENTS) and may_write(path, **scope) for path in tree):
                raise Closed("No writable tracked file matches " + pattern)
    for tester, paths in ((False, [] if patterns else sources), (True, policy["test_paths"])):
        for path in paths:
            if not may_write(path, **edit_scope(policy, tester=tester)):
                raise Closed("A requested file is reserved or protected by the selected scope: " + path)
    if any(test in tree or any(p.startswith(test + "/") for p in tree)
           or any(p.as_posix() in tree for p in Path(test).parents) for test in tests):
        raise Closed("Choose a new test file that does not collide with a tracked file or directory.")
    for path in context:
        if path not in tree:
            raise Closed("Choose a tracked source or context file: " + path)
    # The verifier removes old report matches before it runs owner commands.
    # An overly broad selector could otherwise remove code from every snapshot.
    selectors = policy["execution"]["junit"]
    _validate_group("junit", selectors)
    entries = set(tree) | set(tests)
    for path in list(entries):
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            if path in entries:
                break
            entries.add(path)
    if any(_matches(path, selectors, SEGMENTS) for path in entries):
        raise Closed("JUnit selectors must match generated report files only.")
    selected = checkout.context(head, context, policy["limits"]["context_bytes"])
    if any("content" not in file or "excerpt" in file or "\0" in file["content"] for file in selected.values()):
        raise Closed("Choose complete UTF-8 source and context files totaling at most 100000 bytes.")


def _arguments(argv, program):
    parser = argparse.ArgumentParser(prog=shlex.join([*program, "init"]), description=__doc__,
        epilog="Setup reads local Git and writes only the two inputs. No adapter, build or deployment runs.")
    parser.add_argument("--non-interactive", action="store_true", help="Require all mandatory inputs on the command line")
    fields = [
        parser.add_argument("--product", help="Root of a trusted clean Git checkout"),
        parser.add_argument("--output", help="New private directory outside the checkout"),
        parser.add_argument("--provider-policy", help="Owner profile supplying reasoning and the pinned Podman image"),
        parser.add_argument("--source", action="append", help="Exact tracked file the developer may edit"),
        parser.add_argument("--context", action="append", help="Additional tracked file to show the model (optional)"),
        parser.add_argument("--test-file", help="Exact new file where the tester may add the independent test"),
        parser.add_argument("--protect", action="append", help="Protected test runner or path pattern (optional)"),
        parser.add_argument("--command", action="append", help="Test command split into arguments without a shell"),
        parser.add_argument("--junit", action="append", help="Generated JUnit XML path or glob"),
        parser.add_argument("--objective", help="One bounded behavior change"),
        parser.add_argument("--acceptance", help="Assertion that must fail on the original code and pass on the change"),
    ]
    parser.add_argument("--risk", choices=("low", "medium", "high"), default="low", help="Item risk and ceiling (default low)")
    parser.add_argument("--model-calls", type=int, default=12, help="Lifetime model call limit (default 12)")
    parser.add_argument("--min-tests", type=int, default=1, help="Minimum number of executed tests (default 1)")
    args = parser.parse_args(argv)
    if not args.non_interactive:
        print("Prepare one local change. Only the owner can approve a merge.")
        print("Use a trusted provider profile. Keep secrets out of all answers and commands.")
    for field in fields:
        name = field.dest
        value = getattr(args, name)
        multiple = name in {"source", "context", "protect", "command", "junit"}
        optional = name in {"context", "protect"}
        if value is None and not args.non_interactive:
            if multiple:
                value = []
                print(field.help + " (one per line, Enter to finish)")
                while line := input("> ").strip():
                    value.append(line)
            else:
                value = input(field.help + " > ").strip()
        if not value and optional:
            value = []
        if (not value and not optional) or any(not item.strip() for item in (value if multiple else [value])):
            raise Closed("Missing input " + field.option_strings[0])
        setattr(args, name, value)
    return args


def _instructions(output, program):
    inputs = ["--policy", str(output / "policy.json"), "--goal", str(output / "goal.json")]
    state = ["--state", str(output / "run")]
    print("\nReview both files before checking dependencies. Doctor may run trusted readiness commands.")
    print(shlex.join([*program, "doctor", *inputs]))
    print("\nOnly after readiness and consent to model costs and product data sharing, run")
    print(shlex.join([*program, "start", *inputs, *state]))
    print("\nExit 2 can indicate a pending decision. Inspect its cause and exact candidate.")
    print(shlex.join([*program, "explain", *state]))
    print("For the local review UI, set a private AGENT_REVIEW_TOKEN of at least 32 characters first.")
    print(shlex.join([*program, "review", *state]))
    print("After an approval, advance the run with")
    print(shlex.join([*program, "resume", *state]))


def main(argv=None):
    program = launcher()
    try:
        args = _arguments(argv, program)
        product = Path(args.product).expanduser().resolve(strict=True)
        requested = Path(args.output).expanduser()
        output = requested.parent.resolve(strict=True) / requested.name
        if requested.is_symlink() or output.exists() or output.is_relative_to(product):
            raise Closed("Choose a new output directory outside the product with an existing parent.")
        checkout = _Checkout(product, "")
        head = checkout.inspect()
        policy, goal, plan = _configure(args, checkout, head)
        output.mkdir(mode=0o700)
        atomic_json(output / "policy.json", policy)
        atomic_json(output / "goal.json", goal)
        print(f"Prepared {output} for {checkout.branch} at {head}. No provider or test was called.")
        if policy["reasoning"]["kind"] == "command" and not policy["reasoning"].get("check_argv"):
            print("Add a check_argv readiness handshake before doctor can verify this command adapter.")
        print(plan_table(plan))
        _instructions(output, program)
        return 0
    except (EOFError, KeyboardInterrupt):
        print("Setup cancelled.", file=sys.stderr)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Setup stopped. {exc}", file=sys.stderr)
    return 2
