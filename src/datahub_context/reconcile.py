# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Reconcile a context repo with a DataHub tenant: one identity per page, and a class for every document.

Classes (see the lifecycle): a page's identity (the document it publishes to), a copy (superseded at cutover),
a conflict (owner decides), out of scope (git file outside the governed paths), DataHub-only (adopt or keep
ambient), ambient (semantic anchors; counted, never copied).

The result is written to `.ctx/datahub.yaml` (the identity map) and a readable report.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from datahub_context.datahub import Document
from datahub_context.identity import file_urn
from datahub_context.pages import Page, Repo
from datahub_context.textmatch import Match, compare, shingles

MAP_PATH = ".ctx/datahub.yaml"
GOVERNED_KINDS = {"table", "guide", "routing", "runbook", "decision", "policy"}
DEFAULT_ADOPT = ("Decision", "Runbook", "Norm", "Definition")
DEFAULT_AMBIENT = ("Analysis", "Insight", "Summary")
_RANK = {"exact": 0, "near": 1, "subset": 2, "contains": 3, "same_title": 4}
COPY = {
    "exact",
    "near",
    "subset",
}  # the page holds everything the document says: supersede it
# `<owner/name>/<path>@<commit>`; ctx import guides leaves out `@<commit>` when the source branch lacks the file.
_GIT_ORIGIN = re.compile(
    r"^(?:github:)?([\w.-]+/[\w.-]+)/(\S+?)(?:@[0-9a-fA-F]{7,40})?$"
)
_URN = re.compile(r"urn:li:document:\S+")


@dataclass
class Related:
    urn: str
    title: str
    subtype: str | None
    match: str
    jaccard: float
    containment: float
    covered: float = 0.0
    decided: str | None = (
        None  # the identity map's match text, for an entry an owner placed
    )


@dataclass
class Identity:
    path: str
    id: str
    urn: str
    how: str  # backlink | adopted | new
    supersedes: list[Related] = field(default_factory=list)
    review: list[Related] = field(default_factory=list)
    keep: list[Related] = field(default_factory=list)


@dataclass
class Reconciliation:
    pages: list[Identity]
    out_of_scope: list[Document]
    adopt: list[Document]
    ambient: list[Document]
    undecided: list[Document]
    anchors: int = 0

    def counts(self) -> dict[str, int]:
        return {
            "pages": len(self.pages),
            "pages_keeping_a_urn": sum(
                p.how in ("backlink", "adopted") for p in self.pages
            ),
            "pages_new_urn": sum(p.how == "new" for p in self.pages),
            "copies": sum(len(p.supersedes) for p in self.pages),
            "conflicts": sum(len(p.review) for p in self.pages),
            "out_of_scope": len(self.out_of_scope),
            "datahub_only_adopt": len(self.adopt),
            "datahub_only_ambient": len(self.ambient),
            "datahub_only_undecided": len(self.undecided),
            "anchors": self.anchors,
        }


def origin(page: Page) -> tuple[tuple[str, str] | None, str | None]:
    """(git repo, path) a page was imported from, and/or the DataHub document it was adopted from."""
    src = str(page.fm.get("migrated_from") or "")
    m = _GIT_ORIGIN.match(src)
    git = (m.group(1), m.group(2)) if m and "urn:li:" not in src else None
    urn = (
        page.fm.get("source")
        if str(page.fm.get("source") or "").startswith("urn:li:document:")
        else None
    )
    if not urn:
        u = _URN.search(src)
        urn = u.group(0) if u else None
    return git, urn


