"""Extend focused unittest selections from the exact base tree, without imports."""
from __future__ import annotations

import ast
from io import BytesIO
from pathlib import PurePosixPath

from .io import Closed
from .paths import edit_scope, may_write
from .unittest_runner import DEFAULT_PATTERN, discoverable_files

SCAN_BYTES = 16_000_000


def _modules(tree, policy):
    """Mirror the runner's import roots (checkout and optional src directory)."""
    scope = edit_scope(policy, tester=False)
    for name in tree:
        if not name.endswith(".py") or not may_write(name, **scope):
            continue
        parts = PurePosixPath(name).with_suffix("").parts
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts and all(part.isidentifier() for part in parts):
            yield ".".join(parts)
            if parts[0] == "src" and len(parts) > 1:
                yield ".".join(parts[1:])


def _imports(data):
    # Parse only static imports. Never execute a product test during setup or
    # honour an arbitrary coding cookie from a file in the product.
    try:
        parsed = ast.parse(data.decode("utf-8-sig"))
    except (ValueError, SyntaxError, RecursionError):
        return
    for node in ast.walk(parsed):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level:
            yield node.module
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


def _read_tests(checkout, blobs):
    """Scan immutable blobs in one bounded Git process, ignoring checkout races."""
    data = b"".join(blob.encode() + b"\n" for blob in blobs)
    try:
        batch = checkout.command("cat-file", "--batch", data=data, limit=SCAN_BYTES)
    except Closed as exc:
        if exc.code != "PROCESS_OUTPUT_LIMIT":
            raise
        raise Closed("Related tests exceed scan size. Narrow --tests or use --no-related-tests.") from exc
    stream = BytesIO(batch.stdout)
    for blob in blobs:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [blob.encode(), b"blob"] or not header[2].isdigit():
            raise Closed("Cannot read the tracked test modules for this revision.")
        data = stream.read(int(header[2]))
        if stream.read(1) != b"\n":
            raise Closed("Incomplete test module in Git output.")
        yield blob, data


def related_tests(checkout, tree, policy, directory, selected):
    """Choose conventional names and direct imports only. Freeze exact paths."""
    modules = set(_modules(tree, policy))
    if not modules:
        return []
    root = PurePosixPath(directory)
    conventional = set()
    for module in modules:
        *parents, leaf = module.split(".")
        filename = f"test_{leaf}.py"
        conventional.update((root / filename, root.joinpath(*parents, filename)))
    extra = []
    by_blob = {}
    for path in discoverable_files(directory, tree):
        if str(path) in selected or not path.match(DEFAULT_PATTERN):
            continue
        if path in conventional:
            extra.append(str(path))
        else:
            by_blob.setdefault(tree[str(path)][1], []).append(str(path))
    if by_blob:
        for blob, data in _read_tests(checkout, by_blob):
            if not modules.isdisjoint(_imports(data)):
                extra.extend(by_blob[blob])
    return sorted(extra)
