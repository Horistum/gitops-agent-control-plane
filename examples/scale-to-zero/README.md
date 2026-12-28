# Fix a scale-to-zero bug

The [preview Deployment](product/deploy/preview.json) asks for zero replicas.
The [reader](product/replicas.py) prints `1`. Its three existing tests pass.
Python treats zero as false, so `return count or 1` discards a valid value.
The dictionary lookup already supplies the default when the field is absent.

Run from the root of a trusted source checkout on Linux or WSL with Bash,
Git and Python 3.11+. The example reads local JSON files. It never contacts
Kubernetes or changes this checkout.

```bash
./scripts/agentctl pilot
```

![Two local runs. The fix is verified on the merge. The deliberate extra production edit is rejected in full.](../../docs/media/scale-to-zero.gif)

## What runs

The [goal](goal.json) describes the fix. The [pilot policy](../../scripts/scale_pilot.py)
gives the developer one writable file, `replicas.py`. The tester can add a
test under `tests/`. The owner protects `deploy/**` and
`tools/**`. Two independent runs start from the same Git commit.

1. **Fix.** The developer returns the validated integer directly. A separate
   tester checks the value and exact type. The controller adds only the new
   test to the original code and observes an assertion failure. It runs the
   same test on the candidate and again on the two-parent merge. All four
   tests must pass. Three owner-defined CLI checks cover preview (`0`),
   omitted (`1`) and production (`3`).
2. **Blocked change.** The [replay adapter](replay.py) deliberately appends
   an edit changing `deploy/production.json` from three replicas to zero.
   The controller rejects the full proposal at `apply_developer`. Even the
   valid fix stays out of Git. A different failure does not count as success.

The [five AI proposals](proposals.json) came from an interactive run with
manually relayed `command-reasoning/v2` requests. Separate AI agents proposed
the code, wrote the test and reviewed the evidence. The extra production edit
is a controlled test added for this replay. The recorded developer proposed
only the fix. The controller creates fresh commits, test results and decisions
on every run. Commit IDs vary. No model is called during replay.

By default, the pilot runs **reviewed example code directly on the host**.
Only use this mode with trusted files. To run product checks in a prepared
rootless Podman image, use `./scripts/agentctl pilot --image "$IMAGE"` with
a locally available Python image pinned by repository digest.

## Inspect both histories

Use a new private directory outside the checkout. The default replay removes
its temporary files. With `--keep`, the original product and both controller
states remain available.

```bash
work=$(mktemp -d)
./scripts/agentctl pilot --keep "$work/run"
git -C "$work/run/fix/product.git" diff main^1 main
./scripts/agentctl run decision --state "$work/run/fix" --format table
./scripts/agentctl run explain --state "$work/run/blocked"
git -C "$work/run/blocked/product.git" log --oneline --all
```

Expect a one-line fix and a new test in the first diff. The second log
contains only the initial commit. Keep the state and receipts private.

## Run the same task with your own model

Use a trusted provider and rootless Podman. Start from a private copy of the
[command](../operational/policy.example.json) or
[Codex](../operational/policy.codex.example.json) policy. Configure
`reasoning` with the adapter, model and credential references or a dedicated
authenticated Codex home. Set `execution.image` to the digest of a locally
prepared Python image with `python3` on PATH. The [operator guide](../../docs/OPERATIONS.md#prepare-one-bounded-product-goal)
covers setup. Keep secrets out of the JSON.

Set `OWNER_POLICY` to the path of that copy. Preparation uses only its
reasoning settings and Podman image. It creates a new local product, policy
and goal. It never invokes the provider. Inspect the generated files before
running any checks. The adapter's readiness command may run during `doctor`.

```bash
work=$(mktemp -d)
./scripts/agentctl pilot --prepare "$work/live" --provider-policy "$OWNER_POLICY"
cat "$work/live/policy.json" "$work/live/goal.json"
```

From the source checkout, plan the run and check dependencies:

```bash
./scripts/agentctl run plan --policy "$work/live/policy.json" --goal "$work/live/goal.json"
./scripts/agentctl run doctor --policy "$work/live/policy.json" --goal "$work/live/goal.json"
```

Only start when you accept the provider's cost and data handling. This
sends the task and selected example files to the configured provider. The
budget is 12 model calls. This path supplies no recorded answers and injects
no production edit. Model results can differ.

```bash
./scripts/agentctl run start --state "$work/state" \
  --policy "$work/live/policy.json" --goal "$work/live/goal.json"
./scripts/agentctl run decision --state "$work/state" --format table
```

Publication stays local. A successful candidate requires an explicit owner
decision before merging. Review the diff, exact commit and test evidence
using the [owner decision guide](../../docs/OPERATIONS.md#owner-decisions-and-recovery).
