"""Real immutable Git snapshots and deterministic, controller-owned commits."""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import re
import tempfile

from control_plane_core import require_merge_identity
from .io import Closed, Unavailable, digest, failure, run
from .paths import LEGACY, may_write, valid_path

# Git hooks and aliases pass these variables on, and they would point the commands below at the
# operator's own repository. This is "git rev-parse --local-env-vars" with the namespace and the
# quarantine of a push, but without GIT_CONFIG_COUNT, which can carry transport settings.
LOCATION = frozenset({
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_DIR",
    "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY", "GIT_PREFIX", "GIT_QUARANTINE_PATH", "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE"})


def safe_path(path):
    if not valid_path(path):
        raise Closed("Unsafe repository path")
    return path


def sha(value):
    if not re.fullmatch(r"[0-9a-f]{40}", value or ""):
        raise Closed("Expected exact Git SHA-1")
    return value


def names_repository(url, slug):
    """GitHub ignores the letter case of owner and repository names."""
    return url.lower() in {form.lower() for form in (
        f"https://github.com/{slug}", f"https://github.com/{slug}.git", f"git@github.com:{slug}.git")}


def git_environment():
    """Keep the operator's identity and transport settings, never their repository."""
    return {**{key: value for key, value in os.environ.items() if key not in LOCATION},
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}


