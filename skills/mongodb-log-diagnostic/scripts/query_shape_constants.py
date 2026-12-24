#!/usr/bin/env python3
"""Mark query-shape placeholders whose literal never changes inside a slow-operation group (parser 1.13).

``query_shape`` replaces every literal with ``?``. For each slow-operation group (namespace, plan summary,
query hash) the extractor now also tracks, per placeholder position, a short keyed digest of the literal
that was there. When a group has at least two occurrences and a position held the same value in every
one of them, the group's ``sample_query_shape`` shows ``"?(S)"`` instead of ``"?"`` at that position:

    {"find": "?(S)", "filter": {"status": "?(S)", "customerId": "?"}}

means every logged occurrence queried the same collection and the same ``status`` value (the value itself
is never written), while ``customerId`` varied. ``?(S)`` is a hint for index and caching decisions (a
constant predicate is a partial-index or query-rewrite candidate), not a value.

How it stays cheap: a position can only be constant when the group's *first* record has it, so the first record
sets the candidates and every later record is only compared at the candidates still left. A position that changed
once is dropped and never looked at again; a group without candidates costs nothing.

Privacy: only 64-bit keyed hashes (CPython's per-process randomised string hash) are held in memory while the
log is read; no literal and no hash is written to the extraction.
Memory: at most ``MAX_PATHS`` integers per group, shrinking to the constant positions; groups are already
bounded by ``StreamingSummary.MAX_GROUPS``.
"""

from __future__ import annotations

import hashlib
from typing import Any

SAME = "?(S)"
MAX_PATHS = 256  # positions looked at per record, in document order
MIN_OCCURRENCES = 2
MAX_DEPTH = 8
MAX_ITEMS = 10
_MISSING = object()

_hash = hash


def use_keyed_hash(key: bytes) -> None:
    """Hash with ``key`` instead of the interpreter's per-process seed, for worker processes that are not forked."""
    global _hash

    def keyed(text: str) -> int:
        return int.from_bytes(hashlib.blake2b(text.encode("utf-8", "surrogatepass"), digest_size=8, key=key).digest(), "big")
    _hash = keyed


# Candidates are a tree with the layout of the command: {key or list index: 64-bit hash | subtree}.


class ShapeWithLiterals(dict):
    """A query shape (plain dict for every consumer) that remembers its command until it is folded into a group."""

    __slots__ = ("source",)


def _digest(value: Any) -> int:
    """Hash of one literal; equal exactly when type and value are equal (up to 64-bit collisions)."""
    if value.__class__ is str:
        return _hash(value)
    return ~_hash(f"{value.__class__.__name__}:{value!r}")


def candidates(value: Any, option_keys, sensitive_keys, depth: int = 0, left: list | None = None) -> dict:
    """Tree of the first ``MAX_PATHS`` positions ``query_shape(value, keep_options=True)`` turns into ``?``.

    Mirrors ``query_shape``: sensitive keys are skipped, top-level option keys keep their real value (no
    placeholder), lists keep their first 10 items, recursion stops below depth 8.
    """
    if left is None:
        left = [MAX_PATHS]
    tree: dict = {}
    if depth >= MAX_DEPTH:
        return tree
    for key, item in value.items() if value.__class__ is dict else enumerate(value[:MAX_ITEMS]):
        if left[0] <= 0:
            break
        if key in sensitive_keys or (depth == 0 and key in option_keys):
            continue
        if item.__class__ is dict or item.__class__ is list:
            subtree = candidates(item, option_keys, sensitive_keys, depth + 1, left)
            if subtree:
                tree[key] = subtree
        else:
            left[0] -= 1
            tree[key] = _digest(item)
    return tree


def _positions(value: Any, sensitive_keys, depth: int, option_keys=()) -> int:
    """Number of placeholder positions of a command (lists count their first 10 items)."""
    if depth >= MAX_DEPTH:
        return 0
    total = 0
    if value.__class__ is dict:
        for key, item in value.items():
            if key in sensitive_keys or key in option_keys:
                continue
            total += _positions(item, sensitive_keys, depth + 1) if item.__class__ is dict or item.__class__ is list else 1
    else:
        for item in value[:MAX_ITEMS]:
            total += _positions(item, sensitive_keys, depth + 1) if item.__class__ is dict or item.__class__ is list else 1
    return total


