"""Private records, Git pins and the neutral operator objective."""
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess as sp
import sys
import tempfile

FIRST_PARENT = "3aa7e50d05910744a691c1acccbc348c6e92993a"
PARENT = "c14626a715d5e72d3a003d8e7a7c2cfe5ce88723"
BASE = "7d3725fd7d256e7e0e064f3b1c1d8f48fbcd9988"
PREVIOUS = Path.home() / "gitops-codex49-v5"
BRANCH = "codex-trial"
MAX_ITEMS = 3


IMAGE = "docker.io/library/python:3.12-slim"
LOGIN = Path.home() / ".codex-gitops49"

DEFAULT_WORK = Path.home() / "gitops-codex49-v8-1"
DELIVERY_LIMIT = 16
BASE_COUNT = 79
# Keep experiment-owned files distinct from versioned tests already in the product.
# The path policy, test discovery, prompts and submission gate share this prefix.
TEST_PREFIX = "tests/test_codex_live_v8_"
TEST_SCOPE = TEST_PREFIX + "*.py"


def test_prefix(task_id):
    require(re.fullmatch(r"TASK-[1-9][0-9]*", task_id), "Invalid task id for test scope.")
    return TEST_PREFIX + task_id.removeprefix("TASK-") + "_"


def check_test_scope(product):
    matches = git(product, "ls-files", "-z", "--", ":(glob)" + TEST_SCOPE)
    if matches:
        paths = matches.rstrip("\0").split("\0")
        raise SystemExit(f"Test namespace {TEST_SCOPE} already contains {len(paths)} tracked file(s): "
                         + clean(", ".join(paths[:5])) + ". Keep the original files. No tests were run.")

# Permit design choices within one package. The controller runs from a separate
# pinned checkout. These additional exclusions protect its sensitive boundaries.
PROTECTED = ["agent_runtime/" + name + ".py" for name in (
    "actions", "authorization", "backup", "contracts", "controller", "credentials",
    "git", "github", "initialization", "io", "lifecycle", "paths", "prompts",
    "reasoning", "recovery", "review", "review_assets", "roles", "store",
    "verification", "worker", "workflow"
)]

OBJECTIVE = (
    "Improve the operational reporting experience. Operators need to understand model "
    "consumption, identify incomplete or inconsistent usage records, compare individual "
    "agent activity and obtain reliable machine-readable and human-readable reports. "
    "Preserve compatibility with historical runs and investigate existing implementation "
    "weaknesses before proposing changes."
)

def require(ok, message):
    if not ok:
        raise SystemExit(message)


def clean(value, limit=1200):
    s = str(value)
    return s[:limit].encode("unicode_escape").decode("ascii") + ("..." if len(s) > limit else "")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def read(path):
    require(stat.S_ISREG(path.lstat().st_mode), "Private record is not a regular file.")
    return strict_value(path.read_bytes())


def save(path, value):
    from agent_runtime.io import atomic_json
    atomic_json(path, value)


def command(*args):
    p = sp.run(list(map(str, args)), text=True, stdout=sp.PIPE, timeout=180)
    require(p.returncode == 0, f"{args[0]} failed with exit {p.returncode}.")
    return p.stdout.strip()


def git(path, *args):
    return command("git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false",
                   "-c", "core.fsmonitor=false", "-C", path, *args)


def verify_copy(path, revision):
    require(path.is_dir() and not path.is_symlink() and (path / ".git").is_dir()
            and git(path, "rev-parse", "HEAD") == revision
            and git(path, "branch", "--show-current") == BRANCH
            and not git(path, "remote")
            and not git(path, "status", "--porcelain", "--ignored", "--untracked-files=all"),
            "Pinned copy missing or changed. Inspect " + str(path))


def fresh_copy(source, path, revision):
    if not path.exists():
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            target = Path(tmp) / "copy"
            target.mkdir()
            git(target, "init", "-q", "--template=", "-b", BRANCH)
            git(target, "fetch", "-q", "--no-tags", "--no-recurse-submodules",
                "--depth=1", source, revision)
            git(target, "switch", "-q", "-C", BRANCH, "FETCH_HEAD")
            verify_copy(target, revision)
            target.rename(path)
    verify_copy(path, revision)


def strict_value(text):
    from agent_runtime.io import loads
    value = loads(text)
    digest(value)  # Reject nonfinite or unencodable strings even inside arrays.
    return value


def model_records(store):
    state = store.state
    for key, entry in state.get("receipts", {}).items():
        if entry["kind"] != "model":
            continue
        r = store.read_receipt(key)
        q = r["request"]
        require(q["kind"] == "model" and r["output_hash"] == entry["output_hash"] and
                q["policy_hash"] == state["policy_hash"] and q["runtime_hash"] == state["runtime_hash"],
                "Model observation no longer matches controller ledger.")
        yield key, q, r["output"]


def full_sources(q):
    return {path: v["content"] for path, v in q["payload"]["sources"].items()
            if "content" in v and not v.get("excerpt")}


def confirm(phrase):
    require(sys.stdin.isatty() and sys.stdout.isatty(), "Use a private interactive terminal.")
    answer = input("Type '" + phrase + "' to confirm, or Enter to leave unchanged > ")
    require(answer.strip() == phrase, "No decision saved.")
