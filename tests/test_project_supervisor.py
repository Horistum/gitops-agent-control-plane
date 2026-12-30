"""Detached local runs use the same controller, writer exclusion and owner holds."""
from contextlib import chdir
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from agent_runtime.io import Busy, Closed, atomic_json, locked, read_json
from agent_runtime.project_supervisor import _ProjectService, check_background, start_background, supervisor_active
from agent_runtime.service import RunService
from agent_runtime.store import Store
from agent_runtime.supervisor import supervise
import test_project_cli as fixtures


class ActiveSupervisorTests(unittest.TestCase):
    def test_read_only_probe_uses_the_lock_and_ignores_stale_health(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(supervisor_active(root))
            self.assertFalse(list(root.iterdir()))
            atomic_json(root / "health.json", {"state": "running"})
            with locked(root / "supervisor"):
                self.assertTrue(supervisor_active(root))
                self.assertTrue(supervisor_active(root))
            self.assertFalse(supervisor_active(root))
            path = root / "supervisor" / "writer.lock"
            path.unlink()
            path.symlink_to(root / "health.json")
            with self.assertRaises(Closed):
                supervisor_active(root)
            self.assertEqual(read_json(root / "health.json"), {"state": "running"})


@unittest.skipUnless(shutil.which("git"), "Needs a temporary Git repository")
class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.ProjectTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.isolated_test_peer()
        self.case.invoke(*self.case.setup)

    def start_project(self, *, review=False):
        project = self.case.project
        _, head, config, goal, _ = project.inputs("PRIVATE_GOAL")
        # A local, trusted peer deliberately stops discovery. No Podman, provider
        # login or external network access is needed in the subprocess.
        peer = self.case.root / "peer.py"
        peer.write_text(
            "import json, sys\n"
            "request = json.load(sys.stdin)\n"
            "assert request['input']['phase'] == 'discovery'\n"
            "json.dump(dict(verdict='blocked', summary='PRIVATE_PROVIDER', risk='low',\n"
            "    requested_files=[], findings=[], acceptance_evidence=[], selected_item='TASK-1'), sys.stdout)\n")
        config["reasoning"]["argv"] = [sys.executable, str(peer)]
        config["limits"]["tokens"] = dict(total=320000, overhead=10000, output_reserve=2000, limits={})
        config["project_workflow"]["review_code"] = review
        self.root = project.start(config, goal, head).root

    def wait_for(self, predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.05)
        self.fail("Supervisor did not reach the expected state")

    def stop(self, pid):
        if supervisor_active(self.root):
            os.kill(pid, signal.SIGTERM)
            self.wait_for(lambda: not supervisor_active(self.root))

    def test_detached_session_holds_without_redispatch_or_sensitive_health_data(self):
        self.start_project()
        product = self.case.product
        marker = self.case.root / "unsafe-import"
        for module in ("agent_runtime", "sitecustomize"):
            (product / f"{module}.py").write_text(f"open({str(marker)!r}, 'w').close()\n")
        with chdir(product), patch.dict(os.environ, PYTHONPATH=str(product), PYTHONHOME=str(product)):
            pid = start_background(self.root)
        self.addCleanup(self.stop, pid)
        self.assertEqual(os.getsid(pid), pid)
        self.assertTrue(supervisor_active(self.root))
        with self.assertRaises(Busy):
            start_background(self.root)
        health = self.root / "health.json"
        self.wait_for(lambda: health.exists() and read_json(health)["state"] == "waiting")
        self.assertFalse(marker.exists())
        self.assertIn("PRIVATE_PROVIDER", Store(self.root).state["reason"])
        self.assertEqual(read_json(health)["observed"]["status"], "BLOCKED_POLICY")
        self.assertEqual(read_json(health)["observed"]["model_calls"], 1)
        self.stop(pid)
        self.assertEqual(read_json(health)["state"], "stopped")
        self.assertNotIn("PRIVATE", health.read_text())
        self.assertNotIn(str(product), health.read_text())
        self.assertEqual(Store(self.root).state["model_calls"], 1)

    def test_startup_rechecks_binding_and_times_out_before_any_call(self):
        self.start_project()
        for setting, value in [("check_background", lambda _: "wrong"), ("START_TIMEOUT", 0)]:
            with self.subTest(setting=setting), patch("agent_runtime.project_supervisor." + setting, value):
                with self.assertRaisesRegex(Closed, "startup failed"):
                    start_background(self.root)
                self.assertFalse(supervisor_active(self.root))
                self.assertEqual(Store(self.root).state["model_calls"], 0)
        with locked(self.root):
            with self.assertRaises(Busy):
                start_background(self.root)
        self.assertFalse(supervisor_active(self.root))
        self.assertEqual(Store(self.root).state["model_calls"], 0)

    def test_preexisting_review_checkpoint_cannot_be_bypassed(self):
        self.start_project(review=True)
        with self.assertRaisesRegex(Closed, "--review-code"):
            start_background(self.root)
        self.assertFalse((self.root / "supervisor").exists())
        with self.assertRaisesRegex(Closed, "--review-code"):
            supervise(self.root, max_ticks=1, wait=lambda _: None)
        self.assertEqual(Store(self.root).state["model_calls"], 0)

    def test_persistent_project_supervisor_sanitizes_state_and_checks_pointer(self):
        self.start_project()
        result = supervise(self.root, max_ticks=1, wait=lambda _: None)
        self.assertEqual(result["status"], "BLOCKED_POLICY")
        self.assertEqual(result["model_calls"], 1)
        self.assertNotIn("PRIVATE", (self.root / "health.json").read_text())
        atomic_json(self.case.project.current, {"run": "f" * 32})
        with self.assertRaisesRegex(Closed, "current"):
            supervise(self.root, max_ticks=1, wait=lambda _: None)
        self.assertEqual(Store(self.root).state["model_calls"], 1)

    def test_owner_budget_increase_preserves_binding_and_continue_releases_the_next_tick(self):
        self.start_project()
        owner = RunService(self.root)
        owner.act("pause", owner.decision()["decision_hash"])
        binding = check_background(self.root)
        service = _ProjectService(self.root, binding)
        with locked(self.root):
            self.assertEqual(service.tick()["outcome"], "busy")
        pid = start_background(self.root)
        self.addCleanup(self.stop, pid)
        health = self.root / "health.json"
        self.wait_for(lambda: health.exists() and read_json(health)["state"] == "waiting")
        self.assertEqual(service.status()["model_calls"], 0)
        self.case.invoke("budget", "--tokens", "340000", answer="increase 340000")
        self.assertEqual(service.status()["model_calls"], 0)
        self.assertEqual(owner.usage()["token_budget"]["limit"], 340000)
        owner.act("continue", owner.decision()["decision_hash"])
        self.wait_for(lambda: service.status()["status"] == "BLOCKED_POLICY")
        self.assertEqual(service.status()["model_calls"], 1)
        self.stop(pid)
        store = Store(self.root)
        store.state["policy_hash"] = "0" * 64
        store.save()
        with self.assertRaisesRegex(Closed, "identity changed"):
            service.tick()

    def test_only_the_current_verified_project_can_start(self):
        self.start_project()
        check_background(self.root)
        with patch("agent_runtime.project_supervisor.subprocess.Popen") as spawn:
            atomic_json(self.case.project.current, {"run": "0" * 32})
            with self.assertRaises(Closed):
                start_background(self.root)
            atomic_json(self.case.project.current, {"run": self.root.name})
            store = Store(self.root)
            store.state["policy"]["limits"]["model_calls"] += 1
            store.save()
            with self.assertRaises(Closed):
                start_background(self.root)
            spawn.assert_not_called()
