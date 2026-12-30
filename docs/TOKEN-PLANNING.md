# Plan tokens for a local project

Run `agentctl run --dry-run 'Describe the change'` to see the route and
estimate its token cost before sending anything. The same forecast appears
before the confirmation prompt on a normal run. The forecast reads no
credentials, previous runs or file contents. The existing project preview
still checks the local checkout and any requested draft.

## Reading the two estimates

Both columns assume one successful pass at the displayed risk.

* **Base** uses the actual goal, role instructions and response schema for
  each role. It uses the same small requests as the controller's allowance
  for later roles. It omits future evidence and generally understates the
  cost of completing the route.
* **With context** fills each role's source allowance. The first planning
  turns use the smaller seed limits. Discovery starts without source text
  when the goal has no initial source paths. Tester and review turns also
  include the patch allowance, as does development when using a prior draft
  or repairing a changed candidate.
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

## When a run stops

Check `agentctl budget` on an active run with a token cap. **Remaining**
covers the model roles still ahead. **Planning total with context** adds
the existing charge once. Compare this total with the current run limit.

* A blocked reviewer's admission estimate covers that request. At medium
  risk the normal route still includes `architect_accept`. For example,
  if the charge plus the reviewer is 418,409 and the next role is estimated
  at 52,000, the planning total is 470,409 before any extra turns.
* A follow-up held to protect later roles already includes their base
  allowance. The forecast counts that allowance once.
* An unknown dispatch stays charged. The estimate assumes one separately
  authorized replacement, then the remaining roles. A recovered receipt
  could avoid that replacement.
* A warning beside a role compares its context estimate to its own
  remaining allowance. A larger run total cannot raise role or call limits.

If you choose to increase the cap, pass the **new total** to
`agentctl budget --tokens TOTAL` and check the confirmation prompt.
The estimate never authorizes spending or changes a limit. See
[local project costs and recovery](LOCAL-PROJECT.md#manage-the-cost-of-the-current-goal)
for the role settings and owner actions.
