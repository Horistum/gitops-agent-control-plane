# Plan tokens for a local project

Run `agentctl run --dry-run 'Describe the change'` to see the route and
estimate its token cost before sending anything. The same forecast appears
before the confirmation prompt on a normal run. The forecast reads no
credentials, previous runs or file contents. The existing project preview
still checks the local checkout and any requested draft.

## Reading the two estimates

Both columns assume one successful pass at the displayed risk.

* **Base** uses the actual goal, role instructions and response schema for
  each role. Once independent tests are frozen, it includes the complete
  saved tests for each review and for any supplemental tester. It omits
  future evidence and generally understates the cost of completing the route.
* **With context** fills each role's source allowance. The first planning
  turns use the smaller seed limits. Discovery starts without source text
  when the goal has no initial source paths. Tester and review turns also
  include the patch allowance, as does development when using a prior draft
  or repairing a changed candidate. Frozen files occupy part of the source
  allowance and are counted once per request.
  This scenario helps size the budget for a source-heavy pass.

Each estimate rounds serialized request bytes up to one token per three
bytes and adds overhead and the output reserve. With no `--tokens` setting,
the preview uses the same defaults as `agentctl init` without enabling any
cap. A running project uses the ledger's calibrated overhead. For scale,
an extra 60,000 bytes of context adds about 20,000 input tokens. A separate
call also incurs its own instructions, schema, overhead and output.

Neither column is a guarantee or a provider bill. Actual sources may be
shorter. Inventories, task history, JSON escaping, test evidence, output,
additional context, higher risk and repairs can push costs beyond the
second column. The extra-turn example uses the largest full-window request
on the remaining route. It does not predict how many turns will be needed.

## Track the remaining work

On a capped v2 project, `agentctl status` shows a one-pass forecast during
eligible work and at a token hold. It compares remaining base and context
estimates with the available balance. During a consultation it shows the
lowest base estimate and the largest context estimate across possible
return routes. Those figures can describe different routes. A pending
request suppresses this forecast to avoid counting the reservation twice.

Use `agentctl budget` for the breakdown. During a consultation, each
`Chief route` line estimates one alternative, including the consultation,
its return role, any required supplemental testing and the later reviews.
Compare the alternatives individually. The detailed table uses the one
with the lowest base estimate. The controller checks the actual request,
remaining call count and role balances before offering any route.

A consultation and a later mandatory plan review share the `chief_plan`
allowance. For example, two calls estimated at 15,000 and 18,000 tokens
need 33,000 available for that role. A balance of 30,000 would rule out
that route even if the run has 100,000 tokens left.

## How v2 protects delivery

* If optional advice on a repeated finding or coverage gap would displace
  required work, the controller can skip that call and take the ordinary
  repair path. The original findings and verification requirements remain.
  An explicitly blocked role cannot advance by skipping consultation.
* When a regular request would exceed the available balance, the
  controller can try a smaller input on eligible low or medium risk work.
  It prices the full request again under the same downstream reserve and
  role limits. Preparing that alternative costs no model call.
* `agentctl context --summary` shows how many requests were compacted
  and how many serialized input bytes were removed before adding the
  compaction label. These byte counts cannot establish billed savings.
  A pending request must reproduce its original input before recovery.

## When a run stops

Check `agentctl budget` on an active run with a token cap. **Remaining**
covers the model roles still ahead. **Planning total with context** adds
the existing charge once. Compare this total with the current run limit.

* Before a fresh request, including the first call, a repair or a test
  supplement, the controller checks that the request and a base allowance
  for later required roles fit. A hold creates no reservation. The admission
  estimate shows the request and the delivery reserve separately. The
  forecast counts the reserve once.
* If no permitted consultation route remains, check the frozen tests and
  remaining repair and call limits. Raising the token cap cannot grant
  another test path, authorize edits or replace a missing check.
* An unknown dispatch stays charged. The estimate assumes one separately
  authorized replacement, then the remaining roles. A recovered receipt
  could avoid that replacement. `agentctl retry --wait` checks the
  replacement and delivery reserve before waiting.
* A warning beside a role compares the cumulative context estimate for that
  role to its remaining allowance. If a later role cannot cover even its base
  estimate, the controller stops before spending on the current request.
  A larger run total cannot raise role or call limits.

If you choose to increase the cap, pass the **new total** to
`agentctl budget --tokens TOTAL` and check the confirmation prompt.
The estimate never authorizes spending or changes a limit. See
[local project costs and recovery](LOCAL-PROJECT.md#manage-the-cost-of-the-current-goal)
for the role settings and owner actions.
