# Verify autonomous local delivery

Keep the controller, product and prior runs separate. Use the same controller
revision throughout one run. A new controller cannot resume a run bound to
another runtime. Do not copy its state, receipts or approvals into a new run.

## 1. Exercise the controller offline

From a clean controller checkout, use Python 3.11 or later and Git. The
focused tests use disposable products and controlled role responses. They do
not contact a model or require a provider login.

```bash
./scripts/agentctl self-test &&
PYTHONPATH="$PWD:$PWD/tests" python3 -B -S -m unittest -v \
  test_project_quality_control test_project_quality_probes \
  test_project_supplement_contract test_project_checks test_project_consult \
  test_project_compaction test_project_delivery_reserve \
  test_project_capacity test_project_economy test_project_repeats test_project_family_checks \
  test_architect_delivery test_project_budget test_project_context_report \
  test_project_forecast test_history_usage test_project_repair_limits \
  test_project_mutations test_project_evidence test_project_evidence_views
```

Run `./scripts/agentctl validate` for the full repository checks.
The focused cases make the following failures reproducible without relying
on a model to make a particular mistake.

| Situation | Required observation |
| --- | --- |
| First pass with sufficient evidence | No extra consultation |
| Architect asks for complementary ranges after reading a dependency | Exact edit anchors and the dependency remain together after a restart. No extra request is dispatched. |
| Owner observes the budget during dispatch | Reading works during the active step. A concurrent change still requires exclusive access. |
| Reviewer reports an unexplained gap | Chief can route to independent tests without a source edit |
| Two distinct defects under one criterion | Preserve three modules and reproduce each defect on its own earlier revision |
| Old proof offered for a later repair | Reject the proof before acceptance |
| Independent tests miss a changed input guard | Check isolated alternatives against the same tests. Record which guards survive and review the missing proof. |
| Only the independent proof needs correction | Keep the production revision and all frozen checks. Charge the test repair allowance. |
| Proposed advice would displace delivery | Record the skip and retain the ordinary repair checks |
| Request too large after a repair | Try a smaller verified view once, then stop before dispatch if still over budget |
| Unknown outcome during a consultation | Retain the charge and require a named owner decision |
| Background recovery succeeds | Stop at owner review, then verify the approved local merge before export |

## 2. Repeat a fixed product benchmark

Start Bash at the root of the **new trusted controller** checkout. Keep
that revision fixed until export. The source below is the original local
`history-multi-status` branch from the previous trial. It has repeated
status filters and lacks usage history. Set `previous` to a trusted checkout
holding that same branch and commit. Set `CODEX_HOME` to the intended profile
if you do not use the CLI default.

Keep the previous run and its supervisor untouched. The new trial has a
fresh product, private state and budget. Run every block in the same shell
from the controller directory. Use only its `agentctl` with an explicit
`--product`. Do not launch the product's copy of the controller.

Choose the same trusted Codex CLI on PATH as in the comparison run. Check
its printed version and login before proceeding. The original Python image
must be available in rootless Podman. Preparation and preview request no
model generation. Stop at any failed command.

```bash
controller=$(pwd -P)
: "${previous:?Set previous to the existing trusted product checkout}"
base=d0759e4e6aa5024eedf4b4b161605c2dd137467b
image=docker.io/library/python@sha256:c0f2c86bffc717a7b42cb53ff6022ff5f51f25f355ef496fca4b06b316e78fcd
export XDG_STATE_HOME="$HOME/.local/state"
export PATH="$controller/scripts:$PATH"
hash -r

test "$(command -v agentctl)" = "$controller/scripts/agentctl" &&
git -C "$controller" rev-parse HEAD &&
codex --version &&
codex login status &&
podman image exists "$image" &&
test "$(git -C "$previous" rev-parse refs/heads/history-multi-status)" = "$base" &&
lab=$(mktemp -d "$HOME/agentctl-evidence.XXXXXXXX") &&
product="$lab/product" &&
git clone --no-local --no-tags --single-branch --branch history-multi-status \
  "$previous" "$product" &&
test "$(git -C "$product" rev-parse HEAD)" = "$base" &&
printf 'New product %s\n' "$product" &&
agentctl init --product "$product" --image "$image" \
  --allow agent_runtime/project.py \
  --allow agent_runtime/project_cli.py \
  --allow agent_runtime/project_status.py \
  --test-pattern test_project_history.py \
  --test-pattern test_agentctl_da92b8c850e9.py \
  --test-pattern 'test_usage_*.py' --no-related-tests \
  --test-file 'tests/test_history_usage_{id}.py' \
  --min-tests 32 --risk medium --model-calls 20 --tokens 450000 &&
agentctl doctor --product "$product"
```

Record the new product path for later inspection. Expect 32 original
tests with zero failures, errors and skips. The explicit patterns keep
this baseline comparable. For general projects keep related tests enabled
and select an image that supports their dependencies.

