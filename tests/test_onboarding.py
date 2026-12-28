"""Owner-controlled setup with a disposable product and offline provider doubles."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.cli import main
from agent_runtime.controller import Controller
from agent_runtime.io import read_json
from agent_runtime.planning import delivery_plan
from agent_runtime.service import RunService
from runtime_support import ROOT, build_product, policy


IMAGE = "example.invalid/product@sha256:" + "a" * 64


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="setup with spaces ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.product = self.root / "product"
        build_product(self.product)
        self.output = self.root / "private trial"
        self.owner = self.root / "provider.json"
        self.profile = policy(self.product)
        self.profile["execution"].update(kind="podman", image=IMAGE)
        self.owner.write_text(json.dumps(self.profile))
        self.flags = [
            "--non-interactive", "--product", str(self.product), "--output", str(self.output),
            "--provider-policy", str(self.owner), "--source", "app.py", "--test-file", "tests/test_task_1.py",
            "--protect", "tools/**", "--command", "python3 tools/test.py", "--junit", "results/*.xml",
            "--objective", "Change the return value", "--acceptance", "Calling value() must return 2.",
        ]

    def invoke(self, flags, expected=0):
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(["init", *flags])
        self.assertEqual(code, expected, out.getvalue() + err.getvalue())
        return out.getvalue() + err.getvalue()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.product, *args], text=True).strip()

    def test_setup_keeps_only_configured_provider_and_image_and_never_calls_them(self):
        self.git("branch", "-m", "stable/v2")
        marker = self.root / "called"
        argv = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]
        provider = dict(kind="command", protocol=2, argv=argv, check_argv=argv, timeout=30,
                        model="owner-model", codex_home="",
                        credentials={"MODEL_API_KEY": {"kind": "env", "name": "OWNER_MODEL_KEY"}})
        self.profile.update(reasoning=provider, allowed_paths=["**"], auto_merge_ceiling="high",
                            publication={"kind": "github", "repository": "unused"})
        self.profile["execution"]["commands"] = [argv]
        self.owner.write_text(json.dumps(self.profile))
        index = (self.product / ".git/index").read_bytes()
        with patch.dict(os.environ, GIT_DIR=str(self.root / "ignore"), GIT_WORK_TREE=str(self.root),
                        GIT_INDEX_FILE=str(self.root / "ignore.index"), OWNER_MODEL_KEY="never-copy-me"):
            output = self.invoke([*self.flags, "--context", "tests/test_base.py", "--min-tests", "4",
                                  "--command", 'runner "group name"', "--risk", "high"])
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "ignore.index").exists())
        self.assertEqual((self.product / ".git/index").read_bytes(), index)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("owner approval for plan and merge", output)
        self.assertIn(self.git("rev-parse", "HEAD"), output)
        self.assertEqual({p.name for p in self.output.iterdir()}, {"policy.json", "goal.json"})
        for path in [self.output, *self.output.iterdir()]:
            self.assertFalse(path.stat().st_mode & 0o077)
        config, goal = read_json(self.output / "policy.json"), read_json(self.output / "goal.json")
        self.assertNotIn("never-copy-me", output + json.dumps([config, goal]))
        self.assertEqual(config["reasoning"], provider)
        self.assertEqual(config["base_branch"], "stable/v2")
        self.assertEqual(config["execution"]["commands"], [["python3", "tools/test.py"], ["runner", "group name"]])
        self.assertEqual(config["execution"]["min_tests"], 4)
        self.assertEqual(config["execution"]["image"], IMAGE)
        self.assertEqual(config["publication"]["kind"], "local")
        self.assertEqual(config["allowed_paths"], ["app.py"])
        self.assertEqual(config["test_paths"], ["tests/test_task_1.py"])
        self.assertEqual(config["protected_paths"], ["tools/**"])
        self.assertEqual(goal["items"][0]["context"], ["app.py", "tests/test_base.py"])
        self.assertEqual(config["auto_merge_ceiling"], "none")
        self.assertEqual(goal["auto_merge_ceiling"], "none")
        self.assertTrue(delivery_plan(config, goal)["items"][0]["work_approval"])
        self.assertIn("new output directory", self.invoke(self.flags, 2))

    def test_interactive_source_launcher_prompts_and_produces_executable_plan(self):
        self.profile["reasoning"] = dict(kind="codex", argv=["codex"], model="",
                                         codex_home=str(self.root / "owner"), timeout=60)
        self.owner.write_text(json.dumps(self.profile))
        answers = [str(self.product), str(self.output), str(self.owner), "app.py", "", "README.md", "",
                   "tests/test_new.py", "tools/**", "", "python3 tools/test.py", "", "results/*.xml", "",
                   "Change the return value", "Calling value() must return 2."]
        cli = ROOT / "scripts/agentctl"
        proc = subprocess.run([cli, "init"], cwd=ROOT, input="\n".join(answers) + "\n",
                              text=True, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doctor = next(line for line in proc.stdout.splitlines() if line.startswith("./scripts/agentctl run doctor"))
        args = shlex.split(doctor)[3:]
        result = subprocess.check_output([cli, "run", "plan", *args, "--format", "json"], cwd=ROOT, text=True)
        self.assertTrue(json.loads(result)["items"][0]["merge_approval"])
        self.assertEqual(read_json(self.output / "policy.json")["reasoning"], self.profile["reasoning"])

    def test_local_profile_requires_model_and_image_without_contacting_server(self):
        profile = read_json(ROOT / "examples/operational/provider.local.example.json")
        profile["execution"]["image"] = IMAGE
        profile["reasoning"]["model"] = "   "
        self.owner.write_text(json.dumps(profile))
        self.assertIn("reasoning.model", self.invoke(self.flags, 2))
        self.assertFalse(self.output.exists())
        profile["reasoning"]["model"] = "local-code-model"
        self.owner.write_text(json.dumps(profile))
        with patch("agent_runtime.reasoning.Reasoning.preflight", side_effect=AssertionError):
            self.invoke(self.flags)
        self.assertEqual(read_json(self.output / "policy.json")["reasoning"], profile["reasoning"])

    def test_local_owner_lifecycle_with_real_git_and_trusted_test_peer(self):
        self.invoke(self.flags)
        config = read_json(self.output / "policy.json")
        self.assertEqual(config["execution"]["kind"], "podman")
        # Only the test peer and checked-in fixture execute directly on this host.
        config["execution"].update(kind="trusted-local", image="")
        state = self.output / "run"
        engine = Controller.start(state, config, read_json(self.output / "goal.json"), trusted_local=True)
        service = RunService(state)
        base = self.git("rev-parse", "HEAD")
        for _ in range(50):
            if engine.tick()["status"] != "RUNNING":
                break
        decision = service.decision()
        self.assertEqual(decision["status"], "NEEDS_DECISION", decision.get("reason"))
        self.assertTrue(decision["approvable"])
        self.assertEqual(engine.repo.resolve("main"), base)
        service.approve(decision["binding"], decision["decision_hash"])
        engine = Controller.resume(state)
        for _ in range(50):
            if engine.tick()["status"] != "RUNNING":
                break
        self.assertEqual(engine.state["status"], "COMPLETED", engine.state.get("reason"))
        merged = engine.repo.resolve("main")
        self.assertEqual(engine.repo.parents(merged), [base, decision["head"]])
        self.assertEqual(engine.repo.changed(base, merged), ["app.py", "tests/test_task_1.py"])
        self.assertEqual(self.git("rev-parse", "HEAD"), base)

    def test_invalid_or_ambiguous_envelopes_do_not_create_output(self):
        link = self.root / "alias"
        link.symlink_to(self.product, target_is_directory=True)
        cases = [
            ("--product", str(self.product / "tests")), ("--output", str(link / "private")),
            ("--source", "missing.py"), ("--source", "app.*"), ("--source", "../escape"),
            ("--source", "tools/test.py"), ("--source", " "), ("--context", "missing.py"),
            ("--test-file", "tests/test_base.py"), ("--test-file", "tools/new_test.py"),
            ("--test-file", "tests"), ("--test-file", "app.py/new"),
            ("--test-file", ".github/new"), ("--test-file", "tests/*"),
            ("--junit", "../out.xml"), ("--junit", "**/*.py"), ("--junit", "tests/test_task_1.py"),
            ("--junit", "tests"), ("--junit", "results/**test.xml"),
            ("--command", "'unfinished"), ("--model-calls", "4"), ("--min-tests", "0"),
        ]
        for option, value in cases:
            with self.subTest(option=option, value=value):
                self.invoke([*self.flags, option, value], 2)
                self.assertFalse(self.output.exists())
                self.assertFalse((self.product / "private").exists())
        with patch("builtins.input", side_effect=EOFError):
            self.assertIn("cancelled", self.invoke([], 2))
        with patch("builtins.input", side_effect=AssertionError):
            self.assertIn("--product", self.invoke(["--non-interactive"], 2))

    def test_unprepared_provider_and_unusable_checkout_are_rejected(self):
        for kind, image in [("trusted-local", ""), ("podman", "image:latest"),
                            ("podman", "image@sha256:" + "0" * 64)]:
            self.profile["execution"].update(kind=kind, image=image)
            self.owner.write_text(json.dumps(self.profile))
            self.invoke(self.flags, 2)
        self.profile["execution"].update(kind="podman", image=IMAGE)
        self.profile["reasoning"]["kind"] = "private-malformed-value"
        self.owner.write_text(json.dumps(self.profile))
        self.assertNotIn("private-malformed-value", self.invoke(self.flags, 2))
        self.owner.write_text("invalid json")
        self.invoke(self.flags, 2)
        pending = self.product / "local-change"
        pending.write_text("untracked")
        self.assertIn("clean checkout", self.invoke(self.flags, 2))
        pending.unlink()
        self.git("checkout", "--quiet", "--detach")
        self.assertIn("detached", self.invoke(self.flags, 2))
        self.assertFalse(self.output.exists())
