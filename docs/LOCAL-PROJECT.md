# Deliver a change in your own Git checkout

Use `agentctl` when you have a concrete behavior to change and a passing test
suite. The controller reads the selected branch, runs tests in rootless Podman
and makes commits in a private local repository. You review the actual diff
and authorize each merge there. Export creates a separate local branch in your
checkout. This flow never pushes, deploys or opens a pull request.

Use [Quality validation](QUALITY-VALIDATION.md) to check automatic repairs,
review evidence and spending limits in a separate checkout.
See [Coordinated review and recovery](COORDINATED-REVIEW.md) for combined
feedback, independent test recovery and per-repair usage reports.

## First use with Codex and Python

Use Linux or WSL with Git, Python 3.11+, an authenticated Codex CLI and local
rootless Podman with cgroup v2, systemd and delegated CPU, memory and PID
controllers. Use a trusted controller checkout separate from the product.
Install the package in a virtual environment or put its scripts directory
on PATH for the current shell.

```bash
export PATH="$HOME/gitops-agent-control-plane/scripts:$PATH"
hash -r
command -v agentctl
podman pull docker.io/library/python:3.15-slim
codex login status
```

Keep the controller version fixed until the run ends. In a shell with several
checkouts, put the intended controller's `scripts` directory first on PATH
and check the printed path. Some examples use a Bash variable named `ctl`
to hold that absolute executable path. Invoking `"$ctl"` then starts the
same program as that specific copy of `agentctl`.

If you log in under a dedicated Codex home, set `CODEX_HOME` before checking
login or pass `--codex-home` at initialization. The project saves the path.
Use a trusted checkout whose tracked files and diagnostics can be shared with
the selected provider. Edit restrictions do not restrict source reads.
Do not place secrets in goals, source, test reports or command arguments.

The following example assumes a product with a `src` directory and regular
`unittest` tests in `tests/test_*.py`. Substitute your own checkout, editable
scope and desired behavior. Run all commands from the product root or add
`--product /absolute/path/to/checkout` to each command.

```bash
cd "$HOME/projects/my-product"
agentctl init --allow src --tokens 320000
agentctl doctor
agentctl run "Preserve an explicit replica count of zero. Default to one only when the field is absent." --dry-run
```

