"""One delivery over a GitHub double, disturbed at any contact with the outside.

A contact is one HTTP exchange with GitHub or one git fetch/push. HTTP passes through
the production client, git through a real bare repository. The run is opened again from
disk before every step, so each step is also a restart. Two things are replaced: the model
and the container, because the product tests run on this machine.
"""
import atexit
import contextlib
import functools
from http.client import RemoteDisconnected
from io import BytesIO
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

TESTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [path for path in (str(TESTS.parent), str(TESTS)) if path not in sys.path]

from agent_runtime.actions import action  # noqa: E402
from agent_runtime.controller import Controller  # noqa: E402
from agent_runtime.decisions import decision_document  # noqa: E402
from agent_runtime.explain import explanation_document  # noqa: E402
from agent_runtime.git import GitRepository  # noqa: E402
from agent_runtime.github import GitHub  # noqa: E402
from agent_runtime.io import Closed, Unavailable, atomic_json, digest, run  # noqa: E402,F401
from agent_runtime.store import Store  # noqa: E402
from agent_runtime.usage import usage_report  # noqa: E402,F401
from agent_runtime.verification import Verification  # noqa: E402
from github_double import GitHubDouble, Refused  # noqa: E402,F401
from runtime_support import InProcessProvider, build_product, goal, policy  # noqa: E402

os.environ["DELIVERY_TEST_TOKEN"] = "delivery-test-token"
PUBLICATION = {"kind": "github", "repository": "owner/product", "token_env": "DELIVERY_TEST_TOKEN",
               "required_checks": [{"name": "tests", "app_id": 15368}]}
ORIGIN = "https://github.com/owner/product.git"
FAULTS = {
    "drop-before": "the request gets lost",
    "drop-after": "the request is carried out, the answer gets lost",
    "base": "another commit reaches the base branch first",
    "base+drop-before": "another commit reaches the base branch, then the request gets lost",
    "base+drop-after": "the answer gets lost and another commit reaches the base branch",
    "died+base": "the controller dies after the request and another commit reaches the base branch",
    "refuse": "the other side refuses the request",
    "older": "GitHub shows the pull request as it was before its last push, merge or closing",
    "empty": "the request is carried out, and GitHub answers with an empty JSON object",
}
KILLED, FATAL = "kill -KILL $$", "exit 128"  # Git ends with 128 whatever breaks in it, and also for an unknown commit.


def verification(configuration):
    """The same commands and limits without a container."""
    return Verification({**configuration, "kind": "trusted-local"})


class Died(BaseException):
    """The controller process ends here, without another instruction."""


class WatchedRepository(GitRepository):
    """The run repository. Its contacts with origin can be disturbed."""
    def __init__(self, delivery):
        super().__init__(delivery.run / "product.git", "main")
        self.delivery = delivery

    def command(self, *args, check=True, **kwargs):
        if args[0] not in {"fetch", "push"}:
            self.delivery.processes += bool(self.delivery.github.merges)
            if self.delivery.broken and self.delivery.processes == self.delivery.broken[0]:
                ending, self.delivery.broken = self.delivery.broken[1], None
                return run(["sh", "-c", ending], check=check)
            return super().command(*args, check=check, **kwargs)

        def lose():
            if args[0] == "push" and self.delivery.gateway:
                # Over HTTP a push that breaks off ends like this, with the exit code of a rejected one.
                return run(["sh", "-c", "echo Done; echo 'error: RPC failed; HTTP 502' >&2; exit 1"], check=check)
            lost = tuple("/nonexistent.git" if arg == "origin" else arg for arg in args)
            return GitRepository.command(self, *lost, check=check, **kwargs)

        def refuse():
            if args[0] == "fetch":
                return lose()
            # A server reports its own breakdown in the same way as a rule that forbids the push.
            report = "!\\t" + args[-1] + "\\t[remote rejected] (Internal Server Error)\\nDone\\n"
            return run(["sh", "-c", f"printf '{report}'; exit 1"], check=check)

        return self.delivery.contact("git " + args[0],
                                     lambda: GitRepository.command(self, *args, check=check, **kwargs), lose, refuse)


