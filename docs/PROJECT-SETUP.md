# Prepare one change in your own repository

For the everyday local workflow see [Deliver a change](LOCAL-PROJECT.md).
This guide prepares explicit files for the advanced controller.

Use `agent-control init` from an installation or `./scripts/agentctl run init` from
the controller checkout. For subsequent commands, the source equivalent of
`agent-control` is `./scripts/agentctl run`. The two launchers use the same
controller and policy format.

## Prepare a provider and a test image

Start with a trusted, clean Git checkout on the branch you intend to evaluate.
Choose one behavior that an independent test can reproduce. The existing suite
must pass and emit JUnit XML with unique `classname:name` identities. Make sure
its discovery rules include the new file you will specify.

Choose a provider profile outside the product. For an owner-operated model,
copy [provider.local.example.json](../examples/operational/provider.local.example.json).
Install the controller package so that `agent-reasoning-local` is on PATH,
or replace that executable in both argument arrays with the absolute path
to `scripts/agentctl` followed by a separate `"local-adapter"` argument.
Supply the exact model ID advertised by the server's `GET /v1/models` response.
Set the same port in both `argv` and `check_argv`. This adapter connects to
`127.0.0.1` on the controller host. Generation requires a compatible
`POST /v1/chat/completions` endpoint with JSON output.

You can also use your own [command adapter](MIDDLEWARE.md) with its readiness
handshake or a configured [Codex profile](../examples/operational/policy.codex.example.json).
Keep secrets outside JSON, prompt answers and command lines. Use credential
references or a dedicated authenticated Codex home. Treat the profile as
trusted executable configuration.

Set `execution.kind` to `podman` and `execution.image` to a locally prepared
repository digest. Include all build and test dependencies in the image.
The [operations guide](OPERATIONS.md#prepare-one-bounded-product-goal) describes
rootless Podman and image preparation. Product commands run offline in fresh
snapshots. The provider adapter runs separately on the controller host.

## Create the inputs

Run `agent-control init` to answer prompts. For lists, enter one value per
line and finish with an empty line. To repeat setup without prompts, supply
all mandatory values. This example assumes a product where `value()` currently
returns 1 and the suite uses a tracked test runner.

```bash
work=$(mktemp -d)
agent-control init --non-interactive \
  --product "$HOME/projects/my-product" \
  --output "$work/inputs" \
  --provider-policy "$HOME/private/provider.json" \
  --source app.py \
  --context tests/test_base.py \
  --test-file tests/test_value.py \
  --protect 'tools/**' \
  --command 'python3 tools/test.py' \
  --junit 'results/*.xml' \
  --objective 'Change the default return value of value() to 2.' \
  --acceptance 'An independent call to value() returns the integer 2.'
```

- `--source` selects exact tracked files the developer may edit. `--test-file`
  gives the tester one new file. Include any extra initial context using
  `--context`. The initial context accepts up to 23 UTF-8 files totaling
  100,000 bytes. That selection limits only the initial request.
  The model can ask for more tracked content. Use a checkout whose contents
  you are willing to share with the configured provider.
- Use `--protect` for the runner and other owner-controlled files. Protected
  [path patterns](../examples/operational/README.md#choosing-path-patterns)
  override writable paths. Use a dedicated output location for generated
  reports. Before verification the runner removes previous report matches
  from each snapshot.
- Repeat `--source`, `--context`, `--protect`, `--command` and `--junit` when
  needed. Commands are split into arguments with shell-style quoting and
  executed directly. Specify the test count floor with `--min-tests` (default 1).
- `--risk` sets both the initial risk and the authorized ceiling. The default
  is `low`. A higher assessment blocks the run. Choosing `high` requires
  approval of both the work plan and the candidate. `--model-calls` sets
  a lifetime limit (default 12). Setup rejects an impossible minimum budget.

Setup reads the current Git branch and validates the plan without calling
the adapter, starting a container, running tests or contacting a remote.
The output directory must be new, outside the product and under an existing
parent. It contains only `policy.json` and `goal.json`. Setup imports the
profile's `reasoning` block and pinned Podman image. It creates fresh limits,
permissions and test commands, requires explicit merge approval and fixes
publication to local Git. Review both generated files before use.

## Run and review

```bash
policy="$work/inputs/policy.json"
goal="$work/inputs/goal.json"
state="$work/inputs/run"
agent-control plan --policy "$policy" --goal "$goal"
agent-control doctor --policy "$policy" --goal "$goal"
```

Check `ready` and inspect the individual probes. Doctor can run trusted
readiness commands and resolve credential references. For the local adapter
it checks the model list without requesting generation. Resolve missing
dependencies first and verify the product branch still points to the commit
printed by setup. The controller reads the current branch tip when it starts.

Only proceed if you accept provider charges and data handling.

```bash
agent-control start --policy "$policy" --goal "$goal" --state "$state"
```

A stop for owner input returns exit code 2. Other stops and errors also
return 2. Inspect the reason and the exact candidate before acting.

```bash
agent-control explain --state "$state"
agent-control decision --state "$state" --format table
```

Use the [local review UI](MIDDLEWARE.md#local-decision-review) or the bound
approval command printed by `explain`. An approval records the decision.
Continue the controller to execute the next checks. A high-risk plan can
lead to a second stop for candidate approval.

```bash
agent-control resume --state "$state"
agent-control status --state "$state" --format table
agent-control usage --state "$state"
```

On completion, the verified merge is in `$state/product.git`. The source
checkout stays untouched. For the single-item trial, inspect the actual change
with `git -C "$state/product.git" diff HEAD^1 HEAD`. Keep run data private.
See [owner decisions and recovery](OPERATIONS.md#owner-decisions-and-recovery)
for handling a rejected change or an interrupted run.
