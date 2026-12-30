"""Plan shared measurements after independent audits have closed.

A lexical match is a scheduling hint. It cannot certify a defect, transfer a
test result between unrelated requirements or authorize a change. Retain the
input catalog and show the whole group to the author of the shared probe.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re


_FIELDS = ("source", "anchor", "title", "failure", "reproduction", "behavior", "compatibility")
# These are function words in the English audit protocol. Repeated filler
# should never increase the weight of evidence for a shared reproduction.
_STOP = frozenset("""
    all also and another any are because both but can does each even for from
    has have how into its may must not one only other same should some than
    that the their then there these they this those two was were when where
    which who with without would your
""".split())
_WORD = re.compile(r"\w+")
# Preserve opaque literals and ordered logical qualifiers. Losing just one of
# these to tokenization can reverse a proposed acceptance condition.
_GUARD = re.compile(
    r'''`[^`\n]*`|"[^"\n]*"|(?<!\w)'[^'\n]*'|'''
    r"[+-]?\d+(?:\.\d+)?%?|[!<>=]=?|"
    r"\b\w+_\w+\b|\b(?:true|false|null|none)\b|"
    r"\b(?:not|no|never|neither|cannot|without|\w+n['’]t)\b(?:\s+\w+)?",
    re.IGNORECASE,
)


def _terms(text):
    return frozenset(word for word in _WORD.findall(text.casefold())
                     if len(word) > 2 and word not in _STOP and not word.isdecimal())


@dataclass(frozen=True)
class _Finding:
    location: tuple[str, str]
    evidence: tuple[str, str]
    contract: tuple[str, str]
    guards: tuple[tuple[str, ...], ...]
    symptoms: frozenset[str]
    reproduction: frozenset[str]
    behavior: frozenset[str]
    expectations: frozenset[str]


def _finding(record):
    if not isinstance(record, Mapping) or any(
        not isinstance(record.get(k), str) or not record[k].strip() for k in _FIELDS
    ):
        raise ValueError("A finding needs a source, anchor, title, failure, reproduction, behavior and compatibility")
    # Keep case and internal whitespace in filenames, quoted code and literals.
    contract = record["behavior"].strip(), record["compatibility"].strip()
    return _Finding(
        location=(record["source"], record["anchor"].strip()),
        evidence=(record["failure"].strip(), record["reproduction"].strip()),
        contract=contract,
        guards=tuple(tuple(_GUARD.findall(field)) for field in contract),
        symptoms=_terms(record["failure"]),
        reproduction=_terms(record["reproduction"]),
        behavior=_terms(contract[0]),
        expectations=_terms(" ".join(contract)),
    )


def _compare(a, b):
    """Use separate evidence gates so a long shared preamble cannot win alone."""
    scores = {}

    def decision(equivalent, reason):
        return dict(equivalent=equivalent, reason=reason, scores=scores)

    if a.location != b.location:
        return decision(False, "different_location")
    if a.evidence == b.evidence:
        # Identical observations can be the basis for distinct proposed goals.
        if a.contract != b.contract:
            return decision(False, "different_expectation")
        return decision(True, "same_evidence_and_contract")
    # A minimal pair ("accept" vs "reject", swapped actors, etc.) is
    # particularly dangerous for bag-of-words similarity. Keep both when
    # either evidence or contract changed by at most one word substitution.
    if a.guards != b.guards or any(
        x != y and len(_terms(x) ^ _terms(y)) <= 2
        for x, y in zip(a.contract + a.evidence, b.contract + b.evidence)
    ):
        return decision(False, "different_constraint")

    # Dice overlap in integer percentages. Require at least half the
    # reproduction vocabulary in common. Independent auditors often phrase
    # symptoms and desired behavior differently, so use lower thresholds there.
    for field, minimum, threshold in (("reproduction", 4, 50), ("symptoms", 3, 25), ("expectations", 3, 20)):
        left, right = getattr(a, field), getattr(b, field)
        shared = len(left & right)
        scores[field] = 200 * shared // max(1, len(left) + len(right))
        if shared < minimum or scores[field] < threshold:
            return decision(False, "insufficient_" + field)
    if a.contract != b.contract and len(a.behavior & b.behavior) < 2:
        return decision(False, "insufficient_behavior")
    return decision(True, "shared_measurement_candidate")


def explain_pair(left: Mapping, right: Mapping) -> dict:
    """Return the same scheduling decision as grouping, without private text."""
    return _compare(_finding(left), _finding(right))


def group_findings(claims: Mapping[str, Mapping]) -> dict[str, list[str]]:
    """Partition a bounded audit catalog by stable ID, including all singletons.

    A new member must match every existing group member. Similarity is not
    transitive. Sorted first-fit resolves ties independently of completion
    order, and the first member is the representative.
    """
    if not isinstance(claims, Mapping) or any(not isinstance(k, str) or not k.strip() for k in claims):
        raise ValueError("Expected a mapping with nonempty finding IDs")
    entries = {key: _finding(claims[key]) for key in sorted(claims)}
    groups = {}
    locations = {}
    for key, entry in entries.items():
        candidates = locations.setdefault(entry.location, [])
        for group in candidates:
            if all(_compare(entry, entries[member])["equivalent"] for member in group):
                group.append(key)
                break
        else:
            groups[key] = [key]
            candidates.append(groups[key])
    return groups
