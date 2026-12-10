# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Retire superseded copies on `ctx deploy`.

The copies listed under `supersedes` in the identity map (.ctx/datahub.yaml) are older documents the repo's pages now
replace. Deploy's stale removal only covers documents it published itself, so these are retired here: each one still
PUBLISHED is set UNPUBLISHED (reversible; nothing is deleted).

What is retired is exactly the committed list. Nothing is matched or inferred at deploy time: matching only proposes
candidates (`ctx reconcile`), and an owner moves each into `supersedes` in a reviewed PR.

Guards, all checked before anything is written:
- every entry must be a document URN;
- an entry must not be a document this repo publishes to;
- a run that would unpublish more than `max_changes` documents stops (`--max-retire` raises it).

Removing a URN from `supersedes` does not republish it: ctx has no record of who unpublished a document, so it never
reverses one.

A whole repo retires the same way. `moved_to: <owner>/<repo>` (the repo's content lives elsewhere now) or
`retired: true` (it is simply done) in the identity map makes `ctx deploy` unpublish every document the repo's
connector published, and write nothing. A run that finds no pages without that declaration still fails: an empty
checkout is far more likely a mistake than a decision, and DataHub's own stale removal refuses to act on one.
"""

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from datahub_context.identity import PROP_REPO, document_urn_prefix

DOCUMENT_URN = "urn:li:document:"
PUBLISHED, UNPUBLISHED = "PUBLISHED", "UNPUBLISHED"
DEFAULT_MAX_RETIRE = 25

STATE_QUERY = "query($u: String!) { document(urn: $u) { info { status { state } } } }"
SET_QUERY = (
    "mutation($i: UpdateDocumentStatusInput!) { updateDocumentStatus(input: $i) }"
)


@dataclass
class Copy:
    urn: str
    page: str


@dataclass
class Plan:
    copies: list[Copy] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class Outcome:
    unpublished: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def plan(
    identity_map: dict[str, Any], published: set[str] | frozenset[str] = frozenset()
) -> Plan:
    """The copies to retire, from the committed identity map. `published` holds the URNs this repo publishes to."""
    pages = identity_map.get("pages") or {}
    own = set(published) | {
        e["urn"] for e in pages.values() if isinstance(e, dict) and e.get("urn")
    }
    out, seen = Plan(), set()
    for path, entry in pages.items():
        for c in (entry or {}).get("supersedes") or []:
            urn = c.get("urn") if isinstance(c, dict) else None
            if not isinstance(urn, str) or not urn.startswith(DOCUMENT_URN):
                out.errors.append(
                    f"{path}: supersedes {urn!r}, which is not a document URN"
                )
            elif urn in own:
                out.errors.append(
                    f"{path}: supersedes {urn}, a document this repo publishes to"
                )
            elif urn not in seen:
                seen.add(urn)
                out.copies.append(Copy(urn, path))
    return out


GraphQL = Callable[[str, dict[str, Any]], dict[str, Any]]


def states(run: GraphQL, copies: list[Copy]) -> dict[str, str | None]:
    """Current state of each copy; None when DataHub has no such document (already gone)."""
    result: dict[str, str | None] = {}
    for c in copies:
        doc = (run(STATE_QUERY, {"u": c.urn}).get("document")) or None
        result[c.urn] = (
            ((doc.get("info") or {}).get("status") or {}).get("state") if doc else None
        )
    return result


def to_unpublish(current: dict[str, str | None]) -> list[str]:
    return [urn for urn, state in current.items() if state == PUBLISHED]


def too_many(changes: list[str], max_changes: int, what: str = "copies") -> str | None:
    if len(changes) <= max_changes:
        return None
    return (
        f"would unpublish {len(changes)} {what}, above --max-retire {max_changes}: review with --dry-run, "
        f"then raise --max-retire"
    )


def unpublish(run: GraphQL, urns: list[str]) -> Outcome:
    """Set each document UNPUBLISHED. One failure does not stop the rest; the run reports it."""
    out = Outcome()
    for urn in urns:
        try:
            ok = run(SET_QUERY, {"i": {"urn": urn, "state": UNPUBLISHED}}).get(
                "updateDocumentStatus"
            )
        except Exception as e:  # noqa: BLE001 - any API error is reported against its URN
            out.failed[urn] = str(e)[:200]
            continue
        if ok:
            out.unpublished.append(urn)
        else:
            out.failed[urn] = "DataHub returned false"
    return out


OWNER_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")
OWNED_QUERY = (
    "query($q: String!, $s: Int!, $c: Int!) { searchAcrossEntities(input: {types: [DOCUMENT], query: $q, start: $s, count: $c}) "
    "{ total searchResults { entity { urn ... on Document { info { status { state } "
    "customProperties { key value } } } } } } }"
)


@dataclass
class Retirement:
    moved_to: str | None
    errors: list[str] = field(default_factory=list)


def retirement(identity_map: dict[str, Any], owner_repo: str) -> Retirement | None:
    """The retirement the committed map declares, or None while the repo is live.

    `moved_to: <owner>/<repo>` names the repo that took over; `retired: true` says there is none. Either one
    retires this repo; `retired: false` with no `moved_to` is live."""
    moved, flag = identity_map.get("moved_to"), identity_map.get("retired")
    errors: list[str] = []
    if flag is not None and not isinstance(flag, bool):
        errors.append(f"retired: {flag!r} must be true or false")
    if moved is not None and not (isinstance(moved, str) and OWNER_REPO.match(moved)):
        errors.append(f"moved_to: {moved!r} must be <owner>/<repo>")
    elif isinstance(moved, str) and moved.lower() == owner_repo.lower():
        errors.append(f"moved_to: {moved} is this repo")
    if flag is False and moved:
        errors.append("moved_to and retired: false contradict each other")
    if not moved and flag is not True and not errors:
        return None
    return Retirement(moved if isinstance(moved, str) else None, errors)


PAGE = 25
QUIET_PAGES = 2


def _page(
    run: GraphQL, phrase: str, start: int, count: int
) -> tuple[int, list[dict[str, Any]]]:
    """(total, rows). DataHub fails a whole page when one result can't be resolved for the caller (a document the
    token may not view), so a failing page is read again one row at a time and the unresolvable rows are skipped.
    A page where every row fails is a real error (bad query, no access) and is raised."""
    try:
        page = run(OWNED_QUERY, {"q": phrase, "s": start, "c": count})[
            "searchAcrossEntities"
        ]
        return page["total"], page["searchResults"]
    except Exception:
        if count == 1:
            raise
    rows: list[dict[str, Any]] = []
    total, failed = 0, 0
    for i in range(count):
        try:
            t, r = _page(run, phrase, start + i, 1)
        except Exception as e:  # noqa: BLE001 - one unresolvable row; kept to re-raise if they all fail
            failed, last = failed + 1, e
            continue
        total, rows = max(total, t), rows + r
    if failed == count:
        raise last
    return total, rows


def owned(run: GraphQL, owner_repo: str) -> dict[str, str | None]:
    """Every document the repo's connector published, by state: URNs under the repo's prefix, except those that
    record a different repo (two repos can mint the same id for different files).

    The search is by the repo name and ranked by relevance, so the repo's documents come first; it stops after
    QUIET_PAGES consecutive pages without one (a search token may not honor the quoted phrase and match everything)."""
    prefix, found, start, quiet = document_urn_prefix(owner_repo), {}, 0, 0
    phrase = f'"{owner_repo.split("/", 1)[1]}"'
    while True:
        total, rows = _page(run, phrase, start, PAGE)
        hit = False
        for r in rows:
            e = r["entity"]
            if not e["urn"].startswith(prefix):
                continue
            hit = True
            info = e.get("info") or {}
            props = {p["key"]: p["value"] for p in info.get("customProperties") or []}
            if props.get(PROP_REPO, owner_repo).lower() != owner_repo.lower():
                continue
            found[e["urn"]] = ((info.get("status") or {}).get("state")) or None
        start += PAGE
        quiet = 0 if hit else quiet + 1
        if start >= total or not rows or quiet >= QUIET_PAGES:
            return found


def graphql_runner(graph: Any) -> GraphQL:
    """Adapt a DataHubGraph to the two calls above."""
    return lambda query, variables: graph.execute_graphql(query, variables=variables)
