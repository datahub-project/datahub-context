# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Possible duplicates: two pages of one kind whose `covers` name the same tables (OVL001).

Two guides about one table are common and fine. Two guides about the same set of several tables are more often
one piece of guidance written twice (two teams' copies, a file imported from two repos), which can drift apart
and contradict each other. ctx compares only the tables pages cover, never their text: it points at pairs to read,
it does not judge them.
"""

from __future__ import annotations

import collections
import itertools
from collections.abc import Sequence
from dataclasses import dataclass

from datahub_context.pages import Page, id_key

# The kinds whose pages carry guidance about tables in `covers`. Evals cover tables too, and many evals per table
# is the point; a table page is its table.
KINDS = ("guide", "decision", "runbook", "routing")
MIN_SHARED = 2  # tables in common: one shared table says little
MIN_JACCARD = 0.8  # tables in common over tables either covers
# A page that names the other here has said how the two relate.
LINKS = ("related", "depends_on", "decided_in", "superseded_by", "supersedes")


@dataclass(frozen=True)
class Overlap:
    """`path` covers the same tables as `other` (both pages of `kind`): `shared` of `union` tables."""

    path: str
    other: str
    kind: str
    shared: tuple[str, ...]
    union: int

    @property
    def same(self) -> bool:
        return len(self.shared) == self.union

    def describe(self) -> str:
        what = (
            f"the same {len(self.shared)} tables"
            if self.same
            else f"{len(self.shared)} of the {self.union} tables the two cover"
        )
        return f"{what}: {', '.join(self.shared)}"

    def as_json(self) -> dict[str, object]:
        return {
            "path": self.path,
            "other": self.other,
            "kind": self.kind,
            "tables": list(self.shared),
        }


def _tables(p: Page) -> dict[str, str]:
    return {
        id_key(c): str(c)
        for c in p.covers
        if isinstance(c, str) and c.lower().startswith("table:")
    }


def _names(p: Page) -> set[str]:
    out: set[str] = set()
    for key in LINKS:
        value = p.fm.get(key)
        for ref in value if isinstance(value, list) else [value] if value else []:
            if isinstance(ref, str):
                out.add(ref)
    return out


def overlaps(pages: Sequence[Page]) -> list[Overlap]:
    """Each pair of pages of one kind that share at least MIN_SHARED tables, and at least MIN_JACCARD of the
    tables either covers, unless one names the other (`related`, `superseded_by`, ...). `path` is the later of
    the two by path, so a finding lands on one page."""
    tables = {p.path: _tables(p) for p in pages if p.kind in KINDS}
    by_path = {p.path: p for p in pages if p.path in tables}
    # Only pages that share a table are compared.
    holders: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for path, ts in tables.items():
        for t in ts:
            holders[(by_path[path].kind, t)].append(path)
    pairs: set[tuple[str, str]] = set()
    for paths in holders.values():
        pairs.update(itertools.combinations(sorted(paths), 2))
    out = []
    for a, b in sorted(pairs):
        ta, tb = tables[a], tables[b]
        # Jaccard is at most the smaller set over the larger: skip a pair that cannot reach it.
        if min(len(ta), len(tb)) < MIN_JACCARD * max(len(ta), len(tb)):
            continue
        shared = ta.keys() & tb.keys()
        union = ta.keys() | tb.keys()
        if len(shared) < MIN_SHARED or len(shared) / len(union) < MIN_JACCARD:
            continue
        pa, pb = by_path[a], by_path[b]
        if (pb.id and pb.id in _names(pa)) or (pa.id and pa.id in _names(pb)):
            continue
        out.append(
            Overlap(b, a, pa.kind, tuple(sorted(ta[k] for k in shared)), len(union))
        )
    return out
