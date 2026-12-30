"""Private, read-only Codex account checks using a disposable stdio peer."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.codex_limits import read_limits


class CodexLimitsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home = self.root / "account"
        self.home.mkdir(mode=0o700)
        self.policy = {"kind": "codex", "argv": ["codex"], "codex_home": str(self.home)}
        self.environment = patch.dict(os.environ, PATH=str(self.root), PRIVATE_KEY="PRIVATE_VALUE")
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def simulate(self, response):
        with patch("agent_runtime.codex_limits._Connection") as start:
            client = start.return_value
            client.message.side_effect = [{"id": 1, "result": {}}, response]
            result = read_limits(self.policy)
            client.close.assert_called_once()
            self.assertNotIn("PRIVATE", json.dumps(result))
            return result

    def peer(self, body):
        path = self.root / "codex"
        path.write_text(f"#!{sys.executable} -S\n" + body)
        path.chmod(0o700)
        return read_limits(self.policy)

    def test_exact_handshake_ignores_notifications_and_retains_only_safe_fields(self):
        (self.home / "config.toml").write_text('[projects."/tmp/example"]\ntrust_level="trusted"\n')
        (self.home / "config.toml").chmod(0o600)
        result = self.peer(r'''
import json, os, sys
assert sys.argv[1] == "app-server" and "--stdio" in sys.argv and "--strict-config" in sys.argv
assert "PRIVATE_KEY" not in os.environ and os.getcwd() == os.environ["HOME"] != os.environ["CODEX_HOME"]
print("PRIVATE_STDERR", file=sys.stderr)
request = json.loads(input())
assert request["method"] == "initialize"
print(json.dumps({"id":request["id"], "result":{"userAgent":"PRIVATE"}}), flush=True)
assert json.loads(input()) == {"method":"initialized", "params":{}}
request = json.loads(input())
assert request == {"method":"account/rateLimits/read", "id":2}
print(json.dumps({"method":"account/rateLimits/updated","params":{"primary":{"usedPercent":100}}}))
print(json.dumps({"id":2, "result":{"accountId":"PRIVATE", "ordinaryUsageAllowed":False,
    "rateLimits":{"limitName":"PRIVATE","primary":{"usedPercent":80}},
    "rateLimitsByLimitId":{"codex":{"limitId":"codex", "rateLimitReachedType":"workspace_member_usage_limit_reached",
        "primary":{"usedPercent":0, "windowDurationMins":300, "resetsAt":1700000000},
        "secondary":{"usedPercent":10, "windowDurationMins":10080}, "credits":{"balance":"PRIVATE"}},
        "PRIVATE":{"primary":{"usedPercent":100}}}}}), flush=True)
''')
        self.assertEqual(result, {"status": "available", "ordinary_usage_allowed": False,
                                  "reached": "workspace_member_usage_limit_reached", "windows": [
            {"name": "primary", "used_percent": 0, "window_minutes": 300, "resets_at": 1700000000},
            {"name": "secondary", "used_percent": 10, "window_minutes": 10080, "resets_at": None}]})

    def test_windows_never_imply_admission_or_refusal(self):
        for percentage in (0, 100):
            bucket = {"primary": {"usedPercent": percentage}, "rateLimitReachedType": "PRIVATE"}
            result = self.simulate({"id": 2, "result": {"rateLimits": bucket}})
            self.assertIsNone(result["ordinary_usage_allowed"])
            self.assertIsNone(result["reached"])
            self.assertEqual(result["windows"], [{"name": "primary", "used_percent": percentage,
                                                  "window_minutes": None, "resets_at": None}])
        self.assertEqual(self.simulate({"id": 2, "result": {"rateLimits": {}}})["status"], "unavailable")
        result = self.simulate({"id": 2, "result": {"ordinaryUsageAllowed": True, "rateLimits": {}}})
        self.assertIs(result["ordinary_usage_allowed"], True)

    def test_invalid_snapshots_and_untrusted_frames_cannot_grant_admission(self):
        results = [{"rateLimits": {"primary": row}, "ordinaryUsageAllowed": True} for row in
                   ([], {}, {"usedPercent": False}, {"usedPercent": 101}, {"usedPercent": -1},
                    {"usedPercent": 10, "resetsAt": 10**30}, {"usedPercent": 2, "windowDurationMins": "PRIVATE"})]
        results.extend([[], {"ordinaryUsageAllowed": 1}, {"rateLimitsByLimitId": []},
                        {"rateLimits": {"limitId": "PRIVATE", "primary": {"usedPercent": 1}}}])
        bad = [{"id": 2, "result": value} for value in results]
        bad.extend([{"id": 2, "method": "PRIVATE"}, {"id": 2, "result": {}, "error": {}},
                    {"id": 3, "result": {}}, {"id": 2.0, "result": {}}])
        for response in bad:
            with self.subTest(response=response):
                self.assertEqual(self.simulate(response), {"status": "invalid_response", "windows": [],
                                                           "ordinary_usage_allowed": None, "reached": None})

    def test_provider_errors_never_expose_raw_details_or_attempt_login(self):
        error = {"code": -32600, "message": "codex account authentication required to read rate limits"}
        self.assertEqual(self.simulate({"id": 2, "error": error})["status"], "login_required")
        self.assertEqual(self.simulate({"id": 2, "error": {"message": "PRIVATE"}})["status"], "unavailable")

    def test_unsupported_adapters_and_untrusted_configuration_cannot_start(self):
        with patch("agent_runtime.codex_limits._Connection") as start:
            for changes in ({"kind": "command"}, {"argv": ["/tmp/codex"]}, {"argv": ["codex", "exec"]},
                            {"worker": {}}, {"argv": []}):
                self.assertEqual(read_limits(dict(self.policy, **changes))["status"], "unsupported")
            for text in ('[mcp_servers.custom]\ncommand="PRIVATE"', 'notify=["PRIVATE"]', 'bad='):
                (self.home / "config.toml").write_text(text)
                (self.home / "config.toml").chmod(0o600)
                self.assertEqual(read_limits(self.policy)["status"], "unsafe_home")
            (self.home / "config.toml").unlink()
            self.home.chmod(0o770)
            self.assertEqual(read_limits(self.policy)["status"], "unsafe_home")
            self.home.chmod(0o700)
            (self.home / "hooks.json").symlink_to(self.root / "missing")
            self.assertEqual(read_limits(self.policy)["status"], "unsafe_home")
            start.assert_not_called()

    def test_unavailable_cli_malformed_output_and_timeout_return_no_raw_data(self):
        self.assertEqual(read_limits(self.policy)["status"], "unavailable")
        for peer in ('print("PRIVATE")', 'print("PRIVATE" * 50000)', 'print(\'{"id":1,"id":1,"result":{}}\')'):
            self.assertEqual(self.peer(peer)["status"], "unavailable")
        with patch.dict("agent_runtime.codex_limits._BOUNDS", timeout_seconds=0.1):
            self.assertEqual(self.peer("import time\ntime.sleep(30)")["status"], "timeout")
