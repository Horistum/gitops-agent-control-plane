"""Isolated source launcher for the same pilot shipped with agent-control."""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Keep imports from the original checkout demonstration working.
from agent_pilot.cli import (
    EXAMPLE, PRODUCT_FILES, PRODUCTION, REPLICAS, ROOT, atomic_json, build_product,
    cli_case, configuration, main, prepare, preview, replay, require, run_controller,
    verify_block, verify_merge,
)

if __name__ == "__main__":
    raise SystemExit(main())
