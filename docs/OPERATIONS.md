# Run the operational controller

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
   ChatGPT login contract and capability checks against Codex 0.153.4.
4. Prepare the product's build image and dependencies before the run. Pin the
   image by a locally available repository digest. Execution never pulls images
   or enables the container network. For a Python-only experiment, for example:

   ```bash
   podman pull docker.io/library/python:3.12-slim
   podman image inspect docker.io/library/python:3.12-slim --format '{{index .RepoDigests 0}}'
   ```

5. Provide the controller's GitHub credential through the configured environment
   variable (the example uses `GH_TOKEN`) or an explicit credential broker
   reference, and configure Git's transport separately in a Git configuration file
   or with `GIT_CONFIG_COUNT`; settings given with `git -c` do not reach a run. Only
   explicitly configured model credentials enter the trusted command adapter's
   environment. GitHub credentials are not automatically inherited by that adapter.
   Resolved secrets are never inserted into controller requests, policy, snapshots
   or receipts; the trusted adapter must also avoid echoing them in its response.
   Keep secrets out of Git.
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

## Owner decisions and recovery

| Status or action | Behavior |
|---|---|
| `RUNNING` | Continue the bounded loop |
| `WAITING_EXTERNAL` | No success inferred; the next steps observe the provider again |
| `NEEDS_DECISION` | Review the purpose and use `approve-work` for an accepted plan or `approve` for the exact merge candidate; otherwise replan/cancel |
| `FAILED` | Failed verification or CI: inspect it; an offered `reverify --binding HASH` repeats only the exact completed verification. Exhausted attempts to reach GitHub, Git or a provider: correct the cause, then use `continue` |
| `BLOCKED_POLICY` | No ordinary approval bypass; inspect the policy, identity or protocol reason, then use an offered action |
| `pause` / `continue` | Change authoritative pause state. `continue` also renews exhausted technical attempts |
| `replan` | Close the attempt's open PR, retire the attempt, preserve frozen tests and allocate new identities; a merge that already took place is kept instead, and still needs its verification and approval |
| `cancel` | End the run at any point: close the open PR, or verify a merge that already took place. Never undoes a merge. Repeat it to end the run without an answer |
| `reconcile` | Look at a pending non-model effect again now, without waiting for the retry delay |
| `retry-effect --binding ID` | Explicitly accept another call after an unrecorded model outcome; lifetime budget remains consumed |

```bash
agent-control approve-work --state /absolute/agent-runs/my-goal --binding DISPLAYED_WORK_HASH
agent-control approve --state /absolute/agent-runs/my-goal --binding DISPLAYED_MERGE_HASH
agent-control reverify --state /absolute/agent-runs/my-goal --binding EXACT_DISPLAYED_BINDING
agent-control replan --state /absolute/agent-runs/my-goal
```

Owner commands in the terminal wait until the step in progress ends and act before the
next one, also while `serve` or `resume` drives the run, and `resume` waits for them.
Use Ctrl-C to give up waiting: a command that is only suspended keeps its turn, and no
step runs meanwhile. `tick`, `upgrade`, `backup` and the review UI answer that the run is
busy instead. `status`, `decision` and `explain` never wait: they show the last saved
state.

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
invalidates old candidate/CI/review/approval evidence. A conflict stops the
attempt: `replan` starts another one from the current base, and `reconcile` tries
again once the base branch has changed. Refreshes and CI
repairs are bounded by the repair policy. Only a latest trusted definitive
failure or timed-out candidate check sends the observation to the developer; the same PR is updated only after local gates
pass again. Independent assertions remain frozen. Missing or untrusted checks
never become a successful result. Cancelled, skipped or neutral checks wait and
do not establish a product defect; malformed/conflicting evidence stops a run that
waits for these checks.

Typed transport failure or proven non-dispatch uses bounded persisted backoff.
Exhaustion requires explicit owner continuation; restarting cannot reset it.
Normal pending CI is separate from an infrastructure failure. A dispatched model
turn without a completed matching receipt is never retried automatically.
A run in progress treats a question that GitHub refuses, a missing GitHub
credential and a Git remote without an answer like an outage, because a token
gets rotated and permissions change. `doctor` and `start` report them at once.
While a run verifies a merge or the finished goal, it treats a broken local tool, such
as Git or Podman, in the same way, because no other attempt can take over from there.
A `serve` or `resume` that is already running keeps its environment: start it again
after replacing a token there. A credential broker is asked before every request.

