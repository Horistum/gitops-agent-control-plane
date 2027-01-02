"""Verify the pinned CLI probes with real ledger validation and isolated faulty peers."""
import test_history_trial_visibility as peer


# The peer uses the real ledger projection, including mixed settled and unsent calls.
CLI = peer.CLI.replace("report = usage_report(store)", "report = inspect(store)") + '''
from control_plane_core import fingerprint


def inspect(store):
    state = store.state
    for key, entry in state["receipts"].items():
        if "request" in entry and fingerprint(entry["request"]) != key:
            raise Closed("metadata")
    return usage_report(store, history=True)
'''


class LedgerChecks(peer.CliPeer):
    def test_legacy_unsent_and_invalid_ledger_are_distinguished(self):
        name = "test_budgeted_unsent"
        self.assertIn(name, self.driver.witnesses)
        self.check(name, CLI, 0)
        self.check(name, CLI.replace('history=True', 'history=False'), 1)
        self.check(name, CLI.replace('state = store.state', 'state = store.state; state["policy"].pop("limits")'), 1)
        mixed = CLI.replace('return usage_report(store, history=True)', '''
    report = usage_report(store, history=True)
    if report["not_dispatched"]:
        report["recorded_calls"] = 0
    return report''')
        self.check(name, mixed, 1)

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
            # JSON false equals integer zero under Python dictionary equality.
            loose = CLI.replace('fingerprint(entry["request"]) != key',
                                f'(entry["request"] != store.read_receipt(key)["request"] '
                                f'if entry["kind"] == "{kind}" else fingerprint(entry["request"]) != key)')
            self.check(name, loose, 1)
