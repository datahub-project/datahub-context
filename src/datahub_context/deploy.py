# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx deploy`: publish the repo's pages to DataHub by running DataHub's own GitHub documents source over the local
checkout.

The source normally reads the repository through the GitHub API. `LocalGitClient` answers the same three calls from
git (`ls-tree`, `show`, `rev-parse`), so blob SHAs, document URNs, the folder hierarchy, change detection and the
removal of deleted files are the connector's own, and a repo can move between `ctx deploy` and the managed connector
without duplicates. The context root is an OKF bundle, so the source's OKF import maps each page: `okfProperties`
(with the frontmatter block as `raw`), the subtype from `type`, and owners, tags and glossary terms, and it publishes
the body without the frontmatter. What ctx adds:

- Frontmatter becomes the document's title (`title`, else `name`) and `fm.<key>` custom properties. A file the OKF
  import does not read as a concept (no `type`, or YAML it rejects in a file ctx does not read as a page) is
  published without its frontmatter all the same. A page or eval whose YAML does not parse stops the deploy (OKF002).
- Frontmatter references become graph edges (`plan`): related assets (datasets, metrics), related documents, and,
  for a page the OKF import does not map, glossary terms and owners.
- Apache Ossie metrics publish as DataHub Metrics: each semantic model's, in a Semantic Model of its own, and each
  page's inline `metric:` (one Ossie Metric), in a Semantic Model per domain. DataHub-only metadata comes from the
  DATAHUB custom extension (`ossie.py`), else from the page.

