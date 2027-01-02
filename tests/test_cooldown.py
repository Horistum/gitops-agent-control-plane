"""Offline Codex failure classification and restart-safe rate-limit holds."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agent_runtime.cooldown import Cooldown, codex_failure
from agent_runtime.diagnostics import describe
from agent_runtime.io import Closed, Unavailable
from agent_runtime.reasoning import Reasoning


class CodexDiagnosticTests(unittest.TestCase):
    def test_cli_errors_and_nested_fields_are_reduced_to_safe_values(self):
        for event in (
            {"type": "error", "message": "You've hit your usage limit. Retry-After: 84"},
            {"type": "turn.failed", "error": {"code": "rate_limit_exceeded", "retry_after": 84}},
            {"type": "turn.failed", "error": {"status": 429, "headers": {"retry-after": "84"}}},
            {"type": "error", "error": "Too many requests. Retry-After=84"},
        ):
            with self.subTest(event=event):
                event["debug"] = "PRIVATE_PAYLOAD"
                data = b"not-json\n" + json.dumps(event).encode()
                result = codex_failure(data, b"PRIVATE_STDERR\nRetry-After: 11")
                self.assertEqual((result["category"], result["retry_after"]), ("RATE_LIMIT", 84))
                self.assertEqual(result["source"], event["type"])
                self.assertNotIn("PRIVATE", json.dumps(result))

    def test_stderr_and_bounded_retry_after(self):
        for text, expected in (("4", 4), ("0", None), ("00" * 5000 + "8", 8),
                               ("9" * 5000, 3600), ("-12", None), ("12.5", None),
                               ("42s", None), ("Wed, 21 Oct 2015 07:28:00 GMT", None)):
            result = codex_failure(b"", b"HTTP 429\r\nRetry-After: " + text.encode())
            self.assertEqual(result.get("retry_after"), expected)
            self.assertEqual(result["category"], "RATE_LIMIT")

    def test_explicit_relative_retry_hints_round_up_without_copying_provider_text(self):
        examples = [
            ({"retryAfterMs": 60001}, 61), ({"headers": {"retry-after-ms": "999"}}, 1),
            ({"retry_after_ms": True}, None), ({"retryAfterSeconds": "90"}, 90),
            ({"message": "Please try again in 1.25 minutes."}, 75),
            ({"message": "Retry in 0.1s"}, 1), ({"message": "Retry in 5.2 seconds"}, 6),
            ({"message": "Retry in 1201ms"}, 2), ({"message": "Retry in 300 minutes"}, 3600),
            ({"message": "Retry in 1m 12s"}, None), ({"message": "Try again at 14:31 UTC"}, None),
            ({"message": "Retry in 10s", "retry_after_ms": 122001}, 123),
            ({"message": "Retry in 75.5s", "retry_after": 25}, 76),
        ]
        for error, delay in examples:
            with self.subTest(error=error):
                error = dict(error, status=429, debug="PRIVATE")
                event = json.dumps({"type": "turn.failed", "error": error}).encode()
                diagnostic = codex_failure(event, b"")
                self.assertEqual(diagnostic.get("retry_after"), delay)
                self.assertEqual(diagnostic["limit_kind"], "unspecified")
                self.assertNotIn("PRIVATE", json.dumps(diagnostic))
        self.assertNotIn("retry_after", codex_failure(b"", b"HTTP 401. Retry in 42s."))

    def test_malformed_events_and_model_content_are_never_diagnostics(self):
        data = (b'\xff\n[]\nnull\n{"type":[]}\n{"type":"error","type":"error","message":"429"}\n'
                b'{"type":"item.completed","item":{"text":"HTTP 429 Retry-After: 55"}}\n'
                b'{"type":"turn.failed","error":{"metadata":{"message":"rate limited"}}}\n'
                + b"[" * 2000 + b"\n" + b"8" * 6000)
        self.assertEqual(codex_failure(data, b"\xff"),
                         {"category": "UNKNOWN", "source": "turn.failed", "evidence": "none"})

    def test_distinct_failures_do_not_imply_rate_limit(self):
        self.assertEqual(codex_failure(b"", b"HTTP 503\nRetry-After: 429"),
                         {"category": "SERVER", "retry_after": 429, "source": "stderr",
                          "http_status": 503, "evidence": "http_message"})
        for message, category in ((b"HTTP 401", "AUTH"), (b"dns error", "NETWORK"),
                                  (b"timed out", "TIMEOUT"), (b"HTTP 503", "SERVER"),
                                  (b"context_length_exceeded", "CONTEXT_LIMIT"),
                                  (b"unrecognized", "UNKNOWN")):
            with self.subTest(message=message):
                result = codex_failure(b"", message)
                self.assertEqual(result["category"], category)
                self.assertEqual(result["source"], "stderr")
                self.assertNotIn("limit_kind", result)
                self.assertNotIn("retry_after", result)
                if message.startswith(b"HTTP"):
                    self.assertEqual(result["http_status"], int(message.split()[1]))
                    self.assertEqual(result["evidence"], "http_message")
                else:
                    self.assertEqual(result["evidence"], "none" if category == "UNKNOWN" else "inferred")

    def test_explicit_http_does_not_identify_which_limit_was_hit(self):
        prefix = "exceeded retry limit, last status: 429 Too Many Requests"
        for suffix in ("", ". Try again later. If this keeps happening, check your provider's rate limits."):
            message = prefix + suffix
            data = json.dumps({"type": "turn.failed", "error": {"message": message}}).encode()
            self.assertEqual(codex_failure(data, b"warning: rate_limit_exceeded"),
                             {"source": "turn.failed", "category": "RATE_LIMIT", "http_status": 429,
                              "limit_kind": "unspecified", "evidence": "http_message"})

    def test_short_status_with_a_reason_preserves_cooldown_without_inventing_a_quota(self):
        for message in ("429 rate limit", "429 Too Many Requests", "429 rate-limit"):
            event = json.dumps({"type": "error", "message": message}).encode()
            self.assertEqual(codex_failure(event, b""),
                             {"source": "error", "category": "RATE_LIMIT", "http_status": 429,
                              "limit_kind": "unspecified", "evidence": "http_message"})
        for message in ("429 records", "line 429", "429 rate limits documented"):
            event = json.dumps({"type": "error", "message": message}).encode()
            self.assertEqual(codex_failure(event, b"")["category"], "UNKNOWN")

    def test_machine_fields_outrank_messages_and_generic_error_types(self):
        for key in ("status", "status_code", "statusCode", "http_status"):
            error = {key: "429", "code": "insufficient_quota", "type": "rate_limit_exceeded",
                     "message": "PRIVATE. HTTP 401", "headers": {"Authorization": "PRIVATE"}}
            result = codex_failure(json.dumps({"type": "turn.failed", "error": error}).encode(), b"")
            self.assertEqual(result, {"category": "RATE_LIMIT", "source": "turn.failed",
                                      "provider_code": "insufficient_quota", "limit_kind": "quota",
                                      "http_status": 429, "evidence": "structured"})
        for code, expected in (("rate_limit_exceeded", "rate"), ("usage_limit_reached", "quota")):
            data = json.dumps({"type": "error", "code": code, "message": "PRIVATE"}).encode()
            self.assertEqual(codex_failure(data, b"")["limit_kind"], expected)
        self.assertEqual(codex_failure(b'{"type":"error","status":429,"message":"quota exhausted"}',
                                       b"")["limit_kind"], "unspecified")
        self.assertEqual(codex_failure(b"", b"You've hit your usage limit."),
                         {"source": "stderr", "category": "RATE_LIMIT", "limit_kind": "quota",
                          "evidence": "inferred"})

    def test_reconnect_errors_and_informational_numbers_cannot_override_the_final_result(self):
        early = b'{"type":"error","message":"HTTP 429 Retry-After: 500"}\n'
        end = b'{"type":"turn.failed","error":{"status_code":401,"message":"quota exceeded"}}'
        self.assertEqual(codex_failure(early + end, b"rate_limit_exceeded"),
                         {"source": "turn.failed", "evidence": "structured", "category": "AUTH",
                          "http_status": 401})
        self.assertEqual(codex_failure(early + b'{"type":"turn.completed"}', b"")["category"], "UNKNOWN")
        for text in (b"review rate limits at https://example.invalid", b"429 records", b"line 429",
                     b"usage limit: 500", b"HTTP 400: unknown field rate_limit_exceeded"):
            with self.subTest(message=text):
                self.assertEqual(codex_failure(b"", text)["category"], "UNKNOWN")


class CooldownTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "hold.json"
        self.now = 1234.125

    def cooldown(self):
        return Cooldown(self.path, clock=lambda: self.now)

    def test_codex_failure_holds_the_next_preparation_without_replaying(self):
        cfg = {"kind": "codex", "argv": [sys.executable], "model": "",
               "codex_home": str(self.path.parent), "timeout": 30}
        event = b'{"type":"error","message":"HTTP 429 PRIVATE_BODY Retry-After: 122"}'
        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code), patch("agent_runtime.reasoning.run") as dispatch:
                dispatch.return_value = subprocess.CompletedProcess([], exit_code, event, b"PRIVATE_STDERR")
                client = Reasoning(cfg)
                client.cooldown = self.cooldown()
                client.prepare()
                with self.assertRaises(Unavailable) as caught:
                    client.execute({"phase": "discovery"})
                diagnostic = describe(exc=caught.exception)
                self.assertEqual(diagnostic["details"]["category"], "RATE_LIMIT")
                self.assertEqual(diagnostic["details"]["retry_hint_seconds"], 122)
                self.assertEqual(caught.exception.retry_after, 122)
                self.assertNotIn("PRIVATE_", json.dumps(diagnostic))
                with self.assertRaises(Closed):
                    client.prepare()
                dispatch.assert_called_once()
                client.cooldown.success()

    def test_check_is_read_only_and_respects_the_exact_deadline(self):
        self.cooldown().check()
        self.assertFalse(self.path.exists())
        diagnostic = {"category": "RATE_LIMIT", "retry_after": 215, "raw": "PRIVATE_DATA"}
        self.assertEqual(self.cooldown().failed(diagnostic), 215)
        before = self.path.read_bytes()
        self.assertNotIn(b"PRIVATE_DATA", before)
        self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        self.now += 214.875
        with self.assertRaises(Closed) as caught:
            self.cooldown().check()
        self.assertEqual(caught.exception.code, "CODEX_COOLDOWN")
        self.assertEqual(caught.exception.details,
                         {"category": "RATE_LIMIT", "retry_after": 1, "retry_at": 1450})
        self.assertEqual(self.path.read_bytes(), before)
        self.now += 0.125
        self.cooldown().check()

    def test_exponential_backoff_survives_restarts_until_success(self):
        for expected in [60, 120, 240, 480, 960, 1920, 3600, 3600]:
            self.cooldown().check()
            delay = self.cooldown().failed({"category": "RATE_LIMIT"})
            self.assertEqual(delay, expected)
            self.now += delay
        self.cooldown().success()
        self.cooldown().success()
        self.assertEqual(self.cooldown().failed({"category": "RATE_LIMIT"}), 60)

    def test_other_failures_neither_create_nor_remove_a_hold(self):
        self.assertEqual(self.cooldown().failed({"category": "UNKNOWN", "retry_after": 999}), 0)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.cooldown().failed({"category": "RATE_LIMIT", "retry_after": 10**9}), 3600)
        self.assertEqual(self.cooldown().failed({"category": "AUTH"}), 0)
        self.now += 10
        self.assertEqual(self.cooldown().failed({"category": "RATE_LIMIT"}), 3590)

    def test_bad_state_does_not_allow_a_dispatch_or_leak_data(self):
        for raw in (b"PRIVATE_DATA", b"[]" * 300, b"null", b'{"strikes":true,"retry_at":0}',
                    b'{"strikes":1,"retry_at":1e999}', b'{"strikes":-3,"retry_at":0}'):
            self.path.write_bytes(raw)
            with self.assertRaises(Closed) as caught:
                self.cooldown().check()
            self.assertEqual(caught.exception.code, "CODEX_COOLDOWN_INVALID")
            self.assertNotIn("PRIVATE_DATA", str(caught.exception))
            self.assertEqual(self.path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