def reconcile(
    pages: Sequence[Page],
    docs: Sequence[Document],
    context_repo: str,
    root: str = "",
    adopt_subtypes: Sequence[str] = DEFAULT_ADOPT,
    ambient_subtypes: Sequence[str] = DEFAULT_AMBIENT,
    anchors: int = 0,
) -> Reconciliation:
    governed = [p for p in pages if p.kind in GOVERNED_KINDS]
    docs = [d for d in docs if not d.folder]
    by_urn = {d.urn: d for d in docs}
    by_backlink = {(d.backlink.repo, d.backlink.path): d for d in docs if d.backlink}
    prefix = root.strip("/") + "/" if root.strip("/. ") else ""

    identities: dict[str, Identity] = {}
    claimed: set[str] = set()
    governed_sources: set[tuple[str, str]] = set()
    for p in governed:
        git, adopted = origin(p)
        if git:
            governed_sources.add(git)
        own = by_backlink.get((context_repo, prefix + p.path))
        if own:
            ident = Identity(p.path, p.id, own.urn, "backlink")
        elif git and git in by_backlink:
            ident = Identity(p.path, p.id, by_backlink[git].urn, "backlink")
        elif adopted and adopted in by_urn:
            ident = Identity(p.path, p.id, adopted, "adopted")
        else:
            ident = Identity(
                p.path, p.id, file_urn(context_repo, prefix + p.path), "new"
            )
        identities[p.path] = ident
        claimed.add(ident.urn)

    # Copies: compare each unclaimed document with the pages it shares text or a title with. A document another git
    # repo publishes is that repo's to retire, so it is out of scope here, never a copy.
    index: dict[str, set[str]] = defaultdict(set)
    page_sh = {p.path: shingles(p.text) for p in governed}
    for path, sh in page_sh.items():
        for s in sh:
            index[s].add(path)
    titles = defaultdict(set)
    for p in governed:
        for t in p.titles:
            titles[t.strip().lower()].add(p.path)
    page_by_path = {p.path: p for p in governed}
    matched: set[str] = set()
    for d in docs:
        if d.urn in claimed or (
            d.backlink
            and (
                (d.backlink.repo, d.backlink.path) in governed_sources
                or d.backlink.repo != context_repo
            )
        ):
            continue
        cand = Counter(path for s in shingles(d.text) for path in index.get(s, ()))
        paths = {path for path, n in cand.most_common(5)} | titles.get(
            d.title.strip().lower(), set()
        )
        best: tuple[Match, str] | None = None
        for path in paths:
            m = compare(
                page_by_path[path].text, page_by_path[path].titles, d.text, d.title
            )
            if m and (
                best is None
                or (_RANK[m.kind], -m.jaccard) < (_RANK[best[0].kind], -best[0].jaccard)
            ):
                best = (m, path)
        if not best:
            continue
        m, path = best
        rel = Related(
            d.urn, d.title, d.subtype, m.kind, m.jaccard, m.containment, m.covered
        )
        (
            identities[path].supersedes if m.kind in COPY else identities[path].review
        ).append(rel)
        matched.add(d.urn)

    out_of_scope, adopt, ambient, undecided = [], [], [], []
    for d in docs:
        if d.urn in claimed or d.urn in matched:
            continue
        if d.backlink:
            if (
                d.backlink.repo,
                d.backlink.path,
            ) not in governed_sources and d.backlink.repo != context_repo:
                out_of_scope.append(d)
            continue
        if d.subtype in adopt_subtypes:
            adopt.append(d)
        elif d.subtype in ambient_subtypes:
            ambient.append(d)
        else:
            undecided.append(d)
    return Reconciliation(
        list(identities.values()), out_of_scope, adopt, ambient, undecided, anchors
    )


def _rel(r: Related) -> dict[str, object]:
    return {
        "urn": r.urn,
        "title": r.title,
        "match": r.decided
        or f"{r.match} ({r.jaccard:.2f} overlap, {r.containment:.2f} of the page in it, "
        f"{r.covered:.2f} of it in the page)",
    }


