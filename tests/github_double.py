"""A GitHub double over a real bare repository, as strict as the documented contract.

It answers only what the controller asks for. These points decide a delivery:

* base.sha is recorded when a pull request is opened and when its head is pushed.
  It does not follow the base branch.
* mergeable is null until GitHub has computed it. The first question starts that.
* With strict checks a pull request is "behind" until it contains the base tip.
* A refused write changes nothing. There is one open pull request per branch and one
  merge per pull request, and only of the head that the request names.
* Repository names are case-insensitive. Answers use the canonical spelling.
* A read may show a pull request as it was a moment ago, if a test asks for that.
"""
from io import BytesIO
import copy
import json
import re
from urllib import parse
from urllib.error import HTTPError

from agent_runtime.io import Closed

MERGED_AT = "2026-01-01T00:00:00Z"
PROTECTION = {
    "required_status_checks": {"strict": True, "checks": [{"context": "tests", "app_id": 15368}]},
    "required_pull_request_reviews": {"required_approving_review_count": 0},
    "required_conversation_resolution": {"enabled": True},
    "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False},
    "enforce_admins": {"enabled": True}}


class Refused(Closed):
    """An HTTP refusal. As a transport the double raises what the client would report."""
    def __init__(self, status, message):
        super().__init__(f"GitHub HTTP {status}; {message}")
        self.status = status


