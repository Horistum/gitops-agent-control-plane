"""Reject stale launchers and unexpected flags before any provider or Podman work."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest


class PinnedLauncher(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = Path(__file__).resolve().parents[1] / "scripts/history_trials/pinned.sh"
        self.launch = self.home / "launch"
        self.launch.write_bytes(self.source.read_bytes())
        self.env = dict(HOME=str(self.home), PATH="/usr/bin:/bin", GIT_CONFIG_NOSYSTEM="1")

    def invoke(self, *args):
        return subprocess.run(["bash", str(self.launch), *args], env=self.env, cwd=self.home,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)

    def test_rejects_an_implicit_or_extended_grant(self):
        result = self.invoke("--help")
        self.assertEqual(result.returncode, 0)
        self.assertIn("preflight only", result.stdout)
        for args in ([], ["repo", "sha", "product", "base", "--allow-private-merge"],
                     ["repo", "sha", "product", "base", "--start", "--start"]):
            result = self.invoke(*args)
            self.assertEqual(result.returncode, 2)
            self.assertIn("Usage", result.stderr)
        self.assertEqual(list(self.home.iterdir()), [self.launch])

    @unittest.skipIf(os.geteuid() == 0, "Launcher requires a regular user")
    def test_wrong_launcher_is_refused_before_configuration_or_generation(self):
        def git(*args):
            return subprocess.check_output(["git", *args], env=self.env, cwd=self.home, text=True).strip()
        git("init", "-q", "--template=")
        script = self.home / "scripts/history_trials/pinned.sh"
        script.parent.mkdir(parents=True)
        script.write_bytes(self.source.read_bytes())
        git("add", "scripts")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "Pin")
        head = git("rev-parse", "HEAD")
        args = [str(self.home), head, str(self.home), head, "--start"]
        self.assertIn("Set CODEX_HOME", self.invoke(*args).stderr)
        self.launch.write_bytes(self.source.read_bytes() + b"\n")
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Use the launcher from the selected controller commit", result.stderr)
        self.assertEqual(git("rev-parse", "HEAD"), head)
