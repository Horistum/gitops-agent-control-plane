"""Public project workflow against disposable real Git and a protocol peer."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import atomic_json, read_json
from agent_runtime.project import Project
from agent_runtime.project_cli import main
from agent_runtime.store import Store
from agent_runtime.verification import Verification
from runtime_support import ROOT, build_product, policy


IMAGE = "example.invalid/product@sha256:" + "a" * 64
CLI = ROOT / "scripts" / "agentctl"


def profile(product, image):
    config = policy(product)
    peer = [sys.executable, str(ROOT / "tests/runtime_fixtures/project_provider.py")]
    config["reasoning"].update(argv=peer, check_argv=peer)
    config["execution"].update(kind="podman", image=image)
    return config


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="owner space ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.product = self.root / "product"
        build_product(self.product)
        self.profile = self.root / "provider.json"
        atomic_json(self.profile, profile(self.product, IMAGE))
        env = patch.dict(os.environ, XDG_STATE_HOME=str(self.root / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.project = Project(self.product)
        self.setup = ["init", "--allow", "app.py", "--provider-policy", str(self.profile)]
        self.git = lambda *args: subprocess.check_output(["git", "-C", self.product, *args], text=True).strip()

    def invoke(self, *args, answer="", expected=0):
        with patch("builtins.input", return_value=answer), redirect_stdout(StringIO()) as out, \
                redirect_stderr(StringIO()) as err:
            code = main([*args, "--product", str(self.product)])
        result = out.getvalue() + err.getvalue()
        self.assertEqual(code, expected, result)
        return result

    def isolated_test_peer(self):
        # Only the trusted fixture product is allowed to run on the test host.
        original = Verification.command

        def command(verification, argv, root):
            self.assertEqual(verification.config["kind"], "podman")
            return original(Verification({"kind": "trusted-local", "timeout": 30}), argv, root)

        for name, value in (("command", command), ("preflight", lambda _: {"kind": "podman"})):
            mock = patch.object(Verification, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def test_end_to_end_and_historical_export_with_unchanged_source(self):
        self.isolated_test_peer()
        self.invoke(*self.setup, "--tokens", "600000")
        self.assertIn("Original tests 1", self.invoke("doctor"))
        base = self.git("rev-parse", "HEAD")
        output = self.invoke("run", "Return two", "--one", answer="run", expected=2)
        self.assertIn("baseline", output)
        self.assertIn("unfinished", self.invoke("run", "other", expected=2))
        self.assertIn("NEEDS_DECISION", self.invoke("resume", expected=2))
        status = json.loads(self.invoke("status", "--json"))
        key = status["run_id"]
        self.assertIn(key, self.invoke("history"))
        self.assertIn("return 2", self.invoke("diff"))
        self.assertIn("No action", self.invoke("approve", answer="yes"))
        self.assertIn("NEEDS_DECISION", self.invoke("status"))
        self.assertIn("requires a completed", self.invoke("export", "early", expected=2))
        self.invoke("approve", answer="approve")
        self.assertIn("Verified local merge", self.invoke("resume"))
        merge = json.loads(self.invoke("status", "--json"))["merge_sha"]
        self.assertIn("Token admission", self.invoke("usage"))
        self.assertIn("architect", self.invoke("usage"))
        self.assertGreater(json.loads(self.invoke("usage", "--json"))["recorded_calls"], 5)
        self.invoke("run", "Return two again", answer="run", expected=2)
        self.invoke("reject", answer="reject")
        self.assertIn("CANCELLED", self.invoke("status"))
        self.assertIn(key, self.invoke("status", "--run-id", key))
        (self.product / "app.py").write_text("uncommitted")
        self.assertIn(merge, self.invoke("export", "agent/output", "--run-id", key))
        self.assertEqual(self.git("rev-parse", "agent/output"), merge)
        self.assertIn("return 2", self.git("show", "agent/output:app.py"))
        self.assertEqual((self.product / "app.py").read_text(), "uncommitted")
        self.assertEqual(self.git("rev-parse", "HEAD"), base)
        self.assertIn("never overwritten", self.invoke("export", "main", "--run-id", key, expected=2))
        self.assertIn("never overwritten", self.invoke("export", "agent/output", "--run-id", key, expected=2))
        self.assertIn("full local run", self.invoke("diff", "--run-id", "..", expected=2))

    def test_custom_command_and_junit_and_reconfigure_do_not_change_active_run(self):
        self.isolated_test_peer()
        self.invoke(*self.setup, "--command", "python3 tools/test.py", "--junit", "results/*.xml",
                    "--test-file", "tests/test_custom.py", "--protect", "tools", "--risk", "low")
        result = self.invoke("run", "Make value return 2", "--accept", "value() == 2", answer="run", expected=2)
        before = Store(self.project.root()).state
        self.assertEqual(before["status"], "NEEDS_DECISION", result)
        self.assertEqual(before["goal"]["items"][0]["acceptance"][0]["text"], "value() == 2")
        self.assertEqual(before["policy"]["protected_paths"], ["tools/**"])
        self.invoke(*self.setup, "--replace")
        self.assertEqual(Store(self.project.root()).state, before)
        self.invoke("cancel", answer="cancel")
        self.assertIn("CANCELLED", self.invoke("status"))

    def test_offline_preview_requires_no_login_model_or_podman_and_ignores_product_modules(self):
        (self.product / "agent_runtime.py").write_text("raise Exception('product module imported')")
        self.git("add", "agent_runtime.py")
        self.git("commit", "-m", "Product module name collision")
        for args in (["init", "--allow", "app.py", "--image", IMAGE],
                     ["run", "--dry-run", "Změň návratovou hodnotu na 2."]):
            result = subprocess.run([CLI, *args], cwd=self.product, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(IMAGE, result.stdout)
        self.assertFalse(self.project.current.exists())
        self.assertFalse(self.project.home.stat().st_mode & 0o077)
        self.assertFalse(self.project.settings.stat().st_mode & 0o077)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("No action", self.invoke("run", "Test goal"))
        self.assertFalse(self.project.current.exists())
        self.assertIn("already initialized", self.invoke(*self.setup, expected=2))

    def test_invalid_configuration_or_broken_baseline_cannot_dispatch(self):
        self.isolated_test_peer()
        for flags in (["--allow", "tests"], ["--model-calls", "1"], ["--command", "python3 test.py"],
                      ["--test-file", "tests/test_base.py"], ["--protect", "app.py"],
                      ["--tokens", "100"], ["--test-file", "../test.py"]):
            self.invoke(*self.setup, *flags, expected=2)
            self.assertFalse(self.project.settings.exists())
        self.invoke(*self.setup, "--min-tests", "500")
        with patch("agent_runtime.reasoning.Reasoning.execute") as dispatch:
            self.assertIn("Fix the baseline", self.invoke("run", "Goal", answer="run", expected=2))
            self.assertFalse(self.project.current.exists())
            dispatch.assert_not_called()
        (self.product / "untracked").touch()
        self.assertIn("clean checkout", self.invoke("run", "Goal", "--dry-run", expected=2))

    def test_private_project_and_scope_guards(self):
        self.invoke(*self.setup)
        self.project.home.chmod(0o755)
        self.assertIn("private directory", self.invoke("status", expected=2))
        self.project.home.chmod(0o700)
        with patch.dict(os.environ, XDG_STATE_HOME=str(self.product / "state")):
            self.assertIn("outside", self.invoke(*self.setup, expected=2))
        with patch.dict(os.environ, GIT_DIR=str(self.root)):
            self.assertIn("clean shell", self.invoke("status", expected=2))
        settings = read_json(self.project.settings)
        settings["policy"]["auto_merge_ceiling"] = "low"
        atomic_json(self.project.settings, settings)
        self.assertIn("owner-approved", self.invoke("run", "Goal", expected=2))
