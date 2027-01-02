# V8.1 local investigation

Run `python3 scripts/codex-live-v8.py self-test` from a committed checkout
on Linux as a regular user. It runs the offline regression suite using local Git,
synthetic CLI responses, mutation cases and simulated verification boundaries.
It needs no Codex account, V5 repository, network service or container daemon.
The source launcher copies committed HEAD into a new private controller directory.
A distributed launcher may pin a specific commit instead. Both verify the
checkout before importing it. Keep this directory private and keep using the
same launcher for the whole run.

## Scope of the live comparison

The live experiment is a reproducibility harness for one particular local Git
history. It requires the owner's existing bare V5 repository at
`~/gitops-codex49-v5/state/product.git`, branch `codex-trial`, merge
`7d3725fd7d256e7e0e064f3b1c1d8f48fbcd9988`. It checks both parents and
the reviewed tree before copying from V5. It never writes to the source repo
or the V5 repository. Publication uses a separate local Git repository.
The controller, logs and product live under `~/gitops-codex49-v8-1` (0700).
The distributed launcher expects the pinned commit in `~/gitops-agent-control-plane`.
These experiments ship with the source distribution. They are outside the installed CLI.

The live workflow requires Python 3.11+, Linux Git, local rootless Podman with
cgroup v2 resource delegation, a local `docker.io/library/python:3.12-slim`
image with a repository digest, and a Linux Codex CLI signed into ChatGPT with
the separate `~/.codex-gitops49` home. Inspect that profile and the objective
before sending repository data. The runner pins the local image digest.
Generated checks and product tests run in disposable snapshots with networking
disabled. Treat all generated code, observations and proposals as untrusted.
Inspect the source of each proposed measurement before executing it. Passing
a black-box test cannot prove a hostile implementation honest.

## Continuing a V8 audit that ran out of source context

If both original audits have explicit final responses and one stopped with
`blocked` after dropping requested content, use this path instead of `prepare`.
Run the V8.1 launcher from the same home in a private terminal.

```bash
python3 scripts/codex-live-v8.py import-v8
python3 scripts/codex-live-v8.py inspect --details
python3 scripts/codex-live-v8.py supplement --only B
```

Import reads the locked original `~/gitops-codex49-v8` from controller
`8394f84f8ff8803c63736586b889bdd72e036e2e`. It replays source selection from
the pinned product locally, verifies the session identities and outputs,
and reconstructs all reservation costs in the new directory. It carries the
verified baseline and local image pin. Unknown, incomplete, incompatible or
later-stage runs cannot be imported. The old directory stays untouched.

The preview shows actual delivery by path, line range and byte size. A full
request marked omitted can still have a smaller excerpt under a separate key.
Review coverage and the admission estimate. Substitute A if that audit was
blocked. Only after review, run the following command and confirm the phrase.

```bash
python3 scripts/codex-live-v8.py supplement --only B --send
python3 scripts/codex-live-v8.py inspect --details
```

One additional request is allowed per eligible auditor. It uses only that
auditor's summary and previously requested, omitted source paths on the same
base. Its own journal debits the same per-role and total token limits. The
original refusal remains in history. If a receipt was saved, repeating the
same command consumes it without another call. An uncertain dispatch cannot
be sent again. Only if both audits have valid, source-backed `ready` or
`no_findings` outcomes can you proceed to `draft`. A second block stops the
experiment. No fallback promotes an incomplete audit. The report identifies
carried usage and supplements so comparisons can distinguish extended audits.

## Sequence

Use one command at a time. Stop on any unexpected output.

