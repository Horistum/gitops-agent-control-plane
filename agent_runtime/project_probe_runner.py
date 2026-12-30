"""Source appended to independent unittest modules and run only by the verifier.

Count calls on the provided case separately for each input. A context-manager
assertion counts when entered, not when constructed. Missing checks are errors
so they cannot supply a negative control on the original revision.
"""

PREAMBLE = '''import unittest as _agentctl_unittest
from contextlib import contextmanager as _agentctl_context


class AgentctlNegativeControls(_agentctl_unittest.TestCase):
    def _run_probe(self, check, variant):
        observed = False

        @_agentctl_context
        def entered(manager):
            nonlocal observed
            with manager as value:
                observed = True
                yield value

        class Case:
            def __getattr__(proxy, name):
                method = getattr(self, name)
                if not name.startswith("assert") or not callable(method):
                    return method

                def assertion(*args, **kwargs):
                    nonlocal observed
                    try:
                        result = method(*args, **kwargs)
                    except self.failureException:
                        observed = True
                        raise
                    if hasattr(result, "__enter__"):
                        return entered(result)
                    observed = True
                    return result
                return assertion

        try:
            check(Case(), variant)
        except self.failureException as exc:
            if observed:
                raise
            raise RuntimeError("Failure before case.assert* for probe variant " + variant) from exc
        if not observed:
            raise RuntimeError("Missing case.assert* for probe variant " + variant)
'''
