# Use a model on the controller host

The opt-in `agent-reasoning-local` command implements the existing command/v2
protocol. It connects directly to a trusted server on `127.0.0.1` using HTTP,
with a port you select. It has no provider key, redirect, remote URL, proxy
or fallback. Use a server that processes requests locally and whose logs and
model configuration you control. The adapter does not start a server or
download a model.

## Configure the adapter

The server must list the exact model ID in `GET /v1/models` and accept
`POST /v1/chat/completions` with a system message, a user message,
`stream=false`, `max_tokens` and JSON object output. Select a model with a
context window large enough for the role schema and sources. The response
must contain one finished assistant answer with a JSON object in
`message.content`. Truncated, tool or refused answers cannot authorize work.
The controller validates the role contract again.

From a trusted checkout, prepare a [private profile](../examples/operational/provider.local.example.json)
outside your product. Replace the model ID, the port in both commands and the
image digest. Use the actual digest of a locally prepared
[Podman image](OPERATIONS.md#prepare-one-bounded-product-goal) containing the
product test tools.

```bash
work=$(mktemp -d)
cp examples/operational/provider.local.example.json "$work/provider.json"
```

With this revision installed, use the bundled `agent-reasoning-local`
executable from your virtual environment. For a source-only setup, replace
the executable in both argument arrays with two arguments as shown below.
Use the absolute path to the checkout because the command runs in an empty
directory.

```json
{
  "argv": ["/absolute/path/to/scripts/agentctl", "local-adapter", "--port", "8080"],
  "check_argv": ["/absolute/path/to/scripts/agentctl", "local-adapter", "--port", "8080", "--check"]
}
```

The optional adapter flags `--timeout` and `--max-output-tokens` default to
300 seconds and 8192 tokens. Keep the controller's reasoning timeout above
the adapter deadline. A readiness check only reads the model list. It sends
no product files or generation request.

## Verify the pipeline

After configuring the profile, prepare the bounded sample and review its inputs.

```bash
./scripts/agentctl pilot --prepare "$work/live" --provider-policy "$work/provider.json"
inputs=(--policy "$work/live/policy.json" --goal "$work/live/goal.json")
./scripts/agentctl run plan "${inputs[@]}"
./scripts/agentctl run doctor "${inputs[@]}"
```

Inspect the readiness JSON. The local adapter checks the advertised model
and the executor checks Podman. Neither checks the quality of a model answer.
A server in a different network namespace, including a separate WSL network,
must be reachable from the controller's own loopback interface.

Only proceed if you accept the provider's cost, data handling and the selected
files. The next command dispatches real requests. It has no recorded fallback.

```bash
state="$work/state"
./scripts/agentctl run start --state "$state" "${inputs[@]}"
```

At a stop, [inspect the evidence and finish the decision](../examples/scale-to-zero/README.md#finish-a-pending-decision).
For a different product, use [project setup](PROJECT-SETUP.md) with the same
provider profile and a suitable product image. Do not copy the replay's
trusted host execution setting into a model-backed run.