def apply_decisions(rec: Reconciliation, old: dict[str, Any]) -> Reconciliation:
    """Keep what owners decided in the committed map: entries they moved to `supersedes` or to `keep` stay there."""
    for p in rec.pages:
        entry = (old.get("pages") or {}).get(p.path) or {}
        sup = {x["urn"]: x for x in entry.get("supersedes") or []}
        keep = {x["urn"]: x for x in entry.get("keep") or []}
        fresh = {r.urn: r for r in p.supersedes + p.review}
        p.supersedes = [
            r
            for r in p.supersedes + p.review
            if r.urn in sup or (r in p.supersedes and r.urn not in keep)
        ]
        p.keep = [r for r in fresh.values() if r.urn in keep]
        p.review = [r for r in p.review if r.urn not in sup and r.urn not in keep]
        for urn, x in [*sup.items(), *keep.items()]:
            if (
                urn not in fresh
            ):  # no longer matches, or no longer listed: the owner's decision stands
                rel = Related(
                    urn,
                    x.get("title") or "",
                    None,
                    "decided",
                    0.0,
                    0.0,
                    decided=x.get("match"),
                )
                (p.supersedes if urn in sup else p.keep).append(rel)
    return rec


@dataclass
class Drift:
    new: list[tuple[str, Related]]  # a copy the committed map does not list
    move: list[
        tuple[str, Related]
    ]  # listed under review, but the page now holds all of it


def drift(rec: Reconciliation, old: dict[str, Any]) -> Drift:
    """What a fresh reconciliation (after `apply_decisions`) adds to the committed map."""
    listed = {
        (path, x["urn"]): kind
        for path, e in (old.get("pages") or {}).items()
        for kind in ("supersedes", "review", "keep")
        for x in e.get(kind) or []
    }
    new = [
        (p.path, r)
        for p in rec.pages
        for r in p.supersedes + p.review
        if (p.path, r.urn) not in listed
    ]
    move = [
        (p.path, r)
        for p in rec.pages
        for r in p.supersedes
        if listed.get((p.path, r.urn)) == "review"
    ]
    return Drift(new, move)


def drift_report(d: Drift) -> str:
    if not d.new and not d.move:
        return "The identity map lists every copy of a page in DataHub."
    lines = []
    if d.move:
        lines += [
            "## Move to supersedes",
            "",
            "Listed under `review`, but every part of the document is now in the page.",
            "",
            "| Page | Document | Match |",
            "|---|---|---|",
        ]
        lines += [
            f"| `{path}` | {r.title} (`{r.urn}`) | {_rel(r)['match']} |"
            for path, r in d.move
        ]
        lines.append("")
    if d.new:
        lines += [
            "## Not in the identity map",
            "",
            "| Page | Document | Would go to | Match |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| `{path}` | {r.title} (`{r.urn}`) | {'supersedes' if r.match in COPY else 'review'} | "
            f"{_rel(r)['match']} |"
            for path, r in d.new
        ]
        lines.append("")
    lines.append(
        "Run `ctx reconcile --write` to update the map, then review the diff in a PR."
    )
    return "\n".join(lines)


def _norm(name: str) -> str:
    """A name with case and punctuation dropped: `ecommerce`, `E-Commerce` and `e_commerce` compare equal."""
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def _closest(wanted: str, domains: list[tuple[str, str]]) -> str:
    """The DataHub domains whose names are close to `wanted` (up to three), for a person to pick from."""
    import difflib

    key = _norm(wanted)
    if not key:  # a name with no ASCII letters or digits: nothing to compare it by
        return ""
    by_norm: dict[str, list[str]] = {}
    for urn, n in domains:
        if _norm(n):
            by_norm.setdefault(_norm(n), []).append(f"{n} ({urn})")
    near = difflib.get_close_matches(key, list(by_norm), n=3, cutoff=0.6)
    names = [x for k in near for x in by_norm[k]][:3]
    return f"; closest: {', '.join(names)}" if names else ""


@dataclass
class DomainMatch:
    linked: dict[str, dict[str, str]]  # domain key -> {urn, match}
    unmatched: list[tuple[str, str]]  # (domain key, why)
    notes: list[tuple[str, str]] = field(
        default_factory=list
    )  # (domain key, what a person should check)


