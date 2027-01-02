"""Find possible earlier file visibility checks that mask a later rejection.

This is source navigation, not a proof of execution order or equivalence.
Match positive checks within a function or from a constructor to its own
methods. Only observation line numbers leave this module.
"""
from __future__ import annotations

import ast


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_PRESENCE = ("exists", "lexists", "is_file", "isfile", "is_dir", "isdir")
_MAX_ALIASES = 32
_MAX_TERMS = 16


def _terms(test, operators):
    if isinstance(test, ast.BoolOp) and isinstance(test.op, operators):
        for value in test.values:
            yield from _terms(value, operators)
    else:
        yield test


def _member(node, receiver):
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == receiver:
        return ("member", node.attr)


def _field(node, receiver):
    """Match literal keys across get/subscript spelling and local variable names."""
    if isinstance(node, ast.Subscript):
        key = node.slice
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "get" and node.args):
        key = node.args[0]
    else:
        return _member(node, receiver)
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return ("field", key.value)


def _fact(node, receiver, aliases):
    """A positive presence test or a record predicate. Ignore negative paths."""
    if isinstance(node, ast.Name):
        node = aliases.get(node.id)
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr in _PRESENCE):
        return node.lineno
    if not isinstance(node, ast.Compare) or len(node.ops) != 1:
        return None
    left, right = node.left, node.comparators[0]
    if isinstance(node.ops[0], ast.In):
        return _member(right, receiver)
    if not isinstance(node.ops[0], (ast.Eq, ast.Is)):
        return None
    if isinstance(left, ast.Constant):
        left, right = right, left
    if isinstance(left, ast.Name):
        left = aliases.get(left.id)
    field = _field(left, receiver)
    if field and isinstance(right, ast.Constant):
        return (field, type(right.value), right.value)


def _targets(node):
    """Names rebound by assignment, including nested and starred destructuring."""
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Starred):
        yield from _targets(node.value)
    elif isinstance(node, (ast.List, ast.Tuple)):
        for target in node.elts:
            yield from _targets(target)


def _assign(aliases, target, value=None):
    for name in _targets(target):
        aliases.pop(name, None)
    if (isinstance(target, ast.Name) and len(aliases) < _MAX_ALIASES
            and isinstance(value, (ast.Call, ast.Subscript, ast.Attribute, ast.Compare))):
        aliases[target.id] = value


def _events(body, receiver, aliases, context=()):
    """Track straight-line aliases and the positive branches enclosing a raise."""
    for node in body:
        if isinstance(node, (ast.Assign, ast.Delete)):
            for target in node.targets:
                _assign(aliases, target, getattr(node, "value", None))
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            _assign(aliases, node.target, node.value)
        elif isinstance(node, ast.AugAssign):
            _assign(aliases, node.target)
        elif isinstance(node, ast.If):
            tests = (_fact(t, receiver, aliases) for t in _terms(node.test, ast.And))
            conditions = (context + tuple(f for f in tests if f is not None))[-_MAX_TERMS:]
            if any(isinstance(s, ast.Raise) for s in node.body):
                yield node, conditions, aliases
            yield from _events(node.body, receiver, aliases.copy(), conditions)
            yield from _events(node.orelse, receiver, aliases.copy(), context)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
            if isinstance(node, (ast.For, ast.AsyncFor)):
                _assign(aliases, node.target)
            else:
                for item in node.items:
                    _assign(aliases, item.optional_vars)
            yield from _events(node.body, receiver, aliases.copy(), context)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            fn = node.value.func
            if isinstance(fn, ast.Attribute) and fn.attr == "add":
                member = _member(fn.value, receiver)
                if member:
                    yield member, context, aliases


def _inspect(fn, guards, earlier, result, *, method=False):
    args = fn.args.posonlyargs + fn.args.args
    receiver = args[0].arg if method and args else None
    observed = {}
    saved = []
    for node, facts, aliases in _events(fn.body, receiver, {}):
        if isinstance(node, tuple):
            saved.append((node, facts))
            continue
        line = next((fact for fact in facts if isinstance(fact, int)), None)
        if line:
            for fact in facts:
                if isinstance(fact, tuple):
                    observed.setdefault(fact, line)
        elif node in guards and (observed or earlier):
            # A different OR operand may already have a failing assertion.
            # Identify the last operand separately for its isolated mutation.
            test = node.test
            split = isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or)
            for operand in test.values if split else (test,):
                for term in _terms(operand, (ast.And, ast.Or)):
                    fact = _fact(term, receiver, aliases)
                    match = observed.get(fact) or earlier.get(fact)
                    if match:
                        result.setdefault(node, match)
                        if split and operand is test.values[-1]:
                            result[operand] = match
                        break
    # Some constructors record the forbidden identities for a later lookup.
    for member, facts in saved:
        for fact in facts:
            if fact in observed:
                observed.setdefault(member, observed[fact])
    return observed


def _owners(node):
    """Visit declaration blocks eligible for sampling, without walking expressions."""
    if isinstance(node, (ast.Module, ast.ClassDef)):
        yield node
    for child in node.body:
        if isinstance(child, (ast.ClassDef, ast.If, ast.For, *_FUNCTIONS)):
            yield from _owners(child)


def visibility_lines(raw, tree, rows):
    """Map new mutable guard nodes to possible masking observations."""
    if not any(name.encode() in raw for name in _PRESENCE):
        return {}
    guards = {guard for _, _, guard in rows}
    result = {}
    for owner in _owners(tree):
        method = isinstance(owner, ast.ClassDef)
        functions = [node for node in owner.body if isinstance(node, _FUNCTIONS)]
        constructors = [fn for fn in functions if method and fn.name == "__init__"]
        earlier = _inspect(constructors[0], guards, {}, result, method=True) if len(constructors) == 1 else {}
        for fn in functions:
            if not method or fn.name != "__init__":
                _inspect(fn, guards, earlier, result, method=method)
    return result
