# Deliver a change in your own Git checkout

Use `agentctl` when you have a concrete behavior to change and a passing test
suite. The controller reads the selected branch, runs tests in rootless Podman
and makes commits in a private local repository. You review the actual diff
and authorize each merge there. Export creates a separate local branch in your
checkout. This flow never pushes, deploys or opens a pull request.

## First use with Codex and Python

Use Linux or WSL with Git, Python 3.11+, an authenticated Codex CLI and local
rootless Podman with cgroup v2, systemd and delegated CPU, memory and PID
controllers. Use a trusted controller checkout separate from the product.
Install the package in a virtual environment or put its scripts directory
on PATH for the current shell.

```bash
export PATH="$HOME/gitops-agent-control-plane/scripts:$PATH"
podman pull docker.io/library/python:3.12-slim
codex login status
```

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
  --test-pattern test_token_budget.py
agentctl doctor
```

Use `--tests path` to change the discovery directory. Patterns match filenames
case-sensitively. Quote wildcards to prevent shell expansion. Each pattern
must match a tracked test module. The supplied patterns replace the default
and run in a single discovery pass, so overlapping matches run once.

The runner also includes the exact new test file for the current run, even
when its name falls outside the patterns. You can omit `--test-file`. To
keep that test in the same selection after export and checkout, give it a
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

```bash
agentctl status
agentctl usage
agentctl diff
```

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
app-server using the run's saved Codex home. They issue `account/rateLimits/read`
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
`agentctl retry --wait` can wait through the local cooldown, recheck the
decision and ask for confirmation. Ctrl+C during the wait or Enter at the
prompt leaves the run alone. A changed decision stops the command. A saved
receipt calls for `reconcile-effect`. Without it, `retry-effect` retires the
uncertain request and permits a potentially billable replacement. The old
reservation remains charged. Only a separate `agentctl resume --one` advances
one step. Stop and inspect the new status before continuing.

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
| Failed verification or exhausted technical retries | Resolve the cause and use `agentctl retry` if offered. It shows the exact action before asking for confirmation. Then resume. |
| No calls or tokens left | The run limit is immutable. Cancel eligible unmerged work, review scope and start a new goal explicitly. A cancellation never refunds an unknown call. |
| Changed controller | Keep the original installation for the active run or follow the [upgrade procedure](OPERATIONS.md). |

The default is 24 model calls per goal, two repairs and medium risk.
`--tokens` optionally limits admission using reported usage plus estimates
for unobserved work. Actual usage can exceed an estimate. Cached input is
part of input. The table shows partial counter coverage and separates unknown
outcomes from unsent requests, including runs without recorded calls.

In `agentctl usage`, **Reported tokens** adds observed input and output once.
It excludes estimates. A missing input or output observation on a recorded
call or an unknown outcome marks the sum `(partial)`. Unsent requests do
not reduce coverage. A dash means neither input nor output was reported.
An observed zero stays visible. For example, 300 input tokens (including
100 cached) and 20 output tokens with one unknown call give `320 (partial)`.
**Token admission** may be higher because it also reserves estimates.
Use `agentctl usage --json` for the original structured counters. Treat it as private.

`agentctl history` lists run IDs. Add `--run-id ID` to `status`, `usage`,
`diff` or `export` to select an earlier run. The state directory defaults to
`~/.local/state/agentctl/`, keyed by the absolute checkout path. Keep
`XDG_STATE_HOME` and the checkout path stable. The directory includes source
snapshots, prompts and private evidence. Reconfigure with `init --replace`
and all desired settings. Existing runs retain their original policy.
One unfinished run is allowed per project directory.

The installed `agent-control` and checkout `./scripts/agentctl run <command>`
still support the [explicit policy and state interface](OPERATIONS.md) for
multi-item goals and GitHub governance. On the checkout launcher use
`agentctl run -- "status"` for a goal equal to a reserved subcommand name.