def match_domains(
    specs: dict[str, Any],
    old: dict[str, Any],
    children: Callable[[str | None], list[tuple[str, str]]],
) -> DomainMatch:
    """Link each domain ctx.yaml declares to a DataHub Domain. An owner's `match: manual` entry is kept as it is,
    and so is a `match: name` link whose Domain is still there (under the same parent): a link once made is not
    dropped because a name changed. A domain with no link matches by name among DataHub's top-level domains (a
    nested one, among the children of its parent's match, `children`): its `name` exactly, trimmed and ignoring
    case; when that finds none, or no `name` is declared, its name or slug ignoring case and punctuation, with a
    note naming what that matched. ctx never creates a DataHub Domain: one with no match, or several (each URN
    named), is listed for a person."""
    linked: dict[str, dict[str, str]] = {}
    unmatched: list[tuple[str, str]] = []
    notes: list[tuple[str, str]] = []
    listed: dict[str | None, list[tuple[str, str]]] = {}
    for key in sorted(map(str, specs), key=lambda k: (k.count("."), k)):
        prev = old.get(key) or {}
        if prev.get("match") == "manual" and prev.get("urn"):
            linked[key] = {"urn": str(prev["urn"]), "match": "manual"}
            continue
        parent, _, slug = key.rpartition(".")
        if parent and parent not in linked:
            unmatched.append((key, f"its parent {parent} has no DataHub domain"))
            continue
        under = linked[parent]["urn"] if parent else None
        if under not in listed:
            listed[under] = children(under)
        names = dict(listed[under])
        if prev.get("urn") and str(prev["urn"]) in names:
            linked[key] = {
                "urn": str(prev["urn"]),
                "match": str(prev.get("match") or "name"),
            }
            continue
        spec = specs.get(key)
        name = str(spec.get("name") or "").strip() if isinstance(spec, dict) else ""
        hits = sorted(
            {
                u
                for u, n in listed[under]
                if name and n.strip().casefold() == name.casefold()
            }
        )
        if not hits:
            wanted = {_norm(name), _norm(slug)} - {""}
            hits = sorted({u for u, n in listed[under] if _norm(n) in wanted})
        if len(hits) == 1:
            linked[key] = {"urn": hits[0], "match": "name"}
            # Matched by more than case (punctuation dropped): a person checks it is the one.
            if names[hits[0]].strip().casefold() not in {
                name.casefold(),
                slug.casefold(),
            }:
                notes.append(
                    (
                        key,
                        f"no DataHub domain is named exactly {name or slug}; linked {hits[0]} ({names[hits[0]]}), "
                        "whose name matches ignoring case and punctuation. Check it is the one",
                    )
                )
        else:
            where = f"under {parent}'s domain" if parent else "at the top level"
            unmatched.append(
                (
                    key,
                    f"{len(hits)} DataHub domains named {name or slug} {where}: {', '.join(hits)}"
                    if hits
                    else f"no DataHub domain named {name or slug} {where}"
                    + _closest(name or slug, listed[under]),
                )
            )
    return DomainMatch(linked, unmatched, notes)


def domains_report(m: DomainMatch) -> str:
    lines = [f"Domains: {len(m.linked)} linked to DataHub, {len(m.unmatched)} not."]
    for key, why in m.unmatched:
        lines.append(f"  {key}: {why}")
    for key, note in m.notes:
        lines.append(f"  note: {key}: {note}")
    if m.unmatched:
        lines.append(
            "  ctx never creates DataHub domains. Ask a DataHub admin to create each, then run "
            "`ctx reconcile --write`; or set its `urn` under `domains:` in .ctx/datahub.yaml with `match: manual`."
        )
    return "\n".join(lines)


def to_map(
    rec: Reconciliation,
    tenant: str,
    context_repo: str,
    domains: dict[str, dict[str, str]] | None = None,
) -> str:
    """The identity map. Owners edit `review` entries: move one to `supersedes`, or delete it to keep it separate."""
    pages = {}
    for p in sorted(rec.pages, key=lambda x: x.path):
        entry: dict[str, object] = {"urn": p.urn, "identity": p.how}
        if p.supersedes:
            entry["supersedes"] = [_rel(r) for r in p.supersedes]
        if p.review:
            entry["review"] = [_rel(r) for r in p.review]
        if p.keep:
            entry["keep"] = [_rel(r) for r in p.keep]
        pages[p.path] = entry
    doc = {
        "version": 1,
        "tenant": tenant,
        "publish": {"connector": "github-documents-cloud", "repo": context_repo},
        "pages": pages,
    }
    if domains:
        doc["domains"] = domains
    return dump_map(doc)


