# GitOps Agent Control Plane

**AI writes the code. You control what gets merged.**

Choose a model, limit which files it can edit and require an independent
test to fail on the original code, pass on the fix and pass again on the merge.
Use your own project for live work or [try deterministic fixtures](#try-it-locally)
offline without a provider.

[**Try the interactive demo on Horistum.com**](https://www.horistum.com/section/technology/) | [Run locally](#try-it-locally) | [How it works](#how-it-works)

## Work on your own repository

On Linux or WSL, use the [project CLI](docs/LOCAL-PROJECT.md) with a clean
product checkout, Codex CLI and rootless Podman. This example assumes Python
sources in `src`, unittest discovery in `tests` and a prepared Python image.
Substitute your editable paths and goal. No experiment scripts are required.

```bash
export PATH="$HOME/gitops-agent-control-plane/scripts:$PATH"
cd "$HOME/projects/my-product"
agentctl init --allow src
agentctl doctor
agentctl run "Keep an explicit zero replica count when reading a manifest." \
  --keep "An absent replica count still defaults to one."
```

For [unattended development](docs/LOCAL-PROJECT.md#run-in-the-background),
add `--background` to the initial run. The worker keeps going after terminal
exit, waits at owner decisions and continues after approval. Use
`agentctl status`, `agentctl pause` and `agentctl continue` from the same
project. The host must stay running.

Preview [token estimates](docs/TOKEN-PLANNING.md) with `agentctl run "goal" --dry-run`.
After initialization, `agentctl limits` can check the Codex account online without
a model turn. Compare calls, context requests and reported tokens by role with
`agentctl context --summary` during or after a run.

Use `--review-code` to inspect `agentctl diff` before spending a tester call.
To undo an unrelated change, use `agentctl restore --hunk ID` with the
displayed ID. For a model correction, use `agentctl revise "Describe the correction" --hunk ID`.
Both require confirmation and fresh verification on resume.
To accept the reviewed candidate at the owner decision,
run `agentctl approve`. In foreground mode, follow with `agentctl resume` to verify the private merge.
Use `agentctl export review/result` to create a new local branch without
changing your working files. [Custom runners, budgets and recovery](docs/LOCAL-PROJECT.md).

For a larger Python suite, repeat [`--test-pattern`](docs/LOCAL-PROJECT.md#select-unittest-files)
on `agentctl init` to select test files. The new independent test is included automatically.
Find recent results with `agentctl history --limit 5`. For an interrupted run,
check `agentctl status` and [recovery options](docs/LOCAL-PROJECT.md#recover-and-continue)
before spending more.

## Try it locally

A preview environment asks for zero replicas. A bug in a manifest reader returns
one. Decide whether to merge the fix after the controller rejects a proposal that
also changes production. Run this in a trusted checkout on Linux or WSL with
Python 3.11+, Bash and Git.

```bash
./scripts/agentctl pilot --review
```

The example uses **recorded proposals and deterministic fixtures**. It runs the
operational controller, Git and tests on your machine, with no paid calls or
cluster access. The corrected candidate needs your approval. Type `approve` to
verify the local merge or `reject` to leave the branch unchanged.

| What you want to do | From the checkout | After installing this revision |
| --- | --- | --- |
| Review and decide in the terminal | `./scripts/agentctl pilot --review` | `agent-control pilot --review` |
| [Review in a browser](examples/scale-to-zero/README.md#review-in-a-browser) with a private token | `./scripts/agentctl pilot --web` | `agent-control pilot --web` |
| Replay both cases unattended | `./scripts/agentctl pilot` | `agent-control pilot` |
| [Prepare explicit policy files](docs/PROJECT-SETUP.md) | `./scripts/agentctl run init` | `agent-control init` |

[Inspect the history or try your own model](examples/scale-to-zero/README.md).
Use `--keep NEW_DIR` to save private evidence. The animation shows the unattended
variant. Its two runs use independent local repositories.

![The regression fails on the original code and passes on the fix. The deliberate extra production edit is blocked.](docs/media/scale-to-zero.gif)

The shorter [greeting tour](docs/media/agentctl-tour.gif) runs with
`./scripts/agentctl tour`. Use `./scripts/agentctl demo happy-path` to keep the
reference fixture results in `.demo/runs/`.

### Preview a real policy offline

```bash
./scripts/agentctl run plan \
  --policy examples/operational/policy.example.json \
  --goal examples/operational/goal.example.json
```

The example needs **at least 7 of 64 model calls** and owner approval to merge.
The plan lists the roles for each task. Add `--format json` for automation.
An impossible budget returns exit code 2 before a model call. You can try
these templates unchanged for planning, then replace the placeholders before
running your own project.

## How it works

The model proposes a patch. The controller checks the owner's policy before
applying it. The decision core evaluates evidence and determines which step
is allowed next. Only the runtime executes commands and talks to Git or CI.

```mermaid
flowchart TD
    accTitle: How the controller checks a proposed change
    accDescr: The runtime takes a patch and owner policy, asks the decision core for the next step and collects evidence from tests and Git.
    agent["Coding agent"] -->|Proposed patch| runtime["Controller runtime"]
    owner["Owner"] -->|Policy and approvals| runtime
    runtime <-->|Evidence and decisions| core["Decision core"]
    runtime <-->|Tests and results| runner["Test runner"]
    runtime <-->|Commits and checks| git["Git and CI"]
```

The controller runs on **one owner-operated host** with a per-run lock, private local state and
durable receipts. No external database is required.

| Stage | Decision |
| --- | --- |
| Plan | Select dependency-ready work. High-risk work requires approval of the plan and scope. |
| Verify | Run existing tests. Check new behavior on the original and proposed code using the same independent tests. |
| Review | Inspect the actual patch. A severe finding requires repair and owner review of the corrected candidate. |
| Deliver | Check the exact SHA, verify merge parents and rerun acceptance. Preserve earlier obligations across tasks. |

[Plan a pilot](docs/FIRST-RUN.md) | [Connect an adapter](docs/MIDDLEWARE.md) | [Review a decision](docs/OPERATOR-EXPERIENCE.md)

Version 1.10.1 includes `agent_runtime`, the operational controller, and
`control_plane_core`, the shared decision logic. Use the controller or
[embed the core](docs/ADOPTION.md) in an existing service. A JSON command
adapter connects your own provider. Codex CLI is also supported. The optional
[brokered Codex worker](docs/BROKERED-WORKER.md) requires explicit configuration,
a pinned CLI/schema and target-host commissioning. Independent agent sessions
outside these interfaces remain outside controller authority.

The examples demonstrate control decisions. Assess model quality and product
integration separately on your own workload. See the [pilot checklist](docs/FIRST-RUN.md)
and [deployment scope](docs/HOSTING.md).

## Run on your product

For a single local goal, use the [project CLI](docs/LOCAL-PROJECT.md). The following commands cover advanced policies and remote publication.

Python 3.11+, Git, your trusted reasoning adapter and a prepared rootless Podman
image are required for the command/GitHub profile. Supply a clean product checkout, exact path
limits, owner-authored commands, trusted CI check identities and explicit item
acceptance criteria. Examples are in [examples/operational](examples/operational).

```bash
python3 -m pip install .
agent-control plan --policy /absolute/policy.json --goal /absolute/goal.json
agent-control doctor --policy /absolute/policy.json --goal /absolute/goal.json
agent-control start --policy /absolute/policy.json --goal /absolute/goal.json \
  --state /absolute/agent-runs/my-goal
agent-control status --state /absolute/agent-runs/my-goal
agent-control explain --state /absolute/agent-runs/my-goal
agent-control decision --state /absolute/agent-runs/my-goal
agent-control usage --state /absolute/agent-runs/my-goal
agent-control resume --state /absolute/agent-runs/my-goal
```

The same interface is available from the checkout as `./scripts/agentctl run`.
`resume` continues durable state; it does not start a fresh model conversation for
an already recorded effect. The state directory contains private source/proposal
receipts and must remain outside the product checkout.

A model may request files, exact line ranges, literal searches and bounded PR facts, propose implementation or independent tests, and
reject an actual candidate during review. The compatibility transport exposes
data only; the optional worker exposes source read/search and authorized staging
only. Neither can choose build commands, widen goal authority or approve a merge.
Required implementation permission binds the accepted work plan; required merge
permission separately binds the exact verified candidate.

The [operations guide](docs/OPERATIONS.md) covers setup, execution, approval,
recovery, image preparation and safe runtime upgrades. Local-only execution is
available for owner-trusted code with an explicit `--trusted-local` opt-in. It
cannot publish to GitHub. Its output is the run-owned `product.git`; it does not
modify the source checkout.

For the command protocol, rotating credentials, worker integration and local
review, start with the [middleware integration guide](docs/MIDDLEWARE.md).
`model_calls` reserves attempts, including uncertain outcomes; receipt-derived
usage is operational accounting, not an exactly-once billing ledger.

For upgrade procedures see [recovery and operations](docs/RECOVERY-170.md)
and [receipt reconciliation](docs/RECOVERY-180.md). Contributors can follow
[portable development and synchronization](docs/PORTABLE-DEVELOPMENT.md).

## Components and ownership

| Component | Responsibility |
|---|---|
| `control_plane_core` | Workflow aggregate, authority, context and typed evidence decisions; no credentials, network, process or Git effects |
| `agent_runtime` | Operational reasoning, credential resolution, GitHub, Git, verification, local persistence, embedding and owner review |
| `reference_runtime` | Versioned deterministic fixture profile and property-probe conformance demonstrations |
| Existing consumer controllers | Product-specific authority formats and service deployment; may reuse the core without running another controller |

Both operational runtimes call `development-workflow/v1` for advancement, repair,
risk escalation and evidence invalidation. The same release gate checks candidate,
integration and merged-product observations against head, base and specification.
The graph adapts to risk; independent executable verification remains mandatory.
See the [generated phase graph](docs/WORKFLOW.md) and
[operator guide](docs/OPERATOR-EXPERIENCE.md) for a readable explanation of progress,
recovery commands and the location of the run-owned result. `explain` and the
review UI combine these observations; `status --format table` and
`decision --format table` add human-readable output while JSON remains the default.
Critical/high-risk work uses the full planning and acceptance graph. Tests added by the independent
tester are executed on the original code and the candidate, then retained in the
merged product. Later items preserve earlier executed test identities and frozen
assertions. Completion requires staged acceptance and explicit machine goal
conditions, not a model's success declaration.

## Reproduce controller behavior without credentials

```bash
./scripts/agentctl demo happy-path
./scripts/agentctl loop
./scripts/agentctl demo repair-loop
./scripts/agentctl validate
```

The fixture loop demonstrates dependency-ready selection, goal reconciliation,
verification, exact merge, release-state transition and crash recovery. Its repair
proposal is prepared in advance. The operational runtime obtains each proposal
from the configured provider instead.

`raw-outcome-forgery` remains an executable **KNOWN-LIMIT** of the trusted local
property-probe profile. Rootless containers isolate operational execution from
controller credentials and receipts; finite tests, JUnit and output assertions
still do not prove arbitrary semantic correctness or defeat a compromised kernel.

## Contracts

The fixture composition's authored source is [config/contract-set.json](config/contract-set.json).
The following table, policy/schema identities and portable core constant are
generated with `python3 scripts/generate_contracts.py`; CI rejects drift.

<!-- contracts:begin -->
| Component | Contract |
|---|---|
| reference contract | `gitops-agent-control-plane/v7` |
| core contract | `autonomous-control-plane/v1` |
| verification profile | `property-probe/v6` |
| runtime profile | `standalone-local/v2` |
<!-- contracts:end -->

The operational profile is `operational-git/v1`, using the same portable core.
Policy, goal and role schemas are generated from `agent_runtime/contracts.py`
with `scripts/generate_runtime_schemas.py`; CI rejects their drift as well.

Library SemVer is separate from these wire identities. All supported decisions
are exported at the package root and through documented submodules. See the
[adoption guide](docs/ADOPTION.md) for imports, source synchronization and the
consumer compatibility gate.

## Documentation

1. [Architecture and scope](docs/ARCHITECTURE.md): purpose, implementation map and runtime boundaries.
2. [Authority and lifecycle](docs/CORE-CONTRACT.md): goals, policy, human authority and reconciliation.
3. [Verification and limits](docs/VERIFICATION.md): profiles, evidence, schema interoperability and trust boundaries.
4. [Operations](docs/OPERATIONS.md): commands, results and diagnostics.
5. [Adoption](docs/ADOPTION.md): public API, generated contracts, compatibility tests and consumer responsibilities.
6. [Middleware integration](docs/MIDDLEWARE.md): provider/credential contracts, one-tick service API, usage and local review.
7. [Deployment scope](docs/HOSTING.md): supported local storage, per-run concurrency and consumer ownership.
8. [Writing an adapter](docs/ADAPTERS.md): command-protocol checklist, credential naming registry and self-certification.

[Review remediation and validation scope](docs/REMEDIATION.md) records the changes
made after architectural review. Historical document links remain as navigation
aliases to these guides.

## Origin, license and branding

Initiated and maintained in the **Horistum GitHub organization**.
Source, documentation, schemas and examples are Apache-2.0 licensed. See
[LICENSE](LICENSE), [NOTICE](NOTICE), [TRADEMARKS.md](TRADEMARKS.md),
[release policy](docs/RELEASES.md), [maintainers](MAINTAINERS.md),
[provenance requirements](docs/PROVENANCE.md) and [publication checklist](docs/PUBLICATION.md).
A passing CI run validates its declared scope; it does not authorize public visibility.

Publication preparation in 1.9.2 adds source-policy checks, source-distribution
round-trip testing, a redacted history scan, and explicit administrator settings.
These changes do not change runtime authority, provider dispatch, receipt replay,
CLI verbs, wire contracts, or the single-host storage model.
