"""Diagnose an offline history trial patch without resuming or granting any action."""
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_runtime import unittest_runner
from agent_runtime.git import GitRepository, sha
from agent_runtime.io import digest
from agent_runtime.project import _private
from agent_runtime.store import Store, validate_authority
from agent_runtime.verification import Verification, junit
from scripts.history_trials.gates import external_checks, require
from scripts.history_trials.run import MINIMUM, PATTERNS, SOURCES


MAX_PATCH = 1_000_000
REPORT = ".history-replay.xml"


def read_patch(path):
    """Treat archives as data only. Never import or unpack their runners."""
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_size <= MAX_PATCH, "Expected a bounded patch file.")
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = [m for m in archive.infolist() if m.filename.lower().endswith(".patch")]
            require(len(members) == 1 and 0 < members[0].file_size <= MAX_PATCH
                    and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", members[0].filename),
                    "Missing or ambiguous replay patch.")
            return archive.read(members[0])
    return path.read_bytes()


def overlay(source, patch):
    """Apply a full-index source diff in an isolated folder. Return only pinned regular source bytes."""
    headers = re.findall(rb"^diff --git a/(\S+) b/\1\nindex ([a-f0-9]{40})\.\.([a-f0-9]{40}) 100644$",
                         patch, re.MULTILINE)
    require(0 < len(headers) == len(re.findall(rb"^diff --git ", patch, re.MULTILINE)),
            "Use a full-index patch without renames, additions or mode changes.")
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        git = GitRepository(root, "")
        expected = {}
        for raw, before, after in headers:
            path = raw.decode("ascii")
            require(path in SOURCES and path not in expected and before != after, "Invalid source path or edit.")
            (root / path).parent.mkdir(exist_ok=True)
            shutil.copyfile(source / path, root / path)
            require(git.text("hash-object", "--no-filters", path) == before.decode(), "Unexpected source revision.")
            expected[path] = after.decode()
        git.command("apply", "--no-index", "--whitespace=error", "-", data=patch)
        for path, blob in expected.items():
            entry = root / path
            require(entry.resolve() == entry and entry.is_file() and entry.stat().st_size <= 8_000_000
                    and git.text("hash-object", "--no-filters", path) == blob, "Unexpected patch result.")
        return {path: (root / path).read_bytes() for path in expected}