def _same_tenant(a: str, b: str) -> bool:
    return a.strip().rstrip("/").casefold() == b.strip().rstrip("/").casefold()


def record_adopted(
    old: dict[str, Any],
    adopted: dict[str, str],
    tenant: str,
    context_repo: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """The identity map with each page `ctx import datahub` wrote (`adopted`: {path: the document's URN}) recorded
    as `to_map` records an adopted identity, `{urn, identity: adopted}`, so deploy publishes the page onto that
    document instead of beside it. Returns the map and a note for each page left out: every page, when the
    documents were read from another DataHub than the map's `tenant` (that document is not on the DataHub this
    repo publishes to); a page whose document the map already gives another page, or lists as a copy of one."""
    doc = dict(old)
    pages: dict[str, Any] = dict(doc.get("pages") or {})
    if doc.get("tenant") and not _same_tenant(str(doc["tenant"]), tenant):
        return old, [
            f"not recorded in {MAP_PATH}: the documents were read from {tenant}, and this repo publishes to "
            f"{doc['tenant']}, so deploy publishes each page there as a new document"
        ]
    owner, listed = _taken(pages)
    notes: list[str] = []
    for path, urn in adopted.items():
        if owner.get(urn, path) != path:
            notes.append(
                f"{path}: not recorded in {MAP_PATH}: {urn} is already the document of {owner[urn]}"
            )
            continue
        if urn in listed:
            notes.append(
                f"{path}: not recorded in {MAP_PATH}: it lists {urn} as a copy of {listed[urn]}; take it out of "
                "that page's supersedes or review, then import it again with --force"
            )
            continue
        e = dict(pages.get(path) or {})
        e.update({"urn": urn, "identity": "adopted"})
        pages[path] = {"urn": urn, "identity": "adopted", **e}
        owner[urn] = path
    if not pages:
        return old, notes
    head: dict[str, Any] = {"version": doc.pop("version", 1)}
    head["tenant"] = doc.pop("tenant", None) or tenant
    publish = doc.pop("publish", None) or (
        {"connector": "github-documents-cloud", "repo": context_repo}
        if context_repo
        else None
    )
    if publish:
        head["publish"] = publish
    doc.pop("pages", None)
    return {**head, "pages": dict(sorted(pages.items())), **doc}, notes


def _taken(pages: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """({URN: the page the map gives it to}, {URN: the page whose supersedes or review lists it as a copy})."""
    owner = {
        str(e.get("urn")): p
        for p, e in pages.items()
        if isinstance(e, dict) and e.get("urn")
    }
    listed = {
        str(x.get("urn")): p
        for p, e in pages.items()
        if isinstance(e, dict)
        for k in ("supersedes", "review")
        for x in e.get(k) or []
        if isinstance(x, dict)
    }
    return owner, listed


def keep_identities(
    old: dict[str, Any], rec: Reconciliation, tenant: str | None = None
) -> tuple[list[str], list[str]]:
    """Add to the committed map each page it lacks whose document reconcile found (identity backlink or
    adopted), as `to_map` writes them, so a page imported after the map was first written keeps its document too.
    Left out, each with a note, as `record_adopted` leaves them out: every page, when reconcile read another DataHub
    than the map's `tenant`; a page whose document the map gives another page, or lists as a copy of one (deploy
    refuses a map that supersedes a document it publishes to). Returns (the paths added, the notes)."""
    pages = old.setdefault("pages", {})
    found = [
        p for p in rec.pages if p.how in ("backlink", "adopted") and p.path not in pages
    ]
    if not found:
        return [], []
    if tenant and old.get("tenant") and not _same_tenant(str(old["tenant"]), tenant):
        return [], [
            f"{len(found)} {'page' if len(found) == 1 else 'pages'} not given {'its' if len(found) == 1 else 'their'} "
            f"DataHub document in {MAP_PATH}: reconcile read {tenant}, and this repo publishes to {old['tenant']}"
        ]
    owner, listed = _taken(pages)
    added: list[str] = []
    notes: list[str] = []
    for p in found:
        if p.urn in owner:
            notes.append(
                f"{p.path}: not recorded in {MAP_PATH}: {p.urn} is already the document of {owner[p.urn]}"
            )
        elif p.urn in listed:
            notes.append(
                f"{p.path}: not recorded in {MAP_PATH}: it lists {p.urn} as a copy of {listed[p.urn]}; take it out "
                "of that page's supersedes or review, then run ctx reconcile --write again"
            )
        else:
            pages[p.path] = {"urn": p.urn, "identity": p.how}
            owner[p.urn] = p.path
            added.append(p.path)
    if added:
        old["pages"] = dict(sorted(pages.items()))
    return added, notes


@dataclass
class Move:
    old: str
    new: str
    id: str
    urn: str  # the DataHub document the page keeps


def moves(repo: Repo, base: str, owner_repo: str | None) -> list[Move]:
    """Pages whose file moved since `base`: the same id at another path. A document's URN follows its file's
    path, so without its identity-map entry a moved page would publish as a new document and its old one, with
    any edits made in DataHub, would be removed. Each keeps its entry, else the URN of its old path."""
    entries = load_map(repo.read(MAP_PATH)).get("pages") or {}
    # Evals are not published as documents (they run by their own DataHub URN), so they carry nothing.
    pages_now = [p for p in repo.pages() if p.kind != "eval"]
    now = {p.id: p.path for p in pages_now if p.id}
    out = []
    # A page adopted from DataHub and moved before its first commit: base never had it, so its entry is found by
    # the document it was adopted from (`source:`), which its frontmatter keeps.
    by_source = {str(p.fm.get("source")): p for p in pages_now if p.fm.get("source")}
    for old_path, e in entries.items():
        if not isinstance(e, dict) or e.get("identity") != "adopted":
            continue
        moved = by_source.get(str(e.get("urn")))
        if (
            moved is None
            or moved.path == old_path
            or moved.path in entries
            or repo.read(old_path) is not None
        ):
            continue
        out.append(Move(old_path, moved.path, moved.id, str(e["urn"])))
    taken = {m.new for m in out}
    for p in Repo(repo.path, ref=base, root=repo.prefix).pages():
        if p.kind == "eval":
            continue
        new = now.get(p.id)
        if not p.id or not new or new == p.path or new in entries or new in taken:
            continue
        if repo.read(p.path) is not None:
            continue  # the old file is still there: a copy, which SCH002 reports, not a move
        urn = (entries.get(p.path) or {}).get("urn") or (
            file_urn(owner_repo, repo.prefix + p.path) if owner_repo else None
        )
        if urn:
            out.append(Move(p.path, new, p.id, str(urn)))
    return out


def apply_moves(repo: Repo, found: Sequence[Move]) -> str:
    """The identity map with each moved page's entry at its new path (written by `ctx check --fix`)."""
    doc = load_map(repo.read(MAP_PATH)) or {"version": 1}
    pages = doc.setdefault("pages", {})
    for m in found:
        pages[m.new] = pages.pop(m.old, None) or {"urn": m.urn, "identity": "backlink"}
    doc["pages"] = dict(sorted(pages.items()))
    return dump_map(doc)


def candidates_path(context_repo: str) -> Path:
    """Where `ctx reconcile` lists the DataHub-only documents it found, for `ctx import datahub --from-map`.
    Outside the repo: on a busy tenant these are thousands of titles (calls, tickets) that name customers, and
    the identity map is reviewed in pull requests."""
    from datahub_context.answer_check import cache_dir

    return (
        cache_dir() / "reconcile" / context_repo.replace("/", "-") / "candidates.yaml"
    )


def write_candidates(rec: Reconciliation, context_repo: str) -> Path:
    path = candidates_path(context_repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        kind: [{"urn": d.urn, "title": d.title, "subtype": d.subtype} for d in docs]
        for kind, docs in (("adopt", rec.adopt), ("undecided", rec.undecided))
    }
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    return path


def dump_map(doc: dict[str, Any]) -> str:
    head = (
        "# Identity of each governed page in DataHub, written by `ctx reconcile` and reviewed in PRs.\n"
        "# urn: the document this page publishes to. identity: backlink (keeps the connector's URN), adopted\n"
        "#   (keeps the DataHub document's URN) or new (the connector mints it at cutover).\n"
        "# supersedes: copies the eval gate suppresses in both arms and cutover unpublishes.\n"
        "# review: possible copies for the page owner. Move an entry to supersedes, or to keep to leave it published.\n"
        "# keep: documents the owner decided are not copies; reconcile never proposes them again.\n"
        "# domains: the DataHub Domain each ctx.yaml domain links to (match: name, or manual when an owner set it).\n"
    )
    return head + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=120)


def amend_map(old: dict[str, Any], d: Drift) -> dict[str, Any]:
    """The committed map with only the drift applied, so the rest of its diff is unchanged. The DataHub-only
    lists older ctx wrote here (`adopt`, `undecided`) are dropped: they live outside the repo now."""
    old.pop("adopt", None)
    old.pop("undecided", None)
    pages = old.setdefault("pages", {})
    moved = {(path, r.urn) for path, r in d.move}
    for path, r in [*d.move, *d.new]:
        e = pages.setdefault(path, {})
        kind = "supersedes" if (path, r.urn) in moved or r.match in COPY else "review"
        for k in ("supersedes", "review", "keep"):
            e[k] = [x for x in e.get(k) or [] if x["urn"] != r.urn] + (
                [_rel(r)] if k == kind else []
            )
        order = ["urn", "identity", "supersedes", "review", "keep"]
        pages[path] = {
            k: e[k] for k in order + [k for k in e if k not in order] if e.get(k)
        }
    return old


def load_map(text: str | None) -> dict[str, Any]:
    return (yaml.safe_load(text) or {}) if text else {}


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"


def verdict(rec: Reconciliation) -> str:
    """One line: what reconcile found that needs someone, or that nothing does."""
    c = rec.counts()
    adopt = (
        [
            f"{_n(c['datahub_only_adopt'], 'DataHub document')} worth adopting (Needs action below)"
        ]
        if c["datahub_only_adopt"]
        else []
    )
    if not c["copies"] and not c["conflicts"]:
        return (
            "; ".join(
                ["Nothing to retire: no copies of these pages were found in DataHub"]
                + adopt
            )
            + "."
        )
    parts = []
    if c["copies"]:
        parts.append(
            f"{_n(c['copies'], 'copy', 'copies')} to retire: DataHub documents that repeat a page; cutover "
            "unpublishes them"
        )
    if c["conflicts"]:
        parts.append(
            f"{_n(c['conflicts'], 'possible copy', 'possible copies')} for page owners to decide (Conflicts below)"
        )
    return "; ".join(parts + adopt) + "."


def report(
    rec: Reconciliation,
    published: Sequence[str] | None = None,
    held: Sequence[str] = (),
) -> str:
    """The report, for a person: the verdict first, then what needs action, then what is for information.
    `published`: the files `ctx deploy` publishes (context-root paths), so the page count can be squared with it;
    `held`: those still holding `ctx init`'s starter text, which deploy holds back."""
    c = rec.counts()
    lines = ["# Reconciliation", "", verdict(rec), ""]
    action = [
        (
            "Copies to retire",
            c["copies"],
            "DataHub documents that repeat a page of this repo; cutover unpublishes them",
        ),
        (
            "Possible copies (owner decides)",
            c["conflicts"],
            "overlap with a page: in .ctx/datahub.yaml move each to `supersedes` (retire) or `keep`",
        ),
        (
            "DataHub documents worth adopting",
            c["datahub_only_adopt"],
            "kinds ctx.yaml `adopt.subtypes` names, only in DataHub: `ctx import datahub --from-map` brings them "
            "into the repo; nothing happens to them otherwise",
        ),
    ]
    action = [row for row in action if row[1]]
    lines += ["## Needs action", ""]
    if action:
        lines += ["| | Count | What it means |", "|---|---:|---|"]
        lines += [f"| {name} | {n} | {what} |" for name, n, what in action]
    else:
        lines.append("Nothing.")
    lines.append("")
    info = [
        (
            "Pages compared",
            c["pages"],
            "this repo's tables, guides, routing, runbooks, decisions and policies",
        ),
        (
            "… already in DataHub",
            c["pages_keeping_a_urn"],
            "the page keeps that document (and its usage) when ctx publishes it",
        ),
        (
            "… new to DataHub",
            c["pages_new_urn"],
            "the first deploy (or cutover) creates its document",
        ),
        (
            "Other git repos' documents",
            c["out_of_scope"],
            "published from another repository; that repo's to manage, not this one's",
        ),
        (
            "DataHub-only, left as they are",
            c["datahub_only_ambient"],
            "kinds ctx.yaml `adopt.ambient` names (analyses, summaries): agents still read them",
        ),
        (
            "DataHub-only, kind not classified",
            c["datahub_only_undecided"],
            "kinds neither `adopt.subtypes` nor `adopt.ambient` names: left as they are",
        ),
        (
            "Semantic anchors",
            c["anchors"],
            "DataHub's own definitions; ctx neither publishes nor retires them",
        ),
    ]
    lines += ["## For information", "", "| | Count | What it means |", "|---|---:|---|"]
    lines += [f"| {name} | {n} | {what} |" for name, n, what in info]
    lines.append("")
    if published is not None:
        compared = {p.path for p in rec.pages}
        others = [p for p in published if p not in compared]
        note = f"ctx deploy publishes {_n(len(published), 'file')}: the {_n(c['pages'], 'page')} compared"
        if others:
            note += (
                f", and {_n(len(others), 'other file')} reconcile does not compare (domain pages, gotchas, other "
                f"types): {_listed(others)}"
            )
        if held:
            verb = "holds" if len(held) == 1 else "hold"
            note += f". {_n(len(held), 'file')} still {verb} ctx init's starter text: held back (published as UNPUBLISHED) until written"
        lines += [
            note
            + ". It also writes a document for the repo and one for each folder, holding no text.",
            "",
        ]
    conflicts = [(p.path, r) for p in rec.pages for r in p.review]
    if conflicts:
        lines += ["## Conflicts", "", "| Page | Document | Match |", "|---|---|---|"]
        lines += [
            f"| `{path}` | {r.title} | {r.match}, {r.jaccard:.2f} overlap |"
            for path, r in conflicts
        ]
        lines.append("")
    if rec.undecided:
        kinds = Counter(d.subtype or "(none)" for d in rec.undecided)
        shown = ", ".join(f"{k} ({n})" for k, n in kinds.most_common(10))
        more = f" and {len(kinds) - 10} more" if len(kinds) > 10 else ""
        lines += [
            "## Kinds not classified",
            "",
            f"{_n(len(kinds), 'kind')} of DataHub document {'is' if len(kinds) == 1 else 'are'} in neither "
            f"`adopt.subtypes` nor `adopt.ambient`: {shown}{more}. Nothing happens to them. Optional: add a kind "
            "to `adopt.subtypes` in ctx.yaml to have reconcile offer its documents for adoption, or to "
            "`adopt.ambient` to stop listing it here.",
            "",
        ]
    return "\n".join(lines)


def _listed(paths: Sequence[str], shown: int = 5) -> str:
    head = ", ".join(f"`{p}`" for p in paths[:shown])
    return head + (f" and {len(paths) - shown} more" if len(paths) > shown else "")
