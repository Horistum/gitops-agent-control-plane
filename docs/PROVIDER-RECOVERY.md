# Recover a direct Codex project call

Start in the product checkout with `agentctl status`. It reads the local run.
Find the pending model call and the **Dispatch** row before deciding what to do.

| What the controller knows | Next step |
| --- | --- |
| Not dispatched | Restore the missing dependency and run `agentctl resume --one` after the displayed recovery deadline. This reuses the call reservation. If the technical retries have run out, review `agentctl retry` and confirm `continue` first. |
| Receipt present | Use `agentctl retry` to review `reconcile-effect`. The controller checks that the original receipt matches the pending request and execution state. An invalid receipt requires investigation. |
| Outcome unknown | A dispatch may already have incurred a charge. Check `agentctl usage` and, for a run with a token limit, `agentctl budget`. Keep the pending call while investigating. |

## What HTTP 429 tells you

A `turn.failed` event carrying HTTP 429 is evidence of a limit. The status
alone cannot identify the exhausted resource, tell you whether model work
started or determine the cost. The next local retry time uses exponential
backoff and recognized provider hints, rounded up to seconds and capped at
one hour. These include integer `Retry-After` seconds, explicit millisecond
fields and simple relative hints such as `try again in 1.5 minutes`. Raw
provider messages, headers and account identifiers stay out of these
diagnostics.

`agentctl status --limits` adds a current account observation. It can show
ordinary usage allowed even after repeated HTTP 429 responses. A window
percentage, a reset time or an elapsed cooldown cannot establish that the
specific model request will succeed. The local token estimate covers
admission to this run. Provider usage and billing can differ.

## Review a replacement

1. Use `agentctl retry` for an offline review. For a direct Codex call with
   a local token ledger, the preview checks the estimated replacement against
   the run and role balances **with the previous reservation still charged**.
   The estimate uses the original request. A new request may omit optional
   context or use a smaller response schema. A token shortfall warns in
   offline review and stops `--wait` before an account check. Resume checks
   the actual request. Raising the run limit requires a separate decision
   and leaves role caps unchanged. Too few calls for the remaining roles
   stops both reviews.
2. To wait for the local cooldown and check the account online, choose
   `agentctl retry --wait`. This may contact the provider through the saved
   Codex home using [the same checks as agentctl limits](LOCAL-PROJECT.md#check-a-codex-limit).
   There is no model turn. An explicit denial or a recognized limit reached
   stops the prompt unless an exhausted window resets within five minutes
   and a second observation reports ordinary usage allowed with no restriction.
   There is at most one recheck. The combined sleeps are capped at one hour
   plus one second for rounding. A login requirement stops the review. An
   unavailable initial observation leaves availability unknown. Check
   `/status` with the same account before deciding.
3. Inspect the effect ID and the cost warning. Press Enter to leave the
   run unchanged. Only typing `retry-effect` retires the displayed pending
   request and permits a replacement. An active supervisor can immediately
   send that replacement. Check `agentctl status` before giving consent.
4. In foreground mode run `agentctl resume --one` when ready. With an active
   supervisor inspect the new status without starting another driver.
   A replacement consumes a new call reservation. A second unknown result
   retains both charges. Recheck the account and budget before considering
   any further attempt.

The wait holds no writer lock. Ctrl+C during a wait leaves this command's
decision unrecorded. A changed decision or a receipt arriving during the
check stops the replacement review. Use the original controller for a
pending run that reports `RUNTIME_CHANGED`.
