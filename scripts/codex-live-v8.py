#!/usr/bin/env python3
"""Start the V8 CLI from a private, verified local Git checkout."""
import os
import sys

# The downloadable launcher sets this literal to the reviewed PR commit.
# In a repository the source launcher follows that checkout's committed HEAD.
PIN = ""

if __name__ == "__main__":
    if sys.platform != "linux" or sys.version_info < (3, 11) or not os.getuid() or os.getuid() != os.geteuid():
        sys.exit("Use Linux/WSL with Python 3.11+ as your regular user.")
    if not (sys.flags.isolated and sys.flags.dont_write_bytecode and sys.flags.no_site):
        os.execv(sys.executable, [sys.executable, "-I", "-B", "-S", *sys.argv])

from contextlib import ExitStack
import fcntl
import hashlib
from pathlib import Path
import re
import stat
import subprocess
import tempfile


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def isolate(home):
    os.umask(0o077)
    for name in list(os.environ):
        if name.startswith(("PYTHON", "GIT_")) or name in {
                "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY", "AGENT_CONTROL_LAUNCHER"}:
            del os.environ[name]
    os.environ.update(GIT_OPTIONAL_LOCKS="0", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                      GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="file",
                      GIT_TERMINAL_PROMPT="0", GIT_ATTR_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1",
                      CODEX_HOME=str(home / ".codex-gitops49"))


def git(path, *args):
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                             "-c", "core.autocrlf=false", "-C", str(path), *args],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    require(not result.returncode, "Local Git failed. Check the checkout and fetch the reviewed PR commit first.")
    return result.stdout


def tree(root, revision):
    files = {}
    for entry in git(root, "ls-tree", "-rz", "--full-tree", revision).split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            require(kind == b"blob" and mode in (b"100644", b"100755"),
                    "Controller must contain only regular files. Symlinks and submodules are forbidden.")
            files[os.fsdecode(name)] = (mode == b"100755", oid.decode("ascii"))
    require({"experiments/__init__.py", "experiments/v8/__init__.py", "experiments/v8/cli.py"} <= files.keys(),
            "V8 CLI missing in the selected commit. Check the controller revision.")
    return files


def verify(root, revision):
    # Reject links even inside .git, and detect ignored or assume-unchanged
    # Python files independently of the Git index and its cached stat data.
    require(root.is_dir() and not root.is_symlink() and root.stat().st_uid == os.getuid()
            and stat.S_IMODE(root.stat().st_mode) == 0o700, "Expected a private controller directory.")
    actual = {}
    for path in root.rglob("*"):
        info = path.lstat()
        require(info.st_uid == os.getuid() and not info.st_mode & 0o022 and
                (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                "Unsafe controller entry. Inspect the private checkout.")
        if stat.S_ISREG(info.st_mode) and path.relative_to(root).parts[0] != ".git":
            data = path.read_bytes()
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
            actual[str(path.relative_to(root))] = (bool(info.st_mode & 0o100), blob)
    require((root / ".git").is_dir() and git(root, "rev-parse", "HEAD").strip() == revision.encode()
            and not git(root, "remote") and actual == tree(root, revision)
            and not git(root, "status", "--porcelain", "--ignored", "--untracked-files=all"),
            "Controller revision, remote or files changed. Inspect the private checkout.")


def controller_copy(home, work):
    root = work / "controller"
    source = home / "gitops-agent-control-plane" if PIN else Path(__file__).absolute().parents[1]
    require(not source.is_symlink() and not (source / ".git").is_symlink(), "Invalid source checkout.")
    revision = PIN or git(source, "rev-parse", "--verify", "HEAD^{commit}").decode("ascii").strip()
    require(re.fullmatch("[0-9a-f]{40}", revision), "Expected an exact controller commit.")
    if not root.exists():
        require((source / ".git").exists(), "Missing local source checkout.")
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            stage = Path(tmp) / "copy"
            stage.mkdir(mode=0o700)
            git(stage, "init", "-q", "--template=")
            git(stage, "fetch", "-q", "--no-tags", "--no-recurse-submodules", "--depth=1", str(source), revision)
            tree(stage, revision)  # Reject symlinks before any checkout.
            git(stage, "checkout", "-q", "--detach", revision)
            verify(stage, revision)
            stage.rename(root)
    else:
        verify(root, revision)
    return root, revision


def private_lock(work, stack):
    if len(sys.argv) == 1 or sys.argv[1] in ("prepare", "import-v8", "self-test") or {"-h", "--help"}.intersection(sys.argv[1:]):
        work.mkdir(mode=0o700, exist_ok=True)
    require(work.is_dir() and not work.is_symlink() and work.stat().st_uid == os.getuid()
            and stat.S_IMODE(work.stat().st_mode) == 0o700, "Use import-v8 or prepare first. V8 requires a private 0700 directory.")
    fd = os.open(work / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
            and not info.st_mode & 0o077, "Unsafe V8 lock.")
    try:
        fcntl.flock(fd, fcntl.LOCK_NB | fcntl.LOCK_EX)
    except BlockingIOError:
        raise SystemExit("Another V8 command is active.") from None
    require(not any(p.is_symlink() for p in work.iterdir()), "Unexpected link in the V8 directory.")
    if sys.argv[1:2] == ["prepare"] and not (work / "ready.json").exists():
        allowed = {".lock", "controller", "product", "baseline.json", "inputs"}
        require(all(p.name in allowed for p in work.iterdir()), "V8 directory already in use. Inspect before preparing.")


def launch():
    home = Path.home()
    require(home.is_absolute() and home == home.resolve(), "Use a real Linux home directory.")
    isolate(home)
    work = home / "gitops-codex49-v8-1"
    with ExitStack() as stack:
        try:
            private_lock(work, stack)
            controller, revision = controller_copy(home, work)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SystemExit(f"V8 bootstrap failed ({type(exc).__name__}). Check local Git and private paths.") from None
        sys.path.insert(0, str(controller))
        from experiments.v8.cli import main
        return main(work, controller, revision)


if __name__ == "__main__":
    sys.exit(launch())