Needs `acryl-datahub` (`pip install 'datahub-context[deploy]'`) to run; `plan` and the helpers above the source class
do not.
"""

import datetime as dt
import functools
import hashlib
import json
import posixpath
import re
import subprocess
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from datahub_context import (
    codeowners,
    contract_envs,
    deploy_mode,
    deploy_token,
    standard,
    starters,
)
from datahub_context import lifecycle as lc
from datahub_context.builtin.standards.okf.nodes import DOC_REFS
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.datahub import dataset_urn
from datahub_context.identity import file_urn, unparseable_urn
from datahub_context.ir import Node, Resolve, as_list, metric_urn
from datahub_context.ir import model_urn as model_urn  # re-exported, as metric_urn is
from datahub_context.pages import Repo

# Files in the context root that are tooling, generated listings or folder notes, not content for readers.
SKIP_NAMES = {"AGENTS.md", "CLAUDE.md", "README.md", "index.md", "log.md"}
SKIP_DIRS = (".github/", ".ctx/", ".claude/", "schemas/")
SOURCE_CLASS = "datahub_context.deploy:LocalGitHubDocumentsSource"
FM_PREFIX = "fm."
MAX_PROPERTY_CHARS = 4000
# The title and text ctx published, hashed; DataHub's copy differing from it means someone edited the page there.
PUBLISHED_HASH_KEY = "ctx_published_hash"
METRIC_PLATFORM = "datahub"
# How plan's `unresolved` marks an asset URN DataHub cannot parse.
UNREADABLE_URN = "not a URN DataHub can read"
# What a document may name in relatedAssets (DocumentInfo's relationship); a Metric or Semantic Model is not one of
# them, so a metric links back to the git file that defines it instead.
RELATED_ASSET_TYPES = {
    "container",
    "dataset",
    "dataJob",
    "dataFlow",
    "dashboard",
    "chart",
    "application",
    "mlModel",
    "mlModelGroup",
    "mlPrimaryKey",
    "mlFeature",
    "mlFeatureTable",
    "dataProduct",
    "domain",
    "glossaryTerm",
    "glossaryNode",
    "tag",
    "structuredProperty",
}


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str]:
    """(frontmatter, body). None when the file has no frontmatter block that parses to a mapping."""
    if not text.startswith("---\n") or text.count("---\n") < 2:
        return None, text
    _, fm_text, body = text.split("---\n", 2)
    try:
        fm = yaml.safe_load(fm_text)
    except (yaml.YAMLError, ValueError):  # a date YAML rejects raises ValueError
        return None, text
    return (fm, body.lstrip("\n")) if isinstance(fm, dict) else (None, text)


def fm_properties(fm: dict[str, Any]) -> dict[str, str]:
    """Each top-level key as `fm.<key>`: scalars as strings, lists and maps as compact JSON."""
    out = {}
    for key, value in fm.items():
        if value is None:
            continue
        if isinstance(value, (dt.date, dt.datetime)):
            # YAML reads timestamps as datetimes; publish them as written (ISO 8601).
            s = value.isoformat().replace("+00:00", "Z")
        elif isinstance(value, (list, dict)):
            s = json.dumps(value, default=str, separators=(",", ":"))
        else:
            s = str(value)
        out[f"{FM_PREFIX}{key}"] = s[:MAX_PROPERTY_CHARS]
    return out


def page_view(path: str, text: str) -> tuple[str, str]:
    """The title and text a file publishes as: frontmatter title (or name) and body, else the file name and file."""
    fm, body = split_frontmatter(text)
    title = posixpath.basename(path)
    if fm is None:
        return title, text
    return str(fm.get("title") or fm.get("name") or title), body


def published_hash(title: str, text: str) -> str:
    # Leading blank lines do not count: the OKF import keeps the ones after the frontmatter, older deploys did not.
    return hashlib.sha256(
        json.dumps({"title": title, "text": text.lstrip("\n")}, sort_keys=True).encode()
    ).hexdigest()


@dataclass
class Drift:
    """Pages whose governed values in DataHub differ from the repo because someone changed them in DataHub.

    Git wins: deploy replaces those values with the repo's (DataHub keeps the replaced version in the page's
    history), unless the run keeps them (`--keep-edits`, `--keep PATH`) or an open write-back pull request
    proposes them (`proposed_paths`).
    """

    keep_all: bool = False
    keep_paths: frozenset[str] = frozenset()
    # Repo paths the open write-back pull request changes: their DataHub edits wait for its review.
    proposed_paths: frozenset[str] = frozenset()
    overwritten: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    # Changed in DataHub and kept because the open write-back pull request proposes the change.
    proposed: list[str] = field(default_factory=list)
    no_baseline: list[str] = field(
        default_factory=list
    )  # published before stamps, commit not in this clone
    # Files changed in the repo and not in DataHub yet: the next deploy publishes them. Not a change in DataHub.
    not_deployed: list[str] = field(default_factory=list)
    # path -> {"fields": [...], "by": actor urn, "at": ISO time}; by/at are the last DataHub edit of the text.
    details: dict[str, dict[str, Any]] = field(default_factory=dict)
    # path -> {key: [urn, ...]}: values added in DataHub that no source claims; reported, not removed.
    added_in_datahub: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    # path -> where the owners of a page with owners added in DataHub come from (`owners_source`): what to change
    # to keep them, since a page that names no owner takes CODEOWNERS'.
    owners_from: dict[str, dict[str, Any]] = field(default_factory=dict)
    # path -> {"repo": (title, text), "datahub": (title, text)}: both copies of a page whose title or text differs.
    texts: dict[str, dict[str, tuple[str, str]]] = field(default_factory=dict)
    # path -> {key: {"only_in_repo": [urn], "only_in_datahub": [urn]}}: tags, owners and terms that differ.
    values: dict[str, dict[str, dict[str, list[str]]]] = field(default_factory=dict)
    # path -> lines of the file before its text (the frontmatter), so a diff's line numbers are the file's.
    offsets: dict[str, int] = field(default_factory=dict)
    # Pages edited in DataHub whose file now holds the same title and text: the repo took the edit. Not drift; the
    # next deploy records it.
    matches: list[str] = field(default_factory=list)

    def keeps(self, path: str) -> bool:
        return self.keep_all or path in self.keep_paths

    def note(
        self,
        path: str,
        fields: list[str],
        info: Any = None,
        repo_page: tuple[str, str] | None = None,
        repo_changed: bool = False,
        offset: int = 0,
    ) -> None:
        """Record a page changed in DataHub; `repo_page` is the repo's (title, text), kept for `--diff`, `offset`
        the lines of the file before that text, and `repo_changed` says the file also changed in the repo since it
        was deployed."""
        entry = self.details.setdefault(path, {"fields": []})
        entry["fields"] = sorted(set(entry["fields"]) | set(fields))
        if repo_changed:
            entry["repo_changed"] = True
        if "content" in fields and info is not None and repo_page is not None:
            contents = getattr(info, "contents", None)
            if offset:
                self.offsets[path] = offset
            self.texts[path] = {
                "repo": repo_page,
                "datahub": (
                    getattr(info, "title", None) or "",
                    getattr(contents, "text", None) or "",
                ),
            }
        # The document's last edit says who changed the text; tags, owners and terms carry no such stamp.
        stamp = getattr(info, "lastModified", None) if "content" in fields else None
        if stamp is not None and getattr(stamp, "actor", None):
            entry["by"] = stamp.actor
            if getattr(stamp, "time", None):
                entry["at"] = (
                    dt.datetime.fromtimestamp(stamp.time / 1000, dt.timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )


def _okf_attributed(attribution: Any) -> bool:
    detail = getattr(attribution, "sourceDetail", None) or {}
    return bool(attribution) and detail.get("origin") == "okf"


def value_diff(
    expected: dict[str, tuple[set[str], bool]],
    current: dict[str, list[tuple[str, Any]]],
) -> dict[str, dict[str, list[str]]]:
    """Per key, the file's values DataHub lacks and DataHub's values the file lacks (a value another source
    attributed is that source's, so it is left out). As `metadata_drift`, a value still attributed to the file is
    left out when an entry did not resolve: the import removes nothing from that key. Only keys that differ."""
    out: dict[str, dict[str, list[str]]] = {}
    for key, (want, complete) in expected.items():
        have = current.get(key) or []
        present = {u for u, _ in have}
        theirs = sorted(
            {
                u
                for u, a in have
                if u not in want and (not a or (complete and _okf_attributed(a)))
            }
        )
        ours = sorted(want - present)
        if ours or theirs:
            out[key] = {"only_in_repo": ours, "only_in_datahub": theirs}
    return out


def metadata_drift(
    expected: dict[str, tuple[set[str], bool]],
    current: dict[str, list[tuple[str, Any]]],
) -> tuple[list[str], dict[str, list[str]]]:
    """Which governed list fields differ from the file in DataHub, and which values DataHub added unclaimed.

    `expected` is, per key, the file's resolved URNs and whether every entry resolved; `current` is DataHub's
    (urn, attribution) pairs per key. A field drifted when a file value is missing, or DataHub holds a value
    attributed to the file that the file no longer has. The second only counts when every entry resolved: the
    OKF import removes nothing from a key with an unresolved entry, so a deploy could never repair it. A value
    with no attribution that the file lacks was added in DataHub: it is reported, not drift deploy repairs, since
    nothing records whether a person or automation added it. A value another source attributed is that source's.
    """
    changed: list[str] = []
    added: dict[str, list[str]] = {}
    for key, (want, removals) in expected.items():
        have = current.get(key) or []
        present = {u for u, _ in have}
        from_file = {u for u, a in have if _okf_attributed(a)}
        if want - present or (removals and from_file - want):
            changed.append(key)
        extra = sorted({u for u, a in have if not a and u not in want})
        if extra:
            added[key] = extra
    return changed, added


def edited_in_datahub(path: str, content: str, info: Any, show: Any) -> bool | None:
    """Whether DataHub's copy of a page differs from what ctx last published; None when that is unknown.

    `info` is the document's DocumentInfo; `show(commit, path)` reads the file at a commit, for pages published
    before ctx stamped them.
    """
    current = published_hash(
        info.title or "", info.contents.text if info.contents else ""
    )
    if current == published_hash(*page_view(path, content)):
        return False  # DataHub already shows this commit's page
    baseline = _baseline(path, info, show)
    return None if baseline is None else current != baseline


def _baseline(path: str, info: Any, show: Any) -> str | None:
    """The hash of what ctx last published to the document, None when that is unknown."""
    props = info.customProperties or {}
    baseline = props.get(PUBLISHED_HASH_KEY)
    if baseline is None:
        commit = props.get("github_commit_sha")
        old = show(commit, path) if commit else None
        if old is None:
            return None
        baseline = published_hash(*page_view(path, old))
    return str(baseline)


def _normal(text: str) -> str:
    """Text without the newlines and blank lines at either end, which an editor in DataHub or on disk adds or
    drops. Spaces inside it count (two at a line's end are a Markdown line break)."""
    return text.replace("\r\n", "\n").strip("\n")


def took_datahub_edit(path: str, content: str, info: Any, show: Any) -> bool:
    """Whether DataHub's copy was edited since ctx published it, the file changed since too, and it now holds the
    same title and text (newlines at either end aside): someone copied the edit into the repo, so the page no
    longer differs, and the next deploy records it."""
    dh_title, dh_text = info.title or "", info.contents.text if info.contents else ""
    title, text = page_view(path, content)
    if title != dh_title or _normal(text) != _normal(dh_text):
        return False
    baseline = _baseline(path, info, show)
    return (
        baseline is not None
        and baseline != published_hash(dh_title, dh_text)
        and baseline != published_hash(title, text)
    )


def text_offset(content: str) -> int:
    """The lines of a file before the text it publishes (its frontmatter, and blank lines after it)."""
    _, body = split_frontmatter(content)
    return content[: len(content) - len(body.lstrip("\n"))].count("\n")


def publishable(path: str, prefix: str) -> bool:
    if not path.startswith(prefix):
        return False
    rel = path[len(prefix) :]
    return rel.rsplit("/", 1)[-1] not in SKIP_NAMES and not rel.startswith(SKIP_DIRS)


def published_files(repo: Repo) -> list[str]:
    """The files `ctx deploy` would publish: markdown with frontmatter, not tooling or listings."""
    return [
        rel
        for rel in repo.files()
        if rel.endswith(".md")
        and publishable(repo.prefix + rel, repo.prefix)
        and not repo.in_skill(rel)
        and split_frontmatter(repo.read(rel) or "")[0] is not None
    ]


def metric_urns(repo: Repo, target: dict[str, Any]) -> list[str]:
    """The Metric URN of every metric `ctx deploy` publishes: the metric nodes plan() reads, so `ctx doctor` asks
    Certify about the same set. Only the URNs are needed, so nothing is looked up."""
    pages = _published_pages(repo)
    at = Resolve(
        platform=str(target.get("metric_platform") or METRIC_PLATFORM),
        owner_repo="",
        domains={},
        link=lambda path: [],
        domain=lambda domain: None,
        table=lambda fqn: None,
        owners=lambda values: [],
        terms=lambda values: [],
        page_tables=lambda fm: [],
        pages=lambda: pages,
        document=lambda page: "",
        owners_written=lambda path, values: None,
        unresolved=lambda why: None,
    )
    return sorted({n.urn for n in standard.nodes(repo, at) if n.kind == "metric"})


def owner_urn(owner: str) -> str | None:
    """A DataHub user or group for an `owners` entry: a URN as written, an email as a user; anything else
    (a GitHub team, `TODO(owner)`) has no DataHub identity and is left out."""
    if owner.startswith(("urn:li:corpuser:", "urn:li:corpGroup:")):
        return owner
    if "@" in owner and not owner.startswith("@") and " " not in owner:
        return f"urn:li:corpuser:{owner}"
    return None


_BARE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PLACEHOLDER = codeowners.PLACEHOLDER


def _no_one(entry: str) -> bool:
    """An entry that is not a mistake for naming no DataHub identity: empty, a GitHub team or a placeholder."""
    return not entry or entry.startswith("@") or bool(_PLACEHOLDER.match(entry))


def owner_identity(entry: str) -> str | None:
    """The user or group a trimmed `owners` entry names, which DataHub may not have: a URN as written, an email
    as a user, a bare id (letters, digits, `.`, `_`, `-`) as the user it would be. None for a GitHub team, a
    placeholder, or an entry that names no one (`Jane Doe`)."""
    if _no_one(entry):
        return None
    return owner_urn(entry) or (
        f"urn:li:corpuser:{entry}" if _BARE_ID.fullmatch(entry) else None
    )


def owner_entries(raw: Any) -> tuple[list[tuple[str, str]], list[str]]:
    """An `owners` value (a list, or a single string as a one-entry list) as (each entry that names a user or
    group, with its URN; each entry that names no one, as written). Entries are trimmed and deduplicated; a GitHub
    team and a placeholder are in neither: they name no DataHub identity, and are not a mistake."""
    named: dict[str, str] = {}
    unnamed: dict[str, None] = {}
    for entry in (o.strip() for o in as_list(raw)):
        if _no_one(entry):
            continue
        urn = owner_identity(entry)
        if urn:
            named.setdefault(entry, urn)
        else:
            unnamed[entry] = None
    return list(named.items()), list(unnamed)


def names_owners(value: Any) -> bool:
    """Whether an `owners` value names anyone: an entry that is not empty and not a placeholder (`TODO(owner)`).
    One that does not (absent, empty, only placeholders) takes its owners from CODEOWNERS at deploy."""
    return codeowners.names_anyone(value)


def github_entries(value: Any, rules: list[Any], path: str) -> tuple[list[str], bool]:
    """(the entries of a file's owners that need a GitHub-to-DataHub lookup, whether they come from CODEOWNERS):
    its `@user` and `@org/team` entries when `owners` names anyone, else the owners CODEOWNERS gives `path` (from
    the git repo root)."""
    if names_owners(value):
        return [
            e.strip()
            for e in as_list(value)
            if e.strip().startswith("@") and not codeowners.placeholder_entry(e)
        ], False
    return codeowners.owners_for(rules, path), True


def effective_owners(value: Any, path: str, found: dict[str, Any] | None) -> Any:
    """The `owners` the OKF import maps for the file at `path`, given `found` (`github_owners`'s lookups: its
    `resolved` and `errored` entries): each `@` entry the frontmatter writes replaced by the owner it resolved to,
    left out when it names no one, and kept as written when its lookup failed (so the import leaves the key
    unresolved and removes nothing). CODEOWNERS' owners are never handed to the import: ctx adds them itself,
    unattributed (`codeowners_owners`). Unchanged when nothing was looked up or the value has no `@` entry."""
    if not found:
        return value
    resolved: dict[str, str] = found.get("resolved") or {}
    errored: Collection[str] = found.get("errored") or ()
    items = value if isinstance(value, list) else [value] if value is not None else []
    if not any(isinstance(e, str) and e.strip().startswith("@") for e in items):
        return value
    out: list[Any] = []
    for e in items:
        if isinstance(e, str) and e.strip().startswith("@"):
            if e.strip() in resolved:
                out.append(resolved[e.strip()])
            elif e.strip() in errored:
                out.append(e)
        else:
            out.append(e)
    return list(dict.fromkeys(out))


def without_owners(value: Any, left_out: Collection[str]) -> Any:
    """A frontmatter `owners` value without its placeholders (`TODO(owner)`) and the entries that name an owner in
    `left_out`, the rest as written; unchanged when it has neither."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return value
    entries = value if isinstance(value, list) else [value]
    kept = [
        e
        for e in entries
        if not (
            isinstance(e, str)
            and (_PLACEHOLDER.match(e.strip()) or owner_identity(e.strip()) in left_out)
        )
    ]
    return value if len(kept) == len(entries) else kept


def term_urn(term: str) -> str:
    return (
        term
        if term.startswith("urn:li:glossaryTerm:")
        else f"urn:li:glossaryTerm:{term}"
    )


@dataclass(frozen=True)
class _Published:
    path: str
    fm: dict[str, Any]
    body: str
    id: str
    domain: str | None


def _published_pages(
    repo: Repo, named: Collection[str] | None = None
) -> list[_Published]:
    """Every published file with frontmatter, not only ctx's page kinds: domain pages, gotchas and content in
    folders of its own (§4.4) publish too. With `named`, only files with one of those names."""
    pages = []
    for rel in repo.files():
        if named is not None and posixpath.basename(rel) not in named:
            continue
        if (
            rel.endswith(".md")
            and publishable(repo.prefix + rel, repo.prefix)
            and not repo.in_skill(rel)
        ):
            fm, body = split_frontmatter(repo.read(rel) or "")
            if fm is not None:
                domain = str(fm.get("domain") or "").removeprefix(
                    "domain:"
                ) or repo.layout().domain_at(rel)
                pages.append(_Published(rel, fm, body, str(fm.get("id") or ""), domain))
    return pages


def preview(repo: Repo, published_anyway: Collection[str] = ()) -> list[dict[str, Any]]:
    """The pages a deploy of `repo` publishes, as a person reviews them: `path` (from the git repo root), `title`
    and `owners` as the file writes them. Not init's placeholders: those are held back (`placeholders`), unless
    in `published_anyway` (certified by a person in DataHub)."""
    rules = codeowners.load(repo)[1]

    def owners(p: _Published) -> dict[str, Any]:
        value = p.fm.get("owners")
        if names_owners(value):
            return {"owners": as_list(value)}
        # No one named: the deploy takes the owners CODEOWNERS gives the file (looked up in DataHub then).
        return {
            "owners": [],
            "codeowners": codeowners.owners_for(rules, repo.prefix + p.path),
        }

    return [
        {
            "path": repo.prefix + p.path,
            "title": str(p.fm.get("title") or p.fm.get("name") or ""),
            **owners(p),
        }
        for p in sorted(_published_pages(repo), key=lambda p: p.path)
        if repo.prefix + p.path in published_anyway
        or not starters.placeholder(p.fm, p.body)
    ]


def placeholders(repo: Repo, named: Collection[str] | None = None) -> list[str]:
    """The pages (from the git repo root) still holding the text `ctx init` wrote: deploy holds them back. With
    `named`, only files with one of those names are read (a quick look for `ctx check`; deploy reads them all)."""
    return sorted(
        repo.prefix + p.path
        for p in _published_pages(repo, named)
        if starters.placeholder(p.fm, p.body)
    )


def plan(
    repo: Repo,
    owner_repo: str,
    cfg: dict[str, Any],
    target: dict[str, Any],
    branch: str = "main",
) -> dict[str, Any]:
    """What the repo says about the graph. JSON-safe, so it travels in the recipe.

    `docs[<path in the git repo>]`: `related_assets`, `related_documents`, `terms`, `owners`, `domain` for that
    page's document.
    `self_links`: each file's links to the page itself (a Table page whose `covers` names its own table), which are
    left out: the page is that page already, and DataHub refuses a document related to itself.
    `metrics` and `models`: every Apache Ossie metric (in a semantic model, or inline on the page that defines it)
    and the semantic model it belongs to. What DataHub needs beyond Ossie comes from the DATAHUB extension, else
    from the page. `unresolved`: references that name nothing.
    """
    platform = str(target.get("metric_platform") or METRIC_PLATFORM)
    # A DataHub that accepts more (metric, semanticModel) says so in the target; older ones reject the whole write.
    linkable_types = RELATED_ASSET_TYPES | set(
        as_list(target.get("related_asset_types"))
    )
    table_template = (cfg.get("sync") or {}).get("table_dataset_urn")
    domains = cfg.get("domains") or {}
    identity = yaml.safe_load(repo.read(".ctx/datahub.yaml") or "") or {}
    mapped = {p: (e or {}).get("urn") for p, e in (identity.get("pages") or {}).items()}
    domain_urns = {
        str(d): (e or {}).get("urn") for d, e in (identity.get("domains") or {}).items()
    }
    pages = _published_pages(repo)
    unresolved: set[str] = set()
    # file (from the git repo root) -> each of its links that names the page itself, as `<key>: <id>`.
    self_links: dict[str, list[str]] = {}

    def source_link(path: str) -> list[list[str]]:
        url = f"https://github.com/{owner_repo}/blob/{branch}/{repo.prefix}{path}"
        return [[url, f"Defined in git: {repo.prefix}{path}"]]

    def doc_urn(page: Any) -> str:
        return mapped.get(page.path) or file_urn(owner_repo, repo.prefix + page.path)

    def domain_urn(domain: str | None) -> str | None:
        """The DataHub Domain a repo domain links to (identity map); ctx never creates one."""
        if not domain:
            return None
        urn = domain_urns.get(domain)
        if not urn:
            unresolved.add(
                f"domain:{domain} (no DataHub domain in .ctx/datahub.yaml; ctx reconcile --write links it)"
            )
        return urn

    table_links: dict[str, str] = {}

    def table(fqn: str) -> str | None:
        if not table_template:
            unresolved.add(f"table:{fqn}")
            return None
        urn = dataset_urn(table_template, fqn)
        table_links[f"table:{fqn}"] = urn
        return urn

    def owners_of(values: Any) -> list[str]:
        # Read as an eval's owners are; `check_owners` then leaves out the ones DataHub does not have.
        return sorted(
            {u for u in (owner_identity(o.strip()) for o in as_list(values)) if u}
        )

    # file (from the git repo root) -> the owners its frontmatter or DATAHUB extension names, for `check_owners`.
    owner_files: dict[str, dict[str, list[Any]]] = {}
    codeowners_file, codeowners_rules = codeowners.load(repo)
    # file (from the git repo root) -> its GitHub owners (`@user`, `@org/team`, and CODEOWNERS' emails), for
    # `github_owners` to look up; and the files whose owners come from CODEOWNERS.
    github: dict[str, list[str]] = {}
    from_codeowners: list[str] = []

    def note_owners(path: str, values: Any) -> None:
        named, unnamed = owner_entries(values)
        if not named and not unnamed:
            return
        seen = owner_files.setdefault(repo.prefix + path, {"named": [], "unnamed": []})
        seen["named"] += [list(n) for n in named if list(n) not in seen["named"]]
        seen["unnamed"] += [u for u in unnamed if u not in seen["unnamed"]]

    def terms_of(values: Any) -> list[str]:
        return sorted({term_urn(t) for t in as_list(values)})

    def page_tables(fm: dict[str, Any]) -> list[str]:
        out = [
            u
            for u in as_list(fm.get("related_assets"))
            if u.startswith("urn:li:dataset:")
        ]
        for key in DOC_REFS:
            out += [
                table(r.split(":", 1)[1]) or ""
                for r in as_list(fm.get(key))
                if r.startswith("table:")
            ]
        return sorted({u for u in out if u})

    # What the standards say, as nodes in DataHub's model (`ir`); each standard asks this target what its
    # references name.
    at = Resolve(
        platform=platform,
        owner_repo=owner_repo,
        domains=domains,
        link=source_link,
        domain=domain_urn,
        table=table,
        owners=owners_of,
        terms=terms_of,
        page_tables=page_tables,
        pages=lambda: pages,
        document=doc_urn,
        owners_written=note_owners,
        unresolved=unresolved.add,
    )
    documents: list[Node] = []
    # Each contract file (from the git repo root) and the logical datasets DataHub's `odcs` source builds from it.
    contracts: dict[str, list[str]] = {}
    models: dict[str, dict[str, Any]] = {}
    metrics: dict[str, dict[str, Any]] = {}  # by ctx id
    # Where each metric is defined, for its certification: the page of an inline metric; the model file of one in
    # a semantic model, with its Ossie name and domain.
    inline_of: dict[str, str] = {}
    model_of: dict[str, tuple[str, str, str | None]] = {}
    page_paths = {p.path for p in pages}
    for node in standard.nodes(repo, at):
        if node.kind == "document":
            # The DataHub target writes a page's document: a document from any other file it cannot write yet.
            if node.origin.path not in page_paths:
                raise ValueError(
                    f"the DataHub target cannot write a document from {node.origin.standard}: {node.origin.path}"
                )
            documents.append(node)
        elif node.kind == "dataset" and node.origin.standard == "odcs":
            contracts.setdefault(node.fields["path"], []).append(node.urn)
        elif node.kind == "glossaryTerm" and node.origin.standard == "rdf":
            # Ontology terms (RDF) are checked, not published (SPEC §4.5): DataHub's `rdf` source would name two
            # terms of one `#` namespace alike, so this target writes none of them yet.
            continue
        elif node.kind == "semanticModel":
            models.setdefault(node.urn, dict(node.fields))
        elif node.kind == "metric":
            # Read where it is first found, across standards as within one.
            if node.id in metrics:
                continue
            metrics[node.id] = dict(node.fields)
            # An inline metric's origin is its page.
            if node.origin.path in page_paths:
                inline_of[node.id] = node.origin.path
            else:
                model_of[node.id] = (
                    node.origin.path,
                    node.fields["id"],
                    node.origin.domain,
                )
        else:
            raise ValueError(
                f"the DataHub target cannot write a {node.kind} ({node.origin.standard}: {node.origin.path})"
            )

    # Read lazily by covers(): a name no loop below reuses (a reused `ref` once sent a page's link as the revision).
    head = repo.ref or "HEAD"
    # page path -> why its human stamp does not cover the current content
    uncovered: dict[str, str] = {}
    # page path -> each human stamp that covers the current content, as [actor, at]: a grant from one still holds
    covering: dict[str, list[list[Any]]] = {}

    def show(commit: str, path: str) -> str | None:
        try:
            return repo.git("show", f"{commit}:{path}")
        except subprocess.CalledProcessError:
            return None

    def covers(page: _Published) -> bool | None:
        full = repo.prefix + page.path
        try:
            change = lc.last_change(repo.git, show, head, full, page_view)
        except (subprocess.CalledProcessError, OSError) as exc:
            detail = str(getattr(exc, "stderr", "") or exc).strip()
            uncovered[page.path] = (
                f"git could not read the page's history: {detail[:200]}"
            )
            return None
        latest = lc.latest_stamp(page.fm)
        result = lc.stamp_covers(latest, change, split_frontmatter)
        if change is not None:
            covering[page.path] = [
                [s.actor, s.millis, s.day]
                for s in lc.human_stamps(page.fm)
                if lc.stamp_covers(s, change, split_frontmatter)
            ]
        if result is None:
            uncovered[page.path] = (
                "the git history does not reach the page's last change (a shallow clone: check out with "
                "fetch-depth: 0)"
            )
        elif result is False and change is not None:
            now = show(head, full) or ""
            before = (
                page_view(full, change.before) if change.before is not None else None
            )
            uncovered[page.path] = lc.what_changed(change, before, page_view(full, now))
        return result

    @functools.cache
    def head_text(full: str) -> str:
        """A model file as the deployed commit has it, read once for all its metrics."""
        return show(head, full) or ""

    def metric_lifecycle(
        mid: str, model_path: str, name: str, domain: str | None
    ) -> tuple[str, dict[str, Any]]:
        """A semantic model's metric under the lifecycle policy: its stamp is the `verified` in its DATAHUB
        extension, and covers its definition (ossie.metric_view) the way a page's covers its text. A metric is not
        held back: the publish settings are for pages."""
        full = repo.prefix + model_path

        def view(path: str, text: str) -> tuple[str, str]:
            return ossie.metric_view(ossie.model_metric(text, path, name))

        def stamps_in(text: str) -> tuple[dict[str, Any]]:
            found = ossie.model_metric(text, full, name)
            metric = found[0] if found else {}
            return ({"verified": ossie.extension(metric, "metric")[0].get("verified")},)

        now = stamps_in(head_text(full))[0]

        def covers_metric() -> bool | None:
            try:
                change = lc.last_change(repo.git, show, head, full, view)
            except (subprocess.CalledProcessError, OSError) as exc:
                detail = str(getattr(exc, "stderr", "") or exc).strip()
                uncovered[mid] = (
                    f"git could not read the metric's history: {detail[:200]}"
                )
                return None
            result = lc.stamp_covers(lc.latest_stamp(now), change, stamps_in)
            if change is not None:
                covering[mid] = [
                    [s.actor, s.millis, s.day]
                    for s in lc.human_stamps(now)
                    if lc.stamp_covers(s, change, stamps_in)
                ]
            if result is None:
                uncovered[mid] = (
                    "the git history does not reach the metric's last change (a shallow clone: check out with "
                    "fetch-depth: 0)"
                )
            elif result is False and change is not None:
                uncovered[mid] = lc.what_changed(
                    change,
                    view(full, change.before) if change.before is not None else None,
                    view(full, head_text(full)),
                    what="metric",
                    parts=("display name", "definition"),
                )
            return result

        policy = lc.settings(cfg, domain)
        decision = replace(lc.decide(now, policy, covers_metric), held=None)
        return full, {
            **decision.as_json(),
            "uncovered": uncovered.get(mid),
            "covering": covering.get(mid, []),
            **policy["certification"],
        }

    # A link names a page by its id; the last page with an id is the one it names.
    by_id = {d.id: d.urn for d in documents if d.id}
    page_at = {p.path: p for p in pages}
    docs: dict[str, dict[str, Any]] = {}
    for d in documents:
        page = page_at[d.origin.path]
        fm = page.fm
        policy = lc.settings(cfg, page.domain)
        decision = lc.decide(fm, policy, functools.partial(covers, page))
        if starters.placeholder(fm, page.body):
            # Held back as the policy holds a page: UNPUBLISHED, so a stub an earlier deploy published comes down,
            # and the document stays for the pages that link it.
            decision = replace(decision, held=starters.HELD)
        # The links between nodes, by ctx id.
        assets = list(d.fields["related_assets"])
        related = []
        for key, link in d.fields["links"]:
            if (
                link.startswith("metric:")
                and link in metrics
                and "metric" in linkable_types
            ):
                m = metrics[link]
                assets.append(metric_urn(m["platform"], m["path"], m["id"]))
            elif link in by_id and key != "defines":
                if by_id[link] == d.urn:
                    # DataHub refuses a document related to itself, and the whole write with it.
                    self_links.setdefault(d.fields["path"], []).append(f"{key}: {link}")
                    continue
                related.append(by_id[link])
            elif link.split(":", 1)[0] in (
                "guide",
                "routing",
                "runbook",
                "decision",
                "domain",
            ):
                unresolved.add(link)
        linkable = set()
        for a in filter(None, assets):
            kind = a.split(":")[2] if a.count(":") >= 3 else ""
            if kind in linkable_types and (why := unparseable_urn(a)):
                # The SDK would refuse it when the document is built; caught here it never counts as missing.
                unresolved.add(f"{a} in {page.path} ({UNREADABLE_URN}: {why})")
            elif kind in linkable_types:
                linkable.add(a)
            else:
                unresolved.add(
                    f"{a} in {page.path} (a document cannot link a {kind or 'non-URN'})"
                )
        note_owners(page.path, fm.get("owners"))
        entries, inherited = github_entries(
            fm.get("owners"), codeowners_rules, repo.prefix + page.path
        )
        if entries:
            github[repo.prefix + page.path] = entries
            if inherited:
                from_codeowners.append(repo.prefix + page.path)
        docs[d.fields["path"]] = {
            "related_assets": sorted(linkable),
            "related_documents": sorted(set(related)),
            "terms": d.fields["terms"],
            "owners": d.fields["owners"],
            "domain": d.fields["domain"],
            "urn": d.urn,
            "identity": str(
                (identity.get("pages") or {}).get(page.path, {}).get("identity") or ""
            ),
            "lifecycle": {
                **decision.as_json(),
                "uncovered": uncovered.get(page.path),
                "covering": covering.get(page.path, []),
                **policy["certification"],
            },
        }
    for mid, m in metrics.items():
        if mid in inline_of:
            # An inline metric is reviewed with its page: the page's stamp, policy and decision are the metric's.
            file = repo.prefix + inline_of[mid]
            life = docs[file]["lifecycle"]
        elif mid in model_of:
            file, life = metric_lifecycle(mid, *model_of[mid])
        else:
            continue
        m["certification"] = {
            "key": mid,
            "urn": metric_urn(m["platform"], m["path"], m["id"]),
            "file": file,
            "name": "" if mid in inline_of else model_of[mid][1],
            "lifecycle": life,
        }
    # Team skills (SPEC §11.5), only where there are some: a repo without skills plans as before. Imported here:
    # the skill rules import lint, which imports this module.
    from datahub_context import deploy_skills

    kept_skills: list[str] = []
    found_skills = deploy_skills.collect(
        repo, owner_repo, identity, domain_urn, unresolved.add, kept_skills.append
    )
    skills: dict[str, Any] = {"skills": found_skills} if found_skills else {}
    if kept_skills:
        # Skills this run cannot publish (a broken SKILL.md): kept in the state, so stale removal leaves them be.
        skills["skills_kept"] = kept_skills
    # Only where there are some: a repo without contracts plans as before.
    odcs = (
        {
            "contracts": [
                {"path": p, "datasets": sorted(contracts[p])} for p in sorted(contracts)
            ]
        }
        if contracts
        else {}
    )
    return {
        **odcs,
        **skills,
        "docs": docs,
        "metrics": sorted(metrics.values(), key=lambda m: (m["path"], m["id"])),
        "models": sorted(models.values(), key=lambda m: (m["path"], m["id"])),
        "unresolved": sorted(unresolved),
        # Links a page makes to itself, left out (`self_link_note` says so).
        "self_links": dict(sorted(self_links.items())),
        # Each table id and the dataset URN the template made of it; `ctx deploy` checks DataHub has each one.
        "table_links": dict(sorted(table_links.items())),
        "table_template": bool(table_template),
        # Each file's owners as written, looked up by `check_owners` before anything is published.
        "owners": dict(sorted(owner_files.items())),
        # Each file's GitHub owners, looked up by `github_owners`; those of a page that names no one are CODEOWNERS'.
        "github_owners": dict(sorted(github.items())),
        "codeowners": sorted(from_codeowners),
        "codeowners_file": codeowners_file,
        "codeowners_url": f"https://github.com/{owner_repo}/blob/{branch}/{codeowners_file}"
        if codeowners_file
        else None,
    }


TABLE_TEMPLATE_EXAMPLE = "urn:li:dataset:(urn:li:dataPlatform:<platform>,{fqn},PROD)"
_DATASETS_EXIST = "query datasetsExist($urns: [String!]!) { entities(urns: $urns) { urn ... on Dataset { exists } } }"


def missing_datasets(
    run_gql: Any, links: dict[str, str], chunk: int = 100
) -> dict[str, str]:
    """The table links whose dataset DataHub does not have, as {table id: URN}.

    A wrong platform, env or case in sync.table_dataset_urn makes URNs that name nothing; DataHub accepts the
    edge, so nothing else reports it.
    """
    urns = sorted(set(links.values()))
    found: set[str] = set()
    for i in range(0, len(urns), chunk):
        data = run_gql(_DATASETS_EXIST, {"urns": urns[i : i + chunk]}) or {}
        found |= {e["urn"] for e in data.get("entities") or [] if e and e.get("exists")}
    return {t: u for t, u in links.items() if u not in found}


_SEARCH_DATASETS = (
    "query searchDatasets($q: String!) { searchAcrossEntities(input: {types: [DATASET], query: $q, start: 0, "
    "count: 50}) { searchResults { entity { urn } } } }"
)
_DATASET_URN = re.compile(
    r"^urn:li:dataset:\(urn:li:dataPlatform:([^,()]+),(.+),([^,()]+)\)$"
)


def dataset_candidates(
    run_gql: Any, missing: dict[str, str], template: str, limit: int = 5
) -> tuple[dict[str, list[str]], str | None]:
    """For table links DataHub does not have, the datasets it does have under the same name: on the template's
    platform and env, the name ending in the table id, case ignored ({table id: URNs}; the first `limit` tables,
    each searched once). And the `sync.table_dataset_urn` that would link them all, when every match on that
    platform puts the same prefix (a platform instance) before the id, spelled as the page spells it. Read-only:
    a suggestion for a person, never a link."""
    p = re.match(
        r"^urn:li:dataset:\(urn:li:dataPlatform:([^,()]+),(.*)\{fqn\}(.*),([^,()]+)\)$",
        str(template),
    )
    if not p:
        return {}, None
    platform, before, after, env = p.groups()
    found: dict[str, list[str]] = {}
    prefixes: set[str] = set()
    exact = True
    for table, _ in list(missing.items())[:limit]:
        fqn = table.split(":", 1)[-1]
        data = run_gql(_SEARCH_DATASETS, {"q": fqn}) or {}
        results = (data.get("searchAcrossEntities") or {}).get("searchResults") or []
        hits = []
        for r in results:
            m = _DATASET_URN.match(
                str(((r or {}).get("entity") or {}).get("urn") or "")
            )
            if not m or m.group(1) != platform or m.group(3) != env:
                continue
            name = m.group(2)
            if name.lower() == fqn.lower() or name.lower().endswith("." + fqn.lower()):
                hits.append(m.group(0))
                prefixes.add(name[: len(name) - len(fqn)])
                exact = exact and name.endswith(fqn)
        if hits:
            found[table] = sorted(set(hits))
    suggestion = None
    if (
        found
        and len(prefixes) == 1
        and exact
        and len(found) == min(len(missing), limit)
    ):
        prefix = next(iter(prefixes))
        if (before, after) != (prefix, ""):
            suggestion = (
                f"urn:li:dataset:(urn:li:dataPlatform:{platform},{prefix}{{fqn}},{env})"
            )
    return found, suggestion


_OWNERS_EXIST = (
    "query ownersExist($urns: [String!]!) { entities(urns: $urns) { urn "
    "... on CorpUser { exists } ... on CorpGroup { exists } } }"
)


def known_owners(
    run_gql: Any, urns: list[str], chunk: int = 100
) -> tuple[set[str], dict[str, str]]:
    """(the users and groups DataHub has, of `urns`; each one DataHub could not look up, with why).

    One GraphQL call per `chunk` URNs. A URN DataHub cannot parse fails its whole batch, naming it, so such a
    batch is asked again one URN at a time and the error is that owner's alone. Any other error (a refused
    token, an older DataHub) is the whole batch's; when the first batch fails that way, this raises at once.
    """
    found: set[str] = set()
    failed: dict[str, str] = {}
    answered = False

    def ask(batch: list[str]) -> None:
        data = run_gql(_OWNERS_EXIST, {"urns": batch}) or {}
        found.update(
            e["urn"] for e in data.get("entities") or [] if e and e.get("exists")
        )

    for i in range(0, len(urns), chunk):
        batch = urns[i : i + chunk]
        try:
            ask(batch)
            answered = True
            continue
        except Exception as e:  # noqa: BLE001 - one owner's, or the whole batch's: decided below
            err = str(e)
        if len(batch) == 1 or not any(u in err for u in batch):
            if not answered:
                raise RuntimeError(err[:200])
            failed.update(dict.fromkeys(batch, err[:200]))
            continue
        for urn in batch:
            try:
                ask([urn])
                answered = True
            except Exception as e:  # noqa: BLE001 - this owner's lookup is this owner's warning
                failed[urn] = str(e)[:200]
    if urns and not answered:
        raise RuntimeError(next(iter(failed.values())))
    return found, failed


@dataclass(frozen=True)
class OwnerNotLinked:
    """An `owners` entry a deploy does not link as the file says: `path` (from the git repo root), `owner` as
    written, `why`."""

    path: str
    owner: str
    why: str

    def __str__(self) -> str:
        return f"{self.path}: owner {self.owner} {self.why}"

    def as_json(self) -> dict[str, str]:
        return {"path": self.path, "owner": self.owner, "why": self.why}


def owner_lines(
    items: list[OwnerNotLinked], limit: int = 20, files: int = 5
) -> list[str]:
    """`items` for a person: one line per owner and why, naming up to `files` files, and at most `limit` lines."""
    grouped: dict[tuple[str, str], list[str]] = {}
    for o in items:
        grouped.setdefault((o.owner, o.why), []).append(o.path)
    lines = []
    for (owner, why), paths in grouped.items():
        where = ", ".join(paths[:files]) + (
            f" and {len(paths) - files} more" if len(paths) > files else ""
        )
        n = f"{len(paths)} files" if len(paths) > 1 else "1 file"
        lines.append(f"owner {owner} ({n}: {where}) {why}")
    if len(lines) > limit:
        lines = lines[:limit] + [
            f"and {len(lines) - limit} more owners: `ctx deploy --dry-run --json` lists them all"
        ]
    return lines


def self_link_note(self_links: dict[str, list[str]], files: int = 10) -> str | None:
    """One line for every page that links to itself (`plan`'s `self_links`), naming up to `files` files."""
    if not self_links:
        return None

    def table_cover(link: str) -> bool:
        # Only a Table page's id is a table id: its own dataset is linked already, so the link is implied.
        return link.startswith("covers: table:")

    def what(link: str) -> str:
        return (
            "covers its own table"
            if table_cover(link)
            else f"links to itself in {link.partition(': ')[0]}"
        )

    parts = [
        f"{path}: {', '.join(dict.fromkeys(what(x) for x in links))}"
        for path, links in list(self_links.items())[:files]
    ]
    if len(self_links) > files:
        parts.append(f"and {len(self_links) - files} more files")
    links = [x for v in self_links.values() for x in v]
    implied = all(map(table_cover, links))
    if len(links) == 1:
        end = (
            "that link is implied and was skipped"
            if implied
            else "that link was skipped"
        )
    else:
        end = (
            "those links are implied and were skipped"
            if implied
            else "those links were skipped"
        )
    return "; ".join(parts) + f"; {end}"


def _bare_id(entry: str) -> bool:
    return "@" not in entry and not entry.startswith("urn:")


FRONTMATTER = "frontmatter"


def owners_source(value: Any, path: str, graph: dict[str, Any]) -> dict[str, Any]:
    """Where the owners of the page at `path` (from the git repo root) come from, given its `owners` and the
    deploy's plan: `{"source": "frontmatter", "entries": [...]}` when it names anyone, else `{"source":
    "CODEOWNERS", "entries": [...], "file": <the CODEOWNERS file or None>}`, with the entries CODEOWNERS gives it
    (none when no rule matches it)."""
    if names_owners(value):
        return {
            "source": FRONTMATTER,
            "entries": [
                e for e in as_list(value) if not codeowners.placeholder_entry(str(e))
            ],
        }
    inherited = path in (graph.get("codeowners") or [])
    return {
        "source": codeowners.CODEOWNERS,
        "entries": list((graph.get("github_owners") or {}).get(path) or [])
        if inherited
        else [],
        "file": graph.get("codeowners_file"),
    }


def added_owners_advice(where: dict[str, Any] | None) -> str:
    """What to do about owners added in DataHub to one page, by where its owners come from (`owners_source`)."""
    if (where or {}).get("source") == FRONTMATTER:
        return "this page names its owners in its frontmatter: add them to its `owners`, or remove them in DataHub"
    entries = ", ".join((where or {}).get("entries") or [])
    line = (
        f"its CODEOWNERS line ({entries})"
        if entries
        else "CODEOWNERS (no line matches it yet)"
    )
    return (
        f"this page's owners come from {line}: add the person or group there, with owners.map in ctx.yaml where "
        "a GitHub handle or team differs from its DataHub user or group, or remove them in DataHub"
    )


def check_owners(graph: dict[str, Any], run_gql: Any) -> list[OwnerNotLinked]:
    """Look up every owner the plan names (`graph["owners"]`, deduplicated across files). An email or URN DataHub
    has no user or group for yet is linked as written, as ingestion sources link theirs, and listed. A bare id
    DataHub has no user for is left out: taken off each document, metric and semantic model, listed in
    `graph["owners_left_out"]` for the OKF import (`without_owners`), and returned once per file with why, with
    the entries that name no one. The frontmatter keeps every entry (`okfProperties.raw`, `fm.owners`).

    An owner DataHub could not look up is linked as written (a bare id excepted: it names a user only if DataHub
    says it has one), so a passing failure never takes a real owner off a page. When DataHub answers none of the
    lookups, this raises, with only the unchecked bare ids and the unparseable URNs taken off. An unparseable
    URN (`urn:li:corpuser:a,b@example.com`) is never sent or linked: it names no one.
    """
    files: dict[str, dict[str, list[Any]]] = graph.get("owners") or {}
    named = sorted({u for f in files.values() for _, u in f["named"]})
    # Checked here, never sent: one such URN would fail its whole batch, and linked, the page's write.
    invalid = {u: why for u in named if (why := unparseable_urn(u))}
    urns = [u for u in named if u not in invalid]
    bare = {u for f in files.values() for e, u in f["named"] if _bare_id(e)}
    try:
        known, failed = known_owners(run_gql, urns) if urns else (set(), {})
    except Exception:
        _take_off(graph, bare | set(invalid))
        graph["owners_left_out"] = sorted(invalid)
        raise
    # An email or URN names its owner exactly, so it is linked as written even before DataHub has the user or
    # group, as ingestion sources link theirs: it shows once DataHub has them (SSO, SCIM). A bare id is only a
    # guess at a user, so it is linked only once DataHub says it has one.
    explicit = {u for f in files.values() for e, u in f["named"] if not _bare_id(e)}
    unknown = {
        u for u in named if u not in known and u not in failed and u not in invalid
    }
    left_out = sorted((unknown - explicit) | set(invalid))
    out: list[OwnerNotLinked] = []
    for path, f in sorted(files.items()):
        for entry, urn in f["named"]:
            if urn in invalid:
                why = (
                    f"names no valid DataHub user or group ({invalid[urn]}), so it is not linked: write one "
                    "owner per entry, as an email, a user id, or a urn:li:corpGroup:<id>"
                )
            elif urn in failed:
                linked = "not linked" if _bare_id(entry) else "linked as written"
                why = f"could not be looked up in DataHub, so it is {linked}: {failed[urn]}"
            elif urn not in known and urn in explicit:
                why = (
                    "is not a user or group in DataHub yet, so it is linked as written and shows once DataHub "
                    "has it: if it should be there already, check the owner in the file"
                )
            elif urn not in known:
                why = (
                    "is not a user or group in DataHub, so it is not linked: add it in DataHub or change the "
                    "owner in the file"
                )
                if urn.startswith("urn:li:corpuser:") and _bare_id(entry):
                    why += f" (for a group, write urn:li:corpGroup:{entry})"
            else:
                continue
            out.append(OwnerNotLinked(path, entry, why))
        out += [
            OwnerNotLinked(
                path,
                entry,
                "names no DataHub user or group, so it is not linked: write an email, a user id, or a "
                "urn:li:corpGroup:<id>",
            )
            for entry in f["unnamed"]
        ]
    _take_off(graph, set(left_out) | (bare & set(failed)))
    # The OKF import looks a bare id up itself, so only what DataHub said it lacks is kept from it.
    graph["owners_left_out"] = left_out
    return out


def _take_off(graph: dict[str, Any], drop: set[str]) -> None:
    """Remove `drop` from the owners of every document, metric and semantic model in the plan."""
    if not drop:
        return
    for item in [
        *(graph.get("docs") or {}).values(),
        *(graph.get("metrics") or []),
        *(graph.get("models") or []),
    ]:
        if item.get("owners"):
            item["owners"] = [o for o in item["owners"] if o not in drop]


# The source ctx gives an owner it adds from CODEOWNERS when the repo's URL is unknown; with it, the URL of the
# CODEOWNERS file. Either way it ends with CODEOWNERS, which is how `from_codeowners` knows it.
CODEOWNERS_SOURCE = "CODEOWNERS"


def from_codeowners(owner: Any) -> bool:
    """Whether a DataHub Owner is one ctx added from CODEOWNERS (its source: SOURCE_CONTROL, at a CODEOWNERS)."""
    source = getattr(owner, "source", None)
    return (
        source is not None
        and str(getattr(source, "type", "")) == "SOURCE_CONTROL"
        and str(getattr(source, "url", "") or "").endswith("CODEOWNERS")
    )


def _github_why(why: str, inherited: bool) -> str:
    return f"(from CODEOWNERS) {why}" if inherited else why


def github_owners(
    graph: dict[str, Any],
    run_gql: Any,
    explicit: dict[str, str] | None = None,
    cache: codeowners.Cache | None = None,
) -> list[OwnerNotLinked]:
    """Look up the GitHub owners the plan names (`graph["github_owners"]`: `@user`, `@org/team`, and for a page
    that names no owner, every entry CODEOWNERS gives it) as DataHub users and groups (`codeowners.resolve`, with
    `owners.map` from ctx.yaml as `explicit`; `cache` shared with `eval_owners`).

    A page's own `@` entries join its `owners`, as written there. CODEOWNERS' owners go to `codeowners_owners`:
    ctx adds them to the document unattributed and never removes one (a CODEOWNERS change removes no one, and an
    owner a person added in DataHub is never claimed by the file). What the entries resolved to, and which lookups
    failed, are kept as `graph["github_resolved"]` and `graph["github_errored"]` for the OKF import
    (`effective_owners`). Returns one item per file and entry that resolves to no one, with why."""
    files: dict[str, list[str]] = graph.get("github_owners") or {}
    inherited = set(graph.get("codeowners") or [])
    found, why, errored = codeowners.resolve(
        {e for v in files.values() for e in v}, run_gql, explicit, cache
    )
    graph["github_resolved"] = found
    graph["github_errored"] = sorted(errored)
    out: list[OwnerNotLinked] = []
    for path, entries in sorted(files.items()):
        doc = (graph.get("docs") or {}).get(path)
        urns = {found[e] for e in entries if e in found}
        if doc is not None and path in inherited:
            doc["codeowners_owners"] = sorted(urns)
        elif doc is not None:
            doc["owners"] = sorted(set(doc.get("owners") or []) | urns)
        out += [
            OwnerNotLinked(path, e, _github_why(why[e], path in inherited))
            for e in entries
            if e in why
        ]
    return out


def eval_owners(
    evals: list[Any],
    repo: Repo,
    run_gql: Any,
    explicit: dict[str, str] | None = None,
    cache: codeowners.Cache | None = None,
) -> tuple[list[Any], list[OwnerNotLinked]]:
    """The evals with their GitHub owners looked up as `github_owners` does for pages: an eval whose `owners`
    names no one takes CODEOWNERS' for its file; its `@` entries otherwise. Each owner found is added to
    `owners_checked`, which the deploy hook adds to the eval in DataHub (it only adds); each entry that resolves to
    no one is returned, with why. `owners_codeowners` keeps only the CODEOWNERS entries found: the deploy adds no
    other, so an access check must not count them."""
    rules = codeowners.load(repo)[1]
    wanted: dict[str, tuple[list[str], bool]] = {}
    for e in evals:
        path = repo.prefix + e.path
        if _names_owners(e):
            wanted[e.id] = (list(e.owners_github), False)
        else:
            wanted[e.id] = (codeowners.owners_for(rules, path), True)
    found, why, _ = codeowners.resolve(
        {x for entries, _ in wanted.values() for x in entries}, run_gql, explicit, cache
    )
    out, problems = [], []
    for e in evals:
        entries, inherited = wanted[e.id]
        urns = [found[x] for x in entries if x in found]
        if inherited and e.owners_codeowners:
            e = replace(
                e, owners_codeowners=tuple(x for x in e.owners_codeowners if x in found)
            )
        out.append(
            replace(e, owners_checked=tuple(dict.fromkeys([*e.owners_checked, *urns])))
            if urns
            else e
        )
        problems += [
            OwnerNotLinked(repo.prefix + e.path, x, _github_why(why[x], inherited))
            for x in entries
            if x in why
        ]
    return out, problems


def _names_owners(e: Any) -> bool:
    """Whether an eval (deploy_evals.DeployEval) names an owner of its own; one that does not takes CODEOWNERS'."""
    return bool(e.owners_checked or e.owners_unnamed or e.owners_github)


@dataclass
class Ownerless:
    """What the CODEOWNERS entries that govern a deploy's pages and evals resolve to. `pages`, `evals` (paths from
    the git repo root): those that publish with no owners, as no entry CODEOWNERS gives them names a DataHub user
    or group; `entries`: those files' entries (placeholders left out), for `owners.map`. `unresolved`: every entry
    (placeholders left out) that names no DataHub user or group, with why, and `governs`: the pages and evals each
    of those is given by CODEOWNERS, which get no owner from it. `errored`: entries whose lookup failed.
    `looked_up`: every entry looked up (placeholders left out)."""

    pages: list[str] = field(default_factory=list)
    evals: list[str] = field(default_factory=list)
    entries: list[str] = field(default_factory=list)
    unresolved: dict[str, str] = field(default_factory=dict)
    governs: dict[str, list[str]] = field(default_factory=dict)
    errored: list[str] = field(default_factory=list)
    looked_up: list[str] = field(default_factory=list)

    def line(self) -> str | None:
        """`N pages publish with no owners: CODEOWNERS entries ... name no DataHub user or group; map them ...`."""
        if not (self.pages or self.evals):
            return None
        return codeowners.ownerless_line(len(self.pages), len(self.evals), self.entries)

    def as_json(self) -> dict[str, Any]:
        return {
            "pages": self.pages,
            "evals": self.evals,
            "entries": self.entries,
            "unresolved": [
                {"entry": e, "why": why, "governs": self.governs.get(e, [])}
                for e, why in sorted(self.unresolved.items())
            ],
            "errored": self.errored,
            "looked_up": self.looked_up,
        }


def codeowners_ownerless(
    repo: Repo,
    evals: Iterable[Any],
    run_gql: Any,
    explicit: dict[str, str] | None = None,
    cache: codeowners.Cache | None = None,
) -> Ownerless:
    """The pages a deploy of `repo` publishes (init's held-back starters left out) and the `evals` it publishes
    (deploy_evals.DeployEval) whose owners come from CODEOWNERS, with their entries looked up as `github_owners`
    and `eval_owners` look them up (`codeowners.resolve`, sharing `cache`, so a deploy asks nothing twice).
    Raises as `codeowners.resolve` does when every lookup fails."""
    rules = codeowners.load(repo)[1]
    governed: dict[str, list[str]] = {}
    for p in _published_pages(repo):
        path = repo.prefix + p.path
        if not names_owners(p.fm.get("owners")) and not starters.placeholder(
            p.fm, p.body
        ):
            governed[path] = codeowners.owners_for(rules, path)
    pages = set(governed)
    for e in evals:
        if not _names_owners(e):
            path = repo.prefix + e.path
            governed[path] = codeowners.owners_for(rules, path)
    found, why, errored = codeowners.resolve(
        {e for v in governed.values() for e in v}, run_gql, explicit, cache
    )
    files, entries = codeowners.ownerless(governed, found, errored)
    unresolved = {
        e: w
        for e, w in sorted(why.items())
        if e not in errored and not codeowners.placeholder_entry(e)
    }
    return Ownerless(
        pages=[f for f in files if f in pages],
        evals=[f for f in files if f not in pages],
        entries=entries,
        unresolved=unresolved,
        governs={
            e: sorted(p for p, v in governed.items() if e in v) for e in unresolved
        },
        errored=sorted(errored),
        looked_up=sorted(
            {
                e
                for v in governed.values()
                for e in v
                if not codeowners.placeholder_entry(e)
            }
        ),
    )


class LocalGitClient:
    """The GitHub API calls the documents source makes, answered from a local clone at one commit."""

    def __init__(self, repo_path: str, ref: str, prefix: str = ""):
        self.repo_path, self.ref, self.prefix = repo_path, ref, prefix
        self.repo = Repo(Path(repo_path), ref, prefix)
        self.last_api_error = None
        self.last_file: tuple[str, str] | None = None
        # Every index.md in the tree, listed or not: the source finds OKF bundles by their okf_version.
        self.index_file_paths: set[str] = set()

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", self.repo_path, *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def list_matching_files(
        self, owner_repo: str, branch: str, path_prefix: str, extensions: list[str]
    ) -> tuple[list[Any], bool]:
        from datahub.ingestion.source.repository_documents.client import (
            RepositoryFileInfo,
        )

        exts = tuple(e.lower() for e in extensions)
        prefix = path_prefix.strip("/")
        out = []
        self.index_file_paths = set()
        # <mode> blob <sha> <size>\t<path>; the blob sha is the one GitHub's tree API reports.
        for line in self._git("ls-tree", "-r", "-l", self.ref).splitlines():
            meta, path = line.split("\t", 1)
            _, kind, sha, size = meta.split()
            if kind == "blob" and posixpath.basename(path) == "index.md":
                self.index_file_paths.add(path)
            if kind != "blob" or not path.lower().endswith(exts):
                continue
            if prefix and not path.startswith(prefix + "/"):
                continue
            rel = path[len(self.prefix) :]
            # A skill bundle publishes as an agentSkill (`deploy_skills`), never as documents.
            if (
                not publishable(path, self.prefix)
                or self.repo.excluded(rel)
                or self.repo.in_skill(rel)
            ):
                continue
            out.append(RepositoryFileInfo(path=path, size=int(size), sha=sha))
        return out, False

    def fetch_file_content(
        self, owner_repo: str, file_path: str, branch: str
    ) -> str | None:
        content = self.show(self.ref, file_path)
        # The source fetches a file, then decides whether to skip it; the drift check needs that file.
        self.last_file = (file_path, content) if content is not None else None
        return content

    def show(self, ref: str, file_path: str) -> str | None:
        try:
            return self._git("show", f"{ref}:{file_path}")
        except subprocess.CalledProcessError:
            return None

    def get_latest_commit_sha(self, owner_repo: str, branch: str) -> str:
        return self._git("rev-parse", self.ref).strip()


def _okf_owners_for_import(
    frontmatter: Any,
    file_path: str,
    github: dict[str, Any] | None,
    left_out: frozenset[str],
) -> Any:
    """The frontmatter handed to the connector's OKF import, with ctx's owners: each `@` entry replaced by the
    DataHub owner it resolved to (`effective_owners`; CODEOWNERS' owners ctx adds itself), and the owners
    `check_owners` left out and the placeholders (`TODO(owner)`) dropped. The import links an email or URN without asking DataHub and would log a
    placeholder as an unresolved value; `raw` keeps every entry. The same frontmatter when nothing changes."""
    if github:
        value = frontmatter.values.get("owners")
        owners = effective_owners(value, file_path, github)
        if owners is not value:
            frontmatter = replace(
                frontmatter, values={**frontmatter.values, "owners": owners}
            )
    if "owners" in frontmatter.values:
        owners = frontmatter.values["owners"]
        kept = without_owners(owners, left_out)
        if kept is not owners:
            frontmatter = replace(
                frontmatter, values={**frontmatter.values, "owners": kept}
            )
    return frontmatter


def _source_class() -> Any:
    from datahub.ingestion.source.github_documents.github_documents_config import (
        GitHubDocumentsSourceConfig,
    )
    from datahub.ingestion.source.github_documents.github_documents_source import (
        GitHubDocumentsSource,
    )

    class LocalGitHubDocumentsConfig(GitHubDocumentsSourceConfig):
        local_path: str
        ref: str = "HEAD"
        context_prefix: str = ""
        graph: dict = {}
        keep_edits: bool = False
        keep_paths: list[str] = []
        proposed_paths: list[str] = []
        contract_envs: dict[str, str] | None = None

    class _Source(GitHubDocumentsSource):
        """DataHub's GitHub documents source, reading a local clone; frontmatter becomes title and properties."""

        @classmethod
        def create(cls, config_dict: dict, ctx: Any) -> "_Source":
            return cls(LocalGitHubDocumentsConfig.model_validate(config_dict), ctx)

        def _create_client(self) -> Any:
            # The connector's client calls, answered from git.
            config: Any = self.config
            return LocalGitClient(config.local_path, config.ref, config.context_prefix)

        def __init__(self, config: Any, ctx: Any):
            super().__init__(config, ctx)
            self.graph: dict[str, Any] = config.graph
            self._owners_left_out = frozenset(self.graph.get("owners_left_out") or ())
            self._github = (
                {
                    "resolved": self.graph["github_resolved"],
                    "errored": frozenset(self.graph.get("github_errored") or ()),
                }
                if self.graph.get("github_resolved") is not None
                else None
            )
            # Pages whose GitHub owners could not all be looked up this run (every page with some, when none
            # could): their owner drift is not reported.
            github_files: dict[str, list[str]] = self.graph.get("github_owners") or {}
            errored = set(self.graph.get("github_errored") or ())
            self._github_unsure = frozenset(
                p
                for p, entries in github_files.items()
                if self._github is None or errored & set(entries)
            )
            # The owners this file's document gets added, unattributed, after the page (`_emit_file_document`).
            self._owner_patch: tuple[str, list[str], set[str]] | None = None
            self.drift = Drift(
                keep_all=config.keep_edits,
                keep_paths=frozenset(config.keep_paths),
                proposed_paths=frozenset(config.proposed_paths),
            )
            self._info: Any = None  # the DocumentInfo read for the file being decided
            self.lifecycle = lc.Report()
            self._certs = Certifications(
                self.ctx.graph, self.lifecycle, getattr(config, "repository", None)
            )
            # Every document the run publishes: the repo's root, each folder and each file, as {path, urn, kind}.
            self.documents: list[dict[str, str]] = []
            # file -> each link or value DataHub's SDK refused, as `<kind> <urn>: <why>`: the page publishes without
            # it.
            self.links_not_written: dict[str, list[str]] = {}

        def _map_okf(self, frontmatter: Any, **kwargs: Any) -> Any:
            """The OKF import, handed the page's owners as ctx publishes them (`_okf_owners_for_import`)."""
            frontmatter = _okf_owners_for_import(
                frontmatter,
                str(kwargs.get("file_path") or ""),
                self._github,
                self._owners_left_out,
            )
            return super()._map_okf(frontmatter, **kwargs)

        def _edges(self, path: str) -> dict[str, Any]:
            return (self.graph.get("docs") or {}).get(path) or {}

        def _should_skip_unchanged_file(
            self, document_urn: str, *args: Any, **kwargs: Any
        ) -> bool:
            skip = bool(
                super()._should_skip_unchanged_file(document_urn, *args, **kwargs)
            )
            self._info = None
            current = self.client.last_file  # type: ignore[attr-defined]
            fields = ["content"] if self._edited_in_datahub(document_urn) else []
            # Every page, so values added in DataHub are listed whatever else changed. A file that changed is
            # rewritten anyway, and the difference may be the repo's own change, so only an unchanged file's
            # tags, owners and terms count as changed in DataHub.
            changed = self._metadata_drift(
                document_urn, bool(kwargs.get("is_okf_concept"))
            )
            if skip:
                fields += changed
                missing = (
                    []
                    if kwargs.get("is_okf_concept") or current is None
                    else self._owners_missing(document_urn)
                )
                if missing:
                    # Owners of the file DataHub lacks (one created since): a deploy writes them with the page,
                    # unless this run keeps the page.
                    fields.append("owners")
                    owners = {"only_in_repo": missing, "only_in_datahub": []}
                    self.drift.values.setdefault(current[0], {})["owners"] = owners
            # Owners CODEOWNERS gives the page that DataHub lacks: not an edit made in DataHub, only not deployed
            # yet (the first deploy after an upgrade adds them), so they never count as drift.
            co_missing = (
                self._codeowners_missing(document_urn)
                if skip and current is not None
                else []
            )
            if fields and current is not None:
                return self._keep_edit(current[0], skip, fields)
            matched = current is not None and current[0] in self.drift.matches
            if (not skip or co_missing) and current is not None and not matched:
                self.drift.not_deployed.append(current[0])
            if co_missing:
                return False
            # An unchanged page is still rewritten when the policy now publishes or holds it differently, or
            # when the repo now links it to something DataHub does not have (a table template added later); a
            # page whose file took DataHub's edit is rewritten so the deploy records it.
            return (
                skip
                and not matched
                and not self._state_differs(document_urn)
                and not self._links_differ(document_urn)
            )

        def _current_info(self, document_urn: str) -> Any:
            """The document's DocumentInfo in DataHub, or None when it cannot be read."""
            from datahub.metadata.schema_classes import DocumentInfoClass

            if self._info is not None:
                return self._info
            if not self.ctx.graph:
                return None
            try:
                return self.ctx.graph.get_aspect(document_urn, DocumentInfoClass)
            except Exception:  # noqa: BLE001 - unreadable: the source's own change detection decides
                return None

        def _links_differ(self, document_urn: str) -> bool:
            """Whether the repo now links the document to an asset or document DataHub does not have.

            Links live in DocumentInfo, which the source writes only for a changed file, so a table template or
            identity map added later never reaches an unchanged page. Links added in DataHub alone do not count:
            like tags and owners added there, they are not a reason to rewrite the page.
            """
            current = self.client.last_file  # type: ignore[attr-defined]
            if not self.ctx.graph or current is None:
                return False
            info = self._current_info(document_urn)
            if info is None:
                return False
            edges = self._edges(current[0])
            have = {a.asset for a in getattr(info, "relatedAssets", None) or []} | {
                d.document for d in getattr(info, "relatedDocuments", None) or []
            }
            want = set(edges.get("related_assets") or []) | set(
                edges.get("related_documents") or []
            )
            # Never written (_build_document leaves it out), so never missing.
            want.discard(str(document_urn))
            return not want <= have

        def _owners_missing(self, document_urn: str) -> list[str]:
            """The owners a page the OKF import does not map names that its document in DataHub lacks.

            ctx writes such a page's owners with the document, which the source writes only for a changed file;
            an owner that DataHub had no user for when the page was published would otherwise never link. Owners
            added in DataHub alone do not count. (An OKF page's owners are the import's: `_metadata_drift`.)
            """
            from datahub.metadata.schema_classes import OwnershipClass

            current = self.client.last_file  # type: ignore[attr-defined]
            if not self.ctx.graph or current is None:
                return []
            want = set(self._edges(current[0]).get("owners") or [])
            if not want:
                return []
            try:
                aspect = self.ctx.graph.get_aspect(document_urn, OwnershipClass)
            except Exception:  # noqa: BLE001 - unreadable: the source's own change detection decides
                return []
            have = {o.owner for o in getattr(aspect, "owners", None) or []}
            return sorted(want - have)

        def _codeowners_missing(self, document_urn: str) -> list[str]:
            """The owners CODEOWNERS gives the page (`codeowners_owners`) that its document in DataHub lacks."""
            from datahub.metadata.schema_classes import OwnershipClass

            current = self.client.last_file  # type: ignore[attr-defined]
            if not self.ctx.graph or current is None:
                return []
            want = set(self._edges(current[0]).get("codeowners_owners") or [])
            if not want:
                return []
            try:
                aspect = self.ctx.graph.get_aspect(document_urn, OwnershipClass)
            except Exception:  # noqa: BLE001 - unreadable: the source's own change detection decides
                return []
            have = {o.owner for o in getattr(aspect, "owners", None) or []}
            return sorted(want - have)

        def _state_differs(self, document_urn: str) -> bool:
            current = self.client.last_file  # type: ignore[attr-defined]
            if not self.ctx.graph or current is None:
                return False
            info = self._current_info(document_urn)
            if info is None:
                return False
            status = getattr(info, "status", None)
            state = getattr(status, "state", None)
            return state is not None and state != self._state(current[0], document_urn)

        def _state(self, path: str, document_urn: str) -> str:
            """PUBLISHED, or UNPUBLISHED for a page the policy holds back (unless certified in DataHub, not by ctx)."""
            held = (self._edges(path).get("lifecycle") or {}).get("held")
            if not held:
                return "PUBLISHED"
            # Only a certification made in DataHub overrides the policy; ctx grants none to a held-back page.
            if self._certs.certified(document_urn) and not self._certs.ctx_granted(
                document_urn
            ):
                if path not in self.lifecycle.kept_certified:
                    self.lifecycle.kept_certified.append(path)
                return "PUBLISHED"
            self.lifecycle.held[path] = held
            return "UNPUBLISHED"

        def _keep_edit(self, path: str, skip: bool, fields: list[str]) -> bool:
            """Whether to skip a page changed in DataHub: no (git wins), unless this run keeps the change."""
            current = self.client.last_file  # type: ignore[attr-defined]
            repo_page = page_view(*current) if current is not None else None
            self.drift.note(
                path,
                fields,
                self._info,
                repo_page,
                repo_changed=not skip,
                offset=text_offset(current[1]) if current is not None else 0,
            )
            if self.drift.keeps(path):
                if path not in self.drift.kept:
                    self.drift.kept.append(path)
            elif path in self.drift.proposed_paths:
                if path not in self.drift.proposed:
                    self.drift.proposed.append(path)
            else:
                if path not in self.drift.overwritten:
                    self.drift.overwritten.append(path)
                return False
            if not skip:
                # The source counts a skip as unchanged; this page changed in the repo.
                self.report.files_skipped_unchanged -= 1
            # Skipping keeps the document (stale removal and resurrection treat it as unchanged).
            return True

        def _metadata_drift(self, document_urn: str, okf_concept: bool) -> list[str]:
            """Governed list fields (tags, owners, terms) whose values in DataHub differ from the file."""
            current = self.client.last_file  # type: ignore[attr-defined]
            if not self.ctx.graph or current is None or not okf_concept:
                return []  # only an OKF concept's values are attributed to the file
            path, content = current
            try:
                # The OKF import's own parsing and resolution, so ctx expects exactly what deploy writes.
                from datahub.ingestion.source.repository_documents.okf_frontmatter import (
                    parse_okf_frontmatter,
                )
                from datahub.ingestion.source.repository_documents.report import (
                    RepositoryDocumentsSourceReport,
                )
                from datahub.metadata.schema_classes import (
                    GlobalTagsClass,
                    GlossaryTermsClass,
                    OwnershipClass,
                )
            except ImportError:
                return []
            # A report of its own: the source already warned about this file's frontmatter.
            fm = parse_okf_frontmatter(
                content, path=path, report=RepositoryDocumentsSourceReport()
            )
            if fm is None:
                return []
            ctx_added: set[str] = set()
            aspects = {
                "tags": (GlobalTagsClass, "tags", "tag"),
                "owners": (OwnershipClass, "owners", "owner"),
                "glossary_terms": (GlossaryTermsClass, "terms", "urn"),
            }
            expected: dict[str, tuple[set[str], bool]] = {}
            have: dict[str, list[tuple[str, Any]]] = {}
            for key, (cls, attr, name) in aspects.items():
                value = fm.values.get(key)
                if key == "owners":
                    value = effective_owners(value, path, self._github)
                try:
                    expected[key] = self._expected_values(value, key)
                    aspect = self.ctx.graph.get_aspect(document_urn, cls)
                except Exception:  # noqa: BLE001 - this key unreadable: say nothing about it
                    expected.pop(key, None)
                    continue
                values: list[Any] = getattr(aspect, attr) if aspect else []
                have[key] = [(getattr(v, name), v.attribution) for v in values]
                if key == "owners":
                    # Owners ctx added from CODEOWNERS, in any run: marked by their source, whatever this run's
                    # CODEOWNERS says of the page.
                    ctx_added = {o.owner for o in values if from_codeowners(o)}
            if path in self._github_unsure:
                # A CODEOWNERS lookup failed for this page this run: what its owners should be is unknown.
                expected.pop("owners", None)
                have.pop("owners", None)
            changed, added = metadata_drift(expected, have)
            # Owners CODEOWNERS gives the page are ctx's, added unattributed: not values added in DataHub.
            inherited = (
                set(self._edges(path).get("codeowners_owners") or []) | ctx_added
            )
            if inherited and "owners" in added:
                added["owners"] = [u for u in added["owners"] if u not in inherited]
                if not added["owners"]:
                    del added["owners"]
            if added:
                self.drift.added_in_datahub[path] = added
            if "owners" in added:
                self.drift.owners_from[path] = owners_source(
                    fm.values.get("owners"), path, self.graph
                )
            differ = value_diff(expected, have)
            if inherited and "owners" in differ:
                d = differ["owners"]
                d["only_in_datahub"] = [
                    u for u in d["only_in_datahub"] if u not in inherited
                ]
                if not d["only_in_datahub"] and not d["only_in_repo"]:
                    del differ["owners"]
            if differ:
                self.drift.values[path] = differ
            return changed

        def _expected_values(self, value: Any, key: str) -> tuple[set[str], bool]:
            """The URNs the OKF import writes for one key, and whether every entry resolved (as `map_okf`)."""
            from datahub.ingestion.source.repository_documents.okf_mapping import (
                resolve_reference,
            )

            if key == "owners":
                value = without_owners(value, self._owners_left_out)
            if value is None or (isinstance(value, str) and not value.strip()):
                entries: list[Any] = []
            elif isinstance(value, list):
                entries = value
            else:
                entries = [value]
            resolved: set[str] = set()
            complete = True
            for entry in entries:
                urn = None
                if isinstance(entry, str) and entry.strip():
                    try:
                        urn = resolve_reference(
                            entry.strip(),
                            key,  # type: ignore[arg-type]
                            self.ctx,
                            self._okf_lookup_cache,
                        )
                    except Exception:  # noqa: BLE001 - as the import: an entry that fails is unresolved
                        urn = None
                if urn is None:
                    complete = False
                else:
                    resolved.add(urn)
            return resolved, complete

        def _edited_in_datahub(self, document_urn: str) -> str | None:
            """The page's path when DataHub's copy was edited since ctx published it."""
            from datahub.metadata.schema_classes import DocumentInfoClass

            current = self.client.last_file  # type: ignore[attr-defined]
            if not self.ctx.graph or current is None:
                return None
            path, content = current
            try:
                info = self.ctx.graph.get_aspect(document_urn, DocumentInfoClass)
            except Exception:  # noqa: BLE001 - unreadable: the source's own change detection decides
                return None
            if info is None:
                return None
            self._info = info
            if took_datahub_edit(path, content, info, self.client.show):  # type: ignore[attr-defined]
                self.drift.matches.append(path)
                return None
            edited = edited_in_datahub(path, content, info, self.client.show)  # type: ignore[attr-defined]
            if edited is None:
                self.drift.no_baseline.append(path)
            return path if edited else None

        def _build_document(
            self,
            doc_id: str,
            title: str,
            text: str,
            owner_repo: str,
            branch: str,
            repo_path: str,
            parent_document: str | None,
            custom_properties: dict[str, str],
            is_directory: bool = False,
        ) -> Any:
            from datahub.ingestion.source.repository_documents.source import (
                compute_file_content_hash,
            )

            current = self.client.last_file  # type: ignore[attr-defined]
            # The source hands an OKF concept over as its body alone; it maps the frontmatter itself.
            okf = bool(current and current[0] == repo_path and current[1] != text)
            if okf:
                fm = split_frontmatter(current[1])[0]  # type: ignore[index]
            else:
                fm, body = split_frontmatter(text)
                if fm is not None:
                    text = body
                    # content_hash is the hash of the text DataHub holds (the sync-back contract).
                    custom_properties = {
                        **custom_properties,
                        "content_hash": compute_file_content_hash(text),
                    }
            if fm is not None:
                title = str(fm.get("title") or fm.get("name") or title)
                custom_properties = {**custom_properties, **fm_properties(fm)}
            custom_properties = {
                **custom_properties,
                PUBLISHED_HASH_KEY: published_hash(title, text),
            }
            doc = super()._build_document(
                doc_id,
                title,
                text,
                owner_repo,
                branch,
                repo_path,
                parent_document,
                custom_properties,
                is_directory=is_directory,
            )
            edges = self._edges(repo_path)
            if self._state(repo_path, str(doc.urn)) == "UNPUBLISHED":
                doc.unpublish()
            # The plan leaves out a page's links to itself, by the URN it gives each page. The source can still
            # resolve a page to another document (one DataHub already has for its source id), so it is checked
            # again against the URN this document is written at.
            related_documents = []
            for u in edges.get("related_documents") or []:
                if u == str(doc.urn):
                    self.links_not_written.setdefault(repo_path, []).append(
                        f"related document {u}: the page itself"
                    )
                else:
                    related_documents.append(u)
            self._link(
                repo_path,
                "related asset",
                doc.set_related_assets,
                edges.get("related_assets"),
            )
            self._link(
                repo_path,
                "related document",
                doc.set_related_documents,
                related_documents,
            )
            # For an OKF concept the source writes owners, tags and terms from the same keys, attributed to the
            # file; writing them here too would add unattributed copies that sync-back reads as DataHub edits.
            if not okf:
                self._link(
                    repo_path, "glossary term", doc.set_terms, edges.get("terms")
                )
            # Owners are only added, as a patch after the page (`_emit_file_document`), so an owner a person added
            # in DataHub stays: the page's own (when the OKF import does not map it) and CODEOWNERS', which are
            # never attributed to the file.
            adds = [] if okf else list(edges.get("owners") or [])
            adds += [u for u in edges.get("codeowners_owners") or [] if u not in adds]
            good = []
            for urn in adds:
                why = unparseable_urn(urn)
                if why or not urn.startswith(("urn:li:corpuser:", "urn:li:corpGroup:")):
                    self.links_not_written.setdefault(repo_path, []).append(
                        f"owner {urn}: {why or 'not a user or group'}"
                    )
                else:
                    good.append(urn)
            self._owner_patch = (
                (str(doc.urn), good, set(edges.get("codeowners_owners") or []))
                if good
                else None
            )
            if edges.get("domain"):
                self._link(
                    repo_path,
                    "domain",
                    lambda d: doc.set_domain(d[0]),
                    [edges["domain"]],
                )
            return doc

        def _emit_file_document(self, *args: Any, **kwargs: Any) -> Any:
            """The file's document, then the owners it gets added (`_build_document`), as one patch: add-only."""
            from datahub.ingestion.api.workunit import MetadataWorkUnit
            from datahub.metadata.schema_classes import (
                OwnerClass,
                OwnershipSourceClass,
                OwnershipSourceTypeClass,
                OwnershipTypeClass,
            )
            from datahub.specific.document import DocumentPatchBuilder

            self._owner_patch = None
            yield from super()._emit_file_document(*args, **kwargs)
            if self._owner_patch is None:
                return
            urn, owners, inherited = self._owner_patch
            self._owner_patch = None
            patch = DocumentPatchBuilder(urn)
            marked = OwnershipSourceClass(
                type=OwnershipSourceTypeClass.SOURCE_CONTROL,
                url=str(self.graph.get("codeowners_url") or CODEOWNERS_SOURCE),
            )
            for o in owners:
                patch.add_owner(
                    OwnerClass(
                        owner=o,
                        type=OwnershipTypeClass.TECHNICAL_OWNER,
                        # Recognisable later as ctx's from CODEOWNERS, whatever CODEOWNERS then says.
                        source=marked if o in inherited else None,
                    )
                )
            for i, mcp in enumerate(patch.build()):
                yield MetadataWorkUnit(id=f"{urn}-ctx-owners-{i}", mcp_raw=mcp)

        def _link(
            self, path: str, kind: str, setter: Callable[[Any], Any], urns: Any
        ) -> None:
            """`setter(urns)`, leaving out each URN the SDK refuses (it raises, and one bad page would stop the
            whole deploy): each is listed for the page as `<kind> <urn>: <why>`, and the page publishes without
            it. The plan already leaves out an asset URN DataHub cannot read; this is the backstop."""
            from datahub.errors import SdkUsageError
            from datahub.utilities.urns.error import InvalidUrnError

            if not urns:
                return
            good = []
            for urn in urns:
                try:
                    setter([urn])
                except (SdkUsageError, InvalidUrnError) as e:
                    self.links_not_written.setdefault(path, []).append(
                        f"{kind} {urn}: {str(e)[:200]}"
                    )
                else:
                    good.append(urn)
            if good:
                setter(good)

        def _resolve_document_identity(
            self,
            source_id: str,
            owner_repo: str,
            path: str,
            *,
            is_directory: bool = False,
        ) -> tuple[str, str]:
            # A page keeps the document the identity map pins it to: a moved page's (`backlink`, written by
            # `ctx check --fix`) and an adopted one's (`adopted`, written by `ctx import datahub` and `ctx
            # reconcile`), so the page replaces that document instead of publishing beside it.
            edges = (self.graph.get("docs") or {}).get(path) or {}
            urn = str(edges.get("urn") or "")
            if (
                not is_directory
                and edges.get("identity") in ("backlink", "adopted")
                and urn.startswith("urn:li:document:")
            ):
                found = urn[len("urn:li:document:") :], urn
            else:
                found = super()._resolve_document_identity(
                    source_id, owner_repo, path, is_directory=is_directory
                )
            self.documents.append(
                {
                    "path": path,
                    "urn": str(found[1]),
                    "kind": "folder" if is_directory else "page",
                }
            )
            return found  # type: ignore[no-any-return]

        def _emit_repo_root_document(self, *args: Any, **kwargs: Any) -> Any:
            yield from super()._emit_repo_root_document(*args, **kwargs)
            urn = self._source_id_to_urn.get(self._repo_root_source_id or "")
            if urn:
                self.documents.append({"path": "", "urn": str(urn), "kind": "root"})

        def get_workunits_internal(self) -> Any:
            yield from super().get_workunits_internal()
            # Skills are written after the pipeline (`deploy_skills.write`); their URNs join this run's state, so
            # a skill removed from the repo is soft-deleted as a removed page is. None on a DataHub without them.
            for urn in self.graph.get("skill_state_urns") or []:
                self.stale_entity_removal_handler.add_entity_to_state("agentSkill", urn)
            # Emitted on every run, unchanged or not, so stale removal keeps them while their page exists.
            yield from _metric_workunits(self.graph)
            # Data contracts, built by DataHub's `odcs` source, on every run as metrics are.
            yield from self._contract_workunits()
            # The source skips files it already published, edges and all; a domain linked after a page was
            # published (`ctx reconcile --write`) would never reach it. The domain is its own aspect, so it is
            # written for every page on every run without touching the document.
            yield from _domain_workunits(self.graph)
            # Certification follows the stamps whether or not the page changed. It is decided here and written
            # after the pipeline (Certifications.write): DataHub rejects a whole batch over one refused write.
            self._certs.plan(self.graph, self._last_change, self._last_metric_change)

        def _contract_workunits(self) -> Any:
            """Each contract the plan lists, as DataHub's `odcs` source builds it from the file at the deployed
            commit: the logical datasets, their schemas and assertions, and the data contract. What the source
            reports (a value it could not map, an owner it could not resolve) is reported here."""
            contracts = self.graph.get("contracts") or []
            if not contracts:
                return
            try:
                from datahub.ingestion.source.odcs.odcs_config import (
                    ODCSSourceConfig,
                    ServerMapping,
                )
                from datahub.ingestion.source.odcs.odcs_source import (
                    ODCSSource,
                    _load_contract_yaml,
                )
            except ImportError as missing:
                # A failure, not a warning: stale removal skips a run with failures, so what an earlier deploy
                # published stays.
                self.report.failure(
                    title="Data contracts not published",
                    message="DataHub's odcs source could not load; install datahub-context[deploy]",
                    context=str(missing),
                )
                return
            odcs = odcs_source(
                ODCSSource,
                ODCSSourceConfig,
                self.config.local_path,  # type: ignore[attr-defined]
                self.ctx,
            )
            ref = self.config.ref  # type: ignore[attr-defined]
            envs = self.config.contract_envs  # type: ignore[attr-defined]
            # contract -> why DataHub has nothing new from it this run
            skipped: dict[str, str] = {}
            for c in contracts:
                path = c["path"]
                text = self.client.show(ref, path)  # type: ignore[attr-defined]
                doc = _load_contract_yaml(text) if text is not None else None
                if not isinstance(doc, dict):
                    skipped[path] = f"not a contract at {ref}"
                    continue
                emitted = 0
                try:
                    if envs is not None:
                        # Per contract: the same server name can be dev in one contract and prod in another. The
                        # source reads the setting each time it binds a contract's table.
                        odcs.config.server_overrides = [
                            ServerMapping(server=server, env=env)
                            for server, env in contract_envs.overrides(doc, envs)
                        ]
                    for wu in odcs._process_document(
                        doc, source_uri=path, source_file=posixpath.basename(path)
                    ):
                        emitted += 1
                        yield wu
                except Exception as e:  # noqa: BLE001 - as DataHub's own loop: one contract never stops the rest
                    skipped[path] = (
                        f"DataHub's odcs source failed on it: {type(e).__name__}: {e}"
                    )
                    continue
                if not emitted:
                    skipped[path] = (
                        "DataHub's odcs source skipped it (its warnings say why)"
                    )
            yield from odcs._emit_data_product_output_ports()
            for path, why in skipped.items():
                # A failure: stale removal then keeps what an earlier deploy published for the contract.
                self.report.failure(
                    title="Data contract not published", message=why, context=path
                )
            longest_first = sorted(
                (c["path"] for c in contracts), key=len, reverse=True
            )
            for level, entries in (
                ("warning", odcs.report.warnings),
                ("failure", odcs.report.failures),
            ):
                for entry in entries:
                    getattr(self.report, level)(
                        title=entry.title,
                        message=entry.message,
                        context=", ".join(entry.context),
                    )
                    # Listed with the published contract it is about, as a page's refused links are.
                    for where in entry.context:
                        about = _contract_of(where, longest_first)
                        if about and about[0] not in skipped:
                            self.links_not_written.setdefault(about[0], []).append(
                                f"{entry.title}: {about[1]}"
                            )

        @property
        def certifications(self) -> "Certifications":
            return self._certs

        def _last_change(self, path: str) -> "lc.Change | None":
            git = self.client._git  # type: ignore[attr-defined]
            show = self.client.show  # type: ignore[attr-defined]
            try:
                return lc.last_change(git, show, self.client.ref, path, page_view)  # type: ignore[attr-defined]
            except subprocess.CalledProcessError:
                return None

        def _last_metric_change(self, path: str, name: str) -> "lc.Change | None":
            """The last change to one metric's definition in a semantic model file."""
            git = self.client._git  # type: ignore[attr-defined]
            show = self.client.show  # type: ignore[attr-defined]

            def view(p: str, text: str) -> tuple[str, str]:
                return ossie.metric_view(ossie.model_metric(text, p, name))

            try:
                return lc.last_change(git, show, self.client.ref, path, view)  # type: ignore[attr-defined]
            except subprocess.CalledProcessError:
                return None

    return _Source


CERT_TYPE_QUERY = '{ __type(name: "Certification") { name } }'
# Asked per entity type, so a repo with only pages never names Metric: a DataHub whose GraphQL has no Metric type
# still certifies pages.
CERT_QUERY = """query($urns: [String!]!) {
  entities(urns: $urns) { urn ... on %s { exists certification { status lastModified actor source note } } }
}"""
ME_QUERY = "{ me { corpUser { urn } } }"
USERS_QUERY = """query($urns: [String!]!) { entities(urns: $urns) { urn ... on CorpUser { exists } } }"""
USER_BY_EMAIL_QUERY = """query($email: String!) {
  searchAcrossEntities(input: {types: [CORP_USER], query: "*", count: 2,
    orFilters: [{and: [{field: "email", values: [$email]}]}]}) { total searchResults { entity { urn } } }
}"""
# DataHub's privilege for writing the `certification` aspect, granting or clearing; editing the entity is not enough.
CERTIFY_PRIVILEGE = "CERTIFY_ENTITY"
CERTIFY_FIX = "Certify (CERTIFY_ENTITY) on documents"


@dataclass(frozen=True)
class _Kind:
    """What ctx certifies: a page's Document or a Metric. One place says how each is named to DataHub."""

    entity_type: str  # the MCP's entityType
    graphql_type: str  # the GraphQL type a query fragment names
    resource_type: str  # getGrantedPrivileges' EntityType
    noun: str  # in a reason: "the page's", "the metric's"
    fix: str  # the privilege to grant


_DOCUMENT = _Kind("document", "Document", "DOCUMENT", "page", CERTIFY_FIX)
_METRIC = _Kind(
    "metric", "Metric", "METRIC", "metric", "Certify (CERTIFY_ENTITY) on metrics"
)


def kind_of(urn: str) -> _Kind:
    return _METRIC if urn.startswith("urn:li:metric:") else _DOCUMENT


def certify_fix(urn: str) -> str:
    return kind_of(urn).fix


def granted_many(
    run_gql: Any, actor: str, urns: list[str], step: int = 25
) -> dict[str, bool | None]:
    """Whether DataHub grants `actor` CERTIFY_ENTITY on each document or metric (None: it did not say), asked
    `step` at a time with aliased `getGrantedPrivileges`, one entity type per request so a server that refuses one
    type's question still answers for the other. Raises when DataHub cannot be asked."""
    out: dict[str, bool | None] = {}
    by_kind: dict[str, list[str]] = {}
    for u in urns:
        by_kind.setdefault(kind_of(u).resource_type, []).append(u)
    chunks = [
        group[i : i + step]
        for group in by_kind.values()
        for i in range(0, len(group), step)
    ]
    for chunk in chunks:
        heads = ", ".join(
            f"$i{n}: GetGrantedPrivilegesInput!" for n in range(len(chunk))
        )
        body = " ".join(
            f"p{n}: getGrantedPrivileges(input: $i{n}) {{ privileges }}"
            for n in range(len(chunk))
        )
        variables = {
            f"i{n}": {
                "actorUrn": actor,
                "resourceSpec": {
                    "resourceType": kind_of(u).resource_type,
                    "resourceUrn": u,
                },
            }
            for n, u in enumerate(chunk)
        }
        data = run_gql(f"query ctxCertify({heads}) {{ {body} }}", variables) or {}
        for n, u in enumerate(chunk):
            names = (data.get(f"p{n}") or {}).get("privileges")
            out[u] = None if names is None else CERTIFY_PRIVILEGE in names
    return out


class Certifications:
    """DataHub's certification of each document, read once, and the writes the lifecycle policy calls for.

    Certification exists on DataHub Cloud only; on a server without it everything here is a no-op and each page
    with a human stamp says why. ctx certifies through the aspect with source INGESTION (a source system that
    carries its own certification signal) and a note naming the stamp, so it can tell its own grants from
    certifications made in DataHub. DataHub records a certification as made by whoever writes it: the deploy
    token's user, with the stamp's person in the note. That person must be a DataHub user (IDENTITY_FORMS), and the
    token needs CERTIFY_ENTITY on the document. Every page with a stamp that is not certified gets a reason.
    """

    def __init__(self, graph: Any, report: lc.Report, repo: str | None = None):
        self.graph, self.report = graph, report
        self.repo = repo  # owner/name, for the command that replaces CI's token
        self._supported: bool | None = None
        self._by_urn: dict[str, dict[str, Any] | None] = {}
        self._writer: str | None = None
        self._writer_read = False
        self._people: dict[str, tuple[str | None, str | None]] = {}
        self.actions: list[CertAction] = []
        self._edges: dict[str, dict[str, Any]] = {}
        # How long `write` waits for this run's new documents to be readable (DataHub writes them asynchronously).
        self.wait_seconds, self.poll_seconds = 20.0, 1.0
        self.sleep: Callable[[float], None] = time.sleep
        self._exists: dict[
            str, bool
        ] = {}  # whether the document existed before this run
        # Why no metric is certified this run: DataHub would not say how its metrics are certified (an older
        # GraphQL without Metric). Pages are unaffected.
        self.metrics_unreadable: str | None = None

    def supported(self) -> bool:
        if self._supported is None:
            if self.graph is None:
                self._supported, why = False, "no DataHub connection"
            else:
                try:
                    found = (self.graph.execute_graphql(CERT_TYPE_QUERY) or {}).get(
                        "__type"
                    )
                    self._supported, why = (
                        bool(found),
                        "this DataHub has no certification",
                    )
                except Exception as exc:  # noqa: BLE001 - reported, deploy goes on
                    self._supported, why = (
                        False,
                        f"could not read certification support: {exc}",
                    )
            if not self._supported:
                self.report.unsupported = why
        return self._supported

    def load(self, urns: list[str]) -> None:
        missing = [u for u in urns if u not in self._by_urn]
        if not missing or not self.supported():
            return
        for kind in (_DOCUMENT, _METRIC):
            todo = [u for u in missing if kind_of(u) is kind]
            for i in range(0, len(todo), 50):
                chunk = todo[i : i + 50]
                try:
                    data = (
                        self.graph.execute_graphql(
                            CERT_QUERY % kind.graphql_type, variables={"urns": chunk}
                        )
                        or {}
                    )
                except Exception as exc:  # noqa: BLE001 - metrics only: pages go on
                    if kind is _DOCUMENT:
                        raise
                    self.metrics_unreadable = (
                        f"could not read the metrics' certification: {str(exc)[:200]}"
                    )
                    break
                rows = {e["urn"]: e for e in data.get("entities") or [] if e}
                for urn in chunk:
                    row = rows.get(urn) or {}
                    self._by_urn[urn] = row.get("certification")
                    self._exists[urn] = bool(row.get("exists"))

    def certified(self, urn: str) -> bool:
        try:
            self.load([urn])
        except Exception:  # noqa: BLE001 - unreadable: treat as not certified
            return False
        return bool((self._by_urn.get(urn) or {}).get("status"))

    def writer(self) -> str | None:
        """The deploy token's user: DataHub accepts a certification only as made by its writer."""
        if not self._writer_read:
            self._writer_read = True
            try:
                me = self.graph.execute_graphql(ME_QUERY) or {}
                self._writer = ((me.get("me") or {}).get("corpUser") or {}).get("urn")
            except Exception:  # noqa: BLE001 - unknown writer: nothing is certified, and each page says why
                self._writer = None
        return self._writer

    def _gql(self, query: str, variables: dict[str, Any]) -> Any:
        return self.graph.execute_graphql(query, variables=variables)

    def person(self, actor: str) -> tuple[str | None, str | None]:
        """(the DataHub user a stamp's `human:<actor>` names, why none): a user id, a user URN, or an email that
        is a user id or the email of exactly one user."""
        if actor in self._people:
            return self._people[actor]
        forms = lc.IDENTITY_FORMS
        candidate = (
            actor
            if actor.startswith("urn:li:corpuser:")
            else f"urn:li:corpuser:{actor}"
        )
        found: tuple[str | None, str | None]
        try:
            rows = (self._gql(USERS_QUERY, {"urns": [candidate]}) or {}).get(
                "entities"
            ) or []
            if any(r and r.get("urn") == candidate and r.get("exists") for r in rows):
                found = (candidate, None)
            elif "@" in actor and not actor.startswith("urn:"):
                hits = (self._gql(USER_BY_EMAIL_QUERY, {"email": actor}) or {}).get(
                    "searchAcrossEntities"
                ) or {}
                urns = [
                    ((r or {}).get("entity") or {}).get("urn")
                    for r in hits.get("searchResults") or []
                ]
                urns = [u for u in urns if u]
                if len(urns) == 1 and int(hits.get("total") or 0) <= 1:
                    found = (urns[0], None)
                elif urns:
                    found = (
                        None,
                        f"human:{actor} is the email of more than one DataHub user; write {forms}",
                    )
                else:
                    found = (
                        None,
                        f"human:{actor} is not a DataHub user (no user has that id or email); write {forms}",
                    )
            else:
                found = (
                    None,
                    f"human:{actor} is not a DataHub user ({candidate} does not exist); write {forms}",
                )
        except Exception as exc:  # noqa: BLE001 - not certified on a guess; the page says why
            found = (
                None,
                f"could not look up human:{actor} in DataHub: {str(exc)[:200]}",
            )
        self._people[actor] = found
        return found

    def _skip(self, path: str, why: str) -> None:
        self.report.not_certified[path] = why

    def ctx_granted(self, urn: str) -> bool:
        """Certified, by ctx from a stamp."""
        cert = self._by_urn.get(urn) or {}
        return bool(cert.get("status")) and _ctx_made(cert)

    def plan(self, graph: dict[str, Any], last_change: Any, metric_change: Any) -> None:
        """Decide each page's and each metric's certification write (self.actions); `write` makes them after the
        pipeline. `last_change(path)` is a page's last content change; `metric_change(file, name)` a semantic
        model's metric's. An inline metric follows its page: same stamp, same policy, same file."""
        items: list[tuple[str, str, dict[str, Any], str, Any, dict[str, Any]]] = []
        for path, edges in sorted((graph.get("docs") or {}).items()):
            if edges.get("urn") and edges.get("lifecycle"):
                items.append(
                    (
                        path,
                        edges["urn"],
                        edges["lifecycle"],
                        path,
                        functools.partial(last_change, path),
                        edges,
                    )
                )
        for m in sorted(
            graph.get("metrics") or [],
            key=lambda m: str((m.get("certification") or {}).get("key")),
        ):
            c = m.get("certification")
            if not c:
                continue
            if c["name"]:  # a semantic model's metric: its definition's history
                change = functools.partial(metric_change, c["file"], c["name"])
            else:  # an inline metric: its page's
                change = functools.partial(last_change, c["file"])
            items.append((c["key"], c["urn"], c["lifecycle"], c["file"], change, m))
        if not items:
            return
        if not self.supported():
            for path, _urn, policy, *_rest in items:
                if policy.get("stamped") and lc.certifies(policy):
                    self._skip(path, f"not certified: {self.report.unsupported}")
            return
        self.load([urn for _p, urn, *_rest in items])
        for path, urn, policy, file, change_of, edges in items:
            self._edges[path] = edges
            if kind_of(urn) is _METRIC and self.metrics_unreadable:
                if policy.get("stamped") and lc.certifies(policy):
                    self._skip(path, f"not certified: {self.metrics_unreadable}")
                continue
            cert = self._by_urn.get(urn) or {}
            stamp = policy.get("stamp")
            ours = _ctx_made(cert)
            # ctx's own grant still holds while the stamp it came from covers the current text.
            stale = ours and not _grant_covered(
                cert.get("note"), policy.get("covering")
            )
            on = lc.certifies(policy)
            # Another condition of `requires` the page does not meet (status: stable). A held-back page goes to
            # _plan_grant whatever it is: its certification follows the hold (cleared_held).
            unmet = lc.unmet(policy) if on else None
            if stamp and on and (policy.get("held") or not unmet):
                self._plan_grant(path, urn, stamp, cert, ours, stale, policy, file)
                continue
            if policy.get("stamped") and not cert.get("status"):
                self._skip(
                    path,
                    "certification is off: ctx.yaml lifecycle.certification.requires "
                    + (
                        "does not list human_verified"
                        if policy.get("requires")
                        else "is not set"
                    )
                    if not on
                    else unmet
                    or policy.get("uncovered")
                    or f"the human verified stamp does not cover the {kind_of(urn).noun}'s current "
                    + ("text" if kind_of(urn) is _DOCUMENT else "definition"),
                )
            if not cert.get("status"):
                continue
            if ours:
                # ctx's grant no longer meets the policy: its stamp no longer covers the text, or the page left a
                # status `requires` names.
                changed = stale or bool(unmet)
            else:
                change = change_of()
                changed = bool(change) and change.epoch_seconds * 1000 > int(
                    cert.get("lastModified") or 0
                )
            self._on_change(path, urn, policy, changed)

    def _plan_grant(
        self,
        path: str,
        urn: str,
        stamp: dict[str, Any],
        cert: dict[str, Any],
        ours: bool,
        stale: bool,
        policy: dict[str, Any],
        file: str | None = None,
    ) -> None:
        note = _grant_note(
            stamp["actor"], stamp.get("at"), file or path, stamp.get("day")
        )
        cleared_at = int(cert.get("lastModified") or 0)
        if not cert.get("status") and cert and cleared_at >= (stamp.get("at") or 0):
            # A person cleared it in DataHub after this review; only a newer stamp certifies again.
            self.report.cleared.append(path)
            self._skip(
                path,
                "the certification was cleared in DataHub after the latest verified stamp; a person verifies "
                f"the {kind_of(urn).noun} again to certify it",
            )
            return
        if policy.get("held") and not (cert.get("status") and not ours):
            # Certifying would publish it (a certified page is never held back), so ctx grants none, and clears
            # one it granted before. A certification made in DataHub is a person's call: left alone.
            held = f"held back: {policy['held']}"
            self._skip(path, held)  # the clear's outcome, if any, completes it (write)
            if ours and cert.get("status"):
                self._clear(path, urn, policy, held=held)
            return
        # A note written before it gave the stamp's own date names the same stamp by its UTC date.
        utc_note = _grant_note(stamp["actor"], stamp.get("at"), file or path)
        if cert.get("status") and not (
            ours and cert.get("note") not in (note, utc_note)
        ):
            return  # certified already: ctx's grant for this stamp, or one made in DataHub
        reviewer, why = self.person(str(stamp["actor"]))
        writer = self.writer()
        if reviewer is None:
            self._skip(path, why or "")
        elif writer is None:
            self._skip(
                path, "could not tell which DataHub user the token is (GraphQL `me`)"
            )
        elif reviewer == writer:
            self._skip(path, f"{deploy_token.SELF_STAMP} ({writer})")
            if self.report.self_stamp_note is None:
                # Once per run, so the fix is said once; the account is read only now that it matters.
                kind = deploy_token.account(self._gql)
                self.report.self_stamp_note = deploy_token.self_stamp_note(
                    writer, kind, self.repo
                )
        else:
            self.actions.append(
                CertAction(
                    "grant",
                    path,
                    urn,
                    policy,
                    stamp.get("at"),
                    note,
                    regrant=ours and bool(cert.get("status")),
                    stale=stale,
                    expect_domain=self._edges[path].get("domain"),
                    expect_owners=bool(self._edges[path].get("owners")),
                )
            )
            return
        self._blocked(path, urn, cert, ours, stale, policy)

    def _blocked(
        self,
        path: str,
        urn: str,
        cert: dict[str, Any],
        ours: bool,
        stale: bool,
        policy: dict[str, Any],
    ) -> None:
        """A new stamp that is not granted leaves ctx's earlier grant in place: if the stamp that grant came from no
        longer covers the text, the policy's on_content_change applies to it."""
        if ours and cert.get("status"):
            self._on_change(path, urn, policy, stale)

    def _on_change(
        self, path: str, urn: str, policy: dict[str, Any], changed: bool
    ) -> None:
        if not changed or policy.get("on_content_change") == "keep":
            return
        if policy.get("on_content_change") == "revoke":
            self._clear(path, urn, policy)
        else:
            self.report.outdated.append(path)

    def _clear(
        self, path: str, urn: str, policy: dict[str, Any], held: str | None = None
    ) -> None:
        """Clear ctx's certification: its text changed (on_content_change: revoke), or the page is `held` back."""
        if self.writer() is None:
            self._not_cleared(
                path,
                held,
                "could not tell which DataHub user the token is (GraphQL `me`)",
            )
            return
        self.actions.append(
            CertAction("clear", path, urn, policy, None, None, held=held)
        )

    def _not_cleared(self, path: str, held: str | None, error: str) -> None:
        what = (
            f"{held}; ctx's certification could not be cleared"
            if held
            else "not cleared"
        )
        self.report.revoke_failed[path] = (
            f"{what}: {error}; DataHub still shows it certified"
        )

    def _ready(self, actions: list["CertAction"]) -> set[str]:
        """The new documents (none before this run) whose writes DataHub has made readable, waiting a bounded
        while. Page writes are synchronous, but a read can still lag them (a read cache, a search index); until a
        document's domain and owners are readable, a policy scoped to them answers no, and a certification written
        then can be refused the same way."""
        pending = {a.urn: a for a in actions}
        ready: set[str] = set()
        waited = 0.0
        while pending:
            rows: list[Any] = []
            for kind in (_DOCUMENT, _METRIC):
                urns = sorted(u for u in pending if kind_of(u) is kind)
                if not urns:
                    continue
                try:
                    data = (
                        self._gql(READY_QUERY % kind.graphql_type, {"urns": urns}) or {}
                    )
                except Exception:  # noqa: BLE001 - cannot tell: not ready
                    data = {}
                rows += data.get("entities") or []
            for row in rows:
                action = pending.get(str((row or {}).get("urn")))
                if action is not None and _readable(row, action):
                    ready.add(action.urn)
                    del pending[action.urn]
            if not pending or waited >= self.wait_seconds:
                break
            self.sleep(self.poll_seconds)
            waited += self.poll_seconds
        return ready

    def write(
        self,
        emit: Callable[[Any], Any] | None,
        failed_urns: Iterable[str] = (),
    ) -> list[Any]:
        """Make the planned writes, one at a time, after the pipeline, so each has its own outcome and a refused one
        touches nothing else. `emit` writes one MCP and raises when DataHub refuses it; None for a dry run, which
        only reports. Pages whose own writes failed are not certified. Returns the MCPs (for the dry run's file)."""
        failed = set(failed_urns)
        mcps: list[Any] = []
        writer = self.writer() or ""
        grants = [a for a in self.actions if a.kind == "grant" and a.urn not in failed]
        new = [a for a in grants if self._exists.get(a.urn) is False]
        # A dry run writes nothing, so a new document never becomes readable: its privilege is unknown.
        unseen: set[str] = set()
        if emit is not None and new:
            unseen = {a.urn for a in new} - self._ready(new)
        allowed: dict[str, bool | None] = {}
        to_check = [a.urn for a in grants if a.urn not in unseen]
        if to_check:
            try:
                allowed = granted_many(self._gql, writer, to_check)
            except Exception:  # noqa: BLE001 - an older DataHub, or a refused read: unknown, so written
                allowed = {}

        def put(action: "CertAction") -> str | None:
            mcp = _certification_mcp(action.urn, writer, action.at, action.note)
            mcps.append(mcp)
            if emit is None:
                return None
            try:
                emit(mcp)
            except Exception as exc:  # noqa: BLE001 - the page's warning
                return str(exc)[:300] or type(exc).__name__
            return None

        def fallback(action: "CertAction") -> None:
            # The new grant did not land: ctx's earlier one stays, so its content-change rule applies to it.
            if action.regrant and action.stale:
                if action.policy.get("on_content_change") == "revoke":
                    clear(
                        CertAction(
                            "clear", action.path, action.urn, action.policy, None, None
                        )
                    )
                elif action.policy.get("on_content_change") != "keep":
                    self.report.outdated.append(action.path)

        def clear(action: "CertAction") -> None:
            error = put(action)
            if error is not None:
                self._not_cleared(action.path, action.held, error)
            elif action.held:
                self.report.cleared_held.append(action.path)
                self._skip(action.path, f"{action.held}; ctx's certification cleared")
            else:
                self.report.revoked.append(action.path)

        for action in self.actions:
            if action.kind == "clear":
                clear(action)
                continue
            if action.urn in failed:
                self._skip(
                    action.path,
                    "not certified: the batch holding the page's write failed in this run; the next deploy "
                    "certifies it",
                )
                fallback(action)
                continue
            if action.urn in unseen:
                self._skip(
                    action.path,
                    "not certified: the new document is not yet readable in DataHub; the next deploy checks it "
                    "again",
                )
                continue
            if allowed.get(action.urn) is False and (
                emit is not None or self._exists.get(action.urn)
            ):
                self._skip(
                    action.path,
                    f"the token's user {writer} lacks {certify_fix(action.urn)}",
                )
                fallback(action)
                continue
            error = put(action)
            if error is None:
                self.report.certified.append(action.path)
            else:
                self._skip(action.path, f"the certification write failed: {error}")
                fallback(action)
        return mcps


@dataclass
class CertAction:
    """One certification write ctx decided on: a grant from a stamp, or a clear."""

    kind: str  # grant | clear
    path: str
    urn: str
    policy: dict[str, Any]
    at: int | None
    note: str | None
    regrant: bool = False  # replaces ctx's earlier grant
    stale: bool = False  # ...whose stamp no longer covers the text
    held: str | None = None  # a clear because the page is held back: why
    expect_domain: str | None = (
        None  # what a new document shows once DataHub has written it
    )
    expect_owners: bool = False


# Per entity type, as CERT_QUERY.
READY_QUERY = """query($urns: [String!]!) { entities(urns: $urns) { urn ... on %s {
  exists domain { domain { urn } } ownership { owners { owner { __typename } } } } } }"""


def _readable(row: dict[str, Any], action: CertAction) -> bool:
    """Whether DataHub shows the new document with what a scoped policy reads: its domain and owners."""
    if not row.get("exists"):
        return False
    domain = ((row.get("domain") or {}).get("domain") or {}).get("urn")
    if action.expect_domain and domain != action.expect_domain:
        return False
    return not action.expect_owners or bool((row.get("ownership") or {}).get("owners"))


def _ctx_made(cert: dict[str, Any]) -> bool:
    """A certification ctx granted: source INGESTION and ctx's note. One made in DataHub (MANUAL) never is."""
    return cert.get("source") == "INGESTION" and str(cert.get("note") or "").startswith(
        lc.NOTE_PREFIX
    )


_NOTE = re.compile(
    r"^" + re.escape(lc.NOTE_PREFIX) + r"verified by human:(?P<actor>.+?) on "
    r"(?P<when>\d{4}-\d{2}-\d{2}|an unknown date) in "
)


def _utc_day(at: int | None) -> str | None:
    return (
        dt.datetime.fromtimestamp(at / 1000, dt.timezone.utc).date().isoformat()
        if at
        else None
    )


def _grant_note(actor: str, at: int | None, path: str, day: str | None = None) -> str:
    """ctx's certification note. The date is the stamp's own (`day`, in the time zone it was written in), else the
    UTC date of `at`."""
    when = day or _utc_day(at) or "an unknown date"
    return f"{lc.NOTE_PREFIX}verified by human:{actor} on {when} in {path}"


def _grant_covered(note: Any, covering: Any) -> bool:
    """Whether ctx's grant (its note names the stamp's person and date) came from a stamp that still covers the
    current text. The path is left out: a page moved without a text change keeps its review. A note written before
    the date was the stamp's own carries its UTC date, which matches too."""
    m = _NOTE.match(str(note or ""))
    if not m:
        return False
    for actor, at, *rest in covering or []:
        days = {rest[0] if rest else None, _utc_day(at)} - {None} or {None}
        for day in days:
            theirs = _NOTE.match(_grant_note(str(actor), at, "-", day))
            if theirs and (theirs["actor"], theirs["when"]) == (m["actor"], m["when"]):
                return True
    return False


def _certification_mcp(urn: str, actor: str, at: int | None, note: str | None) -> Any:
    """The `certification` aspect as JSON: the acryl-datahub release ctx pins has no class for it."""
    from datahub.metadata.schema_classes import (
        ChangeTypeClass,
        GenericAspectClass,
        MetadataChangeProposalClass,
    )

    time = at or int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
    stamp = {"time": time, "actor": actor}
    aspect: dict[str, Any] = {"lastModified": stamp, "lastModifiedSource": "INGESTION"}
    if note is not None:  # a grant; without one the certification is cleared
        aspect["current"] = {
            "status": "CERTIFIED",
            "certified": stamp,
            "source": "INGESTION",
            "note": note,
        }
    return MetadataChangeProposalClass(
        entityType=kind_of(urn).entity_type,
        entityUrn=urn,
        changeType=ChangeTypeClass.UPSERT,
        aspectName="certification",
        aspect=GenericAspectClass(
            contentType="application/json", value=json.dumps(aspect).encode()
        ),
    )


def _domain_workunits(graph: dict[str, Any]) -> Any:
    from datahub.emitter.mcp import MetadataChangeProposalWrapper
    from datahub.metadata.schema_classes import DomainsClass

    for edges in (graph.get("docs") or {}).values():
        if edges.get("domain") and edges.get("urn"):
            yield MetadataChangeProposalWrapper(
                entityUrn=edges["urn"], aspect=DomainsClass(domains=[edges["domain"]])
            ).as_workunit()


def _entity(kind: str, f: dict[str, Any]) -> Any:
    """The DataHub SDK entity a node's fields build (`ir`): the SDK, not ctx, turns it into aspects."""
    if kind not in ("semanticModel", "metric"):
        raise ValueError(f"the DataHub target cannot write a {kind}")
    from datahub.sdk._semantic_shared import AiContextInput, DialectExpressionInput
    from datahub.sdk.metric import Metric
    from datahub.sdk.semantic_model import SemanticModel

    if kind == "semanticModel":
        return SemanticModel(
            platform=f["platform"],
            path=f["path"],
            id=f["id"],
            name=f["name"],
            description=f["description"],
            native_definition=f["definition"],
            owners=f["owners"] or None,
            terms=f["terms"] or None,
            links=[(url, label) for url, label in f["links"]] or None,
            domain=f.get("domain") or None,
        )
    if kind == "metric":
        return Metric(
            platform=f["platform"],
            path=f["path"],
            id=f["id"],
            semantic_model=f["semantic_model"],
            name=f["name"],
            description=f["description"] or None,
            expression=[
                DialectExpressionInput(expression=x, dialect=d)
                for d, x in f["expressions"]
            ]
            or None,
            upstream_datasets=f["upstream_datasets"],
            ai_context=AiContextInput(**f["ai_context"]) if f["ai_context"] else None,
            owners=f["owners"] or None,
            terms=f["terms"] or None,
            links=[(url, label) for url, label in f["links"]] or None,
            domain=f.get("domain") or None,
        )


def _contract_of(where: str, paths: list[str]) -> tuple[str, str] | None:
    """The contract a report context of DataHub's odcs source names (`<path>: ...` or `file=<path> ...`), as a
    whole path (`paths` longest first), and the rest of the context."""
    for p in paths:
        m = re.search(rf"(?:^|(?<=[\s=])){re.escape(p)}(?=$|[\s:,])", where)
        if m:
            rest = where[: m.start()].removesuffix("file=") + where[m.end() :]
            return p, " ".join(rest.split()).strip(" :")
    return None


def _metric_workunits(graph: dict[str, Any]) -> Any:
    for m in graph.get("models") or []:
        yield from _entity("semanticModel", m).as_workunits()
    for m in graph.get("metrics") or []:
        yield from _entity("metric", m).as_workunits()


def __getattr__(name: str) -> Any:
    # The recipe names this class; it is built on first use so importing this module never needs acryl-datahub.
    if name == "LocalGitHubDocumentsSource":
        return _source_class()
    raise AttributeError(name)


def identity_config(
    owner_repo: str, branch: str, prefix: str, target: dict[str, Any]
) -> dict[str, Any]:
    """The connector settings that decide each document's URN and place in the folder hierarchy. Anything else
    that reads or writes the same documents through the connector (DataHub's sync-back, SPEC §7.7 write-back)
    must use exactly these, so the root document is always set explicitly rather than left to a default."""
    config: dict[str, Any] = {
        "repository": owner_repo,
        "branch": branch,
        "create_repo_root_document": True,
        "document_import_mode": str(target.get("import_mode") or "EXTERNAL").upper(),
    }
    if prefix.strip("/"):
        config["path_prefix"] = prefix.strip("/")
    if target.get("parent"):
        config["parent_document_urn"] = target["parent"]
    return config


def odcs_source(source_cls: Any, config_cls: Any, path: str, ctx: Any) -> Any:
    """DataHub's `odcs` source, run inside ctx deploy's pipeline. Its own stateful ingestion is off: the pipeline's
    source already holds the checkpoint (a second registration fails the run), and the contracts' entities join
    that source's state, so a contract removed from the repo is removed as a page is."""
    return source_cls(
        config_cls(
            path=path,
            # ctx check refuses a contract that breaks its schema; so does the deploy.
            strict_validation=True,
            stateful_ingestion={"enabled": False},
        ),
        ctx,
    )


def pipeline_name(owner_repo: str) -> str:
    return f"ctx-deploy-{owner_repo.replace('/', '-')}"


# Each deploy ends by writing its stale-page removal checkpoint: a dataJob the ingestion framework names for the
# pipeline and the connector's platform (StaleEntityRemovalHandler.compute_job_id("github")).
CHECKPOINT_JOB = "github_stale_entity_removal"


def checkpoint_urn(owner_repo: str) -> str:
    return f"urn:li:dataJob:(urn:li:dataFlow:(datahub,{pipeline_name(owner_repo)},prod),{CHECKPOINT_JOB})"


def recipe(
    *,
    repo_path: Path,
    prefix: str,
    owner_repo: str,
    branch: str,
    ref: str,
    target: dict[str, Any],
    sink: dict[str, Any],
    graph: dict[str, Any] | None = None,
    keep_edits: bool = False,
    keep_paths: list[str] | None = None,
    proposed_paths: list[str] | None = None,
) -> dict[str, Any]:
    """The ingestion recipe: the connector's config, read from the local clone, with stateful removal of deleted pages.

    A page changed in DataHub since ctx published it gets the repo's version back (git wins), unless `keep_edits`
    is set, its repo path is in `keep_paths`, or the open write-back pull request changes it (`proposed_paths`).
    """
    config: dict[str, Any] = {
        "graph": graph or {},
        "keep_edits": keep_edits,
        "keep_paths": list(keep_paths or []),
        "proposed_paths": sorted(proposed_paths or []),
        **identity_config(owner_repo, branch, prefix, target),
        "github_token": "unused-local-clone",
        "local_path": str(repo_path),
        "ref": ref,
        "context_prefix": prefix,
        "file_extensions": [".md"],
        # On unless the datahub target sets `okf: false`; the server must have the okfProperties aspect
        # (DataHub 1.10 or later, DataHub Cloud 2.4.4 or later). Every page is an OKF concept (SPEC §1); the context root is the bundle even
        # before its index.md carries okf_version.
        "enable_okf": target.get("okf") is not False,
        "okf_bundle_roots": [prefix.strip("/")],
        "stateful_ingestion": {"enabled": True, "remove_stale_metadata": True},
    }
    envs = contract_envs.mapping(target)
    if envs is not None:
        config["contract_envs"] = envs
    return {
        "pipeline_name": pipeline_name(owner_repo),
        "source": {"type": SOURCE_CLASS, "config": config},
        "sink": sink,
    }


def datahub_target(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """The `datahub` entry of publish.targets, as a dict ({} for the bare string `datahub`). Raises ValueError
    when its settings are not a mapping (`ctx check` reports that as DPL002)."""
    for t in (cfg.get("publish") or {}).get("targets") or []:
        if t == "datahub":
            return {}
        if isinstance(t, dict) and "datahub" in t:
            settings = t["datahub"]
            if settings is not None and not isinstance(settings, dict):
                raise ValueError(deploy_mode.NOT_A_MAPPING)
            return dict(settings or {})
    return None


def drift_check_on(ctx_yaml: Path) -> bool:
    """Whether the repo wants the hourly drift check: yes unless the datahub target sets `drift_check: false`."""
    try:
        cfg = yaml.safe_load(ctx_yaml.read_text(encoding="utf-8")) or {}
        target = datahub_target(cfg) if isinstance(cfg, dict) else None
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError):
        return True
    return (target or {}).get("drift_check") is not False