class Delivery:
    def __init__(self, directory, *, provider=None, spelling="owner/product", local=False, gateway=False):
        self.directory, self.run = Path(directory), Path(directory) / "run"
        self.remote = GitRepository(self.directory / "remote.git", "main")
        self.github = GitHubDouble(self.remote, "Owner/Product")  # the canonical spelling
        self.provider = provider or InProcessProvider()
        self.publication = {**PUBLICATION, "repository": spelling}
        self.local, self.now, self.moves = local, 1_000_000, 0
        self.contacts, self.plan = [], []
        self.down = False  # every exchange gets lost
        self.gateway = gateway  # a lost exchange looks like HTTP 502 instead of a dropped connection
        self.writes, self.last_write = 0, None  # the controller dies "before" or "after" this durable write
        self.processes, self.broken = 0, None  # the local Git process with this number after the merge ends like this
        self.stopped = None  # why settle() found no way forward

    @classmethod
    def start(cls, directory, *, files=None, spec=None, two=False, **kwargs):
        """A new run whose product has these additional files."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        delivery = cls(directory, **kwargs)
        product, remote = directory / "product", directory / "remote.git"
        build_product(product, two=two)
        for name, content in (files or {}).items():
            path = product / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content if isinstance(content, bytes) else content.encode())
        if files:
            run(["git", "-C", str(product), "add", "--all"])
            run(["git", "-C", str(product), "commit", "--message", "More files"])
        run(["git", "clone", "--bare", str(product), str(remote)])
        run(["git", "-C", str(product), "remote", "add", "origin", ORIGIN])
        rules = policy(product)
        if not delivery.local:
            rules.update(publication=delivery.publication, execution={
                **rules["execution"], "kind": "podman", "image": "tests@sha256:" + "0" * 64})
        with patch("agent_runtime.controller.GitHub", lambda *_: delivery.client()), \
                patch("agent_runtime.controller.Verification", verification), \
                patch.object(GitRepository, "remote_base", lambda _: delivery.remote.resolve("main")):
            Controller.start(delivery.run, rules, spec or goal(two=two), trusted_local=True)
        delivery.connect()
        return delivery

    @classmethod
    def copy(cls, prepared, directory, **kwargs):
        """The same run once more, up to where the prepared one has come."""
        shutil.copytree(prepared, directory, dirs_exist_ok=True)
        delivery = cls(directory, **kwargs)
        delivery.connect()
        return delivery

    def connect(self):
        GitRepository(self.run / "product.git", "main").text("remote", "set-url", "origin",
                                                             str(self.directory / "remote.git"))

    def disturb(self, where, how):
        """Plan a fault for the first contact with this position or label.

        It is one of FAULTS, or a call that may return one or give the answer itself.
        """
        self.plan.append((where, how))
        return self

    def contact(self, label, perform, lose, refuse):
        self.contacts.append(label)
        if self.down:
            return lose()
        fault = None
        for entry in self.plan:
            if entry[0] == len(self.contacts) or isinstance(entry[0], str) and label.startswith(entry[0]):
                self.plan.remove(entry)
                fault = entry[1]
                break
        if callable(fault):
            fault = fault()
        if isinstance(fault, BytesIO):
            return fault
        if fault in {"base", "base+drop-before"}:
            self.move_base()
        if fault in {"drop-before", "base+drop-before"}:
            return lose()
        if fault == "refuse":
            return refuse()
        if fault == "older":
            self.github.look_back()
        answer = perform()
        if fault in {"base+drop-after", "died+base"}:
            self.move_base()
        if fault == "died+base":
            raise Died
        if fault == "empty" and not label.startswith("git "):
            return BytesIO(b"{}")
        return lose() if fault in {"drop-after", "base+drop-after", "empty"} else answer

    def write(self, path, value):
        self.writes += 1
        if self.last_write == (self.writes, "before"):
            raise Died
        atomic_json(path, value)
        if self.last_write == (self.writes, "after"):
            raise Died

    @contextlib.contextmanager
    def process(self):
        """The writes of one step or owner command."""
        with patch("agent_runtime.store.atomic_json", self.write), patch("agent_runtime.archive.atomic_json", self.write):
            yield

    def open(self, request, timeout=None):
        method, url = request.get_method(), request.full_url
        path = url.split("/repos/")[1].split("?")[0].split("/")[2:]
        route = re.sub("[0-9a-f]{40}", "SHA", "/".join(path))

        def answer(status):
            raise HTTPError(url, status, "refused", {}, BytesIO(b"{}"))

        def lose():
            if self.gateway:
                answer(502)
            raise RemoteDisconnected("Remote end closed connection without response")

        return self.contact(f"{method} {route}", lambda: self.github.open(request, timeout), lose,
                            lambda: answer({"GET": 404, "PUT": 405}.get(method, 422)))

    def client(self):
        client = GitHub(self.publication, "main")
        client.opener = self
        return client

    def controller(self, root=None):
        if self.local:
            return Controller(self.run, reasoning=self.provider, clock=lambda: self.now)
        engine = Controller(self.run, reasoning=self.provider, github=self.client(), clock=lambda: self.now,
                            verification=verification(Store(self.run).state["policy"]["execution"]))
        engine.repo = WatchedRepository(self)
        return engine

    def tick(self):
        try:
            with self.process():
                return self.controller().tick()
        except Died:
            return None

    def drive(self, limit=60, until=None):
        """Step like a scheduler until the run ends, asks its owner or only waits."""
        report = None
        for _ in range(limit):
            report = self.tick()
            if report is None:
                continue
            if until and until(report):
                return report
            if report["status"] == "WAITING_EXTERNAL":
                self.now = max(self.now + 60, (report["technical_recovery"] or {}).get("next_attempt", 0))
            elif report["status"] != "RUNNING":
                return report
        return report

    def drive_into(self, where, how):
        """Step until the planned disturbance has just happened."""
        self.disturb(where, how)
        return self.drive(until=lambda _: not self.plan)

    def act(self, name, **kwargs):
        """The answer to an owner command: a status, or the text of the refusal."""
        with self.process(), patch("agent_runtime.actions.Controller", side_effect=self.controller):
            try:
                return action(self.run, name, **kwargs)["status"]
            except Died:
                return "died"
            except Exception as exc:
                return "refused: " + str(exc)

    @property
    def state(self):
        return Store(self.run).state

    @property
    def decision(self):
        return decision_document(self.state)

    @property
    def advice(self):
        """The one command that explain recommends."""
        return (explanation_document(Store(self.run))["next_action"] or {}).get("id")

    @property
    def calls(self):
        return [call["phase"] for call in self.provider.calls]

    def commit(self, files, *, onto="main"):
        """Another person pushes. None as content deletes the file."""
        self.moves += 1
        before = self.remote.resolve("refs/heads/" + onto)
        edits = []
        for path, content in files.items():
            old = self.remote.read(before, path)
            edits.append({"path": path, "delete": content is None, "content": content or "",
                          "expected_sha256": digest(old) if old is not None else ""})
        after = self.remote.commit(before, edits, f"person-{self.moves}", allowed=["*"], protected=[])
        self.remote.text("update-ref", "refs/heads/" + onto, after, before)
        return after

    def move_base(self):
        return self.commit({f"UPSTREAM-{self.moves + 1}.md": "Another team\n"})

    def outcome(self):
        """What is left when nothing more happens."""
        state, pulls = self.state, self.github.pulls.values()
        return {"status": state["status"], "completed": len(state["completed"]),
                "pending": (state["pending"] or {}).get("kind"), "merges": self.github.merges,
                "pulls": len(pulls), "open": sum(pull["state"] == "open" for pull in pulls)}

    def settle(self):
        """An owner who takes every offered way forward, and cancels when there is none."""
        used = []
        self.drive()
        for _ in range(4):
            if self.state["status"] in {"COMPLETED", "CANCELLED"}:
                return used
            decision = self.decision
            offered = [name for name in ("continue", "reconcile", "reverify") if name in decision["actions"]
                       and used.count(name) < 2 and (name != "continue" or decision["technical_continue_allowed"])]
            if not offered:
                break
            used.append(offered[0])
            self.act(offered[0], binding=decision["reverification_binding"] if offered[0] == "reverify" else None)
            self.drive()
        if self.state["status"] not in {"COMPLETED", "CANCELLED"}:
            self.stopped = self.state["reason"]
        for _ in range(2):
            if self.state["status"] not in {"COMPLETED", "CANCELLED"}:
                used.append("cancel")
                self.act("cancel")
                self.drive()
        return used


@functools.cache
def prepared(goal_kind="one"):
    """Bring one run to its first publication. The tests continue with copies of it."""
    directory = Path(tempfile.mkdtemp(prefix="delivery-"))
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    delivery = Delivery.start(directory, two=goal_kind == "two", spec=GOALS[goal_kind]())
    report = delivery.drive(until=lambda step: step["phase"] == "publish")
    if report["phase"] != "publish":
        raise RuntimeError(report)
    return directory


def integration_goal():
    spec = goal()
    spec["items"][0]["acceptance"].append({"id": "CI", "text": "The merge passes", "kind": "ci",
                                           "paths": [], "targets": ["candidate", "integration"]})
    return spec


GOALS = {"one": goal, "two": lambda: goal(two=True), "approval": lambda: goal(approval=True),
         "integration": integration_goal}


class DeliveryTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def delivery(self, goal_kind="one", **kwargs):
        copies = len(list(self.directory.iterdir()))
        return Delivery.copy(prepared(goal_kind), self.directory / str(copies), **kwargs)

    def waiting_for_checks(self, goal_kind="one", **kwargs):
        """A published candidate whose checks are still running."""
        delivery = self.delivery(goal_kind, **kwargs)
        delivery.github.checks = lambda revision: None
        report = delivery.drive(until=lambda step: step["status"] == "WAITING_EXTERNAL")
        self.assertEqual((report["status"], report["phase"]), ("WAITING_EXTERNAL", "ci"), report)
        delivery.github.checks = lambda revision: "success"
        return delivery

    def refreshed(self):
        """A pull request that shows the older candidate, while the refreshed one is ready to be published."""
        run = self.waiting_for_checks()
        run.move_base()
        self.assertEqual(run.drive(until=lambda step: step["phase"] == "publish")["phase"], "publish")
        return run

    def assert_delivered(self, delivery, *, calls=0, pulls=1, items=1):
        """Completed for the current tip, with one merge per item and nothing left over."""
        report = delivery.drive()
        self.assertEqual(delivery.outcome(), {"status": "COMPLETED", "completed": items, "pending": None,
                                              "merges": items, "pulls": pulls, "open": 0}, report)
        self.assertEqual(delivery.state["criteria_head"], delivery.remote.resolve("main"))
        self.assertTrue(delivery.state["goal_evidence"]["passed"])
        self.assertEqual(len(delivery.calls), calls, delivery.calls)

    def assert_cancelled(self, delivery, *, completed=0, merges=0, pulls=1, open_pulls=0):
        report = delivery.drive()
        self.assertEqual(delivery.outcome(), {"status": "CANCELLED", "completed": completed, "pending": None,
                                              "merges": merges, "pulls": pulls, "open": open_pulls}, report)
        for note in ("owner_intent", "stop_after_merge", "technical_recovery", "completion_recovery"):
            self.assertNotIn(note, delivery.state)
