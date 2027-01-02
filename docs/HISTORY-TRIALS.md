# Disposable local Codex development trials

This controller checkout can supervise the history usage task in WSL with
local Codex CLI, Git and rootless Podman. It has no remote control listener.
It does not attach this computer to a ChatGPT conversation. Use a clean,
trusted controller revision and the dedicated, already authenticated
`CODEX_HOME`. Run from the controller repository root.

Use a local checkout at the multi-status revision, before history gained
usage reporting. The benchmark requires the original project history,
multi-status and usage tests (at least 32 tests). The working tree, existing runs and their budgets remain separate.
The provider can receive tracked product files, paths, the goal and test diagnostics.

## Pinned WSL trial

Use an already fetched, trusted controller commit and a local product
commit. Set `repo` and `product` to their absolute checkout paths and
`rev` and `base` to their respective full commit IDs. Select the directory
containing Codex CLI 0.180.0 with `CODEX_BIN` if needed.

```bash
(
  set -euo pipefail
  launch=$(mktemp)
  trap 'rm -f -- "$launch"' EXIT
  git -C "$repo" show "$rev:scripts/history_trials/pinned.sh" > "$launch"
  bash "$launch" "$repo" "$rev" "$product" "$base"
)
```

The launcher checks its own revision, stable Python 3.15 and Codex
login. It creates a separate detached controller and runs its self-test
and offline timing, cost and review regressions using trusted fixtures.
It pulls the pinned Podman image if missing and checks the product without
generation. Append `--start` to the **bash** invocation for one live
trial with the same checks, up to 20 calls, 450,000 admission tokens
and permission for a verified private merge. This can consume provider
quota. It never pushes to the source repository. Concurrent launches
for the same user are refused.

The isolated product must include all ancestors of the requested commit.
A local fetch can report success despite a missing parent in a shallow
source. The launcher checks the copied history before spending a model
call. If that check fails, provide a complete local copy of the product.

Keep the printed session and log paths. The live trial prints status,
context totals and usage when results are available. In `results.json`,
a turn's `lookup_reason` explains an available follow-up and `lookup_limit`
identifies a restriction. `secondary_matches` counts extra search locations.
A turn with `status: protocol_error` consumed a response that the controller
discarded. Both counters contribute to measured usage when present.
An unmeasured call still prevents a complete cost comparison.
Neither an allowed follow-up nor a search match proves a file was read.

The `efficiency` entry measures a single trial. The comparison target is
at most 14 reservations and 350,000 reported input plus output tokens.
Cached input is included once. Lookup tokens are the subset spent on
`need_context` replies. A verified delivery with complete counters records
`met` or `exceeded`. A verified delivery with incomplete counters records
`unmeasured`. All other outcomes record `unverified`, even when inexpensive.
The benchmark has no effect on admission, retries, approvals or the trial
exit code. Compare fresh trials on the same product and report the full
cost of any continuations.

## Early production verification

The history trial pins the owner's CLI checks, adapter and diagnostic vocabulary
in the local project policy. This is an opt-in controller feature. Other
projects keep their verification workflow and do not load a history task.
The controller never resolves an executable from a product path or a saved
policy value.

1. After a developer commit passes the original suite with retained identities,
   the controller runs the fixed CLI scenarios in rootless Podman during
   `verify`, before paying for the first independent test proposal.
2. It saves the outcome in the same verification receipt, bound to the exact
   revision. Recovery reuses a saved receipt. A complete failure report sends
   one bounded correction to the developer for all failed cases. Only trusted
   descriptions are included. Candidate output and hidden assertions stay
   out of the advice.
3. On the next production revision it checks the failed cases first, then
   the remaining cases on another clean snapshot. Each scenario runs once
   during this observation. A missing result, a changed driver, a lost baseline
   test or an identical failing tree cannot trigger another paid correction.
4. An early pass does not authorize delivery. The tester still has to demonstrate
   negative controls on the original code and pass on the candidate. Frozen
   tests stay in force. Both final reviews and the normal merge gates still
   apply. A delegated trial independently rechecks the entire CLI suite on
   the exact candidate and again on the resulting private merge.

The launcher prints `Early CLI checks` and records the head, tree and failed
case names in `results.json` under `early_checks`. An early correction consumes
one existing production repair. It cannot grant extra calls, tokens, file
access or approval. A manually approved run can finish its normal merge
and postmerge stages with the same controller. Only the local trial driver
can attest to a verified trial.

### Recover a local verification

Use the **original controller checkout**, the session's product directory and
its private state directory. With `session` and `controller` set to the absolute
paths printed at launch, inspect the current run first.

```bash
export XDG_STATE_HOME="$session/state"
cd "$session/product-1"
"$controller/scripts/agentctl" status
```

Select the product number printed for the affected trial. Check its run ID
and stop the foreground driver before taking over. For a held local verification,
run `agentctl retry` with that same executable. Confirm `reconcile` for a pending
local operation, or `reverify` for a terminated check after fixing its external
cause. For a running checkpoint, follow the displayed one-step command directly.