def _keep_equal(tree: dict, value: Any) -> dict:
    """Drop from ``tree`` every candidate whose literal in ``value`` is missing or different."""
    changed = []
    if value.__class__ is dict:
        get = value.get
        for key, want in tree.items():
            item = get(key, _MISSING)
            kind = item.__class__
            if want.__class__ is int:
                if kind is str:
                    if _hash(item) != want: changed.append(key)
                elif kind is dict or kind is list or item is _MISSING or _digest(item) != want: changed.append(key)
            elif (kind is not dict and kind is not list) or not _keep_equal(want, item): changed.append(key)
    else:
        size = len(value)
        for key, want in tree.items():
            item = value[key] if key.__class__ is int and key < size else _MISSING
            kind = item.__class__
            if want.__class__ is int:
                if kind is dict or kind is list or item is _MISSING or _digest(item) != want: changed.append(key)
            elif (kind is not dict and kind is not list) or not _keep_equal(want, item): changed.append(key)
    for key in changed:
        del tree[key]
    return tree


def _common(tree: dict, other: dict) -> dict:
    """Candidates present in both trees with the same hash."""
    result = {}
    for key, want in tree.items():
        have = other.get(key)
        if want.__class__ is int:
            if have.__class__ is int and have == want: result[key] = want
        elif have.__class__ is dict:
            subtree = _common(want, have)
            if subtree: result[key] = subtree
    return result


def track_literals(state: dict, source: Any, option_keys, sensitive_keys, maybe_wide: bool = True) -> None:
    """Fold one occurrence of a slow-operation group (``state``) into its candidates.

    ``source`` is the command document, or None when the record has none (then no position can be claimed
    constant). ``maybe_wide=False`` promises that it has at most ``MAX_PATHS`` positions."""
    tracking = state.get("literal_tracking")
    if tracking is None:
        state["literal_tracking"] = [1, None if source is None else candidates(source, option_keys, sensitive_keys)]
        return
    tree = tracking[1]
    if not tree:
        return
    tracking[0] += 1
    if source is None:
        tracking[1] = None
    elif _keep_equal(tree, source) and maybe_wide and _positions(source, sensitive_keys, 0, option_keys) > MAX_PATHS:
        tracking[1] = _common(tree, candidates(source, option_keys, sensitive_keys))  # positions past the limit do not count


def merge_literals(state: dict, later: list) -> None:
    """Fold the tracking of later occurrences of the same group (another part of the log) into ``state``."""
    tracking = state.get("literal_tracking")
    if tracking is None:
        state["literal_tracking"] = later
        return
    tracking[0] += later[0]
    tracking[1] = _common(tracking[1], later[1]) if tracking[1] and later[1] else None


def with_literals(shape: Any, source: Any, option_keys, sensitive_keys) -> Any:
    """``shape`` as a :class:`ShapeWithLiterals` for :func:`track_group_literals`."""
    if not isinstance(shape, dict) or not isinstance(source, dict):
        return shape
    tracked = ShapeWithLiterals(shape)
    tracked.source = (source, option_keys, sensitive_keys)
    return tracked


def track_group_literals(state: dict, shape: Any) -> None:
    """:func:`track_literals` for a shape made by :func:`with_literals`; other shapes count as untracked."""
    source = getattr(shape, "source", None)
    if source is None:
        track_literals(state, None, (), ())
        return
    shape.source = None
    track_literals(state, *source)


def mark_same(shape: Any, tree: Any) -> Any:
    """Copy of ``shape`` with ``"?"`` replaced by ``"?(S)"`` at the positions left in ``tree``."""
    if isinstance(shape, dict):
        get = tree.get if tree.__class__ is dict else {}.get
        return {key: mark_same(value, get(key)) for key, value in shape.items()}
    if isinstance(shape, list):
        get = tree.get if tree.__class__ is dict else {}.get
        return [mark_same(value, get(index)) for index, value in enumerate(shape)]
    return SAME if shape == "?" and tree.__class__ is int else shape


def mark_group_literals(states) -> int:
    """Replace each group's ``sample_query_shape`` by its marked copy; returns the number of marked groups."""
    marked = 0
    for state in states:
        shape = state.get("sample_query_shape")
        occurrences, tree = state.pop("literal_tracking", None) or (0, None)
        if occurrences < MIN_OCCURRENCES: tree = None
        if isinstance(shape, dict):
            # Always a plain dict copy: the hashes never outlive the run or reach the output.
            state["sample_query_shape"] = mark_same(shape, tree)
            marked += bool(tree)
    return marked