- `init` stores private settings outside Git. It resolves the prepared local
  image to a repository digest. Repeat `--allow` for several directories,
  individual files or quoted [patterns](../examples/operational/README.md#choosing-path-patterns).
  Use `--protect` for additional exclusions. An existing directory includes its
  descendants. Protect all test infrastructure and existing tests.
- `doctor` checks the provider handshake, container isolation and the current
  baseline. The built-in runner imports the checkout and its optional `src`
  directory. Use `--tests path` to change discovery. At least one test must
  execute. Prepare a custom image with dependencies if necessary.
- `run --dry-run` shows the exact commit, permissions, route and minimum call
  count. These three commands make no generation requests. Doctor cannot tell
  you the remaining provider quota.
- Setup requires a clean checkout with a committed local branch. Operational
  snapshots support regular files in SHA-1 repositories. Symlinks, submodules,
  oversized files and snapshots are refused. Keep private state on the Linux
  filesystem with owner-only permissions.

## Select unittest files

By default, the built-in runner discovers `test_*.py` under `tests`. To focus
on part of a larger suite, repeat `--test-pattern` at initialization. For
example, in a separate checkout of this repository, select the usage modules
and the token budget tests together.

```bash
agentctl init --allow agent_runtime/project_status.py \
  --test-pattern 'test_usage_*.py' \
  --test-pattern test_token_budget.py --no-related-tests
agentctl doctor
```

Use `--tests path` to change the discovery directory. Patterns match filenames
case-sensitively. Quote wildcards to prevent shell expansion. Each pattern
must match a tracked test module. The supplied patterns replace the default
and run in a single discovery pass, so overlapping matches run once.

New focused configurations also include related Python tests by default.
The controller scans the exact base revision for conventional
`test_<module>.py` files and direct absolute imports of writable modules.
It lists additions before generation and freezes them for the run. Dynamic
imports, subprocess callers and indirect dependencies can escape this check.
Keep explicit patterns and use the complete suite in CI. The example opts
out with `--no-related-tests` because other integration tests need Git in the
image. Prefer a suitable test image when those checks matter. Existing settings
retain their original selection until you explicitly configure them again.

The runner also includes the exact new test paths for the current run, even
when their names fall outside the patterns. You can omit `--test-file`. To
keep those tests in the same selection after export and checkout, use a
matching name such as `--test-file 'tests/test_usage_{id}.py'`. Custom
`--command` and `--junit` configurations cannot use `--test-pattern`.
To change an existing selection, use `agentctl init --replace` with all
desired settings and check the baseline again with `agentctl doctor`.

## Run and decide

```bash
agentctl run "Preserve an explicit replica count of zero. Default to one only when the field is absent."
```

Check the branch, scope, objective and provider. Type `run` to allow context
sharing and model calls. Enter leaves the project unchanged. The command
checks the original suite before paid discovery. The controller independently
records its baseline on the private revision for comparison. Supply
`--accept "observable requirement"` to make the test criterion more precise.
Use `--one` to advance a single controller step. Each step makes at most one
model request. Roles receive a bounded repository inventory or planned files
and can request exact files, excerpts and searches.

During foreground `run` and `resume`, a terminal shows the current step and elapsed
time on stderr after five seconds, then every fifteen seconds. Press Ctrl+C
once to finish the current step, save its result and stop before the next
step. Check `agentctl status` and use `agentctl resume` when ready. A second
Ctrl+C forces an interruption and can leave an unknown provider outcome.
There is no automatic retry. At confirmation prompts Ctrl+C cancels the prompt.

### Run in the background

After project initialization, give the worker one goal and confirm the displayed
scope and cost exposure once. This example starts a fresh local run.

```bash
agentctl run "Keep an explicit zero replica count when reading a manifest." \
  --keep "An absent replica count still defaults to one." --background
```

The launch checks the original tests and creates a private run. It returns
success after the worker acquires the supervisor lock and accepts the handoff.
Only `COMPLETED` with verified postmerge evidence means delivery succeeded.
A failed launch can leave a resumable run. Check `agentctl status` before
starting again. The worker advances discovery, design, implementation,
testing, bounded repairs and review under the original policy and budget.
It waits through eligible temporary external delays. Stable holds incur no
model calls. It exits when the run completes or is cancelled.

| Operator intent | Command and effect |
|---|---|
| Inspect progress | `agentctl status` shows the live lock. `agentctl context --summary` shows role costs. |
| Pause | `agentctl pause` stops between steps. A busy call may finish and incur a charge. Check for the paused status. |
| Lift a pause | Confirm `agentctl continue`. With exhausted technical retries, use `agentctl retry` to review renewal. |
| Decide | Review `agentctl diff` and use `agentctl approve --full` or reject the displayed candidate. |
| Recover after worker exit | Check status first. Use `agentctl resume --background` with the original controller and the same project. |
| Stop unmerged work | Confirm `agentctl cancel`. The worker exits when it observes cancellation. |

An active worker can start the next eligible step immediately after any
owner action, including a budget increase, correction or permission to replace
an uncertain call. Review recovery and potential charges before confirming.
There is no need to run `resume` after a decision while the worker is active.
The CLI rejects a second driver. Use the foreground for `--one` or
`--review-code`. A run created with a code review checkpoint keeps it.

The worker uses the same local account, state, credentials and installation.
Keep that installation available. Closing a terminal is fine after launch.
Suspending the host or shutting down WSL stops progress. For continuous
operation use a persistent Linux host and the [service setup](RECOVERY-170.md#local-supervisor-and-review)
with a fixed private run directory and one scheduler. Use the same user,
controller build, state home and provider environment as the initial launch.
`agent-control serve --state RUN` checks the current project pointer before
starting unfinished project work. Both supervisors refuse runs configured
with `--review-code`. Keep those runs in the foreground.

This local project mode
accepts commands from the owner through the CLI. GitHub publication uses a
[separate policy](OPERATIONS.md). Issue comments and project fields cannot
authorize local actions.

### Inspect planning and test context

```bash
agentctl context --summary
agentctl context --role architect
agentctl context --role chief_plan
agentctl context --role test_design
agentctl context --role tester
agentctl context --role reviewer
agentctl context --role tester --run-id "$old_run_id" --json
```

These read-only views work on retained runs, including those created by an
earlier controller. Each row describes the inputs prepared for one request
and what its response asked for next. Check the dispatch status before
interpreting a row. A saved response can still be awaiting reconciliation.
`dropped` compares consecutive inputs, while `omitted`, `missing` and
`binary` explain why a selector supplied no text. A full file can replace
an earlier excerpt. Byte counts cover source text only. Paths can be private.
The report leaves out file contents, search terms, model prose and test code.

Use `--summary` to compare attempts without displaying source paths. Lookups
count recorded `need_context` responses. Input and output use the observed
counters, including explicit zeros. A star means some potentially dispatched
calls lack that counter. A dash means no observations. Unknown outcomes
remain visible and prepared bytes can include unsent calls. The per-turn
JSON view also includes the portable usage counters, without provider metadata.

The summary separates unique and repeated source bytes. The JSON names are
`unique_source_bytes` and `repeated_source_bytes`. The comparison uses the
same path, Git blob and line positions within a role and an attempt. A full
read after a partial read counts only previously unseen lines as new.
Prepared bytes are not billed tokens. Repetition can be necessary because
each request runs in a fresh session.
The `Repeat %` column gives the repeated share of prepared source bytes.
`Lookup tokens` sums reported input and output on calls that returned
`need_context`. It excludes the cost of the later reply that did the work.
Zero lookups cost zero. A missing counter on a lookup remains unknown.
The summary adds the reported costs across the selected roles under
`All lookup tokens`. On new autonomous runs the detailed view also shows
the last constraint that reduced a role's lookup allowance. See
`lookup_limit` in JSON. A zero allowance still permits an answer or a block.
Each detailed lookup shows its own reported cost and the new source bytes,
blank line bytes and search hits delivered in the next confirmed round.
An interrupted call, role switch or missing adjacent round leaves
`lookup_result` unknown. Search results can still help without new source lines.
When all dispatched calls have input and output counters and the sum is positive,
the summary shows the share spent on lookup replies. It counts cached input once.
The final-turn counts distinguish a request for a decision from a role actually
returning `ready` or `blocked`. Neither the lookup share nor a byte count
measures code quality or proves that a particular call could have been avoided.

The summary lists chief consultations by attempt and turn. Use
`agentctl context --role chief_plan` to see which role requested help,
what triggered the consultation, its outcome and the destination role.
For compacted requests, `compaction.saved_bytes` in the per-turn JSON
measures serialized input removed before adding the compaction label.
Use `agentctl usage` to compare actual reported consumption across runs.

For a local project, the architect starts with up to six literal source
targets within 48,000 bytes. With the bundled unittest runner, the first
turn and turns with missing paths can list up to eight tracked examples
from the configured suite by name. On a follow-up, required files and fresh requests take
priority. The controller reopens observed targets and recent dependencies
from the same revision when they fit. This does not expand edit permissions.
If a lookup returns only known text, the architect can get one final turn
to supply a plan with the required anchors or explain what is missing.

For projects with delivery economy, asking for a small range in an edit
target does not evict the earlier parser, dispatch or validation code.
The controller packs fresh reads first and reopens previously observed
literal targets from Git when they fit. The full file can cover an explicit
range. Up to two recent implementation reads sharing at most 24,000 bytes
take priority over optional examples within the existing 40,000-byte
recent-read window. An incidental dependency gets one subsequent turn.
An owner-named module can remain relevant longer. A chief architect can
request new reads and send the planner back to the original edit targets.
The same limits and independent checks apply after the referral.

Line excerpts use one-based inclusive ranges such as `module.py#L1-L100`.
Each excerpt can cover at most 400 lines. When space permits, the controller
splits a longer model request into adjacent excerpts before reading Git.
The normal source byte and file limits still apply. Reversed ranges and
expansions that would exceed the available slots produce bounded feedback.
Valid requests in the same response remain eligible. The request row keeps
the original selectors. The next input row shows the split and rejected
counts, along with the sources actually supplied. A split is not evidence
that every line was delivered. A planned anchor may cross the boundary only
if the observed excerpts cover every line of the same file and revision.

Each test turn has its own context. The controller prioritizes required
and explicitly requested sources, then fits relevant tests, planned code
and recent reads within the file and byte limits. The built-in unittest
runner's selectors guide the choice of examples. The tester can also
reopen unchanged references observed during test design, such as a fixture
helper or an entry point. The controller checks the design revision and
observed content and reads from the current Git snapshot. Automatic test
references are limited to four files and 24,000 bytes combined. They grant
no write access and cannot replace independent tests.

If a lookup cycles back to known content, or the remaining allowance
permits no more lookups, the controller requests a final decision. Test
design must supply scenarios and the tester must supply new tests with
bindings, or identify the missing evidence and affected criterion.
The controller still runs and evaluates the tests before approval.

### How a blocked role gets help

New local runs using the bundled unittest runner with direct Codex or a
command/v2 peer enable `project_workflow.architect_consultation = "v1"`,
`project_workflow.quality_control = "v2"` and `project_workflow.delivery_economy = "v1"`.
Normal work needs no extra call. In foreground and background mode a
blocked planner, developer, tester or reviewer can ask the chief architect
for a decision. A stalled context lookup can take the same route.
The separate `chief_plan` request receives the goal, the specific obstacle,
a bounded summary of the plan and up to 9,000 source bytes from the same
revision. It has no editing, execution or approval authority.

With v2, a reviewer can also seek advice after an earlier repair if a
blocking finding or coverage gap remains. A review marked `ready` with
an unexplained evidence gap can trigger a consultation on the first pass.
These optional consultations require room for another independent test.
If the remaining calls or tokens cannot cover advice and a return route,
the controller records `Advice skipped` and tries the ordinary repair path
under the same limits. An explicitly blocked role still needs a decision.

The first review can trigger `systemic_finding` for stored or external data.
It requires at least two distinct medium correctness or security findings
and a test or evidence gap. Repeating the same wording does not qualify.
The chief considers the common invariant and related cases in one referral.
High and critical findings stay on the owner approval record after a repair.
On a new autonomous project, a blocked reviewer can refer an in-scope
defect to the chief for a production repair with fresh independent checks.
A pure testing gap goes to the tester. A chief decision cannot clear the
finding by repeating the review.

On the first attempt a developer can block before submitting any changes
because a required declaration is missing. Even if all findings are high
severity, the controller can request one evidence-only consultation on
an unchanged, noncritical low- or medium-risk base. It checks the developer
receipt, planning results, authority, repair history and budget first. The
chief must select new tracked lines. Repeated evidence, mixed findings,
critical severity and uncertain outcomes cannot use this exception. A return
spends a production repair and allows one final developer response. A severe
finding stays on the approval record, including in disposable trials.

With `agentctl run --coordinate`, the controller budgets optional lookups
against the remaining delivery work. At review time, `agentctl budget`
can compare a clean pass, a source repair, and a blind second opinion
followed by a test or source correction. Each path includes its own
independent tests and fresh reviews as applicable. Costs use observed
charges and the request floor including required frozen tests. They are
alternative forecasts. Do not add them together or to the recovery plan.

On noncritical low and medium risk work the controller can shorten
retrieval after delivering a requested batch. For each search it checks
the first scheduled excerpt. Additional matches are navigation hints.
Every explicit request still counts, including a second match requested
by range. For planning, the edit targets must also be present. For the
first reviewer, a complete patch, changed sources and frozen tests for
the current candidate can justify protecting repair capacity even before
a lookup. A reviewer can still report a concrete blocker. No opinion
on an old candidate can approve a changed one.

When a whole Python dependency cannot fit, direct Codex planning and
review may receive a matching declaration from the same Git revision.
These reads share the original limits and add at most 2,000 source bytes
per dependency and 6,000 per request. A partial read retains the omission
and cannot satisfy a whole-file request. `agentctl context --role reviewer`
explains why retrieval remained available. The summary counts actual
requests by reason. Older receipts can lack this information.

For direct Codex, `symbol_locations` lists candidate declarations from
the current Git revision. The first tester can receive a bounded index
of changed Python rejection conditions, including sibling field names.
These are hints only. A surviving mutation and a single, unambiguous
review finding about that same guard can share one required test method.
Both reasons remain available. Distinct or ambiguous cases still need
distinct new methods. `agentctl context --summary` counts provider findings
across calls, grouped by product, proof and low-severity advice. These
counts can include repeats and do not determine approval.

When multiple routes fit, a coordinated chief can compare estimated calls
and tokens for the work after the decision. Estimates include required checks
and observed role costs. The comparison is omitted if adding it could crowd
out a route. A cheaper remedy is appropriate only if it resolves the blocker.

For coordinated low- and medium-risk corrections, the controller first
looks up a disputed Python operation and its conditional reader in the
candidate's own imports. These optional Git excerpts share a 12,000-byte
allowance. This applies to failed owner checks and to later source repairs.

When the controller offers `can_request_evidence`, a blocked developer on the
final turn can list exact `path.py#L10-L40` locations in `requested_files`.
Citations in prose cannot trigger a read. A ready proposal must leave this
list empty. If only evidence is missing, the controller can return the same
charged correction directly to the developer once per attempt. It checks the
blocked receipt, candidate, scope, frozen evidence and actual Git lines.
Only up to three distinct read-only sibling modules and 24,000 bytes
qualify. At least one range must add evidence. The return is an ordinary
priced call with no further lookups. A repeat refusal on the same head
stops. `context --summary` shows prepared, ready and blocked returns,
and trial turns mark them with `lookup_limit=repair_read`.

For other eligible blockers while correcting a reviewed defect, the chief can
identify a needed contract and return the same correction to that developer
once. This works even on the last production repair. The controller checks
the candidate, planned regions, remaining proof obligations and frozen test
identity before reusing the repair. The cost check includes the known
edit regions and patch before consulting. Additional selected files and
the final advice can raise the actual cost. Advice and the return each
consume a model call. The developer gets no new chain of lookups. The tester alone
can add a separate module. A changed scope, exceeded risk ceiling, missing
approval or uncertain provider outcome still requires the usual decision.
The tester should vary one property at a time. For nested evidence, keep
the outer record internally consistent while exercising an invalid child.
Pair it with a compatible positive case. A mismatched outer identity alone
cannot establish that the nested value was checked.

| Decision | Operational effect |
| --- | --- |
| `ready` | Give the original role guidance and optionally reopen up to three tracked paths or excerpts. The role must still finish its work. |
| `test` | Return a coverage gap to the tester. Preserve the frozen suite and add independent checks. |
| `fix` | Return to the developer for an in-scope defect and repeat verification and review. A frozen suite requires room for a supplemental check. |
| `replan` | Invalidate the plan and dependent approvals. The architect must select authorized regions again. |
| `blocked` | Stop for an owner decision if the available evidence or scope is insufficient. |

A blocking review includes a bounded account of its findings. A concrete
correctness or security finding removes the option to simply repeat the
review. Its regression must fail on the affected revision. With no remaining
test slot the run stops before spending another repair on unverified code.

The controller offers only eligible routes. Each role can consult once per
attempt by default. With `autonomous_repair=v1` a second consultation for
the role requires both a different candidate and a distinct cause.
The controller identifies repeats by an identical guard trial or matching
finding kind and whitespace-normalized description. A shared acceptance
criterion alone is insufficient. New findings with a clear remedy can go
directly to the appropriate role. A blocked reviewer reporting an explicit
guard gap still needs independent evidence. A new correction spends a
repair. Returning to the same charged developer correction does not
spend another. A tester blocked solely on a serious evidence or testing
issue can receive guidance to complete its own proposal. It cannot
dismiss a production finding. All calls count against the existing
call and token limits. The consultation cannot approve the plan, replace
a required review, enlarge the budget, override an owner-selected hunk,
authorize a high-risk plan or retry a call of unknown outcome.
Check `agentctl status` for the latest routing decision and `agentctl diff`
for the decision history and untrusted rationale. The `chief_plan`
accounting row also includes ordinary high-risk planning calls. The
supervisor still waits for the owner before a local merge.

### Independent negative tests and automatic repairs

New v2 runs use the `unittest/v1` independent check protocol. Before you
confirm the run, the preview lists the primary test path and all reserved
supplemental paths. New direct Codex runs using built-in unittest discovery
bind `evidence_review=v1` and `autonomous_repair=v1` to the policy.
Before the first suite is frozen, one initial correction can fix a
rejected test binding or a mismatch on the original code when repairs are
enabled. Inspect the counters and reason in `agentctl status`. Use
`agentctl diff` for private findings and sample identities.

With coordinated review the controller also checks straightforward
`unittest.TestCase` declarations for duplicate methods and missing or
incorrect method bindings before applying the first module. Dynamic
discovery still belongs to the test runner. This check executes no code.

When a rejected baseline draft fits the context, the tester can correct
unique nonoverlapping substrings or fix bindings without rewriting the
module. Coordinated runs can retain the authorized draft after an initial
proposal error and again after a later baseline mismatch. Each return
uses an existing repair slot. The draft must fit within 64,000 serialized
bytes and the remaining input window. The controller binds it to the task,
attempt, revision and rejection. After execution it checks mode changes
against observed outcomes, regenerates the probe harness and requires
fresh original and candidate evidence.
An oversized draft uses the normal proposal path. No correction can use
this mechanism to rewrite a frozen suite. New projects have separate allowances for
production and test-only repairs. The defaults allow two of each and reserve
four supplemental modules. A correction that changes production and adds a
test spends a production repair. A return to the tester alone spends a test
repair. Both draw on the same lifetime model call and token limits.
The forecast prices both allowances. To leave room for useful lookups, it
protects up to two affordable recovery cycles at the default settings.
Each tester proposal can create only the next named file. The developer
cannot edit any of them. Custom runners, command/v1, brokered workers
and previously bound policies keep their existing contracts.

These checks use existing role calls during a successful first pass.

1. Planning, test and review roles classify the changed behavior as internal,
   external or stored. A data classification by any of them persists even
   if a later role disagrees.
2. The tester proposes ordinary positive methods plus a negative or boundary
   helper per behavior criterion. For external or stored data the controller
   generates six additional cases per behavior criterion, plus five under
   `evidence_review=v1`. The tester supplies
   the inputs and expected public behavior. A missing assertion or an
   unrelated assertion error in the fixture cannot demonstrate a defect.
3. On the original version each declared new behavior must fail by assertion.
   Regressions must pass there. Both groups must execute and pass on the
   candidate and after merge. Each reviewing role must assess the observed
   probes before approving the candidate. `agentctl diff` shows their names.
   These checks establish execution and expected outcomes. Reviewers still
   need to evaluate whether the fixtures exercise the right failure modes.
4. A review identifying missing coverage can send work straight to the
   tester. A production defect also goes to the developer. The controller
   can add another independent module for each eligible repair. It keeps
   all frozen files and bindings, runs the combined suite on the original
   and the candidate, and requests a bounded code repair if a new assertion
   exposes a defect.
   A data-handling correction requested via `agentctl revise` also uses
   the spare module when available. `restore` needs no model for the edit.

| Case | What to check in the generated tests |
| --- | --- |
| `missing` | Remove a required field. |
| `wrong_type` | Supply a value of the wrong type. |
| `invalid_value` | Keep the correct type and violate a documented constraint. |
| `duplicate` | Repeat an identity or operation and check the specified behavior. |
| `conflict` | Combine individually valid but inconsistent records or fields. |
| `compatible` | Preserve a valid historical or alternative input. |
| `nested` | Break a nested value while keeping outer identities and counts valid. |
| `ownership` | Link a valid record to a different owner. |
| `discriminator` | Exercise an unsupported state or kind. |
| `printable` | Try a well-typed label that violates a supported constraint. |
| `unresolved` | Exercise a record without its backing data. Check for alternate rejection paths. |

For the last five cases and for `revision` and `neighbor`, the tester must
call `case.control(actual, expected)` on a valid public result, change one
condition and assert the resulting behavior. A failure at the control itself
cannot prove the effect of removing a check or reproducing a later defect.
These cases share the primary test module's assertion adapter. The tester
can import fixtures by name from earlier modules. It cannot change them.

For scalar inputs, look for repeated calls and a distinct domain boundary
where record identity or relationships do not apply. Repetition may be valid.

The controller retains the full frozen suite and sends the outstanding checks. For
a specific review gap, it adds a `revision` case for the reported failure
and a `neighbor` case for a related input. When a concrete defect goes to the
developer first, the controller also runs the added tests on a disposable
copy of the exact unfixed candidate. Every new `revision` assertion must
fail there. A `neighbor` may pass. Harness errors, missing bindings and
failures in earlier tests invalidate the reproduction.

A second defect on the same criterion needs fresh evidence on its own
unfixed revision. Check the distinct revision IDs and failing test names
in `agentctl diff`. The controller retains the earlier tests through a
replan and reruns the complete suite on the new candidate. The original
baseline and postmerge checks still apply.

Every additional proposal consumes the existing allowance. Unresolved
coverage gaps, exhausted budgets, safety holds and ambiguous observations
stop advancement. The supervisor never grants itself approval or additional
funds. Start a fresh run to adopt the new test contract. Keep the matching
controller for a run already in progress.

### Measuring whether independent tests catch a missing check

On new autonomous runs, a green candidate can trigger up to eight extra
local Podman executions. The earlier evidence-only profile allows three.
The controller samples new, simple Python rejection conditions in writable
production functions. It disables a single rejection in each disposable
snapshot. For eligible shared validators it can also disable the rejection
at a single call site while preserving the arguments and other callers.
The tester receives the sampled locations to design independent controls.
Reviewers receive measured results and must assess each remaining gap.
Compatible test gaps are grouped into one return. No trial changes a Git object,
the working tree or the saved candidate. Each execution has a separate
receipt bound to the exact candidate and frozen tests. It uses no model call.

With `--coordinate`, spare trial slots can also isolate the last condition
of a compound Python `or` that checks a field, type or pattern. For example,
an invalid outer record can trigger the same exception as a malformed nested
field. A test of the outer record alone would catch removal of the entire
exception. The additional trial preserves every earlier rejection and the
normal short-circuit evaluation. Only a true result of the last operand
loses its rejection. Look for `last OR operand line` in `agentctl diff`.

* **Detected** means a bound independent assertion failed with the same
  executed and skipped identities. Paired probes must pass their control.
* **Survived** means the same suite still passed.
* **Inconclusive** includes a different suite, a harness error or a failure
  confined to unrelated tests.

Each reviewer must resolve every surviving or inconclusive check independently.
A gap reopens bounded work. A covered case needs a bound test and a reason
the behavior remains protected. An omitted or duplicate assessment or a
reference to an unbound test also creates a gap. When this is the only issue,
the controller requests independent evidence within the test repair allowance.
An unresolved gap still blocks approval. Inspect the reasons in `agentctl diff`.
The sample does not cover every expression or path. It grants no approval.

For disputed guards, autonomous projects retain the predicate and caller
identities through supplements. These checks take priority within the same
eight-trial limit. A detection requires a failing bound assertion from the
requested supplement. If the suite still passes with a rejection removed,
the controller can return the missed cases directly to the tester once
within the remaining limits. It prices the actual tester request and
the remaining review route before discarding the current review evidence.
This saves an intermediate model review.
The complete suite and the independent final reviews are still required.
Moved guards can be matched on their syntax. Ambiguous or replaced guards
remain inconclusive. An unresolved repair requires a fresh gap or an
explicit `equivalent` assessment from each reviewer with a reason and a
bound test from that supplement. Inspect those reasons before approval.

### Reducing repeated context

Overlapping line ranges are packed once per request. A follow-up can reopen
recent dependencies when the required route still fits. For a supplemental
test the complete frozen suite replaces speculative example files. The
controller can focus unchanged Python functions out of the source view
while preserving the patch, explicit reads and frozen test bodies. Each
fresh dispatch checks an estimated minimum for the remaining roles,
including known frozen test bytes. Additional work can exceed that estimate.

With coordinated review the controller estimates the first review from
whole production files already observed, counted once per path, and a
test allowance of up to 24,000 bytes. Once a test proposal exists the
forecast uses its actual content, counting earlier frozen modules once.
The label `proposed tests included` means verification is still pending.
This forecast gives optional reads a lower priority than completing
review and correction. Once an edit plan exists, the forecast can also
show a production correction with one evidence retry or a chief-guided
return. These are alternative estimates. The controller protects an
affordable return before spending spare capacity on repeated lookups.
Only the actual request and mandatory reserves
determine admission. No forecast raises a cap or replaces a test.

After a test correction, the controller also estimates a possible chief
transfer of one unused production slot. The forecast includes any remaining
ordinary test repair, a consultation, the additional tester and fresh
reviews. It checks the aggregate and per-role limits and prices alternative
routes separately. Optional review lookups yield to a viable correction.
If another correction cannot fit, the current mandatory review still runs
when affordable. A forecast neither transfers a slot nor authorizes a merge.

New developer turns retain useful dependency excerpts alongside planned
edit regions when space permits. A `synthesis turn` asks the developer to
finish or identify a blocker after repeated overlapping reads have delivered
the requested evidence and one small complete dependency. A lookup that
adds only blank lines outside literals can also close the lookup sequence.
The original requested text stays intact. A concrete blocker may still
go to the chief. No lookup result grants a successful role verdict.

Coordinated development gives the first implementation one lookup ahead of
speculative extra repairs when a complete production repair still fits.
The controller can also reopen verified technical reads from test design at
the same revision. It never forwards the designer's private reasoning or
test bodies through this handoff. For Python, bounded static navigation
can include declarations and literal call sites from the same Git tree.
These are examples, not an exhaustive list of accepted values. Reads grant
no additional edits. Direct Codex receives an index of earlier sources and
notes. The controller retains the complete checkpoints and original hashes.

On the third or later consecutive developer lookup, `lookup_limit=overlap`
can end retrieval if at least two directly requested paths repeat known
lines and every search hit is present. New search additions may total at
most 2,000 bytes and one tenth of the repeated direct bytes. Explicitly
requested new lines, incomplete reads and unresolved searches do not meet
this rule. The developer still receives the requested content and must
implement the plan or identify a blocker.

The v2 handoff summarizes data boundaries, frozen module counts, bindings
per criterion and reproduced repairs. A passing count applies only to
matching evidence for the current candidate. A short index of repaired
lines can help reviewers navigate the full patch. Every required review
still evaluates the complete change and the independent tests.

Direct Codex project turns use a short controller-owned role brief for
noninteractive work. The CLI receives it through a temporary instructions
file. Only fixed instructions go there. Goals, sources, evidence and prior
proposals remain input data. Each role still starts a fresh, read-only
session with a strict output schema. Command adapters and worker sessions
retain their own transport contracts.

For direct project sessions any reported tool attempt discards the entire
proposal. A minimal completed attempt with both token counters allows one
fresh call per role and attempt. Codex CLI 0.180.0 has a second observable
case. It can reject a function-shaped tool search before dispatch and emit
only a start event. Recovery requires the exact CLI version, a completed
assistant message followed immediately by the minimal search start and
terminal usage, and both matching rejection diagnostics. Raw tool names,
arguments and diagnostics stay out of the receipt. An unexpected shape,
a concrete effect, a repeated attempt or an uncertain outcome stops the run.
Older CLIs can omit rejected tools from their event stream.

The discarded response remains charged. Each replacement has a new effect
identity and must fit the remaining call and token budgets, including
capacity for later roles. A replacement for a final turn has zero retrieval
follow-ups, even across a restart. One-shot evidence grants stay closed.
No correction counts as test evidence, a review or an approval by itself.

On the first turn, test design may receive one dependency named in the
goal. The developer may receive two observed dependencies and neighboring
code at edit sites. The controller reads the same Git revision again and
checks the observations against the completed plan. It shares no planning
conversation or past approval. Optional reads yield to explicit requests,
source limits and the delivery reserve. An excerpt never grants edit rights.

On repeated design reads of the same Python revision, the controller can
focus previously observed files on planned sites and local dependencies.
It retains fixture setup, helpers, an example per class and an index of
omitted methods. Explicitly requested files remain available in full
within the normal source limits. This never prunes the suite that executes.
For an in-scope developer repair it can also find short candidate examples
of a disputed field in nearby production modules. Those excerpts are
navigation aids. A producer or consumer alone cannot prove a complete
contract. Duplicate patch additions can refer to the current editable
region by ID and exact line range when all its bytes match.

On ordinary low and medium risk work the tester and accepting architect
may receive excerpts of large modified Python modules. The controller
keeps changed functions, nearby lines, imports, local helpers referenced
directly or through other helpers, and the complete patch to existing
files. Explicit reads take priority. A lookup can request a full file.

The first primary review and all challenge reviews use the normal source
selection. After a repair, the primary reviewer can reuse an earlier full
read or matching excerpts of the unchanged source. For a coordinated
test-only fix, the controller verifies that exactly one new test module
was added. It compares the preceding review request and recorded reads
with the current Git content before omitting unrelated command bodies or
option declarations. The previous request must contain the entire file,
the exact focused excerpts or the complete wider set of excerpts. Partial
overlaps do not qualify. On the same Git revision, blind architecture
review and a supplemental tester can reuse verified read locations
without inheriting a reviewer's verdict. The objective, earlier frozen
tests and the current supplement can keep a sibling command in view.
Both repeat review and architect acceptance require fresh verification
of the repaired candidate and intact independent tests before using excerpts.
Critical work, truncated patches and unsupported syntax keep the normal
source selection. Source limits apply throughout. Missing essential
evidence still calls for a lookup or a block.

For a coordinated follow-up the controller checks the intended production
ranges, blob hashes and line content against Git. A complete authored test
body may exclude a known generated adapter. A truncated range or a missing
requested line retains the ordinary lookup rules. Optional reads can include
small imported reader methods called by the API in the objective. A partial
answer to an omitted dependency keeps its original omission visible.

On coordinated Python tasks the mutation sampler can prioritize up to two
possible timing gaps within its existing limit, after previously disputed
targets. A `visibility_line` identifies an earlier presence check that could
mask a later rejection. The tester should vary when a file becomes visible
and compare a valid arrival with the disputed one. This static hint supplies
no execution evidence. A pinned production driver can designate up to four
checks to compare surviving mutations against a clean snapshot. Only the
same measured target and receipt under the same criteria can combine two
different review directions into one test obligation. The tester receives
both descriptions. Every changed candidate still requires fresh evidence.

With delivery economy, direct Codex can receive a small sibling module
imported by a supplied Python file when the objective names its API.
This read is optional and cannot expand the writable plan. On an architect
follow-up after a full read, the controller can reopen the named operations,
callers and helpers. An explicit request for a file and the last planning
turn keep the normal view. In a coordinated run an explicit line range
can share a focused view only if all requested lines remain present.
The first dependency lookup can also include up to four verified producer
declarations from the same Git revision within 5,000 source bytes.
An indexed search with a complete zero-hit result counts as answered for
planning only when the architect also requested files and received the
required anchors, explicit reads and scheduled hits. An incomplete result
keeps its normal retrieval path. The architect can still report a blocker.
A repeated lookup over the same observed Git lines can end retrieval even
when its selectors use different line ranges.

The controller verifies all frozen test files before producing a smaller
view. Repeated direct Codex reviews can omit the exact controller-generated
assertion adapter, while retaining every authored test and the probe calls.
Earlier delivery policies can give a supplemental tester an index of
unrelated regression methods. With evidence review, authored tests stay
visible. Every omitted adapter names its range and
requires an earlier full observation with matching content. The entire
suite runs on every required revision. Verified passing observations may
group test IDs by criterion and mode under common revision and receipt
hashes. The full records remain in private state.

For eligible requests, `patch_parts` references exact added lines already
supplied in the same request. Context and deletions remain literal. The
controller uses the ordinary representation if the bytes cannot be matched.
Short references such as `P1` are local to the current probe list. Reviews
resolve them to full test identities before evaluating coverage.

Before dispatch the controller tries a smaller input locally on eligible
low or medium risk work. It may drop optional
repeated reads, redundant inventories or text already present in editable
regions. A repeat reviewer can omit unchanged helper bodies used only by
unrelated branches in a previously reviewed, identical file. Changed code,
explicit requests, the patch and frozen tests remain available. The
controller estimates the resulting request again before dispatch. If it
still cannot fit, the run stops without paying for another model call.

### Planned edits

The preview shows the active source edit mode. Direct Codex and command/v2
project runs use `regions/v1`. The architect copies small, unique blocks
of original lines from the observed revision. Each block contains at most
40 lines. Insertions use a neighboring line. An empty anchor designates
a new or empty file. Missing, ambiguous and overlapping anchors are refused.
Test design and development start with nearby excerpts. More reads remain
available within budget. The developer returns replacement text only for
controller-issued IDs. The controller checks the revision, selected spans,
original hashes and file permissions before committing. A single invalid ID
rejects the entire change. Review the intended behavior even within a valid
region. A syntactically valid replacement can still be wrong. The final
edit budget still covers the reconstructed files, including unchanged bytes.
An owner-selected scope follows the changed lines through subsequent repairs
until another owner correction or a new attempt supersedes it.

Legacy command/v1 adapters and the brokered worker keep their whole-file
contract. Explicit `revise --hunk` boundaries also apply to their changes.
The independent tester still writes only new test files.

For a change across modules, describe what must still work. Each distinct
`--keep` creates a separate compatibility criterion. For example, use the
following instead of the simple run above.

```bash
agentctl run "Preserve explicit zero in the manifest reader and its CLI." \
  --keep "Omitting replicas still returns one." \
  --keep "Negative counts still produce a validation error." \
  --review-code
```

The original suite runs before independent testing. With `--review-code`,
the CLI stops in `RUNNING` at `tester` with exit code 2 before requesting
independent tests. The setting survives interruption and `--one`. You can
also use `resume --review-code` for just that invocation. Inspect the patch,
then use `agentctl resume` to continue or request a correction first.

```bash
agentctl status
agentctl usage
agentctl diff
```

### Request a correction

`agentctl diff` includes stable IDs for the current source changes.
`agentctl restore` lists them without changing anything. Use the exact
IDs from the current candidate. For example, to undo two unrelated changes,
replace the sample IDs below, check the selected lines and type `restore`.

```bash
agentctl restore --hunk 0123456789abcdef --hunk fedcba9876543210
agentctl resume --one
agentctl diff
agentctl resume --one
agentctl status
```

Confirmation stages a deterministic reversal. The first step normally
commits it in the private repository and the next checks the original tests.
Neither requires a model. Check the reported phase before continuing.
Restoration consumes one repair, invalidates the previous approval and
preserves frozen independent tests. Further testing and review can incur
charges. Stale IDs, pending operations, selecting all changes or attempting
to edit a test are refused. No local branch is published by this command.

For a correction that needs the developer, append `--hunk ID` to `revise`
for each editable change. The new proposal must leave all other lines intact.
Omitting the selection allows the developer to work within the existing plan.

When status offers `revise`, give a specific correction inside the original
goal and file permissions. For example, if the patch removes validation, use

```bash
agentctl revise "Restore the negative-count check. Keep the explicit zero fix."
agentctl resume
```

Review the candidate and type `revise` to record the feedback. Enter defers.
Run `resume` only after confirming the correction. A revision consumes a repair,
retains the plan, existing charges and frozen independent tests, clears prior
merge approval and sends feedback to the developer on resume. The corrected
candidate must pass verification and review again. If a tester or reviewer
request has an unknown outcome, the separate `revise-effect` confirmation
retires it with its charge intact. A saved response needs reconciliation first.
The controller checks for sufficient remaining model calls. Token estimates
and provider availability may still limit progress.

### Check the evidence and decide

Publication, approval and the final write reopen the original verification
and review receipts. The controller checks the consumed output hashes,
run, policy, attempt and revision, including earlier failing reproductions
for frozen corrections. A summary or another review cannot replace a receipt.
If approval fails because a receipt is missing, restore the original evidence
and review again. If a write pauses, restore the original file before
`agentctl continue` and check `agentctl status`. Use `agentctl resume` when
running in the foreground. An interrupted merge is reconciled first. An
already completed write is never repeated to recreate missing evidence.

The tester and reviewers receive the changes to existing files. Large diffs
are explicitly marked as samples of removed lines. Inspect the complete patch
with `agentctl diff`. A planning scope with multiple files including existing
code requires a new regression test even without `--keep`. Each new behavior
needs an assertion failure on the original. Each preservation test must pass
on the original. Both kinds must pass on the candidate and after merging.
The controller checks test identities and outcomes. Review whether the
assertions actually cover the intended behavior.

A normal approval stop returns exit code 2 with `NEEDS_DECISION`. Read the
status before deciding. Inspect the base, candidate, independent assertion
failures, passing candidate tests, model findings and patch. File contents
and model summaries are untrusted. The terminal escapes control characters
and literal backslashes in patches.

```bash
agentctl approve
```

Compare the base and candidate IDs with the patch you reviewed. By default,
`approve` and `retry` show the changed paths, verdicts, findings and test
evidence without repeating the patch or model summaries. For a full review
at the confirmation prompt, use `agentctl approve --full` or
`agentctl retry --full`. You can always inspect `agentctl diff` separately.
An empty or unreadable candidate patch blocks merge approval in either mode.

Type the displayed word to authorize that exact decision. A stale decision
is refused. A high-risk plan is always shown in full and asks for
`approve-work` first and the merge later requires a separate `approve`.
Press Enter to defer. To stop instead, run `agentctl reject` for an unmerged
candidate or `agentctl cancel` for other cancellable work. To request a new
attempt within the existing budget, use `agentctl replan` when offered.

```bash
agentctl resume
agentctl status
```

After the merge, the tests and goal checks must pass before `COMPLETED`.
Only then copy the verified commit into the product.

```bash
agentctl export review/replicas
git diff HEAD...review/replicas
```

Export refuses existing branch names. It keeps the current branch, index and
working files intact. Inspect or switch to the new branch when ready. Each
new goal starts on the then-current clean branch. Switch to the exported
branch first if the next goal depends on this work.

## Other test suites and adapters

Use a trusted, locally prepared image with all build dependencies available
offline. For example, a project using pytest could configure the following.

```bash
agentctl init --allow src --image localhost/team/python-tests:stable \
  --command 'python3 -m pytest --junitxml=reports/agent.xml' \
  --junit reports/agent.xml --test-file 'tests/test_change_{id}.py'
```

Use a repository digest if the local tag has no RepoDigests entry. Repeat
`--command` and `--junit` when needed. Commands are argument lists split
without a shell. Select only generated XML files. Each test must produce
a unique `classname:name` identity. The tester may add the named new file.
`{id}` gets a fresh suffix per run. Ensure that the suite discovers it.
Document nonstandard test identity conventions in the goal if needed.
Use `--provider-policy /path/to/profile.json` instead of the Codex and image
flags for an [adapter profile](PROJECT-SETUP.md) with a readiness handshake.
Only the reasoning settings and pinned image are imported.

## Check a Codex limit

`agentctl status` and `agentctl usage` stay local. For the direct Codex adapter
choose one of the following from the product directory.

```bash
agentctl limits
agentctl status --limits
agentctl status --limits --json
```

These explicit checks can contact the provider through the installed Codex
app-server using the run's saved Codex home. Before the first run,
`agentctl limits` can also read the project settings saved by `init`.
A damaged current run blocks the check. These commands issue `account/rateLimits/read`
without a thread, a model turn or product context. They never write the run,
reserve a call, change the cooldown or authorize a retry. The CLI may maintain
its own authentication state and caches. A historical run uses its saved
home and reports the **current** account there. The observation cannot identify
the cause of a past failure.

- Each supplied window shows the percentage left, duration if known and local
  reset time if known. JSON includes used percentages and Unix reset seconds.
  The ordinary-usage flag is unknown unless the provider supplies it explicitly.
  Even a high remaining percentage cannot guarantee that the next request will pass.
- `agentctl limits --json` returns the observation alone. Exit 0 means an
  observation was available, even if it reports a restriction. Exit 2 means
  unavailable. With `status --limits` an unavailable observation leaves local
  status usable. Only the opt-in JSON view adds `codex_limits`.
- Use the default `codex` command on a trusted PATH and an owner-controlled
  Codex home outside the product. Custom commands and workers are unsupported.
  Unreviewed configuration such as hooks, alternate providers or MCP servers
  stops the check. For `unsafe_home`, keep the safeguards in place and use
  `/status` in the trusted interactive CLI for that account. For
  `login_required`, check `codex login status` with the same `CODEX_HOME`.

On failure the direct adapter reports the terminal event, the last unresolved
error or a stderr classification. It labels structured fields, HTTP status
in a CLI message and weaker text inferences separately. A bare HTTP 429 leaves
the type of limit unknown. Only recognized provider codes, numeric status,
bounded delay and fixed diagnostic labels are retained from error output.
The local retry time uses the run's backoff and any supported retry hint,
bounded to one hour. This time is independent of account reset times.

For an uncertain dispatched call, inspect the pending effect and budget.
`agentctl retry` works offline. For direct Codex, `agentctl retry --wait`
waits through the local cooldown, checks the account online and may check
once more after a nearby reset. Read the [recovery guide](PROVIDER-RECOVERY.md)
for the costs and stopping conditions. Ctrl+C during the wait or Enter at
the prompt leaves the run alone. A changed decision stops the command. A saved
receipt calls for `reconcile-effect`. Without it, `retry-effect` retires the
uncertain request and permits a potentially billable replacement. The old
reservation remains charged. An active supervisor may send the replacement
immediately. In foreground mode use `agentctl resume --one` and inspect the
new status before continuing.

If an earlier controller owns a pending effect, keep using that controller
for all decisions and execution. From the product directory you may run
`/path/to/new/controller/scripts/agentctl limits` to check the account.
Seeing `RUNTIME_CHANGED` in a newer status view does not change the stored
hold. Resolve the pending effect with the original controller before
considering any upgrade. Never rewrite a runtime hash or edit a receipt.

## Recover and continue

| What you see | Owner action |
| --- | --- |
| Interrupted or unfinished | Read `agentctl status`, then `agentctl resume`. A saved response is validated and reused. |
| Temporary dependency failure | Restore the dependency and resume after the displayed deadline. A proven unsent call keeps its original reservation. |
| Unknown model outcome | Use `agentctl retry` to inspect the available recovery. A present receipt requires reconciliation. A replacement needs explicit `retry-effect` consent and may incur another charge. |
| Provider rate limit | Wait until the displayed local retry time. This does not guarantee quota renewal. Check provider availability before authorizing a replacement. |
| `PLANNING_BLOCKED` | Inspect `agentctl context --role architect` and `agentctl diff`. Planning stopped before candidate verification. Check missing evidence or a severe finding before replanning. |
| `TEST_PROPOSAL_BLOCKED` | Inspect `agentctl context --role tester` or `--role test_design` and the reason in `agentctl status`. No new tests were accepted at this step. Verify the configured suite before replanning or reusing the draft. |
| Failed verification or exhausted technical retries | Resolve the cause and use `agentctl retry` if offered. It shows the exact action before asking for confirmation. Then resume. |
| Unrelated edit or incomplete fix | Inspect `agentctl diff`. Use `agentctl revise "correction"` when offered and resume after confirming. |
| Run token limit reached | Inspect `agentctl budget`. You can explicitly raise the total for this run. |
| Role token limit reached | Inspect `agentctl budget` and the diff. Role limits are fixed for the run. Review the draft recovery procedure below before retiring work. |
| No calls or repairs left | Review the patch before cancelling eligible work. A new run can use a retained draft. Cancellation never refunds an unknown call. |
| Changed controller | Keep the original installation for the active run or follow the [upgrade procedure](OPERATIONS.md). |

The defaults are 24 model calls per goal, medium risk and two repairs
per applicable allowance.
`--tokens` optionally limits admission using reported usage plus estimates
for unobserved work. Actual usage can exceed an estimate. Cached input is
part of input. The table shows partial counter coverage and separates unknown
outcomes from unsent requests, including runs without recorded calls.

### Manage the cost of the current goal

`agentctl run "goal" --dry-run` and `agentctl budget` show per-role
[planning estimates](TOKEN-PLANNING.md). Compare the remaining route,
including acceptance after review, with the current allowance. Check the
effect of an extra context request before deciding whether to increase it.

Plain `agentctl budget` can observe a background step while the supervisor
owns the writer lock. During a pending step it shows the receipt-based
balance and defers the forecast. A confirmed unknown outcome still has
a separate replacement estimate. Changing the limit requires exclusive
access and a fresh check of the reviewed decision after confirmation.

Planners receive a bounded selection of explicitly authorized filenames.
Directory permissions do not preload entire trees. Developers can look up
dependencies while keeping planned files when they fit. Repeated lookups
without progress stop early. Each new project request leaves calls for the
remaining route and, when configured, a minimum token estimate for those
roles including known frozen test bodies. Larger contexts, risk escalation and repairs may need more.

For a new project you can also cap individual roles within the shared total.

```bash
agentctl init --allow src --tokens 320000 \
  --role-tokens test_design=85000 --role-tokens tester=110000
```

Each role can appear once. Its limit must exceed the 12,000-token overhead
and output reserve and stay within the run total. These are admission
ceilings across attempts, including estimates for unknown outcomes. They
do not set aside tokens for any role or change provider quotas. Leave them
out to share the run total without additional restrictions. For an existing
project use `init --replace` with **all** desired settings for future runs.
Check current charges and remaining allowances before increasing the total.

```bash
agentctl budget
agentctl budget --tokens 500000
```

The second command asks for `increase 500000` to set the **new total** on an
active local run that already has a token limit. Enter leaves it unchanged.
This keeps every previous charge, the model call cap, role limits, remaining
repairs, account quota and future project defaults intact. It can release a
local token admission hold. It never retries an unknown request, approves a
merge or contacts the model. Check `agentctl status` for the next action.

In `agentctl usage`, **Reported tokens** adds observed input and output once.
It excludes estimates. A missing input or output observation on a recorded
call or an unknown outcome marks the sum `(partial)`. Unsent requests do
not reduce coverage. A dash means neither input nor output was reported.
An observed zero stays visible. For example, 300 input tokens (including
100 cached) and 20 output tokens with one unknown call give `320 (partial)`.
**Token admission** may be higher because it also reserves estimates.
Use `agentctl usage --json` for the original structured counters. Treat it as private.

### Find a run or recover a draft

```bash
agentctl history --limit 5
agentctl history --status BLOCKED_POLICY --limit 3 --json
agentctl history --status RUNNING --status BLOCKED_POLICY --usage --limit 5
agentctl history --usage --json
```

Repeat `--status` for a union of exact values. Duplicate filters never
duplicate a run. History filters before limiting, newest update first,
then ascending run ID. Both views compare timestamp instants in UTC and
treat timestamps without an offset as UTC. Output retains the original
timestamp spelling. Unrecognized date strings sort after valid timestamps
in descending lexical order. Usage rejects such a row if selected.
Without `--usage`, the private JSON array includes only `run_id`, `updated_at`,
`status` and the full `objective`. Text previews use the first 160 characters.
Add `--run-id ID` to `status`, `usage`, `context`,
`diff` or `export` to select an earlier run. The state directory defaults to
`~/.local/state/agentctl/`, keyed by the absolute checkout path. Keep
`XDG_STATE_HOME` and the checkout path stable. The directory includes source
snapshots, prompts and private evidence. Reconfigure with `init --replace`
and all desired settings. Existing runs retain their original policy.
One unfinished run is allowed per project directory.

With `--usage`, identity checks still cover every run. Only selected
snapshots have their receipts read. JSON contains `runs` and `totals`.
Each run includes `run_id`, `updated_at`, `status` and the six aggregate
fields `reserved_calls`, `recorded_calls`, `unknown_outcomes`,
`not_dispatched`, `reported_tokens` and `partial`. Totals cover only those
selected runs. Observed input and output count once. Missing values are
`null` (a dash in text) when neither was reported. Explicit zero survives.
Uncertain calls or incomplete observations mark totals as partial. An
unsent call alone does not. A legacy unsent intent without a request
counts even with a token budget. History validates the ledger and leaves
the role unattributed when the intent precedes reservation. A supplied
request in consumed metadata must match its durable identity. An unresolved
request must agree with the token reservation's role. Only open intents
can have a durable receipt awaiting settlement. Standalone
`usage` retains its existing role requirements.
Invalid selected evidence causes exit 2 with
empty stdout and a generic message, without disclosing private records.

If a controller upgrade or an exhausted call limit prevents continuation,
inspect the old diff before retiring anything. Preview a fresh run against
the same clean checkout, branch and base using the new controller.

```bash
agentctl run "Describe the goal again" --from-run "$old_run_id" --dry-run
```

Set `old_run_id` to the full ID from history. A preview can read an active
unmerged candidate without changing either run. If you choose to retire
the old run, use its **original** controller for `agentctl cancel` and read
the cost warning before confirming. Only an owner-cancelled candidate with
matching retained refs and permitted paths can supply a draft to a new run.
Repeat the preview and compare the candidate and draft fingerprints. Then
replace `--dry-run` with `--review-code` and confirm `run` if desired.

To leave unwanted changes out of a reused draft, first list their IDs
with `agentctl restore` while the source run is active. Add one
`--omit-hunk ID` per change to both the preview and the new run.
The preview prints the filtered patch. Verify the source revision, retained
edits and digest before sending it. This works across controller versions
without rebinding or modifying the old run.

The new run starts from the original base with a fresh budget. Only the
developer receives the old production patch as an untrusted suggestion.
Tests, pending calls, approvals, private prompts and evidence do not transfer.
Drafts must fit the full patch allowance of 18,000 JSON-encoded bytes.
An oversized draft can be left out. A draft cannot authorize an edit.

The installed `agent-control` and checkout `./scripts/agentctl run <command>`
still support the [explicit policy and state interface](OPERATIONS.md) for
multi-item goals and GitHub governance. On the checkout launcher use
`agentctl run -- "status"` for a goal equal to a reserved subcommand name.