```bash
"$controller/scripts/agentctl" resume --one
"$controller/scripts/agentctl" status
```

The controller reattaches the pinned checks only if the bundled driver matches.
A saved receipt is consumed once. Without a receipt the same local verification
can run again. A terminated witness gets a separate attempt for that specific
mutation. Prior green guards and frozen tests remain bound to the candidate.
An uncertain model call still requires its own separate recovery decision.

This procedure continues the controller in the foreground. It does not import
private merge delegation, increase the budget, replace a trial report or
attest to a completed benchmark. Further development steps can use the model.
Do not use the budget continuation option to recover a pending verification.

### Late receipts and incomplete totals

The driver stages a valid receipt in its temporary directory. In a separate
CLI process a profile hook publishes it atomically at entry to `usage_report`.
The hook neither changes the function's result nor relies on a delay.
The driver checks the published bytes and allows only that rename during
the hook. If the hook misses its boundary the observation is unavailable.

Both pending and abandoned intents use the following matrix in text and JSON.

| Dispatch state | Receipt visible | Required result |
|---|---|---|
| `not_started` | Never | One unsent, no tokens, complete |
| `not_started` | Before inspection or at the boundary | Exit 2, empty stdout, sanitized error |
| `started` or `dispatched` | At the boundary | Exactly one recorded call |

Separate filtered cases require a dash and a partial marker on both the
row and total for an unknown call or a recorded call without counters.
An unsent-only control must remain complete.

### Legacy reservations and consumed requests

The early checks also exercise six budgeted runs. A pending or abandoned
`not_started` intent can precede a ledger entry, hold a reservation or
already have a released reservation. The driver first supplies a request
and then removes only that field. Both outputs must show one unsent call
per run, no reported tokens and complete accounting. The ledger bytes
must remain unchanged. A missing ledger, a wrong checksum or a recorded
charge contradicting an unsent intent must fail privately.

A second check uses matching consumed metadata and durable receipts for
both a model and a verification effect. It changes only the optional
metadata request to null, a list or another well-formed request. Each
corruption must produce exit 2 with empty stdout and sanitized diagnostics.

These four checks also run on an isolated mutation that survives the
independent suite. If the mutation fails, a fresh clean snapshot of the
same head must pass the subset. The controller records only trusted labels.
A demonstrated difference requires independent test coverage even if both
reviews claim equivalence. Successful external checks alone cannot close a
gap. A disputed site with an inconclusive recheck retains the same comparison.

## Compare a retained candidate and a diagnostic patch offline

From a trusted controller checkout, set `run` to the absolute run directory
containing `state.json`, `head` to its exact 40-character candidate ID and
`patch` to a full-index Git diff or a ZIP containing one such patch. Keep the
original trial directory and locally cached Podman image available.

```bash
python3.15 -IBS scripts/history_trials/replay.py \
  --state "$run" --head "$head" --patch "$patch"
```

This command reads the patch as data. It does not import ZIP code, resume
a run, edit its checkout, call a provider or change a budget. It validates
the retained policy and scope, then runs the CLI scenarios and the original
plus generated tests on separate disposable copies. It checks the identities
across both versions and distinguishes base and generated test methods.
One method can have several failing subtests. The report shows their event
counts separately, with bounded in-file frame locations where available.
A new failure after applying the patch is marked `new`. The output excludes
raw tracebacks, subtest values and stored request bodies.

Exit 0 means the patched copy passed this diagnostic. Exit 1 means a check
failed on the patched copy. Exit 2 means the comparison could not be verified.
None of these results grants approval or replaces evidence in the retained run.
If the original controller has changed, use a fresh trial for development.

## Preflight without generation

```bash
product="$HOME/history-multi-status"
base=$(git -C "$product" rev-parse HEAD)
python3 -IBS scripts/history_trials/run.py --source "$product" --base "$base"
```

This creates a fresh checkout, validates the configuration and executes
the original tests in Podman. The image must already exist locally.
Normal live runs include the same preflight.

## Run without interactive prompts

```bash
python3 -IBS scripts/history_trials/run.py --source "$product" --base "$base" \
  --start --allow-private-merge --attempts 2 --calls 20 --tokens 450000
```

These flags authorize up to two separate local trials with 20 calls and
450,000 estimated admission tokens **each**. Provider billing may differ.
The default target is one independently verified completion. To compare
two successful deliveries, add `--successes 2`. The maximum is three trials.
Each starts from the same commit, in its own clean checkout without remotes
and with new test names and no inherited decisions. Later trials use
different implementation guidance and the same behavioral requirements.

The local controller invokes Codex for its normal roles. Tests execute
only in rootless Podman. The developer can change only
`agent_runtime/project.py`, `agent_runtime/project_cli.py` and
`agent_runtime/project_status.py`. Independent tests have separate new paths.
A returned chief consultation does not expand any write scope. The controller
validates each candidate and its independent negative and positive checks.

