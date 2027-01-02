# Plan tokens for a local project

Run `agentctl run --dry-run 'Describe the change'` to see the route and
estimate its token cost before sending anything. The same forecast appears
before the confirmation prompt on a normal run. The forecast reads no
credentials, previous runs or file contents. The existing project preview
still checks the local checkout and any requested draft.

## Reading the two estimates

Both columns assume one successful pass at the displayed risk.

* **Base** uses the actual goal, role instructions and response schema for
  each role. Once independent tests are frozen, it includes the required
  frozen test view for each review and for any supplemental tester. It omits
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

## Recovery capacity on new unittest projects

The preview and `agentctl budget` show a separate recovery target.
At medium risk a defect at review normally adds a developer, a supplemental
tester and a new reviewer. Acceptance appears once in the main route.
Two production corrections and one possible chief consultation therefore
add seven calls to a seven-call route. On fresh direct Codex projects two
test-only returns can add four more calls, and correcting the first test
draft can add one. These are contingencies. A later issue at acceptance
can require another review. The remaining call allowance also pays for
extra lookups. The controller recalculates the route, available test
modules, remaining repair count and role balances before each normal call.
It prices each potential correction using the larger of the current
minimum and that role's measured mean charge. New tests, larger patches
and extra reads can raise the actual cost.

The recovery target is a planning estimate. The protected amount limits
optional retrieval without charging the ledger. If the full target is
out of reach, the controller protects whole affordable repair cycles
first. An early architect lookup may take priority over optional advice.
On new autonomous runs the controller protects up to two repair cycles
at the default settings. It also protects the first test correction when
affordable. It quotes the current request directly and accounts for any
observed mean charge above the later roles' minimums before offering
optional reads. The same measured costs constrain discretionary advice
and its replacement quote. An unknown prior charge remains in the ledger.
The hard floor still covers the actual request and downstream checks.
Only the owner can raise a run cap. A role ceiling and the call limit
remain fixed. A last review can still block, demand a fix or replan.

Before spending spare turns on repeated design or review lookups, new
autonomous runs can protect one developer lookup for a future correction.
The first design lookup keeps priority. When a production repair is already
under way, one affordable dependency read takes priority over a hypothetical
later repair. Before acceptance has its own observations, optional work
uses the measured reviewer mean as a proxy if it exceeds the base. Actual
dispatch still uses the real envelope, fixed role caps and delivery floor.
These estimates consume no calls or tokens.

When only one independent correction still fits the test path and repair
allowances, a coordinated run protects the tester and all fresh reviews
before offering a discretionary repeat. This protection also applies when
no spare test module remains for a chief transfer. For high-risk changes
the transfer estimate includes every mandatory opinion, including final
chief acceptance.

An evidence retry and a chief-guided return are independent alternatives
for an active correction. The direct read is available at most once per
attempt, even after the candidate changes. An early failed production
check can still qualify for that read when no chief return is permitted.
Each estimate includes the remaining delivery once.

For capped projects, a read-only `agentctl budget` can also compare up to
three recent completed runs in the same checkout. It checks private project
and run identities, authority and receipts. Eligible runs share the same
reasoning configuration, challenge setting, risk ceiling and source scope.
They must have complete token counters, no protocol errors, no outstanding
calls and at least one observation for each remaining role. One forecast
per eligible run sums the per-role mean cost rounded up for each remaining
call. The display uses the lower median of these forecasts. It can miss
model changes behind a provider default. Only aggregate values appear.
Other runs never supply model input, change admission or carry approvals.
This comparison is absent for a fresh checkout, a pending call, active
consultation, a budget increase or no matching history.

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
* New project runs proactively try smaller inputs on eligible low or medium
  risk work. Older v2 profiles use this option only near a limit.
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

For a failed autonomous attempt without a pending effect, the candidate
forecast is hypothetical. Raising its budget cannot restart it. Read
**Owner replan** for the separate fresh route, including discovery, planning,
retained tests, outstanding supplements and prior charges. With seven calls
left, a seven-role replan has no spare turn for a lookup or another repair.
Inspect the hold before using any recovery action.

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