class GitHubDouble:
    def __init__(self, remote, repository="owner/product"):
        self.remote, self.repository = remote, repository
        self.pulls = {}
        self.forks = []  # pull requests of other repositories of the same owner, which a list shows as well
        self.merges = self.closes = 0
        self.checks = lambda revision: "success"  # or "failure", or None while running
        self.review_missing = False
        self.unlisted = 0  # list requests that do not show the newest pull request yet
        self.lag = 0  # reads that still show a pull request as it was before its last push, merge or closing

    @property
    def pr(self):
        return self.pulls[max(self.pulls)] if self.pulls else None

    def tip(self, branch="main"):
        return self.remote.resolve("refs/heads/" + branch)

    def is_ancestor(self, older, newer):
        return self.remote.command("merge-base", "--is-ancestor", older, newer, check=False).returncode == 0

    def __call__(self, path, method, body):
        prefix = "/repos/" + self.repository
        if not path.lower().startswith(prefix.lower()):
            raise AssertionError("Another repository was asked: " + path)
        route, _, query = path[len(prefix):].partition("?")
        self._follow_pushes()
        if method == "GET":
            if route == "":
                return {"full_name": self.repository, "allow_merge_commit": True}
            if route == "/branches/main/protection":
                return copy.deepcopy(PROTECTION)
            if route == "/rules/branches/main":
                return []
            if route.endswith("/check-runs"):
                return {"check_runs": [self._check_run(route.split("/")[2])]}
            if route == "/pulls":
                return self._list(dict(parse.parse_qsl(query)))
        if (method, route) == ("POST", "/pulls"):
            return self._open(body)
        match = re.fullmatch(r"/pulls/([0-9]+)(/merge)?", route)
        if not match:
            raise AssertionError((method, path))
        pull = self.pulls.get(int(match[1]))
        if pull is None:
            raise Refused(404, "Not Found")
        if match[2]:
            return self._merge(pull, body)
        if method == "PATCH":
            return self._close(pull, body)
        return self._read(pull)

    def open(self, request, timeout=None):
        """The urllib opener protocol, so that the production HTTP client takes part."""
        path = request.full_url.removeprefix("https://api.github.com")
        try:
            answer = self(path, request.get_method(), json.loads(request.data) if request.data else None)
        except Refused as refusal:
            raise HTTPError(request.full_url, refusal.status, "refused", {}, BytesIO(b"{}")) from None
        return BytesIO(json.dumps(answer).encode())

    def merge(self, pull, *, squash=False):
        """Merge as GitHub does, also when a person presses the button."""
        base, head = self.tip(), pull["head"]["sha"]
        tree = self.remote.text("merge-tree", "--write-tree", base, head).split("\n")[0]
        commit = self.remote._commit_tree(tree, [base] if squash else [base, head], "service-merge")
        self._remember(pull)
        self.remote.text("update-ref", "refs/heads/main", commit, base)
        self.remote.text("update-ref", "-d", "refs/heads/" + pull["head"]["ref"])
        pull.update(state="closed", merged_at=MERGED_AT, merge_commit_sha=commit)
        self.merges += 1
        return commit

    def _follow_pushes(self):
        for pull in self.pulls.values():
            if pull["state"] == "open" and pull["head"]["sha"] != self.tip(pull["head"]["ref"]):
                self._remember(pull)
                pull["head"]["sha"], pull["base"]["sha"] = self.tip(pull["head"]["ref"]), self.tip()

    def _remember(self, pull):
        pull["earlier"], pull["late"] = self._read(pull), self.lag

    def look_back(self):
        """The next read of a pull request shows it once more as it was before its last change."""
        for pull in self.pulls.values():
            pull["late"] = 1 if pull["earlier"] else 0

    def _check_run(self, revision):
        conclusion = self.checks(revision)
        return {"id": 1, "name": "tests", "head_sha": revision, "app": {"id": 15368},
                "status": "completed" if conclusion else "in_progress", "conclusion": conclusion}

    def _summary(self, pull):
        return copy.deepcopy({key: value for key, value in pull.items() if key not in {"computed", "earlier", "late"}})

    def _list(self, query):
        """List entries carry no mergeability."""
        assert query.keys() <= {"state", "head", "per_page", "page"}, query
        owner, _, branch = query.get("head", ":").partition(":")
        rows = [pull for pull in [*self.forks, *self.pulls.values()]
                if branch in {"", pull["head"]["ref"]} and owner.lower() in {"", self.repository.split("/")[0].lower()}
                and query.get("state", "open") in {"all", pull["state"]}]
        if self.unlisted and rows:
            self.unlisted -= 1
            rows.pop()
        return [self._summary(pull) for pull in rows]

    def _open(self, body):
        branch = body["head"]
        if any(pull["state"] == "open" and pull["head"]["ref"] == branch for pull in self.pulls.values()):
            raise Refused(422, "A pull request already exists")
        if self.is_ancestor(self.tip(branch), self.tip()):
            raise Refused(422, "No commits between the branches")
        number, repository = len(self.pulls) + 1, {"full_name": self.repository}
        self.pulls[number] = {
            "number": number, "html_url": f"https://github.com/{self.repository}/pull/{number}",
            "state": "open", "draft": body["draft"], "merged_at": None, "merge_commit_sha": None,
            "computed": None, "earlier": None, "late": 0,
            "head": {"ref": branch, "sha": self.tip(branch), "repo": repository},
            "base": {"ref": body["base"], "sha": self.tip(), "repo": repository}}
        return {**self._summary(self.pulls[number]), "mergeable": None, "mergeable_state": "unknown"}

    def _read(self, pull):
        if pull["late"]:
            pull["late"] -= 1
            return copy.deepcopy(pull["earlier"])
        frame = [self.tip(), pull["head"]["sha"]]
        if pull["state"] != "open":
            state = {"mergeable": None, "mergeable_state": "unknown"}
        elif pull["computed"] != frame:
            pull["computed"], state = frame, {"mergeable": None, "mergeable_state": "unknown"}
        else:
            state = self._mergeability(pull)
        return {**self._summary(pull), "merged": bool(pull["merged_at"]), **state}

    def _mergeability(self, pull):
        base, head = self.tip(), pull["head"]["sha"]
        trial = self.remote.command("merge-tree", "--write-tree", base, head, check=False)
        if trial.returncode:
            return {"mergeable": False, "mergeable_state": "dirty"}
        # GitHub keeps this trial merge as refs/pull/N/merge.
        pull["merge_commit_sha"] = self.remote._commit_tree(
            trial.stdout.decode().split("\n")[0], [base, head], "trial-merge")
        state = ("draft" if pull["draft"] else
                 "behind" if not self.is_ancestor(base, head) else
                 "blocked" if self.review_missing or self.checks(head) != "success" else "clean")
        return {"mergeable": True, "mergeable_state": state, "merge_commit_sha": pull["merge_commit_sha"]}

    def _merge(self, pull, body):
        assert body["merge_method"] == "merge", body
        if pull["state"] != "open" or self._mergeability(pull)["mergeable_state"] != "clean":
            raise Refused(405, "Pull Request is not mergeable")
        if body["sha"] != pull["head"]["sha"]:
            raise Refused(409, "Head branch was modified")
        return {"merged": True, "sha": self.merge(pull)}

    def _close(self, pull, body):
        assert body == {"state": "closed"}, body
        if pull["merged_at"]:
            # GitHub does not document this answer. A refusal is the harder one to handle.
            raise Refused(422, "Validation Failed")
        if pull["state"] == "open":
            self._remember(pull)
            pull["state"] = "closed"
            self.closes += 1
        return self._summary(pull)