A later step settles an unanswered publication, merge or closing of a PR. An error
message never decides about them. The next step looks at the PR and records what
already took place. Otherwise it finishes the publication or the closing, but it
drops an unanswered merge and decides again from the current base, checks, rules
and approval. The tip of the base branch comes from Git; `base.sha` of a PR only
records where that branch once was. An attempt has one branch and one PR, and
GitHub merges exactly the named head. GitHub can show a new PR or a new commit of it
late. The run waits while the PR shows an earlier commit of the attempt, and a `replan`
looks for an unconfirmed PR for 90 seconds before the next attempt starts. `status`
names the branch of an attempt whose PR was never found.

Roles can use `requested_searches` (literal bounded terms), `requested_files`
(including `path#L20-L100`) and `requested_facts` (`pr:N` in the authorized GitHub
repository; a number that GitHub does not know is reported as not found). Excerpts
identify the complete blob hash and exact included lines. Notes are phase-private
and bound to head/base/specification/goal/policy; repeated requests without new
information stop. Independent review inputs omit previous role verdicts, and
challenge review reconstructs the problem without the old plan.

An approval is invalid after the candidate, base, risk, goal, policy or runtime
changes. Replanning does not reset the run's model-call budget and is not offered
once that budget is used up. A post-merge failure blocks subsequent work; this
runtime does not automatically roll back a product.

A goal is complete only for the current tip of the base branch. When other commits
follow the last merge, that tip needs its own successful trusted checks and the same
verification, once and without a model call. The goal then completes for it. A tip that
does not confirm the goal completes nothing: the run waits for a newer one.
`verification_recovery` in the decision names the receipt of the failed observation.
After correcting an external cause, repeat a failed check on GitHub or use the offered
`reverify`.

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
Without an active attempt, a run that an older version stopped after its last merge or
after exhausted technical attempts goes on with `continue`: the new version looks again.
After another stop, such as an unreachable Git remote or a refused discovery, it needs
`replan` as well. An attempt with a changed candidate, a PR or a pending effect does not
pass `upgrade`. Settle it with the older version first: use `continue` if its technical
attempts are exhausted, then finish the item, or retire the attempt with `replan` while
it is unmerged. If the older version cannot do that either, settle the PR by hand and
start a new run.

### When other people touch the pull request

Leave the PR of an attempt to the run. When somebody pushes to it, closes it,
selects another base branch, squashes it or merges it before its checks were seen,
the run stops and names the PR and, after a push or a merge, the commit. It never
changes such a PR. `cancel` ends the run, and its reason says what was left. `replan`
starts a new attempt once a changed PR is closed without a merge on GitHub or with Git;
until then it is refused, and the run is held with the reason. After a merge that the run
cannot prove, such as a squash or a merge before its checks were seen, only `cancel` is
left. The merge that the run is about to send may also be sent by somebody else: it is
verified in the same way, and a required approval stays required.

### Leave a run

`cancel` is offered until the run ends, also with an unanswered effect, as long as the
installed runtime is the one that the run uses. It lifts a pause and asks GitHub what
became of the published work. An answer decides at once, even when the PR is no longer
the attempt's own. Without an answer the command is saved, and the next steps finish it.
When their bounded attempts are used up, the run is `FAILED` and `continue` asks again.
Repeating `cancel` asks GitHub at most once more and then ends the run in any case; its
reason names the PR that may still be open or the merge that was not verified. `replan`
is saved in the same way; a paused run finishes it after `continue`.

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

`agent-control reverify --state PATH --binding BINDING` is offered only after a completed verification observation caused a FAILED hold, or while a finished goal waits because an observation did not confirm it for the current base tip. The displayed binding names the failed observation, current source/base/specification, goal and policy authority, runtime, approved working set and frozen assertions. For a finished goal it names the base tip, the failed observation and its reason, the number of earlier requests, the goal, the policy and the runtime. No pending effect, approval decision, changed authority or stale binding can use it. At most three such owner requests are allowed per task attempt, and per base tip of a finished goal.

Each request retains the failed observation and allocates a fresh verification receipt; it does not reset model, context, repair or replan budgets and cannot redispatch an uncertain model call. Product failures still use bounded repair or replan; reverification is useful after an external verification dependency has been corrected. Post-merge work remains blocked until the same merged SHA satisfies every completion gate. Old holds without a recorded verification binding do not gain one from their reason text.

Generic `retry` is retired and rejected with a migration message. Technical outages continue through their persisted bounded backoff; exhaustion requires explicit owner continuation of that exact technical episode. Unknown model outcomes retain their separate reconcile-effect/retry-effect protocol.
