"""Authenticated GitHub observations, idempotent PR publication and exact merge."""
from __future__ import annotations

from http.client import HTTPException
import time
from urllib import error, parse, request
from control_plane_core import evaluate_ci_recovery
from .git import sha
from .credentials import CredentialResolver
from .io import Closed, ExternalPending, InvalidJSON, Unavailable, canonical, loads


def _seconds(value):
    """GitHub reports delay seconds or UTC epoch seconds as decimal headers."""
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        if len(value) > 12:
            raise Closed("GitHub retry timestamp exceeds the supported range") from None
        return int(value)
    return None


def _secondary_limit(exc):
    # Secondary throttling can arrive without either timing header. Only
    # inspect a bounded GitHub API message and never include it in diagnostics.
    try:
        body = loads(exc.read(8192))
    except (InvalidJSON, ValueError, OSError, HTTPException, RecursionError):
        return False
    message = body.get("message") if isinstance(body, dict) else None
    return isinstance(message, str) and message.startswith("You have exceeded a secondary rate limit")


def _retry_delay(exc):
    if exc.code not in {403, 408, 409, 429, 500, 502, 503, 504}:
        return None
    headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
    delay = _seconds(headers.get("retry-after"))
    if exc.code in (403, 429):
        exhausted = headers.get("x-ratelimit-remaining") == "0"
        if exc.code == 403 and not exhausted and delay is None and not _secondary_limit(exc):
            return None
        reset = _seconds(headers.get("x-ratelimit-reset")) if exhausted else None
        if reset is not None:
            delay = max(delay or 0, reset - int(time.time()))
        delay = delay or 60
    return delay or 0


def outage(exc, message=None, code=None):
    """The same report as a technical failure: retried a bounded number of times."""
    return Unavailable(message or str(exc), code=code or getattr(exc, "code", None), details=getattr(exc, "details", {}))


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Closed("GitHub redirects are forbidden", code="GITHUB_REFUSED", details={"http_status": code})


