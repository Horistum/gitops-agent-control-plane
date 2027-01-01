# Coordinated review and recovery

For a new local project with direct Codex and built-in unittest discovery,
add `--coordinate` at launch. This is explicit permission to transfer one
unused production correction to independent tests if the chief architect
authorizes it. Without the flag the original allowances remain separate.

```bash
agentctl run "$goal" --accept "$accept" --keep "$keep" --coordinate --background --dry-run
agentctl run "$goal" --accept "$accept" --keep "$keep" --coordinate --background
```

Check the branch, base, grant, test patterns, limits and provider before
confirming. After confirmation the supervisor can perform permitted work
while the terminal is closed. It waits for the owner at approval gates and
for unresolved dispatch outcomes. The model cannot increase budget, change
the grant, approve a merge or publish code.

## How a correction works

1. A medium testing or evidence gap with a free test path can trigger an
   early architecture opinion on the exact candidate. The controller checks
   available calls, per-role and total tokens, including the tester's frozen
   suite and required fresh reviews. Without room it goes directly to repair.
   It does not show the first verdict to the second reviewer.
   A medium correctness finding alongside a medium testing or evidence
   gap can also qualify on noncritical low or medium risk autonomous
   work with chief consultation enabled. This requires capacity for the
   opinion, a developer correction, independent testing and fresh reviews.
   Otherwise the developer takes priority over an optional opinion.
2. The early opinion cannot approve a candidate. The controller combines
   blocking findings and criterion gaps. A second opinion cannot erase
   a first finding. Actual production failures still require source work
   and independent reproduction. Scope, risk and severe issues keep the
   normal restrictions and owner gates.
3. When capacity permits, the chief can advise on a batch. For a test-only
   gap, it can send the batch to the tester or stop. On exhaustion, only
   an explicit chief decision can transfer a production slot. For example,
   two plus two becomes one plus three, once per attempt. No additional
   paths, calls or tokens are granted. A declined or unaffordable transfer
   leaves the allowances unchanged.
4. The tester adds a new module. Each requested proof must identify a distinct
   new bound method. Production counterexamples for the same criterion share
   its mandatory paired revision method. The harness checks method execution,
   original failures, valid controls and the retained suite. Links establish
   traceability. The reviewers still inspect what the assertions prove.
5. The final candidate requires the complete applicable review sequence and
   owner decision. Always inspect the final patch, findings and evidence.
   Run `agentctl approve --full` only for an exact patch you intend to approve.

## Recover a previously blocked local candidate

This is a fresh, potentially billable run for a reproducible defect in the
original requested behavior. Use the same clean product checkout and base.
Keep the old controller installed. Set the following shell variables to the
two absolute paths to scripts/agentctl, the product directory, the full
old run ID and the concrete failure. Verify that the old run is still current.

```bash
"$old_controller" status --product "$product"
"$new_controller" recover "$run_id" --product "$product" --correct "$defect" --dry-run
```

Only after a successful preview, compare the proposed source revision,
objective, test module count, test hash and limits. To retire the current
attempt, use its original controller and read the interactive confirmation.

```bash
"$old_controller" cancel --product "$product"
```

Check the new preview against the original. Confirm the new budget separately.

```bash
"$new_controller" recover "$run_id" --product "$product" --correct "$defect" --dry-run &&
"$new_controller" recover "$run_id" --product "$product" --correct "$defect" --background
```

Recovery requires a settled, unmerged local candidate, matching goal and
test template, a remaining test path and an exact outstanding review with
medium evidence or testing findings only. A changed base, altered frozen
suite, prior guard or revision proofs that need the old receipts, unresolved effect, critical work
or severe finding stops this path. Preserve the old directory if any check
fails. Never alter its state or copy receipts between runs.

The controller reconstructs the old Git **tree** using validated text edits
and checks its tree ID in the new private repository. Commit IDs can differ.
The old source goes to the developer as an untrusted draft. Planning,
development, verification, reviews and decisions start fresh. The old tests
remain frozen. The tester adds coverage and must reproduce the owner's defect
on the reconstructed tree with a passing control. Earlier passing results
and approvals cannot authorize this candidate. This run uses the current
project settings and a new spending limit. The earlier run stays in history.

## Compare runs

```bash
agentctl status
agentctl context --summary
agentctl usage --repairs
agentctl usage --repairs --json
agentctl budget
agentctl diff
```

Run these commands from the product with the intended controller, or use
`--product`. Pass `--run-id` to usage to inspect retained work. Compare
completed runs at the same base, objective, model, tests, limits and merge
gate. Record unknown calls, lookups, total reported tokens, repair periods,
guard observations and owner interventions. Compare results with an
independent set of valid and corrupt examples. A cheaper blocked attempt
does not establish an efficiency improvement.

Repair accounting starts with the first request carrying an increased
counter. The review that triggered a correction stays in its earlier period.
A period ends on the next increase or attempt. Historical calls without
enough information are unclassified. Cached input is a subset of input.
Reported totals exclude estimates and may be partial. Input byte reductions
measure serialized context only. Provider usage and actual charges may differ.

## Developer context after recovery

Coordinated developers can reopen small previously requested contract
examples and producer methods from their current revision. A checkpoint
records what was actually delivered. A search result alone does not grant
a new fixture preference. Reopened lines must match their Git blob and
the observed excerpt. They share the existing optional source budget.

If the developer blocks on high-severity missing evidence before its first
edit to a confirmed recovery, the chief can return that developer once
on the same revision. The return consumes one production repair. The
original correction, frozen tests and negative-control tree remain bound.
The high-severity finding still requires owner review before merging.

The [disposable WSL benchmark](HISTORY-TRIALS.md) runs separate
Codex trials for the usage-history task. Its optional delegation is limited
to fresh, isolated private merges. It cannot authorize a recovery with
severe findings or change the approval policy of an existing project.
