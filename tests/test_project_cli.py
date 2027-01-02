"""Public project workflow against disposable real Git and a protocol peer."""
from contextlib import redirect_stdout, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.io import atomic_json, read_json
from agent_runtime.project import Project
from agent_runtime.project_cli import main
from agent_runtime.service import RunService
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


def prepare_focused_suite(product):
    """Include two existing modules. Only the current run's new test may bypass the filters."""
    tests = product / "tests"
    (tests / "test_usage_current.py").write_text((tests / "test_base.py").read_text())
    (tests / "test_agentctl_previous.py").write_text("raise AssertionError('unselected module imported')\n")
    subprocess.run(["git", "add", "tests"], cwd=product, check=True)
    subprocess.run(["git", "commit", "-qm", "Add focused and unrelated tests"], cwd=product, check=True)
    return ["--test-pattern", "test_base.py", "--test-pattern", "test_usage_*.py", "--min-tests", "2"]


class ProjectRoutingTests(unittest.TestCase):
    """CLI contracts that also run in a minimal image without Git or a provider."""

    def test_diff_receives_only_the_selected_run(self):
        root = Path("state")
        key = "a" * 32
        with patch.object(Project, "root", return_value=root) as resolve, \
                patch("agent_runtime.project_cli.show_diff", autospec=True, return_value=0) as diff:
            self.assertEqual(main(["diff", "--run-id", key]), 0)
        resolve.assert_called_once_with(key)
        diff.assert_called_once_with(root)

    def test_json_limits_are_namespaced_and_requested_explicitly(self):
        state = {"policy": {"reasoning": {"kind": "codex", "codex_home": "/outside-product"}}}
        observation = {"status": "available", "windows": []}
        status = {"status": "RUNNING"}
        with patch.object(Project, "root", return_value=Path("state")), \
                patch("agent_runtime.project_cli.Store") as store, \
                patch("agent_runtime.project_cli.validate_authority"), \
                patch("agent_runtime.project_cli.read_limits", return_value=observation) as limits, \
                patch.object(RunService, "status", side_effect=status.copy):
            store.return_value.state = state
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main(["status", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue()), status)
            limits.assert_not_called()
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(main(["status", "--json", "--limits"]), 0)
            self.assertEqual(json.loads(out.getvalue()), dict(status, codex_limits=observation))
            limits.assert_called_once_with(state["policy"]["reasoning"])


