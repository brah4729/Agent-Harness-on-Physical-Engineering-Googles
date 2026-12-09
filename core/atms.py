"""Lightweight ATMS-style provenance for blackboard parameters.

Doyle (1979) and de Kleer (1986) modeled beliefs with explicit justifications.
Full multi-world ATMS branching is far too heavy for this harness, so each
parameter keeps only three provenance fields (``source_file``, ``revision``,
``depends_on``) and this module answers one deterministic question: when a
premise is replaced, which downstream entries become stale?

Rule of thumb: a revision bump or a newer email invalidates every parameter
that transitively depends on the changed key. Mark them ``STALE``; do not
delete them, because the agent must see that a value was superseded.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def stale_dependents(
    params: Mapping[str, Any], changed: str
) -> list[str]:
    """Return every key that transitively depends on ``changed``.

    Args:
        params: Mapping of parameter key to an object with ``depends_on``.
        changed: Key whose premise was replaced.

    Returns:
        Sorted list of downstream keys (never includes ``changed`` itself).
    """
    stale: set[str] = set()
    frontier = [changed]
    while frontier:
        current = frontier.pop()
        for key, param in params.items():
            deps: Iterable[str] = getattr(param, "depends_on", ()) or ()
            if current in deps and key not in stale and key != changed:
                stale.add(key)
                frontier.append(key)
    return sorted(stale)


def mark_stale(params: Mapping[str, Any], changed: str) -> list[str]:
    """Mark every transitive dependent of ``changed`` as stale in place.

    Args:
        params: Mapping of parameter key to an object with ``stale`` and
            ``depends_on`` attributes (a Pydantic model is fine).
        changed: Key whose premise was replaced.

    Returns:
        The keys that were newly marked stale.
    """
    marked = []
    for key in stale_dependents(params, changed):
        param = params[key]
        if not getattr(param, "stale", False):
            param.stale = True
            marked.append(key)
    return marked