class GitHub:
    def __init__(self, configuration, branch, transport=None, *, credentials=None):
        self.config, self.branch = configuration, branch
        self.prefix = "/repos/" + configuration["repository"]
        self.transport = transport
        self.opener = request.build_opener(NoRedirect())
        self.credentials = credentials or CredentialResolver()

    def api(self, path, method="GET", body=None, optional=False, shape=dict):
        if (path != self.prefix and not path.startswith(self.prefix + "/")) or ".." in path:
            raise Closed("GitHub path exceeds configured repository")
        if self.transport:
            return self.transport(path, method, body)
        reference = self.config.get("credential") or {"kind": "env", "name": self.config["token_env"]}
        try:
            token = self.credentials.resolve(reference, purpose="github:" + self.config["repository"])
        except Closed as exc:
            # Nothing was asked. Like a missing model credential, this passes once the source is back.
            raise Unavailable(f"GitHub {exc}"[:200], code="CREDENTIALS_UNAVAILABLE") from None
        req = request.Request("https://api.github.com" + path, method=method,
            data=canonical(body) if body is not None else None,
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                     "User-Agent": "gitops-agent-control-plane"})
        try:
            with self.opener.open(req, timeout=45) as response:
                data = response.read(8_000_001)
                if len(data) > 8_000_000:
                    raise Closed("GitHub response exceeds byte limit")
                answer = loads(data)
            if not isinstance(answer, shape):
                raise Unavailable("GitHub answered with another kind of JSON")
            return answer
        except error.HTTPError as exc:
            if optional and exc.code == 404:
                return None
            delay = _retry_delay(exc)
            if delay is not None:
                raise Unavailable(f"GitHub HTTP {exc.code}; writes require reconciliation",
                                  retry_after=delay) from None
            raise Closed(f"GitHub HTTP {exc.code}; authority/credential gate closed", code="GITHUB_REFUSED",
                         details={"http_status": exc.code}) from None
        except (OSError, HTTPException):
            # A connection can also break before or inside the answer, not only while it is opened.
            raise Unavailable("GitHub observation unavailable") from None
        except (InvalidJSON, ValueError, RecursionError):
            raise Unavailable("GitHub answered without readable JSON") from None

    def pages(self, path, key=None):
        rows = []
        for page in range(1, 51):
            value = self.api(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}",
                             shape=dict if key else list)
            part = value.get(key) if key else value
            if not isinstance(part, list):
                raise Unavailable(f"GitHub answered without {key}")
            rows.extend(part)
            if len(part) < 100:
                return rows
        raise Closed("Refusing incomplete GitHub pagination")

    def checks(self, revision):
        rows = self.pages(self.prefix + "/commits/" + sha(revision) + "/check-runs", "check_runs")
        if any(not isinstance(row, dict) or row.get("head_sha") != revision for row in rows):
            raise Closed("Check observation names another revision or is malformed")
        observed = [{"id": row.get("id"), "name": row.get("name"),
                     "app_id": row["app"].get("id") if isinstance(row.get("app"), dict) else None,
                     "status": row.get("status"), "conclusion": row.get("conclusion")} for row in rows]
        evaluation = evaluate_ci_recovery(self.config["required_checks"], observed)
        return {"sha": revision, **evaluation, "checks": observed}

    def pull(self, number):
        if type(number) is not int or number < 1:
            raise Closed("Invalid pull request number")
        pull = self.api(self.prefix + f"/pulls/{number}")
        if type(pull.get("number")) is not int:
            raise Unavailable("GitHub answered without a pull request")
        if pull["number"] != number:
            raise Closed("GitHub answered with another pull request")
        return pull

    def identity(self, pull, head):
        """This is the attempt's own pull request, open or merged, and it shows exactly this candidate.

        base.sha is deliberately not compared. GitHub records it when a pull request is opened
        or pushed, so it does not say where the base branch is now. Only Git shows that.
        """
        base, source = pull.get("base") or {}, pull.get("head") or {}
        if pull.get("state") == "closed" and not pull.get("merged_at"):
            problem = "was closed outside this run without a merge"
        elif base.get("ref") != self.branch or not self.owns(base) or not self.owns(source):
            problem = "belongs to another repository or base branch"
        elif source.get("sha") != sha(head):
            problem = f"shows commit {source.get('sha')}, not the candidate {head}"
        else:
            return
        raise Closed(f"Pull request {pull.get('number')} {problem}", code="PULL_REQUEST_CHANGED")

    def owns(self, side):
        """GitHub ignores the letter case of repository names."""
        return str((side.get("repo") or {}).get("full_name")).lower() == self.config["repository"].lower()

    def exact_pull(self, repo, number, head):
        """The attempt's pull request, once it shows this candidate."""
        pull = self.pull(number)
        shown = (pull.get("head") or {}).get("sha")
        if pull.get("state") == "open" and shown != head and repo.contains(head, shown):
            # Nobody has added anything. GitHub can show a push late, also after it was seen once.
            raise ExternalPending(f"Pull request {number} still shows the earlier commit {shown}")
        self.identity(pull, head)
        return pull

    def merged(self, repo, number, head):
        """The commit that merged this exact candidate, or None while it is not merged."""
        pull = self.exact_pull(repo, number, head)
        return sha(pull["merge_commit_sha"]) if pull.get("merged_at") else None

    def find(self, branch):
        """An attempt owns its branch name, so its pull request can be found without a number."""
        query = parse.urlencode({"state": "all", "head": self.config["repository"].split("/")[0] + ":" + branch})
        # GitHub skips a filter that it cannot read and then lists every pull request. The
        # filter names an owner, so it also matches a fork that belongs to the same owner.
        rows = [row for row in self.pages(self.prefix + "/pulls?" + query)
                if (row.get("head") or {}).get("ref") == branch and self.owns(row["head"])]
        if len(rows) > 1:
            raise Closed(f"Branch {branch} has several pull requests: " + ", ".join(str(row["number"]) for row in rows))
        return rows[0] if rows else None

    def publish(self, repo, branch, base, head, title, number=None):
        """Look first, then make the attempt branch and its one pull request show this candidate."""
        pull = self.pull(number) if number else self.find(branch)
        if pull is None:
            repo.publish_branch(branch, head)
            try:
                pull = self.api(self.prefix + "/pulls", "POST", {"head": branch, "base": self.branch,
                    "title": title[:200], "body": "Controller-verified candidate. Exact source, test and review receipts remain in the owner-held run directory.",
                    "draft": False})
            except Closed as exc:
                # "It already exists" is a refusal too. The next step looks again.
                raise outage(exc, f"The pull request is not confirmed ({exc})", "PUBLICATION_NOT_CONFIRMED") from exc
            if type(pull.get("number")) is not int:
                raise Unavailable("The pull request is not confirmed", code="PUBLICATION_NOT_CONFIRMED")
        shown = (pull.get("head") or {}).get("sha")
        if shown != head and pull.get("state") == "open":
            # Repairs and base refreshes extend the published candidate; an
            # unrelated external rewrite must never be silently overwritten.
            self.identity(pull, shown if repo.contains(head, shown) else head)
            repo.publish_branch(branch, head)
            pull = self.exact_pull(repo, pull["number"], head)
        self.identity(pull, head)
        return {"number": pull["number"], "head": head, "base": base, "url": pull["html_url"]}

    def close(self, number):
        """Ask GitHub to close it. A refusal proves nothing, so the answer is only reported."""
        try:
            self.api(self.prefix + f"/pulls/{number}", "PATCH", {"state": "closed"})
        except Closed as exc:
            return str(exc)
        return "GitHub accepted the request to close it"

    def preflight(self):
        metadata = self.api(self.prefix)
        if metadata.get("allow_merge_commit") is not True:
            raise Closed("This runtime requires two-parent GitHub merge commits")
        self.governance()
        return {"repository": self.config["repository"], "merge_commits": True, "governance": "verified"}

    def governance(self):
        """Require strict server-side checks; never use an administrator bypass."""
        encoded = parse.quote(self.branch, safe="")
        protection = self.api(self.prefix + "/branches/" + encoded + "/protection", optional=True)
        required = {(row["name"], row["app_id"]) for row in self.config["required_checks"]}
        if protection:
            checks = protection.get("required_status_checks") or {}
            observed = {(row.get("context"), row.get("app_id")) for row in checks.get("checks", [])}
            reviews = protection.get("required_pull_request_reviews") or {}
            bypass = reviews.get("bypass_pull_request_allowances") or {}
            if (not any(bypass.values()) and checks.get("strict") is True and required <= observed
                    and protection.get("required_pull_request_reviews") is not None
                    and protection.get("required_conversation_resolution", {}).get("enabled") is True
                    and protection.get("allow_force_pushes", {}).get("enabled") is False
                    and protection.get("allow_deletions", {}).get("enabled") is False
                    and protection.get("enforce_admins", {}).get("enabled") is True):
                return
        effective = self.pages(self.prefix + "/rules/branches/" + encoded)
        ids = {row.get("ruleset_id") for row in effective if row.get("ruleset_id")}
        types, checks_ok = set(), False
        for identity in ids:
            rule = self.api(self.prefix + f"/rulesets/{identity}")
            if rule.get("enforcement") != "active" or rule.get("bypass_actors"):
                continue
            for entry in rule.get("rules", []):
                types.add(entry["type"])
                if entry["type"] == "pull_request" and not entry.get("parameters", {}).get("required_review_thread_resolution"):
                    types.discard("pull_request")
                if entry["type"] == "required_status_checks":
                    params = entry.get("parameters", {})
                    observed = {(row.get("context"), row.get("integration_id")) for row in params.get("required_status_checks", [])}
                    checks_ok |= params.get("strict_required_status_checks_policy") is True and required <= observed
        if not checks_ok or not {"pull_request", "deletion", "non_fast_forward"} <= types:
            # GitHub also hides existing rules from a token without the permission to see them.
            raise Closed("Required server-side PR, strict trusted checks and no-bypass governance absent",
                         code="GITHUB_REFUSED")

    def prepare_merge(self, repo, number, head):
        """Check readiness before reserving a write. Only the returned call can send it."""
        pull = self.exact_pull(repo, number, head)
        self.governance()
        if pull.get("draft") or pull.get("mergeable") is not True or pull.get("mergeable_state") != "clean":
            raise ExternalPending(f"Pull request {number} cannot be merged yet; "
                                  f"GitHub shows its state as {pull.get('mergeable_state')}")
        observed = self.checks(head)
        if not observed["passed"]:
            raise ExternalPending(f"Exact candidate checks are not successful ({observed['status']})")

        def submit():
            try:
                result = self.api(self.prefix + f"/pulls/{number}/merge", "PUT", {"sha": head, "merge_method": "merge"})
            except Closed as exc:
                # A refusal does not prove that an earlier request had no effect. The next step looks.
                raise outage(exc, f"The merge is not confirmed ({exc})", "MERGE_NOT_CONFIRMED") from exc
            if result.get("merged") is not True:
                raise Unavailable("The merge is not confirmed", code="MERGE_NOT_CONFIRMED")
            return sha(result["sha"])
        return submit