```bash
goal='Add agentctl history --usage so operators can compare reported model consumption across local runs and see a combined total. Separate CLI options, project selection and presentation across the three authorized modules. Reuse the existing validated usage_report without changing it.'
accept='With --usage apply the existing exact status union, ordering and limit before reading usage. Check all run identities as before. Use the same validated snapshot per run. Read receipts only for selected runs. Invalid selected evidence must return exit 2 with empty stdout and no private data. JSON must contain only runs and totals. Each run has run_id, updated_at, status and these six metrics: reserved_calls, recorded_calls, unknown_outcomes, not_dispatched, reported_tokens, partial. Totals have only the same six metrics over selected runs. Sum observed input plus output once. Never add cache or estimates. Use null when neither counter was observed and preserve reported zero. Partial is true for unknown outcomes or any recorded call missing input or output. Not-dispatched alone is not partial. Empty selection gives runs=[], zero counts, null tokens and partial=false. Text shows the same metrics per run and a Total row, with - for null and a visible partial marker. Exclude objectives, prompts, raw receipts and provider metadata. Test the public CLI with temporary records, including filtered totals, zero, incomplete usage and corrupt evidence. Assert exit status before parsing JSON so unsupported options fail by assertion on the base.'
keep='Without --usage preserve history text and JSON, repeated status filters, ordering and limits. Preserve standalone usage output, read-only inspection, private directory and project/run identity checks. No Git, model, network or writes during inspection.'
agentctl run "$goal" --product "$product" --accept "$accept" --keep "$keep" --background --dry-run
```

Check the product path and revision, three writable modules, primary test
and reserved test paths. Confirm 20 calls, 450,000 tokens, owner approval
and the `Evidence`, `Economy` and `Recovery target` lines. Names of generated
tests are fresh for each run. Keep earlier diffs, findings and model traces
out of the product and prompts.

## 3. Start once and observe

The next command can send tracked files and diagnostics to the provider
and incur charges. Confirm `run` only after reviewing the preview. Keep
the host and WSL running. The supervisor advances eligible work, including
repairs and consultations, until a decision or a hard stop.

```bash
agentctl run "$goal" --product "$product" --accept "$accept" --keep "$keep" --background
```

Record the run ID. These commands inspect progress without generation.

```bash
agentctl status --product "$product"
agentctl context --product "$product" --summary
agentctl usage --product "$product"
agentctl budget --product "$product"
```

- Compare `Production repairs` and `Test repairs`. A correction confined
  to additional independent checks should spend only a test repair.
- Inspect `agentctl context --product "$product" --role chief_plan` after
  a referral. A successful first pass can have zero referrals.
- For a hold, preserve the reason, counters and candidate. Keep both
  limits fixed. Record any manual recovery separately. A stopped run
  cannot establish successful autonomous delivery.

For this fixed exercise use 200,000 tokens at the first successful
review, 280,000 after one correction or 350,000 after two as evaluation
targets. These estimates leave contingency for context and advice. They
are separate from the configured limit. Compare complete reported input
plus output at the **same milestone** and count cached input only once.
Report unknown outcomes and estimates separately. Compare lookup tokens
and repeated source bytes by role. Removed bytes alone do not measure
token savings. The previous trial paused at 363,001 reported tokens and
14 calls before its second test correction. After a manual budget increase
it reached owner review at 532,922 tokens and 19 calls. Keep this trial at
450,000. Reaching the approval screen alone does not demonstrate correctness.

## 4. Review the actual result

Wait for `NEEDS_DECISION` with `APPROVAL_REQUIRED` at `merge`. An earlier
request for a decision needs separate inspection. Check that the run ID
and candidate match the result under review.

```bash
agentctl diff --product "$product"
```

Inspect the complete production patch, independent assertions and any
reproductions. Under `Guard checks`, compare detected, survived and
inconclusive results. Each alternative removes one rejection in an
isolated snapshot. A survivor can expose a missing assertion or a second
guard covering the same input. An inconclusive or unselected case provides
no proof. Review any gaps before authorizing a merge. Check retained
tests and recorded repairs alongside the final test count.

For the owner's review, keep these checks out of the model prompt.

- Confirm a distinct valid pending model ID succeeds with balanced
  reservations. Changing only that ID to an invalid path-like value must
  fail even when the target is absent. Also check a present target.
  Observing file opens alone cannot establish whether a path was probed.
- Check an unresolved model request with a matching ID and wrong nested
  payload type. Independently vary request ownership and dispatch metadata.
  Retain valid historical inputs and check both output modes for exit 2,
  empty stdout and sanitized stderr on invalid selected evidence.
- Check historical text and JSON, status union and limits, cache accounting,
  observed zero versus missing values and the original standalone usage view.

Only the owner can authorize the reviewed candidate with
`agentctl approve --product "$product" --full`. This authorizes a merge in
the private local repository. Wait for `COMPLETED` with a verified local
merge and postmerge tests. To export that result to a new local branch,
run the following from the controller checkout.

```bash
agentctl export verified-history-usage --product "$product" &&
git -C "$product" diff --stat "$base" verified-history-usage &&
test "$(git -C "$product" rev-parse HEAD)" = "$base"
```

The original checkout stays untouched. Export neither switches branches
nor pushes to GitHub. Record controller and product revisions, CLI version,
model, image digest, original and postmerge test counts, independent checks,
repairs, decisions, calls and token admission. Repeat with unrelated tasks
before drawing conclusions about reliability.

See [local projects](LOCAL-PROJECT.md) and [token planning](TOKEN-PLANNING.md).