class GitRepository:
    def __init__(self, directory, branch):
        self.directory, self.branch = Path(directory), branch

    def command(self, *args, data=b"", env=None, check=True, limit=8_000_000):
        return run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.directory), *args],
                   data=data, env={**git_environment(), **(env or {})}, check=check, timeout=120, limit=limit)

    def text(self, *args, **kwargs):
        return self.command(*args, **kwargs).stdout.decode().strip()

    def remote(self, *args):
        """One exchange with origin. Only a rejected update is an answer; any other failure is an outage."""
        result = self.command(*args, check=False)
        if result.returncode:
            details = failure(result, git_environment()).details
            # A push that breaks off over HTTP exits like a rejected one. Only the line about the branch differs.
            if re.search(rb"^!\t[^\t]*\t\[(remote )?rejected\]", result.stdout, re.MULTILINE):
                raise Closed("The remote refused to update the attempt branch", code="GIT_PUSH_REFUSED", details=details)
            raise Unavailable("The Git remote did not answer", code="GIT_REMOTE_UNAVAILABLE", details=details)

    @classmethod
    def initialize(cls, product, directory, policy):
        source = cls(product, policy["base_branch"])
        source.text("check-ref-format", "refs/heads/" + source.branch)
        if source.text("status", "--porcelain", "--untracked-files=all"):
            raise Closed("Start from a clean product checkout")
        expected = source.resolve(source.branch)
        directory = Path(directory)
        if directory.exists():
            raise Closed("Run repository already exists; resume the existing run")
        run(["git", "-c", "core.hooksPath=/dev/null", "clone", "--bare", "--no-hardlinks",
             "--", str(Path(product).resolve()), str(directory)], env=git_environment(), timeout=120)
        repo = cls(directory, source.branch)
        if repo.resolve(source.branch) != expected:
            raise Closed("Product moved during initialization")
        repo.text("config", "core.hooksPath", "/dev/null")
        if policy["publication"]["kind"] == "github":
            remote = source.text("remote", "get-url", "origin")
            if not names_repository(remote, policy["publication"]["repository"]):
                raise Closed("Product origin differs from authorized GitHub repository")
            repo.text("remote", "set-url", "origin", remote)
            repo.text("config", "--unset-all", "remote.origin.fetch", check=False)
            repo.text("config", "--add", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
            if repo.remote_base() != expected:
                raise Closed("Local product base is not current remote base")
        return repo

    def resolve(self, revision):
        return sha(self.text("rev-parse", "--verify", revision + "^{commit}"))

    def remote_base(self):
        self.remote("fetch", "--no-tags", "origin", "refs/heads/" + self.branch)
        return self.resolve("FETCH_HEAD")

    def tree(self, revision):
        result = {}
        for record in self.command("ls-tree", "-rz", sha(revision)).stdout.split(b"\0"):
            if not record:
                continue
            meta, raw_path = record.split(b"\t", 1)
            mode, kind, blob = meta.decode().split()
            path = safe_path(raw_path.decode())
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise Closed("Operational snapshots refuse symlinks and submodules: " + path)
            result[path] = (mode, blob)
        return result

    def read(self, revision, path):
        entries = self.tree(revision)
        if path not in entries:
            return None
        size = int(self.text("cat-file", "-s", entries[path][1]))
        if size > 8_000_000:
            raise Closed("Source blob exceeds snapshot limit")
        return self.command("cat-file", "blob", entries[path][1], limit=8_000_001).stdout

    def context(self, revision, paths, maximum):
        tree = self.tree(revision)
        result, used = {}, 0
        for query in paths:
            match = re.fullmatch(r"(.+)#L([1-9][0-9]*)-L([1-9][0-9]*)", query)
            path = match[1] if match else query
            safe_path(path)
            if match and not int(match[2]) <= int(match[3]) <= int(match[2]) + 399:
                raise Closed("Requested excerpt must contain at most 400 ordered lines")
            if path not in tree:
                result[query] = {"missing": True}
                continue
            size = int(self.text("cat-file", "-s", tree[path][1]))
            if not match and used + size > maximum:
                result[query] = {"omitted": True, "bytes": size, "git_blob": tree[path][1]}
                continue
            data = self.read(revision, path)
            try:
                content = data.decode()
            except UnicodeDecodeError:
                result[query] = {"binary": True, "sha256": digest(data)}
            else:
                info = {"sha256": digest(data)}
                if match:
                    lines = content.splitlines(keepends=True)
                    start, end = int(match[2]), int(match[3])
                    content = "".join(lines[start - 1:end])
                    info["excerpt"] = {"start": start, "end": min(end, len(lines)), "total_lines": len(lines)}
                if used + len(content.encode()) > maximum:
                    info.update(omitted=True, bytes=len(content.encode()))
                else:
                    info["content"] = content
                    used += len(content.encode())
                result[query] = info
        return result

    def search(self, revision, terms):
        results = {}
        for term in terms:
            if not isinstance(term, str) or not 1 <= len(term) <= 200 or "\n" in term or "\0" in term:
                raise Closed("Search terms must be bounded literal single-line strings")
            observed = self.command("grep", "-n", "-z", "-I", "-F", "-e", term, sha(revision), "--", check=False)
            if observed.returncode not in (0, 1):
                raise Closed("Source search failed")
            hits = []
            # The matching lines stay bytes: a file may use any encoding. With -z Git does not quote paths.
            for line in observed.stdout.split(b"\n"):
                match = re.match(rb"[0-9a-f]{40}:([^\0]+)\0([0-9]+)\0", line)
                if match:
                    path, number = safe_path(match[1].decode()), int(match[2])
                    if path not in [row["path"] for row in hits]:
                        hits.append({"path": path, "excerpt": f"{path}#L{max(1, number-12)}-L{number+24}"})
            results[term] = {"matches": hits[:24], "total_files": len(hits), "truncated": len(hits) > 24}
        return results

    @contextlib.contextmanager
    def snapshot(self, revision):
        with tempfile.TemporaryDirectory(prefix="agent-product-") as directory:
            root = Path(directory)
            total = 0
            for path, (mode, blob) in self.tree(revision).items():
                size = int(self.text("cat-file", "-s", blob))
                total += size
                if size > 8_000_000 or total > 256_000_000:
                    raise Closed("Snapshot exceeds declared size limits")
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(self.command("cat-file", "blob", blob, limit=8_000_001).stdout)
                target.chmod(0o755 if mode == "100755" else 0o644)
            yield root

    def validate_edits(self, parent, edits, *, allowed, protected, path_syntax=LEGACY,
                       working_set=None, additions_only=False, maximum=1_000_000):
        """Pure, side-effect-free rejection. Callers check a proposal here first and
        do not reserve a commit that would be refused in the same way every time."""
        if not isinstance(edits, list) or not edits:
            raise Closed("Edits must be a nonempty array")
        for row in edits:
            if (not isinstance(row, dict) or set(row) != {"path", "expected_sha256", "content", "delete"}
                    or not isinstance(row["path"], str) or not isinstance(row["expected_sha256"], str)
                    or type(row["delete"]) is not bool or not isinstance(row["content"], str)
                    or "\0" in row["content"] or (row["delete"] and row["content"])):
                raise Closed("Edits require bounded text and an explicit valid deletion")
            safe_path(row["path"])
        if len({row["path"] for row in edits}) != len(edits):
            raise Closed("Edits must be nonempty and unique")
        if sum(len(row["content"].encode()) for row in edits) > maximum:
            raise Closed("Edit byte limit exceeded")
        for row in edits:
            path = row["path"]
            if not may_write(path, allowed=allowed, protected=protected, path_syntax=path_syntax):
                raise Closed("Edit exceeds path authority: " + path)
            if working_set is not None and path not in working_set:
                raise Closed("Edit exceeds architect working set: " + path)
            old = self.read(parent, path)
            if additions_only and (old is not None or row["delete"]):
                raise Closed("Independent tester may only add new files")
            if (digest(old) if old is not None else "") != row["expected_sha256"]:
                raise Closed("Edit does not name the current source hash: " + path)
            if (row["delete"] and old is None) or (not row["delete"] and old == row["content"].encode()):
                raise Closed("No-op edit")

    def commit(self, parent, edits, effect, *, allowed, protected, path_syntax=LEGACY,
               working_set=None, additions_only=False, maximum=1_000_000):
        # Re-validate here too: a caller that skips the pre-check has no privileged bypass.
        self.validate_edits(parent, edits, allowed=allowed, protected=protected, working_set=working_set,
                            additions_only=additions_only, maximum=maximum, path_syntax=path_syntax)
        tree = self.tree(parent)
        with tempfile.TemporaryDirectory(prefix="agent-index-") as temporary:
            env = {"GIT_INDEX_FILE": str(Path(temporary) / "index")}
            self.text("read-tree", sha(parent), env=env)
            for row in sorted(edits, key=lambda row: not row["delete"]):  # A directory can replace a deleted file.
                path = row["path"]
                if row["delete"]:
                    # --force-remove needs a work tree, and this repository is bare.
                    self.command("update-index", "-z", "--index-info", env=env,
                                 data=f"0 {'0' * 40}\t{path}\0".encode())
                else:
                    blob = self.text("hash-object", "-w", "--stdin", data=row["content"].encode())
                    mode = tree.get(path, ("100644", ""))[0]
                    self.text("update-index", "--add", "--cacheinfo", mode, blob, path, env=env)
            candidate_tree = self.text("write-tree", env=env)
        return self._commit_tree(candidate_tree, [parent], effect)

    def _commit_tree(self, tree, parents, effect):
        env = {"GIT_AUTHOR_NAME": "Agent Control", "GIT_AUTHOR_EMAIL": "agent-control@localhost",
               "GIT_COMMITTER_NAME": "Agent Control", "GIT_COMMITTER_EMAIL": "agent-control@localhost",
               "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000"}
        args = ["commit-tree", tree]
        for parent in parents:
            args += ["-p", sha(parent)]
        commit = sha(self.text(*args, env=env, data=f"Controlled delivery\n\nAgent-Effect: {effect}\n".encode()))
        # Receipts may outlive reflogs. Retain negative controls and intermediate
        # commits as well as published candidates, including before receipt save.
        self.text("update-ref", "refs/agent-effects/" + digest(effect.encode()), commit)
        return commit

    def changed(self, base, head):
        """Every touched path. A detected rename would hide the path a file was moved from."""
        output = self.command("diff", "--name-only", "--no-renames", "-z", sha(base), sha(head)).stdout
        return [safe_path(path.decode()) for path in output.split(b"\0") if path]

    def parents(self, commit):
        return self.text("show", "-s", "--format=%P", sha(commit)).split()

    def merge_local(self, base, head, effect):
        current = self.resolve(self.branch)
        if current != base:
            require_merge_identity(base, head, self.parents(current))
            if f"Agent-Effect: {effect}" not in self.text("show", "-s", "--format=%B", current).splitlines():
                raise Closed("Base moved to an unrelated merge")
            return current
        self.text("merge-base", "--is-ancestor", sha(base), sha(head))
        merge = self._commit_tree(self.text("rev-parse", head + "^{tree}"), [base, head], effect)
        self.text("update-ref", "refs/heads/" + self.branch, merge, base)
        require_merge_identity(base, head, self.parents(merge))
        return merge

    def merged_locally(self, base, head):
        """The merge of an interrupted merge_local(), if it did move the run-owned base branch."""
        current = self.resolve(self.branch)
        return current if current != base and self.parents(current) == [base, head] else None

    def refresh_base(self, head, base, effect):
        # merge-tree writes objects without a checkout, hooks or user merge drivers.
        result = self.command("merge-tree", "--write-tree", sha(head), sha(base), check=False)
        if result.returncode:
            raise Closed("Base refresh has conflicts; no file was overwritten")
        tree = sha(result.stdout.decode().splitlines()[0])
        # This is a candidate checkpoint incorporating a moved baseline, not
        # the final [base, candidate] merge receipt verified by merge_local().
        return self._commit_tree(tree, [head, base], effect)

    def publish_branch(self, branch, head):
        self.text("check-ref-format", "refs/heads/" + branch)
        self.text("update-ref", "refs/heads/" + branch, sha(head))
        self.remote("push", "--porcelain", "--no-follow-tags", "origin", "refs/heads/" + branch + ":refs/heads/" + branch)

    def fetch_merge(self, revision):
        self.remote("fetch", "--no-tags", "origin", sha(revision))
        return self.resolve(revision)
