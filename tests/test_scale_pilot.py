"""Public pilot command, Git effects and owner-controlled live preparation."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.controller import Controller
from agent_runtime.git import GitRepository
from agent_pilot import cli as pilot

CLI = pilot.ROOT / "scripts" / "agentctl"
IMAGE = "docker.io/library/python@sha256:" + "a" * 64


class ScalePilotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pilot test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def invoke(self, *args, ok=True, env=None):
        result = subprocess.run([CLI, *args], cwd=self.root, env=env, text=True,
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_operational_replay_keeps_two_independent_git_histories(self):
        run = self.root / "private run"
        index = self.root / "outside.index"
        index.write_bytes(b"untouched")
        config = self.root / "gitconfig"
        config.write_text("[commit]\n gpgSign = true\n")
        env = dict(os.environ, GIT_INDEX_FILE=str(index), GIT_CONFIG_GLOBAL=str(config),
                   GIT_DIR=str(self.root / "outside.git"), GIT_WORK_TREE=str(self.root))
        output = self.invoke("pilot", "--keep", run, env=env)
        self.assertIn("Original CLI prints 1", output)
        self.assertIn("Merged CLI prints 0", output)
        self.assertIn("BLOCKED_POLICY", output)
        self.assertEqual(index.read_bytes(), b"untouched")
        self.assertFalse((self.root / "outside.git").exists())
        self.assertEqual(run.stat().st_mode & 0o077, 0)
        source = GitRepository(run / "product", "main")
        base = source.resolve("main")
        self.assertEqual(source.text("status", "--porcelain"), "")
        self.assertEqual(set(source.tree(base)), set(pilot.PRODUCT_FILES))
        good, bad = Controller(run / "fix"), Controller(run / "blocked")
        self.assertEqual((good.state["status"], bad.state["status"]), ("COMPLETED", "BLOCKED_POLICY"))
        task, = good.state["archive"]
        test = "ReplicaCount:test_explicit_zero"
        self.assertEqual(task["independent_baseline"]["junit"]["failed_identities"], [test])
        merge = good.repo.resolve("main")
        self.assertEqual(good.repo.parents(merge), [base, task["head"]])
        self.assertEqual(good.repo.changed(base, merge), ["replicas.py", "tests/test_replica_zero.py"])
        self.assertEqual(good.repo.read(merge, "replicas.py"),
                         source.read(base, "replicas.py").replace(b"return count or 1", b"return count"))
        for key in ("candidate_evidence", "postmerge_evidence"):
            report = task[key]["junit"]
            self.assertIn(test, report["executed_identities"])
            self.assertEqual(len(report["executed_identities"]), 4)
            self.assertEqual(report["skipped_identities"], [])
        self.assertEqual(bad.repo.resolve("main"), base)
        self.assertEqual(bad.repo.text("rev-list", "--all", "--count"), "1")
        edit = bad.task["proposal"]["edits"][1]
        self.assertEqual(edit["path"], pilot.PRODUCTION)
        self.assertEqual(json.loads(edit["content"])["spec"]["replicas"], 0)
        self.assertEqual(json.loads(bad.repo.read(base, pilot.PRODUCTION))["spec"]["replicas"], 3)
        # A success or a denial for the wrong reason must fail the demonstration.
        with patch.dict(task["postmerge_evidence"], head=task["head"]):
            with self.assertRaisesRegex(ValueError, "postmerge_evidence"):
                pilot.verify_merge(good, base)
        with patch.dict(bad.state, reason="Another policy failure"):
            with self.assertRaisesRegex(ValueError, "protected production"):
                pilot.verify_block(bad, base)
        self.invoke("pilot", "--keep", run, ok=False)
        self.assertEqual(Controller(run / "fix").repo.resolve("main"), merge)

    def test_keep_refuses_a_dangling_link_and_the_bundled_sample(self):
        target = self.root / "private"
        link = self.root / "link"
        link.symlink_to(target)
        self.assertIn("Choose a new directory", self.invoke("pilot", "--keep", link, ok=False))
        self.assertFalse(target.exists())
        with self.assertRaisesRegex(ValueError, "Choose a new directory"):
            pilot.destination(pilot.EXAMPLE / "product" / "new-trial")

    def test_prepare_uses_only_provider_and_image_without_running_them(self):
        dest, owner = self.root / "live", self.root / "owner.json"
        marker = self.root / "adapter.called"
        argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        reasoning = {"kind": "command", "protocol": 2, "model": "owner", "codex_home": "",
                     "argv": argv, "check_argv": argv, "timeout": 30}
        owner.write_text(json.dumps({"reasoning": reasoning, "auto_merge_ceiling": "high",
                                     "allowed_paths": ["**"], "product": "/ignored",
                                     "execution": {"kind": "podman", "image": IMAGE, "commands": [argv]},
                                     "publication": {"kind": "github"}}))
        args = ("pilot", "--prepare", dest, "--provider-policy", owner)
        self.invoke(*args)
        self.assertFalse(marker.exists())
        policy = json.loads((dest / "policy.json").read_text())
        self.assertEqual(policy["reasoning"], reasoning)
        self.assertEqual(policy["product"], str(dest / "product"))
        self.assertEqual(policy["allowed_paths"], ["replicas.py"])
        self.assertIn("deploy/**", policy["protected_paths"])
        self.assertEqual(policy["execution"]["kind"], "podman")
        self.assertEqual(policy["execution"]["image"], IMAGE)
        self.assertEqual(policy["execution"]["commands"], [["python3", "tools/test.py"]])
        self.assertEqual(policy["publication"]["kind"], "local")
        self.assertEqual(policy["auto_merge_ceiling"], "none")
        self.assertEqual(json.loads((dest / "goal.json").read_text())["auto_merge_ceiling"], "none")
        self.invoke("run", "plan", "--policy", dest / "policy.json", "--goal", dest / "goal.json")
        self.invoke(*args, ok=False)
        self.assertFalse(marker.exists())

    def test_prepare_rejects_ambiguous_modes_and_unprepared_execution(self):
        dest, owner = self.root / "live", self.root / "owner.json"
        args = ("pilot", "--prepare", dest, "--provider-policy", owner)
        template = json.loads((pilot.ROOT / "examples/operational/policy.codex.example.json").read_text())
        for kind, image in (("trusted-local", ""), ("podman", "python:latest"),
                            ("podman", template["execution"]["image"])):
            with self.subTest(kind=kind, image=image):
                template["execution"].update(kind=kind, image=image)
                owner.write_text(json.dumps(template))
                self.invoke(*args, ok=False)
                self.assertFalse(dest.exists())
        self.invoke("pilot", "--prepare", dest, ok=False)
        self.invoke("pilot", "--provider-policy", owner, ok=False)
        self.invoke(*args, "--image", IMAGE, ok=False)
        self.invoke(*args, "--keep", dest, ok=False)
        self.assertFalse(dest.exists())
