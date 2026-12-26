# Release and versioning policy

Current distribution: **1.10.1**.

The distribution version in `pyproject.toml` and `control_plane_core.__version__`
is separate from wire identities authored in
[config/contract-set.json](../config/contract-set.json). Those identities are
projected into the [generated contract table](../README.md#contracts). A profile
change does not automatically change every core/wire contract.

Tags use `vMAJOR.MINOR.PATCH`, exactly matching the tested distribution version.
Do not restart numbering merely because a repository becomes public. A merged
source revision is not a claim that a GitHub release or registry upload exists.

## Compatibility and support

Patch releases fix compatible defects, packaging and documentation. Minor
releases add compatible functionality. Breaking public API, CLI, state or wire
changes require an explicitly documented compatibility decision and appropriate
major version or separately versioned contract. Do not rename technical APIs for
branding. Support covers `main` and the latest public release, with no guaranteed
older backports, as detailed in [SUPPORT](../SUPPORT.md).

Consumer source pins and installed runtimes do not update automatically. Review
and run that consumer's own acceptance/activation gates before adopting new core
bytes. Runtime upgrades still require the documented quiescent boundary.

## Build and inspect the actual distribution

Use a disposable build environment with Python 3.11+ and the declared setuptools
backend (77 or later). No build-time dependency is installed by the runtime.

```bash
python3 -m venv /absolute/build-env
/absolute/build-env/bin/python -m pip install 'setuptools>=77'
/absolute/build-env/bin/python scripts/check_distribution.py   --output /absolute/private-audit/package-check
```

The checker builds a source archive with the backend declared in `pyproject.toml`,
safely extracts it in a clean temporary directory, and builds a wheel from those
extracted bytes. It validates metadata, exact license/NOTICE/branding-policy
bytes, package inventory and source-check inputs; then installs the wheel without
network dependency resolution in a fresh virtual environment. CLI and pure-core
conformance smoke tests run outside the checkout. Reports include artifact hashes
and the build-tool version. This is a functional round-trip, not a claim of
bit-for-bit reproducible builds across arbitrary platforms or build backends.

CI separately runs the operational lifecycle from installed bytes with
`reference_runtime` removed, and executes actual rootless Podman. Those tests
remain required; an import/CLI smoke test is not a substitute.

## Publishing

Complete [PUBLICATION](PUBLICATION.md) first. The maintainer reviews the exact
commit's CI, provenance, redacted history audit and external publication gates.
Create the matching annotated tag on that commit, verify its target, then publish
release notes with compatibility, supported scope, known limits and artifact
SHA-256 values. Protect release tags against replacement/deletion. Do not retag
an existing release; issue a new version for corrections.

Registry publication is optional and separate. Confirm ownership of the actual
package namespace, inspect the final archives, and use a separately approved
publication workflow/credential. The repository's CI only builds/tests artifacts;
it does not upload to PyPI, enable public visibility or grant release authority.

## Unreleased: every stopped delivery has a way forward

- A lost answer of GitHub or the Git remote and a refused question to GitHub are outages with bounded retries. So is a local tool, such as Git or Podman, that breaks while a merge or the finished goal is verified. A push that the remote refuses stops the run. The pull request itself shows whether a publication, merge or closing took place, so an unanswered write no longer locks a run.
- `cancel` is offered until the run ends, and `replan` while the attempt is unmerged and its budgets allow another one, also with an unanswered effect. After exhausted technical attempts `replan` needs a `continue` first. Repeating `cancel` ends the run without an answer and names the pull request or merge that stays unsettled. Owner commands in the terminal wait for the step in progress and act before the next one, so a running `serve` or `resume` no longer refuses them.
- The tip of the base branch comes from Git. `base.sha` of a pull request only records where that branch once was. Commits that follow the last merge need successful trusted checks and are verified once, without a model call, before the goal completes.
- When somebody else changes, closes, squashes or retargets the pull request, the run stops and names it, and the pull request stays untouched.
- Proposals can delete and move files. Search also finds files with non-ASCII names (in UTF-8) and files whose contents are not UTF-8, and a common word in long lines no longer stops the run. `GIT_DIR` and related variables of a calling Git hook no longer redirect the run, and settings given with `git -c` no longer reach it. Repository names ignore letter case like GitHub does.
- For programs that read `diagnostic.code`: waiting for checks or a review is `EXTERNAL_PENDING` instead of `EXTERNAL_UNAVAILABLE`; an answer of GitHub that breaks off, is not JSON or lacks what was asked is `EXTERNAL_UNAVAILABLE` instead of `UNEXPECTED_ERROR` or `POLICY_BLOCKED`; a Git remote without an answer is `GIT_REMOTE_UNAVAILABLE` instead of `PROCESS_FAILED` or `PROCESS_TIMEOUT`, and a push that it refuses is `GIT_PUSH_REFUSED` instead of `PROCESS_FAILED`; a container that Podman cannot start is `PROCESS_FAILED` and no longer a failed verification; a missing GitHub credential is `CREDENTIALS_UNAVAILABLE`, a question that GitHub refuses `GITHUB_REFUSED` and a pull request that somebody else changed `PULL_REQUEST_CHANGED` instead of `POLICY_BLOCKED`. `PUBLICATION_NOT_CONFIRMED`, `MERGE_NOT_CONFIRMED`, `CLOSE_NOT_CONFIRMED` and `GOAL_NOT_CONFIRMED` are new. `status` lists in `unsettled` what an attempt left behind.
- `tests/delivery` disturbs a delivery at every exchange with GitHub and the Git remote from its first publication on, with a strict double of the GitHub API and real Git remotes. A live GitHub repository and a live model were not part of these tests.

Policy, goal and receipt formats are unchanged. The changed runtime bytes need the usual pause and `upgrade` at a quiescent boundary, and worker attestations need renewed commissioning. Without an active attempt, a run that an earlier version stopped after its last merge or after exhausted technical attempts goes on after `upgrade` and `continue`; after another stop, such as an unreachable Git remote or a refused discovery, it needs `replan` as well. An attempt with a changed candidate, a pull request or a pending effect cannot cross that boundary. Settle it with the earlier version first: use `continue` if its technical attempts are exhausted, then finish the item, or retire the attempt with `replan` while it is unmerged. If the earlier version cannot do that either, settle the pull request by hand and start a new run.

## 1.10.1: audited recovery and worker fixes

- Exact-bound owner reverification for completed observations; the retired generic retry never grants authority.
- Identical validation for staged/final edits, adapter/model-bound smoke attestations, safe OS locks and live subprocess output limits.
- Source and built-archive identity scans, consumer-neutral portable transfer tooling and public-origin provenance locks.
- Real adapter and pipe regressions preserve uncertain-call fences, frozen assertions, budgets and original receipts.

This release does not rewrite prior history, publish the repository, establish legal clearance or claim a live target-host smoke. Existing experimental worker attestations require renewed commissioning after code review; unknown old turns still require explicit owner reconciliation/retry.

## 1.10.0: shared autonomy and worker integration

- Purpose-bound work-plan authorization and separate exact-candidate merge approval.
- Typed, persisted technical recovery without relaxing scope, risk, budget or uncertain-effect gates.
- A portable controller-brokered worker package, included in source locks, distributions and runtime fingerprints, with credential-free inspection of the pinned official CLI capabilities.
- Shared scenarios exercise the actual production adapters. Package and controlled-runtime tests do not establish live model convergence or authorize deployment.

Existing wire contract identities remain unchanged. Historical candidate approvals
do not become work-plan authority; an eligible owner-operated runtime upgrade and
fresh owner continuation remain required.

## 1.9.2: publication preparation

- Modern SPDX packaging metadata and explicit license-file inclusion.
- Source-archive to wheel to clean-install checks and negative regression tests.
- Pinned GitHub Actions, bounded job execution, issue forms and maintainer routing.
- Read-only settings audit and a manual administrator configuration guide; no
  automated settings changes, visibility changes or policy bypass.
- Correctly staged publication gates, current support policy, provenance and
  trademark-permission routing, and consumer-neutral public documentation.

The runtime's effect/receipt, approval binding, recovery, provider dispatch,
wire-contract and persistence semantics are unchanged.

## 1.9.1

Fixes environment-dependent redaction corrupting run IDs and hashes in readable
output. Credential inference uses name suffixes and short inferred values match
whole tokens. Explicit credentials retain substring redaction before truncation;
masking is a single pass so replacement markers cannot be corrupted.

## 1.9.0

Adds read-only operator explanations, readable CLI formats, explicit result
location, generated workflow documentation, and a local UI overview. JSON
remains the default. See [OPERATOR-EXPERIENCE](OPERATOR-EXPERIENCE.md).