@unittest.skipUnless(shutil.which("git"), "Git-backed workflow tests require git in the test image")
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

    def blocked_codex(self, *settings, tokens="320000"):
        self.isolated_test_peer()
        home = self.root / "codex"
        home.mkdir(mode=0o700)
        # Exercise the normal executable check even when CI has no Codex installed.
        (self.root / "codex-bin").mkdir()
        (self.root / "codex-bin" / "codex").symlink_to(sys.executable)
        self.enterContext(patch.dict(os.environ, PATH=str(self.root / "codex-bin") + os.pathsep + os.environ["PATH"]))
        self.invoke("init", "--allow", "app.py", "--image", IMAGE, "--codex-home", str(home),
                    "--tokens", tokens, *settings)
        _, head, config, goal, _ = self.project.inputs("Return two")
        with patch("agent_runtime.reasoning.Reasoning.preflight"):
            engine = self.project.start(config, goal, head)
        error = {"status_code": 429, "message": "PRIVATE_CLI_BODY", "retry_after": 240}
        event = json.dumps({"type": "turn.failed", "error": error}).encode()
        with patch("agent_runtime.reasoning.run", return_value=subprocess.CompletedProcess(
                [], 1, event, b"PRIVATE_CLI_STDERR")) as provider:
            self.assertEqual(engine.tick()["status"], "BLOCKED_POLICY")
            provider.assert_called_once()
        return self.project.root()

    def test_limit_observation_is_opt_in_separate_from_local_admission_and_private(self):
        root = self.blocked_codex()

        def snapshot():
            return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

        before = snapshot()
        self.assertFalse(any(b"PRIVATE_CLI" in data for data in before.values()))
        observation = {"status": "available", "ordinary_usage_allowed": None, "reached": None,
                       "windows": [{"name": "secondary", "used_percent": 10, "window_minutes": 10080,
                                    "resets_at": 1800000000}]}
        with patch("agent_runtime.project_cli.read_limits", return_value=observation) as query, \
                patch("agent_runtime.reasoning.run") as provider:
            local = json.loads(self.invoke("status", "--json"))
            self.assertNotIn("codex_limits", local)
            text = self.invoke("status")
            for part in ("turn.failed | structured field", "429", "Limit type unknown", "Local retry after",
                         "Bounded retry hint", "240 seconds", "retry --wait", "agentctl cancel",
                         "Local cooldown expiry does not establish quota renewal"):
                self.assertIn(part, text)
            self.assertNotIn("PRIVATE_CLI", text)
            self.assertIn("Unknown outcomes", self.invoke("usage"))
            query.assert_not_called()
            self.assertEqual(json.loads(self.invoke("status", "--limits", "--json")),
                             dict(local, codex_limits=observation))
            text = self.invoke("status", "--limits")
            self.assertIn("Codex secondary (7d)", text)
            self.assertIn("90% left", text)
            self.assertIn("Token admission", text)
            self.assertIn("Limit type unknown", text)
            self.assertEqual(json.loads(self.invoke("limits", "--json")), observation)
            query.return_value = {"status": "timeout"}
            self.assertIn("timeout", self.invoke("limits", expected=2))
            self.assertIn("BLOCKED_POLICY", self.invoke("status", "--limits"))
            provider.assert_not_called()
        self.assertEqual(snapshot(), before)

    def test_account_observation_before_first_run_never_executes_product_or_replaces_damaged_run(self):
        home = self.root / "home"
        home.mkdir()
        self.invoke("init", "--allow", "app.py", "--image", IMAGE, "--codex-home", str(home))
        observation = {"status": "available", "windows": [], "ordinary_usage_allowed": True, "reached": None}
        with patch("agent_runtime.project_cli.read_limits", return_value=observation) as query, \
                patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
            self.assertEqual(json.loads(self.invoke("limits", "--json")), observation)
            self.assertEqual(query.call_args.args[0]["codex_home"], str(home))
            self.assertFalse(self.project.current.exists())
            self.assertFalse((self.project.home / "runs").exists())
            self.project.current.symlink_to("dangling")
            self.invoke("limits", expected=2)
            self.project.current.unlink()
            settings = read_json(self.project.settings)
            settings["policy"]["product"] = "/wrong"
            atomic_json(self.project.settings, settings)
            self.invoke("limits", expected=2)
            query.assert_called_once()

    def test_limits_observes_older_runs_but_rejects_changed_authority(self):
        root = self.blocked_codex()
        path = root / "state.json"
        state = read_json(path)
        state["runtime_hash"] = "0" * 64
        atomic_json(path, state)
        before = path.read_bytes()
        text = self.invoke("status")
        for part in ("RUNTIME_CHANGED", "Saved stop", "MODEL_OUTCOME_UNKNOWN", "Local retry after",
                     "original agentctl status"):
            self.assertIn(part, text)
        self.assertNotIn("retry --wait", text)
        self.assertIsNone(RunService(root).explain()["next_action"])
        with patch("agent_runtime.project_cli.read_limits", return_value={"status": "login_required"}) as query:
            self.assertIn("login_required", self.invoke("limits", expected=2))
            self.assertEqual(path.read_bytes(), before)
            state["policy"]["reasoning"]["codex_home"] += "-changed"
            atomic_json(path, state)
            self.assertIn("authority", self.invoke("limits", expected=2).lower())
            query.assert_called_once()

    def test_wait_rechecks_the_decision_and_never_automatically_replaces_a_call(self):
        from agent_runtime.cooldown import COOLDOWN_FILE
        root = self.blocked_codex()
        state = (root / "state.json").read_bytes()

        def elapsed(seconds):
            self.assertTrue(0 < seconds <= 240)
            atomic_json(root / COOLDOWN_FILE, {"retry_at": 0, "strikes": 1})

        with patch("agent_runtime.terminal_review.time.sleep") as sleep, patch("agent_runtime.reasoning.run") as call, \
                patch("agent_runtime.terminal_review.read_limits", return_value={"status": "unavailable"}) as query:
            self.assertIn("cooldown", self.invoke("retry", expected=2))
            sleep.assert_not_called()
            sleep.side_effect = KeyboardInterrupt
            self.assertIn("Stopped", self.invoke("retry", "--wait", expected=130))
            query.assert_not_called()
            self.assertEqual((root / "state.json").read_bytes(), state)
            sleep.side_effect = elapsed
            self.assertIn("No action taken", self.invoke("retry", "--wait"))
            self.assertEqual((root / "state.json").read_bytes(), state)
            self.assertIn("Recorded retry-effect", self.invoke("retry", "--wait", answer="retry-effect"))
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(query.call_count, 2)
            call.assert_not_called()
        self.assertEqual(json.loads(self.invoke("usage", "--json"))["unknown_outcomes"], 1)

    def test_wait_stops_on_concurrent_owner_action(self):
        from agent_runtime.actions import action
        root = self.blocked_codex()
        with patch("agent_runtime.terminal_review.time.sleep", side_effect=lambda _: action(root, "pause")), \
                patch("agent_runtime.reasoning.run") as dispatch:
            text = self.invoke("retry", "--wait", answer="retry-effect", expected=2)
            self.assertIn("Decision changed", text)
            self.assertTrue(Store(root).state["paused"])
            dispatch.assert_not_called()

    def test_revise_requires_confirmation_and_fresh_approval_for_the_corrected_commit(self):
        self.isolated_test_peer()
        self.invoke(*self.setup, "--risk", "low")
        original = self.invoke("run", "Return two", answer="run", expected=2)
        self.assertIn("NEEDS_DECISION", original)
        service = RunService(self.project.root())
        old = service.decision()
        note = "Add a comment documenting the checked behavior."
        self.assertIn("No action", self.invoke("revise", note))
        # Losing the active pointer during confirmation must stop the action.
        pointer = self.project.current
        saved = pointer.with_suffix(".saved")

        def move_pointer(_):
            pointer.rename(saved)
            return "revise"

        with patch("builtins.input", side_effect=move_pointer), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(main(["revise", note, "--product", str(self.product)]), 2)
        saved.rename(pointer)
        self.assertEqual(service.decision(), old)
        self.assertIn("agentctl resume", self.invoke("revise", note, answer="revise"))
        self.assertEqual(service.decision()["phase"], "developer")
        self.assertIn("Cannot approve", self.invoke("approve", answer="approve", expected=2))
        self.assertIn("NEEDS_DECISION", self.invoke("resume", expected=2))
        self.assertNotEqual(service.decision()["head"], old["head"])
        diff = self.invoke("diff")
        self.assertIn(note, diff)
        self.assertIn("+# Rechecked after feedback", diff)
        self.invoke("approve", answer="approve")
        self.assertIn("Verified local merge", self.invoke("resume"))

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
        compact = self.invoke("approve", answer="yes")
        self.assertIn("No action", compact)
        self.assertIn("Changed files 2", compact)
        self.assertNotIn("return 2", compact)
        self.assertIn("return 2", self.invoke("approve", "--full"))
        self.assertIn("NEEDS_DECISION", self.invoke("status"))
        self.assertIn("requires a completed", self.invoke("export", "early", expected=2))
        self.invoke("approve", answer="approve")
        self.assertIn("Verified local merge", self.invoke("resume"))
        merge = json.loads(self.invoke("status", "--json"))["merge_sha"]
        usage = self.invoke("usage")
        self.assertIn("Token admission", usage)
        self.assertIn("architect", usage)
        self.assertIn("Reported tokens", usage)
        report = json.loads(self.invoke("usage", "--json"))
        self.assertGreater(report["recorded_calls"], 5)
        self.assertIsInstance(report["reported_tokens"], dict)
        self.assertNotIn("Reported tokens", self.invoke("status"))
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

    def test_patterns_preserve_generated_test_across_approval_and_resume(self):
        self.isolated_test_peer()
        self.invoke(*self.setup, *prepare_focused_suite(self.product), "--risk", "low")
        self.assertIn("Original tests 2 | failures 0 | errors 0", self.invoke("doctor"))
        self.assertIn("NEEDS_DECISION", self.invoke("run", "Return two", answer="run", expected=2))
        self.invoke("approve", answer="approve")
        self.assertIn("COMPLETED", self.invoke("resume"))
        state = Store(self.project.root()).state
        path, = state["policy"]["test_paths"]
        added = Path(path).stem + ".TASK1:test_value"
        selected = ["test_base.Baseline:test_positive", "test_usage_current.Baseline:test_positive"]
        task = state["archive"][0]
        self.assertEqual(task["baseline"]["junit"]["executed_identities"], selected)
        self.assertEqual(task["independent_baseline"]["junit"]["failed_identities"], [added])
        for phase in ("independent_baseline", "candidate_evidence", "postmerge_evidence"):
            self.assertEqual(task[phase]["junit"]["executed_identities"], sorted(selected + [added]), phase)

    def test_one_unmatched_pattern_stops_setup_even_if_another_matches(self):
        with patch("agent_runtime.reasoning.Reasoning.execute") as dispatch:
            output = self.invoke(*self.setup, "--test-pattern", "test_base.py",
                                 "--test-pattern", "test_typo_*.py", expected=2)
            self.assertIn("test_typo_*.py", output)
            self.assertFalse(self.project.settings.exists())
            dispatch.assert_not_called()

    def test_selected_nonstandard_module_at_root_cannot_be_editable(self):
        (self.product / "check_math.py").write_text((self.product / "tests/test_base.py").read_text())
        self.git("add", "check_math.py")
        self.git("commit", "-m", "Add root-level checks")
        flags = ["--tests", ".", "--test-pattern", "check_math.py"]
        output = self.invoke(*self.setup, *flags, "--allow", "check_math.py", expected=2)
        self.assertIn("existing tests", output)
        self.assertIn("check_math.py", output)
        self.assertFalse(self.project.settings.exists())
        self.invoke(*self.setup, *flags)

    def test_run_rechecks_every_saved_pattern_before_dispatch(self):
        self.invoke(*self.setup, *prepare_focused_suite(self.product))
        preview = self.invoke("run", "Return two", "--dry-run")
        self.assertIn("test_base.py", preview)
        self.assertIn("test_usage_*.py", preview)
        self.git("rm", "tests/test_usage_current.py")
        self.git("commit", "-m", "Remove the last usage module")
        with patch("agent_runtime.reasoning.Reasoning.execute") as dispatch:
            output = self.invoke("run", "Return two", answer="run", expected=2)
            self.assertIn("No tracked unittest module", output)
            self.assertIn("test_usage_*.py", output)
            self.assertFalse(self.project.current.exists())
            dispatch.assert_not_called()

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
                      ["--command", "python3 tools/test.py", "--junit", "results/*.xml",
                       "--test-file", "tests/test_custom.py", "--test-pattern", "test_base.py"],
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
