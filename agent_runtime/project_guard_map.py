"""Small first-test navigation hints for changed Python rejections.

Use the same immutable ASTs as the mutation sampler. Navigation can cover
branches that are unsafe to mutate. It does not award coverage or authorize
probes, and never evaluates a condition or discloses a literal error message.
"""
from __future__ import annotations

import ast

from .io import canonical


MAX_MAP_BYTES = 896


def _conditions(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and any(isinstance(s, ast.Raise) for s in node.body):
            yield node


def _field_keys(test, loop):
    """Only literal identifier-shaped keys of indexed reads or membership tests."""
    seen = set()
    for node in sorted((n for n in ast.walk(test) if isinstance(n, (ast.Call, ast.Subscript, ast.Compare))),
                       key=lambda n: (n.lineno, n.col_offset)):
        keys = ()
        if isinstance(node, ast.Subscript):
            keys = (node.slice,)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr == "get"):
            keys = node.args[:1]
        elif isinstance(node, ast.Compare) and isinstance(node.ops[0], (ast.In, ast.NotIn)):
            keys = (node.left,)
        for key in keys:
            candidates = (key,)
            if loop and isinstance(key, ast.Name) and key.id == loop.target.id:
                candidates = loop.iter.elts
            for part in candidates:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    name = part.value
                    if (len(name) <= 32 and name.isascii() and name.isidentifier()
                            and name not in seen):
                        seen.add(name)
                        yield name
                        if len(seen) == 8:
                            return


def _rows(tree):
    loops = {child: loop for loop in ast.walk(tree) if isinstance(loop, ast.For)
             and isinstance(loop.target, ast.Name) and isinstance(loop.iter, (ast.List, ast.Tuple))
             and len(loop.iter.elts) <= 32
             for child in loop.body if isinstance(child, ast.If)}
    for node in sorted(_conditions(tree), key=lambda n: n.lineno):
        test = node.test
        operands = len(test.values) if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or) else 1
        keys = tuple(_field_keys(test, loops.get(node)))
        if keys or operands > 1:
            yield (ast.dump(test), keys), [node.lineno, operands, *keys]


def add_paths(paths, path, before, after):
    """Index changed predicates, including sibling fields behind a single loop."""
    existing = {key for key, _ in _rows(before)}
    for key, row in _rows(after):
        if key in existing:
            continue
        proposal = {**paths, path: [*paths.get(path, []), row]}
        if len(canonical(proposal)) > MAX_MAP_BYTES:
            return
        paths[path] = proposal[path]
