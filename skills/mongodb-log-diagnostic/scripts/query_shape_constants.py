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

Privacy: only 8-byte BLAKE2b digests (keyed per process with a random salt) are held in memory while the
log is read; no literal and no digest is written to the extraction.
Memory: at most ``MAX_PATHS`` positions per group; groups are already bounded by
``StreamingSummary.MAX_GROUPS``.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any

SAME = "?(S)"
MAX_PATHS = 256
MIN_OCCURRENCES = 2
_KEY = os.urandom(16)  # digests are only comparable inside one extraction run


class ShapeWithLiterals(dict):
    """A query shape (plain dict for every consumer) carrying the digests of its redacted literals."""

    __slots__ = ("literals",)


def _digest(value: Any) -> bytes:
    try:
        raw = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = repr(value)
    return hashlib.blake2b(f"{type(value).__name__}:{raw}".encode("utf-8", "replace"),
                           digest_size=8, key=_KEY).digest()


def literal_digests(value: Any, option_keys, sensitive_keys, depth: int = 0, path: tuple = (),
                    out: dict | None = None) -> dict:
    """``{path: digest}`` of every position ``query_shape(value, keep_options=True)`` turns into ``?``.

    Mirrors ``query_shape``: sensitive keys are skipped, top-level option keys keep their real value (no
    placeholder), lists keep their first 10 items, recursion stops below depth 8.
    """
    if out is None:
        out = {}
    if depth > 8 or len(out) >= MAX_PATHS:
        return out
    if isinstance(value, dict):
        for key, item in value.items():
            key = str(key)
            if key in sensitive_keys or (depth == 0 and key in option_keys):
                continue
            literal_digests(item, option_keys, sensitive_keys, depth + 1, path + (key,), out)
    elif isinstance(value, list):
        for index, item in enumerate(value[:10]):
            literal_digests(item, option_keys, sensitive_keys, depth + 1, path + (index,), out)
    else:
        out[path] = _digest(value)
    return out


def with_literals(shape: Any, source: Any, option_keys, sensitive_keys) -> Any:
    """``shape`` as a :class:`ShapeWithLiterals` that remembers the digests of ``source``'s literals."""
    if not isinstance(shape, dict) or not isinstance(source, dict):
        return shape
    tracked = ShapeWithLiterals(shape)
    try:
        tracked.literals = literal_digests(source, option_keys, sensitive_keys)
    except RecursionError:
        tracked.literals = None
    return tracked


def track_group_literals(state: dict, shape: Any) -> None:
    """Fold one occurrence of a slow-operation group (``state``) into its per-position digests."""
    tracking = state.get("literal_tracking")
    if tracking is None:
        tracking = state["literal_tracking"] = {"occurrences": 0, "untracked": 0, "paths": {}}
    tracking["occurrences"] += 1
    literals = getattr(shape, "literals", None)
    if literals is None:
        tracking["untracked"] += 1  # no command / legacy line: no position can be claimed constant
        return
    paths = tracking["paths"]
    for path, digest in literals.items():
        entry = paths.get(path)
        if entry is None:
            if len(paths) < MAX_PATHS:
                paths[path] = [digest, 1]
        else:
            if entry[0] is not None and entry[0] != digest:
                entry[0] = None  # varied
            entry[1] += 1


def constant_paths(state: dict) -> set:
    """Positions that held the same literal in every occurrence of the group (>= 2 occurrences)."""
    tracking = state.get("literal_tracking") or {}
    n = tracking.get("occurrences", 0)
    if n < MIN_OCCURRENCES or tracking.get("untracked"):
        return set()
    return {path for path, (digest, seen) in tracking.get("paths", {}).items() if digest is not None and seen == n}


def mark_same(shape: Any, paths: set, path: tuple = ()) -> Any:
    """Copy of ``shape`` with ``"?"`` replaced by ``"?(S)"`` at ``paths``."""
    if isinstance(shape, dict):
        return {key: mark_same(value, paths, path + (key,)) for key, value in shape.items()}
    if isinstance(shape, list):
        return [mark_same(value, paths, path + (index,)) for index, value in enumerate(shape)]
    return SAME if shape == "?" and path in paths else shape


def mark_group_literals(states) -> int:
    """Replace each group's ``sample_query_shape`` by its marked copy; returns the number of marked groups."""
    marked = 0
    for state in states:
        shape = state.get("sample_query_shape")
        paths = constant_paths(state) if isinstance(shape, dict) else set()
        if isinstance(shape, dict):
            # Always a plain dict copy: the digests never outlive the run or reach the output.
            state["sample_query_shape"] = mark_same(shape, paths)
            marked += bool(paths)
        state.pop("literal_tracking", None)
    return marked
