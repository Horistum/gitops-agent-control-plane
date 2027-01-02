"""Authenticated GitHub observations, idempotent PR publication and exact merge."""
from __future__ import annotations

from http.client import HTTPException
import time
from urllib import error, parse, request
from control_plane_core import require_revision_identity, evaluate_ci_recovery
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
    return isinstance(message, str) and message.startswith("You have exceeded a secondary rate limit.")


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
    # Do not silently shorten a provider deadline to the core's retry cap.
    if delay and delay > 3600:
        raise Closed("GitHub retry delay exceeds the one-hour automatic retry limit") from None
    return delay or 0


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Closed("GitHub redirects are forbidden")


class GitHub:
    def __init__(self, configuration, branch, transport=None, *, credentials=None):
        self.config, self.branch = configuration, branch
        self.prefix = "/repos/" + configuration["repository"]
        self.transport = transport
        self.opener = request.build_opener(NoRedirect())
        self.credentials = credentials or CredentialResolver()

    def api(self, path, method="GET", body=None, optional=False):
        if (path != self.prefix and not path.startswith(self.prefix + "/")) or ".." in path:
            raise Closed("GitHub path exceeds configured repository")
        if self.transport:
            return self.transport(path, method, body)
        reference = self.config.get("credential") or {"kind": "env", "name": self.config["token_env"]}
        token = self.credentials.resolve(reference, purpose="github:" + self.config["repository"])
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
                return loads(data) if data else None
        except error.HTTPError as exc:
            if optional and exc.code == 404:
                return None
            delay = _retry_delay(exc)
            if delay is not None:
                raise Unavailable(f"GitHub HTTP {exc.code}; writes require reconciliation",
                                  retry_after=delay) from None
            raise Closed(f"GitHub HTTP {exc.code}; authority/credential gate closed") from None
        except (error.URLError, TimeoutError):
            raise Unavailable("GitHub observation unavailable") from None

    def pages(self, path, key=None):
        rows = []
        for page in range(1, 51):
            value = self.api(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
            part = value[key] if key else value
            if not isinstance(part, list):
                raise Closed("Malformed paginated GitHub response")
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
        return self.api(self.prefix + f"/pulls/{number}")

    def identity(self, pull, base, head):
        if (pull.get("base", {}).get("ref") != self.branch
                or pull.get("base", {}).get("repo", {}).get("full_name") != self.config["repository"]
                or pull.get("head", {}).get("repo", {}).get("full_name") != self.config["repository"]):
            raise Closed("Pull request repository/base differs")
        require_revision_identity({"base": base, "head": head},
            {"base": pull.get("base", {}).get("sha"), "head": pull.get("head", {}).get("sha")})

    def publish(self, repo, branch, base, head, title):
        query = parse.urlencode({"state": "all", "head": self.config["repository"].split("/")[0] + ":" + branch,
                                 "base": self.branch})
        existing = self.pages(self.prefix + "/pulls?" + query)
        if len(existing) > 1:
            raise Closed("Ambiguous publication identity")
        if existing:
            pull = existing[0]
            previous = pull.get("head", {}).get("sha")
            if previous != head and pull.get("state") == "open" and not pull.get("merged_at"):
                # Repairs and base refreshes extend the published candidate; an
                # unrelated external rewrite must never be silently overwritten.
                self.identity(pull, base, previous)
                repo.text("merge-base", "--is-ancestor", sha(previous), sha(head))
                repo.publish_branch(branch, head)
                pull = self.pull(pull["number"])
            self.identity(pull, base, head)
            if pull["state"] != "open" and not pull.get("merged_at"):
                raise Closed("Published pull request was closed without merge")
        else:
            if repo.remote_base() != base:
                raise Closed("Remote base moved before publication")
            repo.publish_branch(branch, head)
            pull = self.api(self.prefix + "/pulls", "POST", {"head": branch, "base": self.branch,
                "title": title[:200], "body": "Controller-verified candidate. Exact source, test and review receipts remain in the owner-held run directory.",
                "draft": False})
            self.identity(pull, base, head)
        return {"number": pull["number"], "head": head, "base": base, "url": pull["html_url"]}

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
            raise Closed("Required server-side PR, strict trusted checks and no-bypass governance absent")

    def prepare_merge(self, number, base, head, *, fresh=False, before_write=None):
        """Check readiness before reserving a write. Only the returned call can send it."""
        pull = self.pull(number)
        if not isinstance(pull, dict) or type(pull.get("number")) is not int or pull["number"] != number:
            raise Closed("Merge observation names another pull request")
        if not isinstance(pull.get("base"), dict) or not isinstance(pull.get("head"), dict):
            raise Closed("Merge observation lacks a head or base")
        observed_base = pull["base"].get("sha")
        self.identity(pull, observed_base, head)
        if observed_base != base:
            if fresh and pull.get("state") == "open" and not pull.get("merged_at"):
                raise ExternalPending("Base moved during merge preparation; recheck candidate")
            raise Closed("Base changed while reconciling a merge")
        if pull.get("merged_at"):
            merged = sha(pull["merge_commit_sha"])
            return lambda: merged
        self.governance()
        if pull.get("state") != "open" or pull.get("draft"):
            raise Closed("Pull request is not ready for merge")
        if pull.get("mergeable") is not True or pull.get("mergeable_state") != "clean":
            raise ExternalPending("GitHub mergeability/review/strict checks are not ready")
        if not self.checks(head)["passed"]:
            raise ExternalPending("Exact candidate checks are not successful")

        def submit():
            if before_write is not None:
                before_write()
            result = self.api(self.prefix + f"/pulls/{number}/merge", "PUT", {"sha": head, "merge_method": "merge"})
            if result.get("merged") is not True:
                raise Unavailable("Merge outcome not confirmed; reconcile pull request")
            return sha(result["sha"])
        return submit

    def merge(self, number, base, head, *, before_write=None):
        return self.prepare_merge(number, base, head, before_write=before_write)()
