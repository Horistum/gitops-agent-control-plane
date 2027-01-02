"""Verify the pinned CLI probes with real ledger validation and isolated faulty peers."""
import test_history_trial_visibility as peer


# The peer sees only synthetic one-intent snapshots in the budgeted case.
# Check the original ledger before projecting unsent counts. No inferred phase.
CLI = peer.CLI.replace("report = usage_report(store)", "report = inspect(store)") + '''
from .token_budget import TokenBudget


def inspect(store):
    state = store.state
    for key, entry in state["receipts"].items():
        if "request" in entry and entry["request"] != store.read_receipt(key)["request"]:
            raise Closed("metadata")
    if "limits" in state["policy"]:
        intent = state.get("pending") or state["abandoned_effects"][0]
        if "request" not in intent:
            TokenBudget.for_run(store.root, state).check_run(state)
            assert intent["dispatch_state"] == "not_started" and state["model_calls"] == 1
            return dict(reserved_calls=1, recorded_calls=0, unknown_outcomes=0, not_dispatched=1,
                        token_observations=dict(input_tokens=0, output_tokens=0))
    return usage_report(store)
'''


class LedgerChecks(peer.CliPeer):
    def test_legacy_unsent_and_invalid_ledger_are_distinguished(self):
        name = "test_budgeted_unsent"
        self.assertIn(name, self.driver.witnesses)
        self.check(name, CLI, 0)
        self.check(name, CLI.replace('if "request" not in intent:', 'if False:'), 1)
        for bypass in ("pass", "TokenBudget.for_run(store.root, state).report()"):
            self.check(name, CLI.replace('TokenBudget.for_run(store.root, state).check_run(state)', bypass), 1)

    def test_consumed_metadata_checks_both_kinds_and_checks_identity_after_shape(self):
        name = "test_consumed_requests"
        self.assertIn(name, self.driver.witnesses)
        self.check(name, CLI, 0)
        for kind in ("model", "verify"):
            # Keep rejecting null and malformed requests. Accept a different
            # well-shaped one only for the selected kind of consumed receipt.
            condition = f'entry["kind"] == "{kind}" and isinstance(entry["request"], dict)'
            broken = CLI.replace('raise Closed("metadata")', f'if not ({condition}): raise Closed("metadata")')
            self.check(name, broken, 1)
