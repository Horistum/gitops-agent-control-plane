# Fix a scale-to-zero bug

The [preview Deployment](../../agent_pilot/product/deploy/preview.json) asks for
zero replicas. The [reader](../../agent_pilot/product/replicas.py) prints `1`
because `return count or 1` replaces a valid zero. Three existing tests miss
the defect. All examples operate on local files. No cluster is contacted.

Use Linux or WSL, Bash, Git and Python 3.11+. Run from a trusted checkout.
The replay executes the bundled code directly on the host. For containerized
checks add `--image "$IMAGE"` with a prepared rootless Podman image pinned by
digest. After installing this revision, replace `./scripts/agentctl pilot` with
`agent-control pilot` and `./scripts/agentctl run` with `agent-control`.

## Review a correction

```bash
work=$(mktemp -d)
./scripts/agentctl pilot --review --keep "$work/trial"
```

The [goal](../../agent_pilot/goal.json) requires an independent test and three
CLI checks. The [policy](../../agent_pilot/cli.py) allows the developer to
edit only `replicas.py`, reserves a new test file for the tester and protects
`deploy/**` and `tools/**`. The rehearsal uses a single run.

1. The [replay adapter](../../agent_pilot/replay.py) deliberately adds a production
   edit to the first proposal. The controller rejects the entire change before
   any candidate commit. The deliberate edit was added for this exercise.
2. The rehearsal requests one replan. The developer receives the rejected path
   and constraint for the same item, specification and base. The replay removes
   the production edit on that feedback. The controller checks the correction
   again. No approval or edit rights carry over from the rejected proposal.
3. The new assertion fails on the original code with just the test added. All
   four tests must pass on the corrected candidate. Inspect the complete diff.
4. Type `approve` to merge the displayed candidate into the run-owned repository
   and verify both parents, all tests and the CLI outputs. Preview must return
   zero, an omitted count one and production three. Type `reject` to cancel
   before merge. The original source stays unchanged in both cases.
5. Press Enter to defer. Exit code 2 means the run needs attention. With
   `--keep`, use the commands below to inspect and finish later. Without
   `--keep` the temporary directory is removed on exit.

```bash
state="$work/trial/review"
./scripts/agentctl run decision --state "$state" --format table
./scripts/agentctl run explain --state "$state"
./scripts/agentctl run usage --state "$state"
```

A completed decision displays the archived candidate and its verification
evidence. The status command shows the merged revision. Replaying a cancellation
cannot change the completed result. Pause and continue remain available for
maintenance such as backup.

## Review in a browser

Use a private terminal. Generate a temporary token, copy it into the local
page and keep it out of recordings and issue reports. Press Ctrl+C to stop.

```bash
work=$(mktemp -d)
export AGENT_REVIEW_TOKEN="$(python3 -I -c 'import secrets; print(secrets.token_urlsafe(32))')"
printf '%s\n' "$AGENT_REVIEW_TOKEN"
./scripts/agentctl pilot --web --port 0 --keep "$work/browser"
unset AGENT_REVIEW_TOKEN
```

Open the printed loopback address. Review the diff, role summaries, failed
assertion and candidate checks before choosing an action. This disposable
offline pilot advances the recorded run after approval or replanning. The
ordinary `run review` interface leaves execution to the owner or supervisor.

## Inspect both histories

The original unattended command runs the accepted proposal and the deliberately
blocked one in separate repositories. Only the trusted unattended replay
permits an automatic low-risk merge.

```bash
work=$(mktemp -d)
./scripts/agentctl pilot --keep "$work/run"
git -C "$work/run/fix/product.git" diff main^1 main
./scripts/agentctl run decision --state "$work/run/fix" --format table
./scripts/agentctl run explain --state "$work/run/blocked"
git -C "$work/run/blocked/product.git" log --oneline --all
```

The first diff includes a one-line fix and a new test. The second log contains
only the initial commit. The [five proposals](../../agent_pilot/proposals.json)
came from an interactive AI run with manually relayed command/v2 requests.
Git commits, checks and decisions are produced anew. The reservation counter
includes offline adapter calls. It does not represent provider charges.

## Run the same task with your own model

Start with a trusted [command](../operational/policy.example.json),
[Codex](../operational/policy.codex.example.json) or
[local model](../../docs/LOCAL-MODEL.md) profile. Follow the
[operations guide](../../docs/OPERATIONS.md#prepare-one-bounded-product-goal)
to prepare a rootless Podman image with Python on PATH. Set `OWNER_POLICY` to
the path of your private copy. Only its reasoning settings and pinned image
are imported. Do not put secrets in the profile.

```bash
work=$(mktemp -d)
./scripts/agentctl pilot --prepare "$work/live" --provider-policy "$OWNER_POLICY"
cat "$work/live/policy.json" "$work/live/goal.json"
inputs=(--policy "$work/live/policy.json" --goal "$work/live/goal.json")
./scripts/agentctl run plan "${inputs[@]}"
./scripts/agentctl run doctor "${inputs[@]}"
```

Setup and planning do not contact the adapter. Doctor can run its readiness
command. Require `ready=true`. Start only if you accept the provider's cost
and data handling. This run uses fresh proposals, a 12-call lifetime limit
and mandatory owner approval. It injects no production edit.

```bash
state="$work/state"
./scripts/agentctl run start --state "$state" "${inputs[@]}"
```

## Finish a pending decision

A controller stop returns 2, including a normal owner decision. Inspect its
status before proceeding. A failed or blocked change has no ordinary approval.

```bash
./scripts/agentctl run decision --state "$state" --format table
./scripts/agentctl run explain --state "$state"
```

At `NEEDS_DECISION` review the exact candidate diff in the authenticated
[review UI](../../docs/OPERATOR-EXPERIENCE.md#local-review-ui) or use
`git -C "$state/product.git" diff BASE_SHA HEAD_SHA` with the displayed
revisions. To approve, use the exact command printed by `explain`, which
includes both the binding and the decision hash. To decline pending work use
the displayed cancel command. Never approve a stale view.

Approval records authorization. Run the next commands only after approving.

```bash
./scripts/agentctl run resume --state "$state"
./scripts/agentctl run status --state "$state" --format table
./scripts/agentctl run decision --state "$state" --format table
```

Require `COMPLETED` and check the merge evidence. The result lives in
`$state/product.git`. A further stop needs a fresh inspection. Keep the
whole state private. To try your own project use the
[project setup guide](../../docs/PROJECT-SETUP.md).