`--allow-private-merge` explicitly delegates a decision to the local launcher
for the exact new trial. It uses the owner API with the observed decision
hash and candidate binding and records the delegation in the action reason.
It requires both independent reviews, a permitted patch, no unresolved
calls, no severe approval history, and fresh external CLI checks on the
exact candidate. A known failing external check can trigger a bound revision
within the original repair allowance. The launcher checks the resulting
merge parents, tree, postmerge test identities and final goal evidence,
then runs its external checks again. Only `verified` in the session report
counts as success. The private repository's own `COMPLETED` alone is insufficient.
There is no automatic export, product branch update, push or GitHub merge.

Omit the delegation flag to stop at the owner decision. Uncertain calls,
provider errors, authority changes, severe findings and unrecognized failures
stop the session. A settled verification or context failure, admission
exhaustion, or a known failed external check with no revision available can
use a remaining pre-authorized trial. The launcher never raises a limit
automatically. Use one attempt when comparing the cost of a new controller
with an earlier run.

## Continue one budget stop

Preflight shows the cost of the selected review route before generation.
For slow steps the foreground launcher writes the phase and elapsed time
to stderr after five seconds and every 15 seconds thereafter, including
when logging through `tee`. The timer does not inspect the state or call
the provider. It shows elapsed time, not evidence that a step succeeded.
Use the session's `STOP` file to stop after the current step.

After each model reservation the progress line shows remaining tokens.
When available, it also compares a single pass with coordinated review
and correction. These are alternative projections. A test draft can
increase the forecast before the suite is frozen. A projected shortfall
does not stop an affordable required step. Actual usage can differ.
A line containing `retry` describes eligibility for another **fresh** trial.
It is unrelated to `agentctl retry`, which authorizes a replacement for an
uncertain effect.

A settled, run-wide admission stop on an active task can retain an exact
continuation checkpoint in the final row of `results.json`. Inspect the
forecast and the unmet findings first, under the same controller and
`CODEX_HOME`. Use the session directory and trial number from the log.

```bash
export XDG_STATE_HOME="$session/state"
scripts/agentctl budget --product "$session/product-1"
scripts/agentctl diff --product "$session/product-1"
```

If you choose to increase the allowance, set `run_id` to the full retained
run ID and `new_total` to the desired **lifetime** limit including prior
charges. This command authorizes more model calls without a further prompt.

```bash
python3 -IBS scripts/history_trials/run.py --resume-session "$session" \
  --run-id "$run_id" --tokens "$new_total" --start --allow-private-merge
```

The new total must cover the next admission and exceed the prior limit.
It cannot exceed 1,000,000. The minimum does not guarantee completion.
Omit `--allow-private-merge` to stop before approval. Delegation requires
the flag both at launch and at continuation. The caller cannot raise the
call cap or change the checkout, policy, verification or repair limits.

Continuation replaces the last trial report in place and preserves its
existing receipts, new test names, prior failures and charged usage. The
budget increase is recorded in the run's owner action history. No additional
trials or controller diagnosis are scheduled. An interruption immediately
after the grant and before the first tick permits the exact same command
again without a second increase. Once work advances, the old checkpoint
cannot grant more calls.

A different runtime, edited trial scripts, changed state or ledger, unknown
outcome, active writer, stop file or missing checkpoint prevents continuation.
Older sessions without this checkpoint require their original controller
and ordinary owner recovery. Keep the original worktree available.

## Observe or stop

The first line prints the session directory. Keep WSL running. From another
terminal, set `session` to that printed path and choose the current trial number.

```bash
export XDG_STATE_HOME="$session/state"
scripts/agentctl status --product "$session/product-1"
scripts/agentctl context --product "$session/product-1" --summary
cat "$session/results.json"
```

The report is written after each trial. It includes local run IDs, usage,
file selectors and check names. Review it before sharing. Keep state files
and credentials private. To stop after the active step, run
`touch "$session/STOP"`. A model call already in flight can finish and incur
charges. An interrupted or failed launcher does not restart itself.

## Optional offline controller diagnosis

Add `--debug-controller` to the live command to authorize one extra local
`codex exec` session after the last eligible unsuccessful trial. It has a
20-minute timeout and **separate provider usage outside the trial budgets**.
It receives the trial summaries and a fresh controller checkout with no
remote. It uses the workspace-write sandbox with command approvals disabled,
no network for commands, and a temporary home. The write sandbox does not
guarantee that all other files are unreadable. Use a dedicated WSL user
when additional filesystem separation is needed. The Codex client itself
uses the provider connection.

Inspect `diagnosis.txt` and the uncommitted changes in `diagnosis/`.
A proposed controller patch never replaces the trusted launcher or grants
itself permissions. A failed trial stays failed even if this session produces
a useful fix. The stop file prevents starting diagnosis, but does not interrupt
one already running.
