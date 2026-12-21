# Operational inputs

These files are templates for the real `agent-control` runtime, not fixture
selectors. Copy both outside the product checkout and fill in the actual product
path, trusted command provider, model credential reference, pinned prepared image
and GitHub identity/checks. `policy.example.json` is the primary provider-neutral
profile; `policy.codex.example.json` retains the optional authenticated Codex profile.
Optional concrete API adapters are installed as `agent-reasoning-openai` and
`agent-reasoning-anthropic`; use `policy.openai.example.json` or
`policy.anthropic.example.json` and configure an available model and explicit
API key reference. These are owner-selected API billing paths, never a fallback
from Codex or from each other.
The primary generic template still requires your own trusted adapter and its
non-billing `check_argv` handshake. Implement the [documented command protocol](../../docs/MIDDLEWARE.md).
The illustrative product has `app.py`, `tests/test_base.py` and a protected
`tools/test.py` runner that writes `results/*.xml`. Adapt commands and criteria
to your product; the controller does not invent a test harness from this template.

The goal asks for one new observable behavior. Its `auto_merge_ceiling=none`
requires explicit approval of the resulting candidate. The policy allows only
`app.py` and `README.md` source edits and new independent test files. Existing
tests cannot be overwritten by the tester; tools and GitHub workflow authority
cannot be changed by either role.

Use `agent-control doctor --policy POLICY --goal GOAL` before `start`. Full setup,
local-only operation, recovery and exact approval are in
[the operations guide](../../docs/OPERATIONS.md). Schemas can be printed with
`agent-control schema policy`, `schema goal` or a role such as `schema developer`.

For a credential-free development check, `scripts/check_podman_runtime.py`
creates a disposable real Git product and runs the full lifecycle in actual
containers. Its reasoning peer is explicitly test infrastructure; that check
does not claim to exercise a live model.

## Choosing path patterns

The templates select `"path_syntax": "segments-v2"`. Paths are relative to the
repository root and case-sensitive. `*`, `?` and character classes match within
one segment. A standalone `**` matches zero or more complete segments.

| Pattern | Matches in segments-v2 |
| --- | --- |
| `src/*.py` | `src/main.py` only at that depth |
| `src/**/*.py` | `src/main.py` and `src/lib/main.py` at any depth |
| `tools/**` | `tools` and its entire subtree |

Omitting `path_syntax` keeps `legacy-v1`, where `*` can cross directories.
Before switching, run `agent-control doctor --policy POLICY --goal GOAL`.
Its `path_policy` section compares the four pattern lists against tracked files
on the local base branch and shows up to 20 differing paths. Review future
additions separately. In particular, changing `tools/*` to `tools/**` keeps
nested tools protected. Review critical paths for the same change.

In both modes, `protected_paths` vetoes edits and `test_paths` reserves files
for the tester. `critical_paths` requests owner review without granting access.
The controller rejects writes to `.github`, `.agent-control` and `AGENTS.md`
at any depth, regardless of pattern matches.