| Command after the launcher name | Effect |
| --- | --- |
| `prepare --tokens 320000` | Check pins, login, environment, 79 baseline tests and a separate CLI check. Freeze the lifetime limit. |
| `doctor` | Check the local prerequisites and show reservations. This cannot tell when provider quota resets. |
| `audit --only A`, then `audit --only B` | Two isolated sessions with identical objectives, initially empty source sets and a bounded inventory. Each chooses its own requests. |
| `inspect --details` | Inspect private summaries, claims and source paths locally. |
| `draft` | Group only closed audits. A separate verifier designs checks for the representatives in one batch. |
| `inspect --probes`, then `verify` | Review the checks. Run two control and two test observations per valid check offline. |
| `oppose` | Give a fresh opponent every original id, including rejected findings and aliases. The opponent can propose separate measurements. |
| `inspect --details --probes`, then `plan` | Review proposals, run counterchecks offline and compute the suggested selection. |
| `decide --as-planned` | Confirm a selection in the terminal. Use `--ids A1 B2 --reason "…"` for a custom set of displayed eligible ids or `--none --reason "…"` to decline. |
| `approve-plan` | Inspect the frozen goal and policy. Confirm permission to develop. Skip this and all delivery steps when the selection is empty. |
| `develop` | Advance one medium-risk item containing up to three related targets. Stop for owner review. |
| `diff`, then `approve` | Display the exact candidate, replay its probes and authorize only the bound local merge. Alternatively use `reject` or `replan`. |
| `resume`, then `report` | Finish the approved merge offline. Verify postmerge evidence and open the sealed V5 comparison. With no work selected, go straight to `report`. |

For normal steps, `audit`, `draft`, `oppose` and `develop` may request generation. Each accepts
`--one`. The optional `supplement --send` always dispatches at most once. For a single audit step name A or B. Only these live commands expose
repository content to Codex. The verifier and opponent receive case data only
after both auditors have closed. The auditors never receive a solution, earlier
claim, benchmark, prior run or each other's transcript. Independence means
separate sessions and evidence, without assuming independent model errors.

## Evidence and budget

- The V8 operator goal is fixed before the first audit. A source location must
  be verifiable from context delivered to that investigator. A missing anchor
  cannot authorize a change. Lexical grouping is conservative and pairwise.
  All original claims remain available to the opponent. A shared observation
  never establishes an alias independently.
- Confirmation requires stable observations on both inputs, a correct control
  and an exact match to the predeclared failure prediction. A crash or
  nondeterminism remains unverified. A confirmed observation alone does not
  establish a requirement. Gaps and enhancements require explicit selection.
- An authorized change needs independent negative-control failures, fresh
  compatibility tests, candidate tests, CLI evidence, three reviews, owner
  approval and postmerge verification. A fresh measurement must match the
  declared target on both candidate and merge. The external sample is opened
  after the selection is final and recorded in `comparison.json`.
- Each audit gets three regular turns plus the optional supplement above. The verifier and opponent each get
  two. Each regular stage has one additional reservation for a confirmed replacement
  of an unknown outcome. Delivery allows sixteen calls including repairs.
  The shared token ledger can stop any stage earlier. The investigation
  target of 125,000 is advisory. The default 320,000 admission budget covers
  investigation and delivery. A provider response can exceed an estimate.
  See [token limits](OPERATIONS.md#optional-token-limits).
- Historical V7.2 counters are partial. Only the two audits are compared
  directly. The recorded audit total was 234,861 tokens with one unknown
  dispatch. The incomplete run recorded 469,608 tokens and three unknowns.
  Cached input is counted once. These observations cannot establish a bill,
  provider quota or guaranteed savings.

## Interruption

Inspect before continuing. A saved investigation receipt is consumed when
repeating the same command with `--one`. A dispatched request without a
receipt stays charged. A rate-limit event creates a persistent cooldown.
An elapsed cooldown permits a manual attempt without promising availability.
For an uncertain audit use the exact stage, for example
`audit --only B --one --retry-unknown`. For the verifier or opponent use
`draft --one --retry-unknown` or `oppose --one --retry-unknown`.
Only confirm if willing to pay for a replacement. A pending A does not
invalidate B. Both must finish before verification.

For delivery use `explain` and `recover` for one pending local effect or a
saved receipt. For an unknown delivery dispatch, `retry-delivery` requires
interactive approval and preserves its charge. Only a separate
`develop --one` sends the new request. An exhausted budget, missing evidence,
or an incomplete independent review cannot be bypassed with a retry.
Never edit the state or reuse a verified controller directory with a different
revision. Keep the whole private experiment directory together.
