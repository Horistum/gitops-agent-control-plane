"""GitHub's API and Git over real HTTP connections that break in ordinary ways.

Only an answer may decide anything. A connection that breaks off is an outage, whether
or not the request took effect, and the same step can then be repeated.
"""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import request

from agent_runtime.git import GitRepository
from agent_runtime.github import GitHub, NoRedirect
from agent_runtime.io import Closed, Unavailable, run
from runtime_support import build_product

PUBLICATION = {"repository": "owner/product", "token_env": "TRANSPORT_TEST_TOKEN",
               "required_checks": [{"name": "tests", "app_id": 15368}]}


class Peer(BaseHTTPRequestHandler):
    """Sends server.answer to API requests, and speaks Git's HTTP protocol for everything else."""
    def log_message(self, *_):
        pass

    def reply(self, status, body=b"", *, length=None, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        self.wfile.write(body)

    def git(self, *args, data=b""):
        # Nothing of the operator's Git configuration may change what this server does.
        environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.run(["git", *args, str(self.server.repository)], input=data, env=environment,
                              capture_output=True, check=True).stdout

    def do_GET(self):
        if self.path.startswith("/repos/"):
            return self.server.answer(self) if self.server.answer else None  # None closes the connection.
        if self.server.fault == "unavailable":
            return self.reply(503)
        if self.server.fault == "silent":
            return self.connection.recv(1)  # Nothing comes any more. This waits until the client gives up.
        service = self.path.partition("?service=")[2]
        title = f"# service={service}\n"
        self.reply(200, f"{len(title) + 4:04x}{title}0000".encode() + self.git(
            service.removeprefix("git-"), "--stateless-rpc", "--advertise-refs"),
            Content_Type=f"application/x-{service}-advertisement")

    def do_POST(self):
        data, fault = self.rfile.read(int(self.headers["Content-Length"])), self.server.fault
        service = self.path.rpartition("/")[2]
        if fault in {"lost", "refused"}:
            return self.reply(502) if fault == "refused" else None
        report = self.git(service.removeprefix("git-"), "--stateless-rpc", data=data)
        if fault == "unanswered":
            return None
        self.reply(200, report[:len(report) // 2] if fault == "cut" else report, length=len(report),
                   Content_Type=f"application/x-{service}-result")


class Loopback(request.HTTPSHandler):
    """Leads requests for api.github.com to the peer."""
    def __init__(self, port):
        super().__init__()
        self.port = port

    def https_open(self, req):
        return self.do_open(lambda _, **options: HTTPConnection("127.0.0.1", self.port, **options), req)


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
        self.server.answer = self.server.fault = None
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        environment = patch.dict(os.environ, {"TRANSPORT_TEST_TOKEN": "transport-test-token",
                                              "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"})
        environment.start()
        self.addCleanup(environment.stop)


class ClientTests(TransportTests):
    def ask(self, answer, question=lambda client: client.pull(7)):
        self.server.answer = answer
        client = GitHub(PUBLICATION, "main")
        client.opener = request.build_opener(request.ProxyHandler({}), Loopback(self.port), NoRedirect())
        return question(client)

    def test_an_answer_that_never_becomes_readable_json_is_an_outage(self):
        def half_a_chunk(peer):
            peer.send_response(200)
            peer.send_header("Transfer-Encoding", "chunked")
            peer.end_headers()
            peer.wfile.write(b'c8\r\n{"number":')

        answers = {
            "half a chunk": half_a_chunk,
            "no answer": None,
            "half an answer": lambda peer: peer.reply(200, b'{"number":', length=200),
            "a page of a gateway": lambda peer: peer.reply(200, b"<html>Bad gateway</html>"),
            "an empty body": lambda peer: peer.reply(200),
            "another encoding": lambda peer: peer.reply(200, b'{"number":7,"title":"\xe9"}'),
            "a name twice": lambda peer: peer.reply(200, b'{"number":7,"number":7}'),
            "endless nesting": lambda peer: peer.reply(200, b"[" * 200_000),
            "a gateway error": lambda peer: peer.reply(502)}
        for name, answer in answers.items():
            with self.subTest(name), self.assertRaises(Unavailable):
                self.ask(answer)
        self.assertEqual(self.ask(lambda peer: peer.reply(200, b'{"number":7}')), {"number": 7})

    def test_a_refusal_is_an_answer_and_names_its_status(self):
        for status, headers in ((401, {}), (404, {}), (302, {"Location": "https://example.invalid"})):
            with self.subTest(status), self.assertRaises(Closed) as caught:
                self.ask(lambda peer: peer.reply(status, b"{}", **headers))
            self.assertEqual((caught.exception.code, caught.exception.details), ("GITHUB_REFUSED", {"http_status": status}))

    def test_a_missing_token_is_an_outage_and_asks_nothing(self):
        def unexpected(peer):
            raise AssertionError("asked without a token")

        with patch.dict(os.environ):
            del os.environ["TRANSPORT_TEST_TOKEN"]
            with self.assertRaises(Unavailable) as caught:
                self.ask(unexpected)
        self.assertEqual(caught.exception.code, "CREDENTIALS_UNAVAILABLE")

    def test_an_answer_without_what_was_asked_is_an_outage(self):
        head = "a" * 40
        for question, *bodies in (
                (lambda client: client.pull(7), [], None, "7", {}, {"number": "7"}),
                (lambda client: client.checks(head), [], None, {}, {"check_runs": None}, {"check_runs": {}}),
                (lambda client: client.find("agent/one"), None, "7", {}),
                (lambda client: client.preflight(), [], None)):
            for body in bodies:
                with self.subTest(body), self.assertRaises(Unavailable):
                    self.ask(lambda peer: peer.reply(200, json.dumps(body).encode()), question)
        with self.assertRaisesRegex(Closed, "another pull request"):  # This one is a contradiction.
            self.ask(lambda peer: peer.reply(200, b'{"number":8}'))
        self.assertFalse(self.ask(lambda peer: peer.reply(200, b'{"check_runs":[]}'), lambda client: client.checks(head))["passed"])
        self.assertIsNone(self.ask(lambda peer: peer.reply(200, b"[]"), lambda client: client.find("agent/one")))


class GitTests(TransportTests):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        build_product(root / "product")
        self.server.repository = root / "remote.git"
        for name in ("remote.git", "run.git"):
            run(["git", "clone", "--bare", str(root / "product"), str(root / name)])
        self.remote, self.repo = (GitRepository(root / name, "main") for name in ("remote.git", "run.git"))
        self.remote.text("config", "http.receivepack", "true")
        self.repo.text("remote", "set-url", "origin", f"http://127.0.0.1:{self.port}/remote.git")
        self.base = self.repo.resolve("main")

    def candidate(self, name, parent=None):
        return self.repo.commit(parent or self.base, [{"path": "app.py", "content": f"def value():\n    return {name!r}\n",
            "delete": False, "expected_sha256": self.hash("app.py", parent or self.base)}], name, allowed=["*"], protected=[])

    def hash(self, path, revision):
        return self.repo.context(revision, [path], 100_000)[path]["sha256"]

    def test_a_push_that_breaks_off_is_an_outage_and_can_be_repeated(self):
        for fault, arrives in (("lost", False), ("refused", False), ("unanswered", True), ("cut", True),
                               ("unavailable", False)):
            with self.subTest(fault):
                head = self.candidate(fault)
                self.server.fault = fault
                with self.assertRaises(Unavailable) as caught:
                    self.repo.publish_branch("agent/" + fault, head)
                self.assertEqual(caught.exception.code, "GIT_REMOTE_UNAVAILABLE")
                self.server.fault = None
                shown = self.remote.command("rev-parse", "--verify", "refs/heads/agent/" + fault, check=False)
                self.assertEqual(shown.returncode == 0, arrives)
                self.repo.publish_branch("agent/" + fault, head)
                self.assertEqual(self.remote.resolve("refs/heads/agent/" + fault), head)

    def test_a_rejected_push_is_an_answer(self):
        first, second = self.candidate("first"), self.candidate("second")
        self.repo.publish_branch("agent/one", first)
        with self.assertRaises(Closed) as caught:
            self.repo.publish_branch("agent/one", second)  # not a descendant of the published commit
        self.assertEqual((caught.exception.code, caught.exception.details["exit_code"]), ("GIT_PUSH_REFUSED", 1))
        self.assertIn("update refs/heads/agent/one: [rejected]", str(caught.exception))
        self.remote.text("config", "receive.hideRefs", "refs/heads/agent/two")
        with self.assertRaises(Closed) as caught:
            self.repo.publish_branch("agent/two", second)  # the remote itself rejects this name
        self.assertEqual(caught.exception.code, "GIT_PUSH_REFUSED")
        self.assertIn("update refs/heads/agent/two: [remote rejected] (", str(caught.exception))
        self.assertEqual(self.remote.resolve("refs/heads/agent/one"), first)

    def test_an_answer_that_decides_nothing_is_shown(self):
        self.remote.text("update-ref", "refs/heads/agent", self.base)  # No branch can be named agent/one beside it.
        with self.assertRaisesRegex(Unavailable, r"refs/heads/agent/one: \[remote rejected\] \(") as caught:
            self.repo.publish_branch("agent/one", self.candidate("one"))
        self.assertEqual(caught.exception.code, "GIT_REMOTE_UNAVAILABLE")

    def test_a_push_publishes_nothing_but_the_attempt_branch(self):
        self.repo.text("config", "push.followTags", "true")  # an ordinary setting of an operator
        self.repo.text("-c", "user.name=O", "-c", "user.email=o@localhost", "tag", "-a", "private", "-m", "mine", self.base)
        self.repo.publish_branch("agent/one", self.candidate("one"))
        self.assertEqual(self.remote.text("tag"), "")

    def test_a_branch_that_the_remote_does_not_have_is_an_answer(self):
        self.assertIn(self.base.encode(), self.repo.remote("ls-remote", "origin", "refs/heads/main"))
        self.assertEqual(self.repo.remote("ls-remote", "origin", "refs/heads/trunk"), b"")

    def test_a_fetch_without_an_answer_is_an_outage(self):
        self.assertEqual(self.repo.remote_base(), self.base)
        for fault in ("unavailable", "silent"):
            self.server.fault = fault
            with self.subTest(fault), self.assertRaises(Unavailable) as caught, \
                    patch("agent_runtime.git.run", lambda argv, **options: run(argv, **{**options, "timeout": 2})):
                self.repo.remote_base()
            self.assertEqual(caught.exception.code, "GIT_REMOTE_UNAVAILABLE")
        self.server.fault = None
        with self.assertRaises(Unavailable):
            self.repo.fetch_merge("0" * 39 + "1")  # GitHub may know the commit a moment later


if __name__ == "__main__":
    unittest.main()
