# Run the operational controller

For one local goal with CLI approval and export, start with the
[project guide](LOCAL-PROJECT.md). This page describes explicit policies
and the advanced local and GitHub workflows.

Use Linux or WSL, Python 3.11+, Git, a trusted JSON command provider and rootless Podman.
Codex CLI is an optional alternative provider.
Podman needs local cgroup v2 with systemd and delegated CPU, memory and PID
controllers; `doctor` checks these before any model turn. CI uses Ubuntu 24.04.
For older hosts, follow the [rootless delegation requirements](https://kind.sigs.k8s.io/docs/user/rootless/#host-requirements).
Install the distribution with `python3 -m pip install .`, or use
`./scripts/agentctl run` instead of the installed `agent-control` command.
The controller runs as the owner. A local review UI and single-tick scheduling
entrypoint are available; neither requires a hosted service.

## Prepare one bounded product goal

1. Use a clean product Git checkout. Its `origin` must identify the configured
   GitHub repository and its base must equal the current remote branch.
2. Copy `examples/operational/policy.example.json` and `goal.example.json` outside
   that product. Replace all placeholder paths, repository identity, context,
   criteria, test commands, JUnit selectors and required check names/App IDs.
3. Configure `reasoning.kind=command`, an absolute trusted adapter executable and
   explicit credential references. The primary example uses the versioned JSON
   protocol documented in [middleware integration](MIDDLEWARE.md). `doctor`
   checks executable availability, not model authentication or quota.
   For Codex, copy `policy.codex.example.json` instead and configure a dedicated
   authenticated `codex_home`. That optional transport retains its existing
   ChatGPT login contract. CI exercises Codex CLI 0.153.4 and 0.180.0 using
   a loopback Responses fixture and empty homes. See [account observations and
   recovery](LOCAL-PROJECT.md#check-a-codex-limit) for an interrupted local run.
4. Prepare the product's build image and dependencies before the run. Pin the
   image by a locally available repository digest. Execution never pulls images
   or enables the container network. For a Python-only experiment, for example:

   ```bash
   podman pull docker.io/library/python:3.15-slim
   podman image inspect docker.io/library/python:3.15-slim --format '{{index .RepoDigests 0}}'
   ```

5. Provide the controller's GitHub credential through the configured environment
   variable (the example uses `GH_TOKEN`) or an explicit credential broker reference,
   and configure Git's transport separately. Only explicitly configured model
   credentials enter the trusted command adapter's environment. GitHub credentials
   are not automatically inherited by that adapter. Resolved secrets are never
   inserted into controller requests, policy, snapshots or receipts; the trusted
   adapter must also avoid echoing them in its response. Keep secrets out of Git.
6. Protect the target branch with PRs, resolved review threads, strict required
   checks bound to the declared App IDs, and no delete/force-push bypass. Classic
   protection or compatible active rulesets are supported. Permit two-parent
   merge commits. The controller reads and enforces protection; it does not alter it.

The policy is operator authority; models never choose executable commands. Keep
verification tools and existing tests protected. Grant only the source paths the
bounded goal needs. The example goal is illustrative and must match the actual
product; it is not inferred from README prose.

Item IDs use letters, digits, hyphens and underscores. Behavior criteria require
new-behavior negative controls; compatibility criteria require regression bindings.
Documentation-only items run the existing suite and document evidence without
inventing behavior bindings. Set `adaptive_agent_graph` to false only when the
operator requires the full review graph for every risk level (default: true).
Policy CLI cases are invariants checked on every candidate and merged item, so
they must be valid at every intermediate delivery stage. Item-specific future
behavior belongs in the corresponding item's acceptance criteria.

```bash
agent-control doctor --policy /absolute/policy.json --goal /absolute/goal.json
agent-control start --policy /absolute/policy.json --goal /absolute/goal.json \
  --state /absolute/agent-runs/my-goal
agent-control status --state /absolute/agent-runs/my-goal
agent-control resume --state /absolute/agent-runs/my-goal
```

`doctor` makes prerequisite/governance observations but makes no model call and
cannot certify account quota or a product build. `start` creates a private,
run-owned bare Git repository. Model proposals and tests operate on exact snapshots.
GitHub publication pushes an attempt branch and opens/reconciles its PR. It never
pushes directly to the protected base. Model-generated code does not run on the
controller host in the GitHub profile.

`resume --poll-seconds 30` waits without spending model turns while CI is pending.
Each invocation has a step bound; `--max-steps` controls it. Exit 0 means the goal
completed; exit 2 means inspect status or continue the pending run. `status` is
read-only. The final merge SHA and private receipts define the validation scope.

For one combined explanation, run `agent-control explain --state RUN`.
`status --format table` and `decision --format table` provide readable views
alongside their default JSON. The [operator guide](OPERATOR-EXPERIENCE.md) explains
the recovery verbs and state layout; the [phase map](WORKFLOW.md) shows the graph.

## Provider protocol and local operation

The direct Codex CLI reports token counts in the JSONL `turn.completed`
event. In `agent-control usage`, the portable totals contain input, output
and cached input tokens. Additional CLI counters `cache_write_input_tokens`
and `reasoning_output_tokens` are available per call under
`provider.codex_usage_details`. They are never added to those totals.
The reader also accepts the older direct CLI receipts with these counters
inside `usage` and leaves the original files unchanged. Command adapters and
brokered workers retain their own contracts.

If an older run reported a usage error after a completed model turn, check
`status` and the pending effect before taking any action. An observation
failure alone does not justify redispatching the model. Use a fresh state
directory for an independent trial with a new controller revision. Follow
the upgrade procedure below for existing runs.

`reasoning.kind=command` invokes the owner-provided `argv` in an empty directory
with an allowlisted environment. Stdin contains `{instructions,input,output_schema}`;
The legacy protocol (absent `protocol`, or `protocol=1`) returns one role JSON
object on stdout. With `protocol=2`, stdin also supplies model/effect identity and
the response envelope schema; stdout wraps the role result, usage and provider
metadata. The command provider is trusted infrastructure: authenticate using
explicit model credential references, and keep product/GitHub credentials separate.
No fixture implementation is selected
by operational configuration. `agent-control schema developer` prints the contract.

For owner-trusted local code, choose `publication.kind=local` and
`execution.kind=trusted-local`, then pass `--trusted-local` to `start`. This mode
executes real tests and merges into `<state>/product.git`; the original checkout
stays intact. GitHub publication and CI-specific criteria are unavailable in this
mode. Inspect/fetch the resulting commits from the run-owned repository. Local
execution is not a sandbox for untrusted generated code.

## Optional token limits

Set the optional top-level policy property `"context_mode": "indexed"`
to search literal content, paths and Python symbols on the selected Git
revision. It reports bounded call and import hints and excerpts. Dynamic
dispatch may not be visible. The runtime keeps required source files,
explicit requests, summaries and hashes. Request an older optional file
again to see its content. Without this setting the original search and
context retention rules apply. This option is independent of token limits.

For a new run, add a `tokens` object inside the policy's existing `limits`.
This example sets a lifetime allowance of 320,000 input and output tokens
combined, with separate allowances for the developer and tester.

```json
{
  "total": 320000,
  "limits": {"developer": 64000, "tester": 70000},
  "overhead": 10000,
  "output_reserve": 2000
}
```

All four fields are required. Use integer counts. A zero allowance disables
dispatch in that scope. Roles omitted from the inner `limits` share the total.
The existing `model_calls` limit also applies.

Before dispatch the controller reserves one token per three UTF-8 bytes of
the serialized role request, rounded up, plus `overhead` and `output_reserve`.
It increases the overhead estimate when observed input exceeds the estimate.
This controls admission only. A response can exceed its reservation. An
overrun stops further calls in the affected scope. Missing counters retain
their estimates, explicit zero counts release them, and cached input is
counted once. An uncertain dispatch stays charged even after an explicit retry.

`agent-control usage --state RUN` includes `token_budget` for these runs.
Check `charged`, `estimated_tokens`, `remaining`, `overrun` and `by_role`.
The private `token-budget.json` is part of the backup and must accompany a
restored run. Embeddings that start with `external_budget=True` supply their
own shared ledger instead and must resume through the owning controller.

## Owner decisions and recovery

| Status or action | Behavior |
|---|---|
| `RUNNING` | Continue the bounded loop |
| `WAITING_EXTERNAL` | No success inferred; resume observes the provider again |
| `NEEDS_DECISION` | Review the purpose and use `approve-work` for an accepted plan or `approve` for the exact merge candidate; otherwise replan/cancel |
| `FAILED` | Inspect concrete failed verification/CI; an offered `reverify --binding HASH` repeats only the exact completed verification |
| `BLOCKED_POLICY` | No ordinary approval bypass; inspect the policy, identity or protocol reason |
| `pause` / `continue` | Change authoritative pause state; in-progress effects first finish under the writer lock |
| `replan` | Close/reconcile an unmerged PR, retire the attempt, preserve frozen tests and allocate new identities |
| `cancel` | Retire only after pending/merge races are resolved; does not undo a merge |
| `reconcile` | Re-observe/replay a pending non-model effect before other work |
| `retry-effect --binding ID` | Explicitly accept another call after an unrecorded model outcome; lifetime budget remains consumed |

```bash
agent-control approve-work --state /absolute/agent-runs/my-goal --binding DISPLAYED_WORK_HASH
agent-control approve --state /absolute/agent-runs/my-goal --binding DISPLAYED_MERGE_HASH
agent-control reverify --state /absolute/agent-runs/my-goal --binding EXACT_DISPLAYED_BINDING
agent-control replan --state /absolute/agent-runs/my-goal
```

`agent-control decision --state RUN` prints the complete `human-decision.json`
projection, including approval purpose, accepted work plan, SHA, risk, findings
and verification evidence. Work permission survives scoped implementation/test
repairs; a replan or authority change revokes it. Work approval never permits a
merge, and merge approval never permits unapproved high-risk implementation. For a decision
reviewed outside the CLI, include `--decision-hash DISPLAYED_DECISION_HASH` in the
approval command. The local `agent-control review --state RUN` UI always sends
both hashes and rejects a changed document. It binds only to `127.0.0.1`, requires
`AGENT_REVIEW_TOKEN` and serves one owner-selected run. Setup and trust limits are
in [middleware integration](MIDDLEWARE.md#local-decision-review).

For a supervisor or job queue, `agent-control tick --state RUN` performs at most
one reconciliation step without a polling loop. A busy run returns
`{"outcome":"busy","retryable":true}` without executing another effect. A step
may still wait for its bounded provider/build call; execute it in a worker, not
in a webhook request thread. See [the scheduling examples](../examples/operations).

A non-conflicting movement of the base records a durable refresh intent, merges
without force-push, reruns the new baseline and frozen negative controls, and
invalidates old candidate/CI/review/approval evidence. Conflicts and a base that
already contains an unverified candidate stop for diagnosis. Refreshes and CI
repairs are bounded by the repair policy. Only a latest trusted definitive
failure or timed-out candidate check sends the observation to the developer; the same PR is updated only after local gates
pass again. Independent assertions remain frozen. Missing or untrusted checks
never become a successful result. Cancelled, skipped or neutral checks wait and
do not establish a product defect; malformed/conflicting evidence stops.

Typed transport failure or proven non-dispatch uses bounded persisted backoff.
Exhaustion requires explicit owner continuation; restarting cannot reset it.
Normal pending CI is separate from an infrastructure failure. A dispatched model
turn without a completed matching receipt is never retried automatically.

Roles can use `requested_searches` (literal bounded terms), `requested_files`
(including `path#L20-L100`) and `requested_facts` (`pr:N` in the authorized GitHub
repository). Excerpts identify the complete blob hash and exact included lines.
Notes are phase-private and bound to head/base/specification/goal/policy; repeated
requests without new information stop. Independent review inputs omit previous
role verdicts, and challenge review reconstructs the problem without the old plan.

An approval is invalid after the candidate, base, risk, goal, policy or runtime
changes. Replanning does not reset the run's model-call budget. A post-merge failure
blocks subsequent work; this runtime does not automatically roll back a product.

For a hold before any item is selected, inspect `agent-control decision --state RUN`
before paying for another discovery. `status` and `decision` include discovery's
verdict, selected ID, eligible IDs, summary and context requests; `decision` also
includes its findings and feedback. These commands are read-only and call no model.
See [discovery recovery](RECOVERY-182.md) for diagnosis, upgrade and retry steps.

Pause before changing the installed runtime when possible. Version 1.8.3 also
permits the stop-only `pause` action after runtime drift: it checks the saved
authority and exact displayed decision under the writer lock, but does not
accept the new runtime or alter pending effects. See
[failure diagnostics and recovery](RECOVERY-183.md).
At a quiescent boundary:

```bash
agent-control pause --state /absolute/agent-runs/my-goal
# install the reviewed new controller version
agent-control upgrade --state /absolute/agent-runs/my-goal
agent-control continue --state /absolute/agent-runs/my-goal
agent-control resume --state /absolute/agent-runs/my-goal
```

`upgrade --suspend` is limited to a held unchanged attempt with no PR, merge,
checkpoint or pending effect. It cannot migrate an in-flight candidate by relabeling it.
For example, after a planning hold in a local project with no edits, use
the run directory printed by `agentctl status`. Check the run ID, the stop
reason and the absence of an outstanding call first. Keep both controller
versions available. Choose a new private backup filename outside the run.

```bash
"$old_controller/scripts/agentctl" run pause --state "$run" &&
"$old_controller/scripts/agentctl" run backup --state "$run" --output "$backup" &&
"$new_controller/scripts/agentctl" run upgrade --state "$run" --suspend &&
"$new_controller/scripts/agentctl" run continue --state "$run"
```

This archives the held attempt and returns the same run to `reconcile`.
The original goal, receipts, spent budget and diagnostic history remain.
The archived stop is no longer an active failure. Inspect `status` and
`budget` with the new controller in the product checkout. Only when ready
to request another model call, use `agentctl resume --one`.

## Reproducible fixture demonstrations and development checks

```bash
./scripts/agentctl demo happy-path
./scripts/agentctl loop
./scripts/agentctl demo repair-loop
./scripts/agentctl validate
python3 -m pip install -r requirements-test.txt
PYTHONPATH=. python3 tests/test_schema_interoperability.py --require-reference -v
```

These `demo`/`loop` commands use trusted deterministic fixtures. Their local
property-probe executor is not the operational container profile. Results live
under `.demo/runs/`; `agentctl cleanup` removes only demo artifacts. The legacy
bootstrap/diagnose commands check the fixture's Python/Git prerequisites.

Actual rootless execution can be reproduced independently with
`python3 scripts/check_podman_runtime.py --image PINNED_IMAGE`. It executes a real
container lifecycle with a test protocol peer; it does not authenticate a model.

Official transport references: [Codex non-interactive output](https://learn.chatgpt.com/docs/non-interactive-mode),
[Codex CLI options](https://learn.chatgpt.com/docs/developer-commands?surface=cli),
[Podman execution](https://docs.podman.io/en/latest/markdown/podman-run.1.html),
[GitHub merge API](https://docs.github.com/en/rest/pulls/pulls#merge-a-pull-request).

## Re-observing completed verification

`agent-control reverify --state PATH --binding BINDING` is offered only after a completed verification observation caused a FAILED hold. The displayed binding names the failed observation, current source/base/specification, goal and policy authority, runtime, approved working set and frozen assertions. No pending effect, approval decision, changed authority or stale binding can use it. At most three such owner requests are allowed per task attempt.

Each request retains the failed observation and allocates a fresh verification receipt; it does not reset model, context, repair or replan budgets and cannot redispatch an uncertain model call. Product failures still use bounded repair or replan; reverification is useful after an external verification dependency has been corrected. Post-merge work remains blocked until the same merged SHA satisfies every completion gate. Old holds without a recorded verification binding do not gain one from their reason text.

Generic `retry` is retired and rejected with a migration message. Technical outages continue through their persisted bounded backoff; exhaustion requires explicit owner continuation of that exact technical episode. Unknown model outcomes retain their separate reconcile-effect/retry-effect protocol.
