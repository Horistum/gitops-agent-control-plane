# Evaluate the controller on a small change

Pick one reproducible failure in a CLI or a configuration validator. A good
first task is rejecting an invalid manifest while continuing to accept a valid
one. Work on a disposable checkout, with a pinned offline Podman image, local
publication and `auto_merge_ceiling` set to `none`. Leave deployment credentials
and cluster access out of the trial. A local merge updates only the run-owned
Git repository. Owner approval is a gate before merge, not a PR-only mode.

## 1. See a decision

Run `./scripts/agentctl tour` from the repository root. It runs two trusted,
deterministic reference fixtures, checks the actual merge evidence and validates
the policy rejection. For a persistent example, run
`./scripts/agentctl demo forbidden-path` and inspect the printed evidence directory.
The operational controller uses a separate provider and execution configuration.

## 2. Estimate the minimum cost in model calls

```bash
./scripts/agentctl run plan \
  --policy examples/operational/policy.example.json \
  --goal examples/operational/goal.example.json
```

The plan follows the same workflow reducer as the controller and includes
one discovery call per requested item. The adaptive graph has these minimums
for a clean pass at declared risk.

| Review policy | Low | Medium | High |
| --- | ---: | ---: | ---: |
| Standard | 5 | 7 | 9 |
| Additional challenge | 7 | 8 | 10 |

With the fixed graph, all items follow the high-risk route. Actual critical
files, additional context, repairs and repeated attempts can increase the cost.
High-risk work needs separate plan and merge decisions. Final merge authority
depends on the exact diff, reviews and current evidence.

`plan` reads only the two JSON inputs. `plan --format json` returns the item
routes and budget even on a shortfall. `doctor` marks an insufficient budget
as failed. CLI `start` refuses an impossible goal before initializing a run.
Embedders calling `Controller.start` directly retain support for partial runs
and can check `agent_runtime.planning.delivery_plan` first. The lifetime limit
still applies to every reservation. For example, 52 low-risk items need at
least 260 calls even without a challenge. The maximum policy limit is 256.
Split such a goal and keep regression tests in the product across runs.

## 3. Check your environment

Copy a [policy and goal](../examples/operational/README.md) outside the
product and replace the example values. Use the [operations guide](OPERATIONS.md)
for adapters, local publication and rootless Podman. Set a narrow source
allowlist, separate test paths and protected verification tools. Keep
credentials in operator-managed references.

```bash
agent-control doctor --policy "$POLICY" --goal "$GOAL" --junit-root "$SAMPLE"
```

- `doctor` can run configured readiness commands and read GitHub and Git.
  It does not submit a model turn. Require `ready` and inspect unchecked probes.
- `--junit-root` is optional. Point it at a trusted directory containing a
  representative report tree such as `results/*.xml`. Each test needs a
  nonblank, unique `classname:name` identity across all selected reports.
  Give parameterized cases distinct names. Exclude duplicate shards. Sample
  reports never authorize a change. The controller removes old reports before
  running the configured commands on fresh snapshots.
- New templates use `segments-v2`. A single `*` stays within a directory.
  Use `tools/**` for a whole subtree. Existing policies without `path_syntax`
  keep `legacy-v1`. Both versions reserve `.github`, `.agent-control` and
  `AGENTS.md` at every depth. Review `path_policy` in the doctor output before
  migrating. It compares all four pattern groups on the local base branch,
  with up to 20 examples. An unavailable comparison or a clean report says
  nothing about untracked or future files.

## 4. Review the evidence

```bash
agent-control start --policy "$POLICY" --goal "$GOAL" --state "$RUN"
agent-control explain --state "$RUN"
agent-control decision --state "$RUN" --format table
agent-control usage --state "$RUN"
```

A stop for a decision returns exit code 2. Inspect the patch and evidence
before taking an offered action. Approval binds the precise work plan or
candidate. An upstream change invalidates stale approval. GitHub publication
requires trusted GitHub Checks for the configured applications and revisions.
Commit statuses alone are insufficient.

| Observation | Expected next step |
| --- | --- |
| A high or critical defect in a proposal | Repair and review again. Owner approval remains required for that item's corrected SHA across replans. A change risk above the goal ceiling still blocks work. |
| A required test disappears, skips or fails | Stop delivery. Restore the earlier behavior and assertions. A frozen test file must retain its exact contents, even if the change is a comment. |
| A required document vanishes or becomes empty | Restore the document. The check cannot evaluate whether its prose is correct. |
| A check fails after merge | Preserve the merge SHA and investigate. Reverify unchanged inputs only when offered. A different fix requires fresh authority. After a cancel the next step looks at the merge once more, ends the run and names a merge that is still not verified. |
| GitHub is still waiting for review | The reason shows the merge state that GitHub names, such as `blocked` for a missing review or `draft`. The controller polls before recording a merge intent. It checks the current base and approval before attempting a new write. |
| GitHub confirms throttling | Nothing to do while `serve` or `resume --poll-seconds 30` runs; otherwise start one of them. The run respects the whole retry delay. Read-only PR context retries reuse the recorded model request. |
| GitHub or the Git remote does not answer, or GitHub refuses a question | Restore the connection, token or permission. The run asks a bounded number of times and then offers `continue`. Before a write is repeated, the run looks at the PR. GitHub itself refuses a second PR for the same branch and a second merge. |
| Somebody else changed, closed or merged the PR | Inspect the PR that the reason names. Cancel ends the run and leaves that PR as it is. Close a changed PR yourself before a replan. |
| The run should end now | Cancel, also in the middle of a step or an outage. Repeat it if GitHub does not answer, then settle the PR or merge that the reason names. |
| A verifier process stops with malformed JUnit, a timeout or excessive output | Inspect the recorded failure. Reverify after fixing the external cause, or retire unmerged work. Uncertain cleanup keeps the pending operation. |
| A model call might have been sent | Restore the exact receipt and use the offered reconciliation. Only an explicit `retry-effect` or `replan` can risk another charge. |

Earlier tests, frozen assertions, documentation and integration obligations
remain active throughout the run. The controller checks the branch tip again
before reporting success. Commits that followed the last merge need successful
trusted checks and are verified first, without a model call. This is a
point-in-time guarantee. Future changes outside this run require their own
checks. See [verification limits](VERIFICATION.md) for assumptions about the
test harness and the product.

## 5. Decide whether to expand the pilot

Compare the same starting commits and tasks with your usual PR process.
Record rejected and abandoned attempts as well as successes. Track active
review minutes, incorrect acceptances, unapproved writes, elapsed CI time
and actual provider charges per accepted change. Use provider billing records
for costs. The `usage` report counts reservations, recorded payload bytes,
provider-reported tokens, completed items and owner actions. `ci_wait_seconds`
counts time observed between GitHub Checks polls for the same phase and SHA.
It includes polling delays and can include downtime. Use the CI system for
actual job duration.

Keep run data private. The active snapshot references immutable attempt files
in `archive/`. Older inline archives migrate on save. A snapshot or attempt
is limited to 64 MB, an effect receipt to 8 MB and the archive to 512 MB or
1,024 attempts. The controller reserves headroom before dispatch and reads
the bounded archive for validation. A result too large for a receipt becomes
a recorded failure. Back up the entire paused, quiescent run using
`agent-control backup` and restore into a fresh directory. Copying
`state.json` alone loses the evidence. Follow the [upgrade procedure](OPERATIONS.md)
before changing runtime versions.