class Copies:
    """Supply a fresh copy for each container so tests cannot alter a later check."""
    def __init__(self, source, head, changes):
        self.source, self.head, self.changes = source, head, changes

    @contextmanager
    def snapshot(self, revision):
        require(revision == self.head, "Unexpected candidate.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(self.source, root, dirs_exist_ok=True)
            for path, content in self.changes.items():
                (root / path).write_bytes(content)
            yield root


def open_trial(root, head):
    require(root.is_absolute() and root.resolve() == root and root.parent.name == "runs"
            and re.fullmatch("[0-9a-f]{32}", root.name), "Use the absolute retained run directory.")
    for directory in (root.parents[2], root.parents[1], root.parent, root):
        _private(directory)
    state = Store(root).state
    validate_authority(state)
    policy, task = state["policy"], state["task"]
    image = policy["execution"]["image"]
    require(state["run_id"] == root.name and task["head"] == sha(head) and task["base"] == state["base"]
            and root.parents[1].name == digest(os.fsencode(Path(policy["product"]).resolve()))
            and policy["publication"]["kind"] == "local" and policy["execution"]["kind"] == "podman"
            and set(policy["allowed_paths"]) == set(SOURCES)
            and re.fullmatch(r"docker\.io/library/python(?::[a-zA-Z0-9_.-]+)?@sha256:[a-f0-9]{64}", image),
            "Expected the original local history trial and pinned Python image.")
    repo = GitRepository(root / "product.git", "")
    require(repo.directory.resolve() == repo.directory and repo.text("rev-parse", "--is-bare-repository") == "true"
            and repo.resolve(head) == head, "Invalid private trial repository.")
    repo.command("merge-base", "--is-ancestor", sha(state["base"]), head)
    before, after = repo.tree(sha(state["base"])), repo.tree(head)
    tests = {p for p in after if p not in before}
    require(tests and tests <= set(policy["test_paths"]) and all(
        re.fullmatch(r"tests/test_history_usage_[a-f0-9]{12}\.py", path) for path in tests)
        and set(repo.changed(state["base"], head)) <= set(SOURCES) | tests, "Unexpected trial scope.")
    # Do not execute a retained command, use a custom test selector, or import any product code on the host.
    argv = unittest_runner.command("tests", REPORT, PATTERNS, related=sorted(tests))
    execution = dict(kind="podman", image=image, cpus=2, memory_mb=1024, timeout=300, min_tests=MINIMUM,
                     junit=[REPORT], commands=[argv])
    # A test module can re-export cases from outside tests/. Use the retained
    # identities for provenance, not assumptions about a module's filename.
    baseline = task["baseline"]
    original = set(baseline["junit"]["executed_identities"])
    bound = {row["test_id"] for row in task["frozen_tests"]["bindings"]}
    require(baseline["passed"] is True and baseline["head"] == state["base"] and len(original) >= MINIMUM
            and bound and bound.isdisjoint(original), "Missing preserved test evidence.")
    return repo, execution, original, bound, tests


def location(source, path, identity, detail):
    """Only print declared identifiers and numeric locations, never a traceback or subTest values."""
    match = re.fullmatch(r"((?:[a-zA-Z0-9_]+\.)+)([A-Za-z_]\w{0,95}):(test\w{0,120})", identity, re.ASCII)
    if not match:
        return "undisclosed test"
    module, cls, method = match.groups()
    relative = module[:-1].replace(".", "/") + ".py"
    test = source / path
    if path not in {relative, "tests/" + relative} or not test.is_file() or test.resolve() != test:
        return "undisclosed test"
    lines = test.read_text(encoding="utf-8").splitlines()
    inside = False
    for definition, line in enumerate(lines, 1):
        if line and not line[0].isspace() and not line.startswith("#"):
            inside = bool(re.match(r"^class " + cls + r"\b", line))
        if inside and re.match(r"^\s+(?:async )?def " + method + r"\(", line):
            break
    else:
        return "undisclosed test"
    # Helpers may be declared before the test or called by a generated wrapper.
    frames = re.findall(r'^[ \t]*File "/workspace/' + re.escape(path)
                        + r'", line ([0-9]{1,7}), in [A-Za-z0-9_<>.]+[ \t]*$', detail, re.MULTILINE)
    numbers = list(dict.fromkeys(int(n) for n in frames if 1 <= int(n) <= len(lines)))
    result = f"{identity} | {path} | definition {definition}"
    if numbers:
        result += " | reported frames " + ",".join(map(str, numbers[:12])) + (",..." if len(numbers) > 12 else "")
    return result


def run_suite(copies, execution):
    """Preserve subTest event counts alongside the standard, method-level JUnit observation."""
    with copies.snapshot(copies.head) as root:
        report = root / REPORT
        require(not report.exists() and not report.is_symlink(), "Unexpected existing report.")
        command, = execution["commands"]
        result = Verification(execution).command(command, root)
        suite = junit(root, [REPORT])
        require(suite["executed_identities"] and not suite["skipped_identities"], "Incomplete test execution.")
        # The container has stopped. Re-read only the regular, bounded report already validated by junit.
        events = dict(failure=0, error=0)
        for case in ET.fromstring(report.read_bytes()).iter("testcase"):
            detail = []
            for kind in events:
                children = case.findall(kind)
                events[kind] += len(children)
                detail.extend(child.text or "" for child in children)
            if detail:
                suite["details"][case.get("classname") + ":" + case.get("name")] = "\n".join(detail)
        require(result.returncode == int(any(events.values())), "Inconsistent test execution.")
        return dict(junit=suite, passed=result.returncode == 0, events=events)


def inspect(label, copies, execution, original, bound, tests, previous=None):
    problems = []
    cli = external_checks(copies, copies.head, execution, problems=problems)
    require(cli or problems, "External verification unavailable.")
    print(label, "| CLI", "passed" if cli else "failed", *sorted(problems), flush=True)
    observed = run_suite(copies, execution)
    suite = observed["junit"]
    executed = set(suite["executed_identities"])
    failures = set(suite["failed_identities"]) | set(suite["error_identities"])
    generated = executed - original
    require(original <= executed and bound <= generated and not suite["skipped_identities"]
            and (previous is None or previous[0] == executed), "Incomplete or changed test identities.")
    modules = {Path(path).stem for path in tests}
    require({identity.partition(".")[0] for identity in generated} == modules, "Unknown or missing generated tests.")
    print(label, "| base", len(original), "| generated", len(generated), "| failing methods", len(failures),
          "| failure events", observed["events"]["failure"], "| error events", observed["events"]["error"])
    for identity in sorted(failures)[:32]:
        module = identity.partition(":")[0].rpartition(".")[0]
        require(re.fullmatch(r"[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)*", module), "Unexpected test module.")
        relative = module.replace(".", "/") + ".py"
        path = "tests/" + relative if (copies.source / "tests" / relative).is_file() else relative
        detail = suite["details"].get(identity, "")
        status = "new" if previous is not None and identity not in previous[1] else "existing"
        print("  ", status, "generated" if identity in generated else "base",
              location(copies.source, path, identity, detail))
    return executed, failures, cli and observed["passed"] and not failures


def replay(root, head, patch):
    repo, execution, original, bound, tests = open_trial(root, head)
    with repo.snapshot(head) as source:
        changes = overlay(source, read_patch(patch))
        print("Offline diagnostic | candidate", head, "| no run actions", flush=True)
        baseline = inspect("original", Copies(source, head, {}), execution, original, bound, tests)
        after = inspect("patched", Copies(source, head, changes), execution, original, bound, tests, baseline)
        return after[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--patch", type=Path, required=True, help="Full-index patch or ZIP with one top-level .patch")
    args = parser.parse_args()
    for name in list(os.environ):
        if name.startswith(("GIT_", "CODEX_", "OPENAI_")):
            del os.environ[name]
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_REPLACE_OBJECTS="1",
                      GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file")
    try:
        passed = replay(args.state, args.head, args.patch)
    except (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError, zipfile.BadZipFile):
        print("Replay unavailable. Check the original run, head, patch and rootless Podman.", file=sys.stderr)
        return 2
    print("Replay", "passed" if passed else "failed", "| run unchanged")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
