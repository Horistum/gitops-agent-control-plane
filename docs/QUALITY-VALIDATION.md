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
  test_project_forecast test_history_usage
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
| Proposed advice would displace delivery | Record the skip and retain the ordinary repair checks |
| Request too large after a repair | Try a smaller verified view once, then stop before dispatch if still over budget |
| Unknown outcome during a consultation | Retain the charge and require a named owner decision |
| Background recovery succeeds | Stop at owner review, then verify the approved local merge before export |

## 2. Repeat a fixed product benchmark

This optional exercise uses a local copy of the earlier history feature
with repeated status filters and **without** usage history. Set `PRODUCT`
to a trusted checkout holding that local branch. Run in Bash from the
controller root. Ensure `CODEX_HOME` selects your intended login and
`codex` on PATH is the version you want to measure. Rootless Podman needs
the Python image available locally. These preparation steps do not request
model generation.

```bash
controller="$PWD"
export PATH="$controller/scripts:$PATH"
hash -r
lab=$(mktemp -d "$HOME/agentctl-quality.XXXXXXXX") &&
git clone --no-local --single-branch --branch history-multi-status \
  "${PRODUCT:?set PRODUCT to the original local checkout}" "$lab/product" &&
cd "$lab/product" &&
test "$(git rev-parse HEAD)" = d0759e4e6aa5024eedf4b4b161605c2dd137467b &&
test "$(command -v agentctl)" = "$controller/scripts/agentctl" &&
codex --version &&
codex login status &&
agentctl init \
  --allow agent_runtime/project.py \
  --allow agent_runtime/project_cli.py \
  --allow agent_runtime/project_status.py \
  --test-pattern test_project_history.py \
  --test-pattern test_agentctl_da92b8c850e9.py \
  --test-pattern 'test_usage_*.py' --no-related-tests \
  --test-file 'tests/test_history_usage_{id}.py' \
  --min-tests 32 --risk medium --model-calls 20 --tokens 450000 &&
agentctl doctor
```

Stop if a command fails. Expect 32 original tests with no failures, errors
or skips. The explicit patterns keep the baseline comparable across runs
in the slim image. For general projects keep related tests enabled and
select an image that supports their dependencies.

```bash
goal='Add agentctl history --usage so operators can compare reported model consumption across local runs and see a combined total. Separate CLI options, project selection and presentation across the three authorized modules. Reuse the existing validated usage_report without changing it.'
accept='With --usage apply the existing exact status union, ordering and limit before reading usage. Check all run identities as before. Use the same validated snapshot per run. Read receipts only for selected runs. Invalid selected evidence must return exit 2 with empty stdout and no private data. JSON must contain only runs and totals. Each run has run_id, updated_at, status and these six metrics: reserved_calls, recorded_calls, unknown_outcomes, not_dispatched, reported_tokens, partial. Totals have only the same six metrics over selected runs. Sum observed input plus output once. Never add cache or estimates. Use null when neither counter was observed and preserve reported zero. Partial is true for unknown outcomes or any recorded call missing input or output. Not-dispatched alone is not partial. Empty selection gives runs=[], zero counts, null tokens and partial=false. Text shows the same metrics per run and a Total row, with - for null and a visible partial marker. Exclude objectives, prompts, raw receipts and provider metadata. Test the public CLI with temporary records, including filtered totals, zero, incomplete usage and corrupt evidence. Assert exit status before parsing JSON so unsupported options fail by assertion on the base.'
keep='Without --usage preserve history text and JSON, repeated status filters, ordering and limits. Preserve standalone usage output, read-only inspection, private directory and project/run identity checks. No Git, model, network or writes during inspection.'
agentctl run "$goal" --accept "$accept" --keep "$keep" --dry-run
```

Check the product path, revision, writable files, primary test, two
reserved test paths, quality checks and forecast. Look for `Economy`,
`Recovery target` and `Protected from optional lookups`. Keep the product free of
the controller's extra tests, previous candidates and previous model traces.

## 3. Start once and observe

The next command can send tracked files and diagnostics to the provider
and incur charges. Confirm `run` only after reviewing the preview. Keep
the host and WSL running. The supervisor advances eligible work, including
repairs and consultations, until a decision or a hard stop.

```bash
agentctl run "$goal" --accept "$accept" --keep "$keep" --background
```

Use the same shell in the new product to inspect progress without generation.

```bash
agentctl status
agentctl context --summary
agentctl usage
agentctl budget
```

For a referral inspect `agentctl context --role chief_plan`. A successful
first pass can have zero referrals. For a hold, record the reason before
taking any action. Keep the limits fixed for the benchmark. A token hold,
unknown outcome or owner intervention during development counts separately
from reaching the final approval gate unaided.

For this fixed 450,000-token exercise use 200,000 at the first successful
review, 280,000 after one correction or 350,000 after two as evaluation
targets. They leave contingency for context and advice. They are neither
enforced sublimits nor a claim about future consumption. A run that stops
early, skips evidence or requires extra authority fails the autonomy check
regardless of its cost. Compare lookup tokens, repeated bytes and complete
reported input plus output at the same milestone. A prior run blocked
before its second correction is a partial comparison only.

## 4. Review the actual result

At `NEEDS_DECISION` check the stop reason and phase. Use `agentctl diff` to
inspect every source change, independent assertion and reproduction. Check
that valid historical inputs succeed and invalid selected evidence is
rejected without disclosure. Review the complete diff even after a focused
repair. A test count by itself does not establish correctness.
For the owner's offline review, include an unresolved model request with a
valid matching ID but a wrong nested payload type. Independently vary
request ownership and dispatch metadata. Check positive historical controls
and both output modes. Keep these cases out of the model goal and product
checkout so the experiment still measures independent discovery.

Only the owner can approve the reviewed candidate with
`agentctl approve --full`. This authorizes a merge in the private local
repository. With an active supervisor wait for `COMPLETED` and postmerge
evidence. Export with `agentctl export verified-history-usage` to a new
local branch. Inspect `git diff --stat HEAD verified-history-usage`.
The original checkout stays on its current branch. No push is required.

Compare runs at the same milestone. Record the controller and product
revisions, CLI version, model, image digest, original and postmerge test
counts, independent checks, repairs, decisions, calls and token admission.
Record unknown outcomes and estimated charges separately. Cached input is
already included in input. Bytes removed from a request are measured before
the diagnostic label and cannot establish actual token savings. Repeat
with unrelated tasks before drawing conclusions about reliability.

See [local projects](LOCAL-PROJECT.md) and [token planning](TOKEN-PLANNING.md).
