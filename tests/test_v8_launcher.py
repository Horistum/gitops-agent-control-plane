"""Offline launcher checks with local miniature Git repositories and a stub CLI."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest


LAUNCHER = Path(__file__).resolve().parents[1] / "scripts" / "codex-live-v8.py"
STUB = '''
import fcntl
import json
import os
from pathlib import Path
import sys


def main(work, controller, revision):
    assert isinstance(work, Path) and isinstance(controller, Path)
    assert Path(__file__) == controller / "experiments/v8/cli.py"
    assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
    assert not any(name in os.environ for name in (
        "GIT_DIR", "GIT_CONFIG_COUNT", "PYTHONPATH", "OPENAI_API_KEY", "GH_TOKEN"))
    assert os.environ["GIT_ALLOW_PROTOCOL"] == "file"
    with (work / ".lock").open("rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_NB | fcntl.LOCK_EX)
        except BlockingIOError:
            pass
        else:
            raise AssertionError("CLI must run under the exclusive lock")
    print(json.dumps([str(work), str(controller), revision, sys.argv]))
'''


@unittest.skipUnless(sys.platform == "linux" and os.getuid(), "requires an unprivileged Linux user")
class V8LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.source = self.home / "gitops-agent-control-plane"
        self.work = self.home / "gitops-codex49-v8-1"
        self.controller = self.work / "controller"
        self.script = self.source / "scripts" / LAUNCHER.name
        self.download = self.home / LAUNCHER.name
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file"}
        self.script.parent.mkdir(parents=True)
        shutil.copyfile(LAUNCHER, self.script)
        cli = self.source / "experiments/v8/cli.py"
        cli.parent.mkdir(parents=True)
        for folder in (cli.parent, cli.parent.parent):
            (folder / "__init__.py").touch()
        cli.write_text(STUB)
        (self.source / ".gitignore").write_text("__pycache__/\n")
        self.git("init", "-q", "--template=")
        self.pin = self.commit()
        self.pinned(self.pin)

    def git(self, *args, root=None):
        return subprocess.check_output(["git", "-c", "user.name=Example", "-c", "user.email=a@example.invalid",
                                        *args], cwd=root or self.source, env=self.env, text=True).strip()

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "snapshot")
        return self.git("rev-parse", "HEAD")

    def pinned(self, revision):
        self.download.write_text(self.script.read_text().replace('PIN = ""', f'PIN = "{revision}"'))

    def invoke(self, *args, script=None, success=True):
        script = script or self.download
        env = dict(self.env, GIT_DIR=str(self.home / "wrong"), GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath",
                   GIT_CONFIG_VALUE_0=str(self.home / "hooks"), PYTHONPATH=str(self.source),
                   OPENAI_API_KEY="test", GH_TOKEN="test")
        result = subprocess.run([sys.executable, str(script), *args], env=env, cwd=self.home, text=True,
                                capture_output=True, timeout=30)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = [str(self.work), str(self.controller), self.pin, [str(script), *args]]
            self.assertEqual(json.loads(result.stdout), expected)
        else:
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(result.stdout)
        return result.stderr

    def test_in_repo_help_works_from_a_clean_head_and_fails_after_revision_drift(self):
        self.invoke("--help", script=self.script)
        self.assertEqual(stat.S_IMODE(self.work.stat().st_mode), 0o700)
        self.assertEqual(self.git("status", "--porcelain", "--ignored"), "")
        self.assertFalse(self.git("remote", root=self.controller))
        self.assertFalse(self.git("status", "--porcelain", "--ignored", root=self.controller))
        (self.source / "changed").touch()
        self.commit()
        self.invoke("inspect", script=self.script, success=False)

    def test_pinned_launcher_ignores_newer_head_uncommitted_sources_and_hooks(self):
        hooks = self.home / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text('#!/bin/sh\ntouch "$HOME/hook-fired"\n')
        hook.chmod(0o700)
        self.git("config", "core.hooksPath", str(hooks))
        (self.source / "experiments/v8/cli.py").write_text("raise Exception('wrong commit')")
        self.commit()
        (self.source / "experiments/__init__.py").write_text("raise Exception('dirty tree')")
        before = (self.source / ".git/index").read_bytes()
        self.invoke("prepare")
        self.invoke("inspect", "--details")
        self.assertFalse((self.home / "hook-fired").exists())
        self.assertEqual(before, (self.source / ".git/index").read_bytes())
        self.assertEqual(self.git("rev-parse", "HEAD", root=self.controller), self.pin)
        self.assertFalse(self.git("remote", root=self.controller))

    def test_unsafe_work_lock_or_concurrent_writer_never_enters_cli(self):
        self.work.symlink_to(self.source)
        self.invoke("prepare", success=False)
        self.assertFalse((self.source / ".lock").exists())
        self.work.unlink()
        self.work.mkdir()
        self.work.chmod(0o755)
        self.invoke("prepare", success=False)
        self.work.chmod(0o700)
        lock = self.work / ".lock"
        lock.symlink_to(self.home / "missing")
        self.invoke("prepare", success=False)
        lock.unlink()
        lock.touch(mode=0o600)
        with lock.open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            self.assertIn("active", self.invoke("prepare", success=False))
        self.assertFalse(self.controller.exists())

    def test_unknown_revision_and_tracked_symlinks_never_install_a_controller(self):
        for revision in ("HEAD", "0" * 40):
            self.pinned(revision)
            self.invoke("prepare", success=False)
            self.assertFalse(self.controller.exists())
        (self.source / "link").symlink_to("experiments")
        self.pinned(self.commit())
        self.invoke("prepare", success=False)
        self.assertFalse(self.controller.exists())

    def test_changed_files_ignored_files_links_and_remotes_are_rejected(self):
        self.invoke("prepare")
        extra = self.controller / "__pycache__/extra.pyc"
        extra.parent.mkdir()
        extra.touch()
        self.invoke("inspect", success=False)
        extra.unlink()
        extra.symlink_to(self.download)
        self.invoke("inspect", success=False)
        extra.unlink()
        self.git("remote", "add", "local", str(self.source), root=self.controller)
        self.invoke("inspect", success=False)
        self.git("remote", "remove", "local", root=self.controller)
        self.git("update-index", "--assume-unchanged", "experiments/v8/cli.py", root=self.controller)
        (self.controller / "experiments/v8/cli.py").write_text(STUB + "\n")
        self.invoke("inspect", success=False)


if __name__ == "__main__":
    unittest.main()
