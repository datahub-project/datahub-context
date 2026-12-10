# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Import existing context into a context repo. Bodies are copied byte for byte; an import may only choose a file's
location and add frontmatter (id, type, domain, covers, related, provenance).

Sources: a git checkout's guides folder, DataHub documents to adopt (decisions, runbooks, norms, definitions), and
the tenant's evals.
"""

import collections
import fnmatch
import os
import re
import subprocess
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from datahub_context import eval_version as ev
from datahub_context.datahub import (
    ANCHOR_SUBTYPE,
    KEEP_CASE_PLATFORMS,
    DataHub,
    Document,
    domain_of,
    table_of,
)
from datahub_context.eval_format import split_marker
from datahub_context.pages import AGENT_FILES as CTX_AGENT_FILES
from datahub_context.pages import NOT_PAGES, STANDARD_DIRS, TYPE_KIND, id_key

UPPER = re.compile(r"\b([A-Z][A-Z0-9_]*\.[A-Z][A-Z0-9_]*\.[A-Z][A-Z0-9_]*)\b")
# The first part may hold hyphens (a BigQuery project, `my-project.analytics.events`). Not after a `/`, `@`, `:`
# (but `table:`), `.` or `-`, and not before a `/` (but a `/*` comment), a `-` (but a `--` comment) or another part,
# so a path, URL host or e-mail domain is not a table.
LOWER = re.compile(
    r"(?:(?<=table:)|(?<![\w./:@-]))"
    r"([a-z][a-z0-9_]*(?:-[a-z0-9_]+)*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)"
    r"(?!\w|-(?!-)|/(?!\*)|\.\w)"
)
# A whole name in one pair of backticks, in any case, anywhere in the text (`my-project.analytics.events`).
BACKTICKED = re.compile(
    r"`([A-Za-z_][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*\.[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*)`"
)
# A name only the forms added for BigQuery find (backticked in prose, or a hyphenated project) is a file or a host,
# not a table, when it ends in one of these. Names the upper- and lower-case forms always found are kept.
NOT_TABLE_ENDINGS = frozenset(
    "md mdx txt rst yaml yml json toml ini cfg csv tsv sql py ipynb js ts sh html htm xml pdf png jpg svg gz zip "
    "lock log com org net io dev ai".split()
)
SQL_FENCE = re.compile(r"```sql\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
HEADING = re.compile(r"^#\s+(.+)$", re.MULTILINE)
STOP = {
    "over",
    "with",
    "from",
    "into",
    "that",
    "this",
    "reads",
    "data",
    "source",
    "truth",
    "step",
    "base",
    "live",
    "uses",
    "reporting",
    "report",
    "contract",
    "counts",
    "count",
    "guide",
    "rules",
}
# DataHub subtype -> (profile kind, folder) for adopted documents
ADOPT_KIND = {
    "Decision": "decision",
    "Runbook": "runbook",
    "Norm": "guide",
    "Definition": "guide",
}

ExistsFn = Callable[[Iterable[str]], set[str]]
# The commit at the end of a guide's `migrated_from` (`<owner/name>/<path>@<sha>`); an `@` elsewhere is the path's.
COMMIT_SUFFIX = re.compile(r"@[0-9a-fA-F]{7,40}$")
# An importer plugin's item (`ctx import <importer>`): `<importer>:<item id>`, then `@<version>` when the source has
# one. An importer's name has no `/`, so a git source (`<owner/name>/<path>`) never reads as one.
IMPORTER_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
PLUGIN_SOURCE = re.compile(r"^([a-z0-9][a-z0-9_-]*):([^@\s]+)(?:@(\S*))?$")


@dataclass
class ImportResult:
    files: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    # import guides: what was imported ({path, source, type, type_from}), every file left out ({path, reason}),
    # the pages typed Guide only by default, the fields left to fill (ctx/v1 todo items), and how many files
    # were importable at all.
    imported: list[dict] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    defaulted: list[str] = field(default_factory=list)
    todo: list[dict] = field(default_factory=list)
    candidates: int = 0
    # every page under --path was typed Guide by default (so `--path <same> --type <T> --force` retypes only them)
    all_defaulted: bool = False
    # the skipped files that make the run fail: their page is taken by another file or by a page ctx did not write
    conflicts: list[dict] = field(default_factory=list)
    # import evals: evals not imported, each with why ({name, urn, why}): a condition type ctx does not know
    not_imported: list[dict] = field(default_factory=list)
    # import datahub: each document asked for that was not adopted, with why ({urn: why})
    not_adopted: dict[str, str] = field(default_factory=dict)
    # import guides and datahub: per written page, the tables its text names that DataHub has no dataset for, so
    # they are not in its covers ({path, source, tables})
    uncovered: list[dict] = field(default_factory=list)
    # import guides --rename-on-conflict: files imported beside the page that took their name ({path, source, beside})
    renamed: list[dict] = field(default_factory=list)


def slug(text: str, n: int = 60, sep: str = "-", at_word: bool = False) -> str:
    """`text` in lower case, runs of other characters as `sep`, at most `n` long. `at_word`: a longer one is cut at
    the last `sep` that fits (`refund-handling-for`, not `refund-handling-for-ca`), unless its first word alone is
    longer."""
    s = re.sub(r"[^a-z0-9]+", sep, text.lower()).strip(sep)
    if at_word and len(s) > n:
        i = s[: n + 1].rfind(sep)
        s = s[:i] if i > 0 else s
    return s[:n].rstrip(sep) or "page"


def split(text: str):
    if text.startswith("---\n") and text.count("---\n") >= 2:
        _, fm, body = text.split("---\n", 2)
        return yaml.safe_load(fm) or {}, body
    return {}, text


def page(front: dict, body: str) -> str:
    return (
        "---\n"
        + yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=110)
        + "---\n"
        + body
    )


def _a_file_or_host(name: str) -> bool:
    return name.rsplit(".", 1)[-1].lower() in NOT_TABLE_ENDINGS


def table_mentions(text: str, keep_case: bool = False) -> set[str]:
    """`db.schema.table` names: upper-case or in backticks anywhere, lower-case inside SQL blocks and in the first
    heading. A project part may hold hyphens (BigQuery's `my-project.analytics.events`, also backticked part by part
    in SQL). Lower-cased as eval import writes them, unless `keep_case` (`keeps_table_case`); one name in several
    cases is listed once."""
    found = list(UPPER.findall(text))
    found += [m for m in BACKTICKED.findall(text) if not _a_file_or_host(m)]
    heading = HEADING.search(text)
    for block in SQL_FENCE.findall(text) + ([heading.group(1)] if heading else []):
        found += [
            m
            for m in LOWER.findall(block.replace("`", ""))
            if "-" not in m.split(".", 1)[0] or not _a_file_or_host(m)
        ]
    out: dict[str, str] = {}
    for m in found:
        out.setdefault(m.lower(), m if keep_case else m.lower())
    return set(out.values())


def prose_tables(text: str) -> set[str]:
    """Lower-case `db.schema.table` names anywhere in the text (`order_db.sales.orders` in a sentence), beyond what
    `table_mentions` finds. A dotted word in prose may be anything (`v1.2.3`, `config.local.env`), so these count
    only when DataHub has the dataset (`covers_and_missing`); one it lacks is not listed as missing."""
    return {m for m in LOWER.findall(text.replace("`", "")) if not _a_file_or_host(m)}


def unique_ids(ids: Iterable[str]) -> list[str]:
    """`ids` in order, without one already listed in another case (`id_key`)."""
    out: dict[str, str] = {}
    for i in ids:
        out.setdefault(id_key(i), i)
    return list(out.values())


def covers_of(
    texts: Sequence[str], exists: ExistsFn, keep_case: bool = False
) -> list[set[str]]:
    """For each text, the tables it names that exist in DataHub (one batched lookup), as DataHub spells them."""
    return [cov for cov, _ in covers_and_missing(texts, exists, keep_case)]


def covers_and_missing(
    texts: Sequence[str], exists: ExistsFn, keep_case: bool = False
) -> list[tuple[set[str], list[str]]]:
    """For each text, (the tables it names that exist in DataHub, as DataHub spells them; the names it gives that
    DataHub has no dataset for, sorted). One batched lookup. A plain lower-case name in prose (`prose_tables`)
    covers its table when DataHub has it, and is never listed as missing."""
    mentions = [table_mentions(t, keep_case) for t in texts]
    prose = [
        {m for m in prose_tables(t) if m not in {x.lower() for x in ms}}
        for t, ms in zip(texts, mentions, strict=True)
    ]
    named = set().union(*mentions, *prose) if mentions else set()
    real = {r.lower(): r for r in sorted(exists(named))} if named else {}
    return [
        (
            {f"table:{real[m.lower()]}" for m in ms | ps if m.lower() in real},
            sorted(m for m in ms if m.lower() not in real),
        )
        for ms, ps in zip(mentions, prose, strict=True)
    ]


def uncovered_note(path: str, tables: Sequence[str]) -> str:
    """The note for a page whose text names tables DataHub does not have."""
    return (
        f"{path}: names {len(tables)} table(s) DataHub has no dataset for, left out of covers: "
        f"{', '.join(tables)} (ingest them, or fix the name, then add them to covers)"
    )


# The page types ctx knows, and the folder whose name says a file is of that type: the last folder of the type's
# standard location (`runbooks/` -> Runbook, `tables/` -> Table).
PAGE_TYPES = tuple(TYPE_KIND)
TYPE_FOLDERS = {
    where.rsplit("/", 1)[-1]: t
    for t, k in TYPE_KIND.items()
    for where in STANDARD_DIRS[k]
}
IMPORTED_SUFFIXES = (".md",)
AGENT_FILES = ("AGENTS.md", *CTX_AGENT_FILES)
GUIDE_TODO = "TODO(owner): which question this guide answers"


def guides_source(checkout: Path, path: str) -> Path:
    """The folder `--path` names inside `checkout` (relative, `./x`, or absolute inside it). ValueError says why
    it cannot be used."""
    if not checkout.is_dir():
        raise ValueError(
            f"--from {checkout}: no such folder; pass a local checkout of the repo"
        )
    top = checkout.resolve()
    src = (top / (path or ".")).resolve()
    if not src.is_relative_to(top):
        raise ValueError(
            f"--path {path}: {src} is outside --from {checkout}; pass a folder inside it"
        )
    if not src.exists():
        raise ValueError(
            f"--path {path}: no such folder in {checkout}; pass --path with the folder that holds the "
            "files (--path . for the whole repo)"
        )
    if not src.is_dir():
        raise ValueError(
            f"--path {path}: not a folder; pass --path with the folder that holds the files"
        )
    return src


def _type_of(
    rel: PurePosixPath, fm: dict, page_type: str | None
) -> tuple[str, str, str | None]:
    """(type, where it came from, note): --type, else the source's `type:`, else a folder named for a type, else
    Guide. No content heuristics: each signal is one the author wrote down."""
    known = {t.lower(): t for t in PAGE_TYPES}
    declared = fm.get("type")
    if page_type:
        note = (
            f"type: {declared} in the source; --type {page_type} wins"
            if declared and str(declared).lower() != page_type.lower()
            else None
        )
        return page_type, "--type", note
    if isinstance(declared, str) and declared.strip():
        return known.get(declared.lower(), declared), "frontmatter", None
    folders = [d for d in rel.parts[:-1] if d.lower() in TYPE_FOLDERS]
    if folders:
        return TYPE_FOLDERS[folders[-1].lower()], "folder", None
    return "Guide", "default", None


def _dest(kind: str, domain: str | None, name: str) -> str:
    """Where `ctx new` would put a page of this kind: the domain's folder when it has one, else the shared one."""
    wheres = STANDARD_DIRS[kind]
    if domain:
        where = next((w for w in wheres if "{d}" in w), wheres[0])
    else:
        where = next((w for w in wheres if "{d}" not in w), wheres[0])
    where = where.replace("{d}", f"domains/{domain}" if domain else "shared")
    return f"{where}/{name}"


def _source_key(text: str) -> str:
    """`<owner/name>/<repo-relative path>` with empty and `.` segments dropped: older builds wrote `./` and `//`."""
    return "/".join(p for p in text.split("/") if p not in ("", "."))


# The frontmatter keys that name another page by id (lint's REFS, an eval's `covers`, a policy's `applies_to`).
REF_KEYS = (
    "related",
    "depends_on",
    "decided_in",
    "superseded_by",
    "covers",
    "applies_to",
)


@dataclass
class RepoScan:
    """What `ctx import guides` needs from the pages already in the context root, read in one walk.

    sources: the source in each imported page's `migrated_from` (without the commit) -> the page's path.
    ids: every id -> the page that has it (the first, by path). page_id / page_type: by page path.
    refs: an id -> (path, key) of each page or eval naming it. unreadable: (path, why) of files not read."""

    sources: dict[str, str] = field(default_factory=dict)
    ids: dict[str, str] = field(default_factory=dict)
    page_id: dict[str, str] = field(default_factory=dict)
    page_type: dict[str, str] = field(default_factory=dict)
    refs: dict[str, list[tuple[str, str]]] = field(
        default_factory=lambda: collections.defaultdict(list)
    )
    unreadable: list[tuple[str, str]] = field(default_factory=list)


def _yaml_error(e: Exception) -> str:
    """The first line of a YAML error (a bad date raises ValueError: `month must be in 1..12`)."""
    return str(e).splitlines()[0] if str(e) else type(e).__name__


def scan_repo(base: Path) -> RepoScan:
    """Every page and eval under `base` (hidden folders aside): their ids, the ids they name, and the pages
    `ctx import guides` wrote, whatever the folder the page sits in (older builds placed pages differently)."""
    out = RepoScan()
    if not base.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if not name.endswith((".md", ".yaml", ".yml")) or name.startswith("."):
                continue
            p = Path(dirpath) / name
            rel = p.relative_to(base).as_posix()
            if rel == "ctx.yaml":
                continue
            try:
                text = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                out.unreadable.append((rel, str(e)))
                continue
            _scan_file(out, rel, text)
    return out


def scan_files(files: dict[str, str]) -> RepoScan:
    """scan_repo over files given as path (from the context root) -> text, such as a commit's (snapshot.texts)."""
    out = RepoScan()
    for rel in sorted(files):
        parts = rel.split("/")
        if rel == "ctx.yaml" or any(d.startswith(".") for d in parts):
            continue
        if parts[-1].endswith((".md", ".yaml", ".yml")):
            _scan_file(out, rel, files[rel])
    return out


def _scan_file(out: RepoScan, rel: str, text: str) -> None:
    """One page or eval's id, type, references and source, into `out`."""
    try:
        fm = split(text)[0] if rel.endswith(".md") else yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as e:
        out.unreadable.append((rel, f"frontmatter is not valid YAML: {_yaml_error(e)}"))
        return
    if not isinstance(fm, dict):
        return
    pid = fm.get("id")
    if isinstance(pid, str) and pid:
        out.ids.setdefault(pid, rel)
        out.page_id[rel] = pid
    if isinstance(fm.get("type"), str):
        out.page_type[rel] = fm["type"]
    for key in REF_KEYS:
        value = fm.get(key)
        for ref in value if isinstance(value, list) else [value] if value else []:
            if isinstance(ref, str):
                out.refs[ref].append((rel, key))
    mf = fm.get("migrated_from")
    plugin = PLUGIN_SOURCE.match(mf.strip()) if isinstance(mf, str) else None
    # `<owner/name>/<path>@<commit>`, or without the commit when the import found none; a DataHub adoption
    # (`<tenant> <urn>`) holds a space; an importer plugin's item is `<importer>:<id>@<version>`.
    if plugin:
        out.sources.setdefault(f"{plugin.group(1)}:{plugin.group(2)}", rel)
    elif isinstance(mf, str) and "/" in mf and " " not in mf.strip():
        out.sources.setdefault(_source_key(COMMIT_SUFFIX.sub("", mf.strip())), rel)


def imported_sources(base: Path) -> dict[str, str]:
    """The pages under `base` that `ctx import guides` wrote, by the source in their `migrated_from` (without the
    commit) -> the page's path under `base`."""
    return scan_repo(base).sources


# git's own files (a submodule's or worktree's `.git` is a file) and folder placeholders: not content, not reported.
GIT_FILES = (".git", ".gitkeep", ".gitignore", ".gitattributes", ".gitmodules")
# OKF reserves these names for the listings ctx writes (`ctx check --fix`); a page by that name would not be read.
LISTINGS = tuple(n for n in NOT_PAGES if n != "README.md")


def _walk(
    src: Path,
    where: Callable[[Path], str],
    out: ImportResult,
    context_root: Path | None = None,
) -> list[Path]:
    """Every file under `src`. `.git` is not walked; any other hidden folder is reported once and not walked
    (it can hold thousands of files: .venv, .cache), and so is a hidden file. `context_root`, when it sits under
    `src` (an embedded repo imported with `--path .`), is reported once and not walked."""
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(src):
        here = Path(dirpath)
        keep = []
        for d in sorted(dirnames):
            if d == ".git":
                continue
            if d.startswith("."):
                out.skipped.append(
                    {
                        "path": where(here / d) + "/",
                        "reason": "in a hidden folder: not imported (pass --path with it to import it)",
                    }
                )
                continue
            if context_root is not None and (here / d).resolve() == context_root:
                out.skipped.append(
                    {
                        "path": where(here / d) + "/",
                        "reason": "the context root: ctx's own pages are not imported",
                    }
                )
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            if f in GIT_FILES:
                continue
            if f.startswith("."):
                out.skipped.append({"path": where(here / f), "reason": "a hidden file"})
            else:
                files.append(here / f)
    return sorted(files)


def _git_out(checkout: Path, *args: str, stdin: str | None = None) -> str | None:
    """git's stdout in `checkout`, or None when it fails."""
    try:
        return subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            check=True,
            input=stdin,
        ).stdout
    except (subprocess.CalledProcessError, OSError):
        return None


# Where a checkout's default branch is, best first: the remote's HEAD, its main or master, then a local one.
DEFAULT_BRANCH_REFS = (
    "refs/remotes/origin/HEAD",
    "refs/remotes/origin/main",
    "refs/remotes/origin/master",
    "refs/heads/main",
    "refs/heads/master",
)


def default_branch(checkout: Path) -> str | None:
    """The checkout's default branch as a short ref name (`origin/main`, `main`), or None when it has none."""
    for ref in DEFAULT_BRANCH_REFS:
        if (
            _git_out(checkout, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
            is None
        ):
            continue
        if ref.endswith("/HEAD"):
            name = (
                _git_out(checkout, "symbolic-ref", "-q", "--short", ref) or ""
            ).strip()
            return name or "origin/HEAD"
        return ref.split("/", 2)[2]
    return None


@dataclass
class SourceCommits:
    """The commit `migrated_from` records for each source file. `sha`: per file (relative to the checkout) the
    short commit, or None when the default branch does not have the file as it is; `branch`: the default branch
    looked at (None: the checkout has none, so HEAD was used)."""

    sha: dict[str, str | None]
    branch: str | None


def source_commits(checkout: Path, files: Sequence[str]) -> SourceCommits:
    """For each file (a path relative to `checkout`), the commit to record in `migrated_from`: one on the source
    repo's default branch whose copy of the file is the file as imported.

    That commit is where HEAD meets the default branch (their merge base). With `--from .` on a setup branch, HEAD
    is ctx's own commit, which the default branch may never have (a squash merge drops it), so the file is recorded
    at the commit it came from. A file that differs there (changed on this branch, or never committed) gets no
    commit. A checkout with no default branch is read at HEAD."""
    branch = default_branch(checkout)
    base = None
    if branch:
        base = (_git_out(checkout, "merge-base", "HEAD", branch) or "").strip() or None
    if base is None:
        base = (_git_out(checkout, "rev-parse", "HEAD") or "").strip() or None
    if base is None:
        return SourceCommits({f: None for f in files}, branch)
    short = (_git_out(checkout, "rev-parse", "--short=7", base) or "").strip() or base[
        :7
    ]
    # Each file's blob at the base (paths relative to the checkout), and as it is on disk (git's filters applied).
    listed = _git_out(checkout, "ls-tree", "-r", "-z", base, "--", ".") or ""
    at_base: dict[str, str] = {}
    for entry in listed.split("\0"):
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        if path and len(parts) == 3 and parts[1] == "blob":
            at_base[path] = parts[2]
    hashed = (
        _git_out(
            checkout,
            "hash-object",
            "--stdin-paths",
            stdin="".join(f"{f}\n" for f in files),
        )
        or ""
    ).split()
    now = dict(zip(files, hashed, strict=True)) if len(hashed) == len(files) else {}
    return SourceCommits(
        {
            f: short if f in at_base and at_base[f] == now.get(f) else None
            for f in files
        },
        branch,
    )


@dataclass
class _Plan:
    rel: PurePosixPath
    fm: dict
    body: str
    ptype: str
    type_from: str
    type_note: str | None
    kind: str
    domain: str | None
    name: str
    dest: str
    origin: str = ""
    prior: str | None = None
    note: str | None = None
    page_id: str = ""
    keys: tuple[str, ...] = ()


@dataclass
class _Found:
    """A file or item to import. `rel`: its path in the source, which gives its domain, type folder and file name.
    `origin`: how the report names it. `keys`: what an earlier import's `migrated_from` (without its version)
    reads as, to find the page it wrote."""

    rel: PurePosixPath
    fm: dict
    body: str
    origin: str
    keys: tuple[str, ...]


# What `migrated_from` records for each written plan's origin, and notes about it.
Provenance = Callable[[list[_Plan]], tuple[dict[str, str], list[str]]]


def import_git_guides(
    checkout: Path,
    repo_name: str,
    guides_dir: str,
    exists: ExistsFn,
    domain_map: dict[str, str] | None = None,
    page_type: str | None = None,
    into: Path | None = None,
    force: bool = False,
    keep_case: bool = False,
    rename_suffix: str | None = None,
) -> ImportResult:
    """`<guides_dir>/<folder>/x.md` -> `domains/<folder>/<type folder>/x.md`; top-level files -> `shared/`.

    A folder named for a page type (`runbooks/`, `tables/`) says the type and is not a domain. Two files that would
    land on one page get their domain in front of the name (`runbooks/finance-restart.md`); any still colliding is
    a conflict (`conflicts`). `into` is the context root: a source a page there was already imported from (its
    `migrated_from`, wherever the page sits) is skipped, or with `force` re-imported over that page; a destination
    taken by a page this import did not write is a conflict unless `force`. With `rename_suffix`, a file whose
    page is taken (by a page this import did not write, or another file of this run) is imported beside it as
    `<name>-<suffix>.md` with its own id instead (`renamed`); a Table page keeps its conflict, as its id names the
    table. Every file not imported is in `skipped`, with why. `exists` is asked only about tables the written pages
    name; the names DataHub has no dataset for are in `uncovered`. `migrated_from` records the source file's
    commit on the source repo's default branch (`source_commits`), or none, with a note."""
    src = guides_source(checkout, guides_dir)
    top = checkout.resolve()
    try:
        subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--short=7", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise ValueError(
            f"--from {checkout}: not a git checkout with a commit; migrated_from records the "
            "source commit, so import from a clone"
        ) from e
    out = ImportResult()
    context_root = into.resolve() if into else None
    if context_root is not None and context_root == src:
        raise ValueError(
            f"--path {guides_dir}: that is the context root itself; pass the folder that holds the files to import"
        )

    def where(p: Path) -> str:
        return p.relative_to(top).as_posix()

    found = []
    for p in _walk(src, where, out, context_root):
        rel = p.relative_to(src)
        if p.suffix.lower() not in IMPORTED_SUFFIXES:
            kind = p.suffix or "no extension"
            out.skipped.append(
                {
                    "path": where(p),
                    "reason": f"not Markdown ({kind}): only .md files are imported",
                }
            )
            continue
        if rel.name.lower() == "readme.md":
            out.skipped.append(
                {"path": where(p), "reason": "a folder README, not a page"}
            )
            continue
        if rel.name in AGENT_FILES:
            out.skipped.append(
                {
                    "path": where(p),
                    "reason": "instructions for coding agents, not a page",
                }
            )
            continue
        if rel.name in LISTINGS:
            out.skipped.append(
                {
                    "path": where(p),
                    "reason": f"a listing: OKF reserves {rel.name} for the listing ctx writes (rename the file to "
                    "import it as a page)",
                }
            )
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            out.skipped.append({"path": where(p), "reason": f"unreadable: {e}"})
            continue
        if not text.strip():
            out.skipped.append({"path": where(p), "reason": "empty"})
            continue
        try:
            fm, body = split(text)
        except (
            yaml.YAMLError,
            ValueError,
        ) as e:  # a bad date (2024-13-45) raises ValueError
            out.skipped.append(
                {
                    "path": where(p),
                    "reason": f"frontmatter is not valid YAML: {_yaml_error(e)}",
                }
            )
            continue
        if not isinstance(fm, dict):
            out.skipped.append(
                {"path": where(p), "reason": "frontmatter is not a YAML mapping"}
            )
            continue
        found.append((rel, fm, body))
    repo = repo_name.strip("/")
    roots = {top.as_posix(), checkout.absolute().as_posix()}
    items = []
    for rel, fm, body in found:
        origin = where(src / rel)
        keys = [_source_key(f"{repo}/{origin}")] + [
            _source_key(f"{repo}/{r}/{origin}") for r in roots
        ]
        items.append(
            _Found(PurePosixPath(rel.as_posix()), fm, body, origin, tuple(keys))
        )

    def provenance(writes: list[_Plan]) -> tuple[dict[str, str], list[str]]:
        commits = source_commits(checkout, [pl.origin for pl in writes])
        recorded, no_commit = {}, []
        for pl in writes:
            sha = commits.sha.get(pl.origin)
            recorded[pl.origin] = f"{repo}/{pl.origin}" + (f"@{sha}" if sha else "")
            if not sha:
                no_commit.append(pl.origin)
        notes = []
        if no_commit:
            on = f"{commits.branch}" if commits.branch else "HEAD"
            notes.append(
                f"{len(no_commit)} file(s) are not on {on} as imported (changed there, or never committed): their "
                f"migrated_from records no commit ({', '.join(no_commit[:5])}{', ...' if len(no_commit) > 5 else ''})"
            )
        return recorded, notes

    return import_found(
        items,
        out,
        exists,
        provenance,
        domain_map=domain_map,
        page_type=page_type,
        into=into,
        force=force,
        keep_case=keep_case,
        rename_suffix=rename_suffix,
    )


def import_found(
    found: Sequence[_Found],
    out: ImportResult,
    exists: ExistsFn,
    provenance: Provenance,
    domain_map: dict[str, str] | None = None,
    page_type: str | None = None,
    into: Path | None = None,
    force: bool = False,
    keep_case: bool = False,
    rename_suffix: str | None = None,
    snapshot: bool = False,
    freed: Collection[str] = (),
    taken_ids: dict[str, str] | None = None,
) -> ImportResult:
    """Place, name and id each found file or item, and write its page into `out` (the core of every import of
    pages: `ctx import guides` and each importer plugin). See import_git_guides for the rules.

    `snapshot`: `into` is the last snapshot of an importer's branch (snapshot.py), not the person's checkout. A page
    it already has is rendered again with its id kept, and moves to where ctx now places it when that place is free
    (git's rename detection carries a person's edits along); a page another source wrote still conflicts.

    `freed`: the pages this snapshot removes (their items left the source). No page takes one of those places in the
    same snapshot, or git would see one page modified and merge the edits made to the removed page into another
    document: a new page that would land there goes beside it (`<name>-<suffix>.md`, `new` by default) for this run,
    and a page that would move there stays. `taken_ids`: ids held elsewhere (the person's branch, the freed pages),
    which no new id takes; an id already given is kept whatever they say."""
    out.candidates = len(found)

    plans: list[_Plan] = []
    for f in found:
        rel, fm, body = f.rel, f.fm, f.body
        ptype, type_from, type_note = _type_of(rel, fm, page_type)
        kind = TYPE_KIND.get(ptype, "guide")
        dirs = [d for d in rel.parts[:-1] if d.lower() not in TYPE_FOLDERS]
        folder = dirs[0] if dirs else None
        domain = (domain_map or {}).get(folder, folder) if folder else None
        plans.append(
            _Plan(
                rel,
                fm,
                body,
                ptype,
                type_from,
                type_note,
                kind,
                domain,
                rel.name,
                _dest(kind, domain, rel.name),
                origin=f.origin,
                keys=f.keys,
            )
        )
    # Every page under --path typed by default: re-importing that same --path with --type retypes only them.
    out.all_defaulted = bool(plans) and all(pl.type_from == "default" for pl in plans)
    # Files that would land on one page (runbooks and routing have no domain folder): the domain goes in front of
    # the name, as `ctx new <kind> <domain>-<name>` would.
    by_dest: dict[str, list[_Plan]] = collections.defaultdict(list)
    for pl in plans:
        by_dest[pl.dest].append(pl)
    for dest, group in by_dest.items():
        if len(group) < 2:
            continue
        others = [g.origin for g in group]
        for pl in group:
            if pl.domain:
                pl.name = f"{slug(pl.domain)}-{pl.rel.name}"
                pl.dest = _dest(pl.kind, pl.domain, pl.name)
                pl.note = (
                    f"{pl.origin}: {', '.join(o for o in others if o != pl.origin)} would also land on {dest}; "
                    f"imported as {pl.dest}"
                )

    # The pages already in the context root: what was imported (a page whose migrated_from names this source, in
    # this placement or an older build's), and every id, so a new page's id is unique across the repo.
    scan = scan_repo(into) if into else RepoScan()
    for path, why in scan.unreadable:
        out.notes.append(
            f"{path}: unreadable ({why}); not checked for an earlier import or its id"
        )
    already = scan.sources
    claimed: dict[str, str] = {}
    for pl in plans:
        pl.prior = next((already[k] for k in pl.keys if k in already), None)
        if pl.prior:
            claimed.setdefault(pl.prior, pl.origin)

    def conflict(pl: _Plan, reason: str) -> None:
        entry = {"path": pl.origin, "reason": f"conflict: {reason}"}
        out.skipped.append(entry)
        out.conflicts.append(entry)

    # Ids: one an earlier import wrote stays (it is what related, depends_on and covers name); a new one is unique
    # across the repo. `owner` is the page that holds an id now, or the source taking it in this run.
    owner: dict[str, str] = {**(taken_ids or {}), **scan.ids}

    def taken(pid: str, mine: str | None) -> str | None:
        """Who holds `pid`, unless it is the page `mine` (the one this import overwrites)."""
        held = owner.get(pid)
        return None if held is None or held == mine else held

    def unique(pl: _Plan, base: str, mine: str | None) -> str:
        """`base`, else the domain in front of its name (as the file name gets it), else a number after it."""
        kind, name = base.split(":", 1)
        tries = [base]
        if pl.domain and not name.startswith(f"{slug(pl.domain)}-"):
            tries.append(f"{kind}:{slug(pl.domain)}-{name}")
        pid = next((t for t in tries if not taken(t, mine)), None)
        n = 2
        while pid is None:
            pid = f"{tries[-1]}-{n}" if not taken(f"{tries[-1]}-{n}", mine) else None
            n += 1
        return pid

    def retarget(pl: _Plan, old: str, new: str) -> None:
        """A re-import changed an id: say so, and list each page or eval naming the old one as an edit to make."""
        users = sorted(
            {(path, key) for path, key in scan.refs.get(old, []) if path != pl.prior}
        )
        names = ", ".join(f"{path} ({key})" for path, key in users)
        out.notes.append(
            f"{pl.origin}: its id is now {new} (was {old}): a {pl.ptype} id starts with {pl.kind}:"
            + (
                f"; {len(users)} file(s) still name {old}, fix them: {names}"
                if users
                else ""
            )
        )
        for path, key in users:
            out.todo.append(
                {
                    "kind": "edit",
                    "path": path,
                    "detail": f"{key}: {old} is now {new} ({pl.origin} was re-imported as a {pl.ptype})",
                }
            )

    def why_moved(pl: _Plan) -> str:
        """Why ctx would place a re-imported page elsewhere than where it sits."""
        before = scan.page_type.get(pl.prior or "")
        if before and before.lower() != pl.ptype.lower():
            return (
                f"it is now a {pl.ptype} (was {before}), which ctx places at {pl.dest}"
            )
        if pl.name != pl.rel.name:
            return f"another file now has its name, so ctx names it {pl.dest}"
        return f"ctx now places it at {pl.dest}"

    def taken_by(pl: _Plan) -> str | None:
        """Why the file's page is taken (by another file of this run, or a page this import did not write)."""
        if pl.dest in claimed:
            return f"would land on {pl.dest}, which {claimed[pl.dest]} already takes"
        if into and (into / pl.dest).exists() and (rename_suffix or not force):
            fix = (
                "--rename-on-conflict imports it beside it"
                if snapshot
                else "--force overwrites that page"
            )
            return f"{pl.dest} exists and this import did not write it; {fix}"
        return None

    def beside(pl: _Plan, suffix: str | None = None) -> str:
        """Put the file beside the page that took its name: `<name>-<suffix>.md`, else a number after that."""
        stem = Path(pl.name).stem
        n = 1
        while True:
            name = f"{stem}-{suffix or rename_suffix}{'' if n == 1 else f'-{n}'}.md"
            dest = _dest(pl.kind, pl.domain, name)
            if (
                dest not in claimed
                and dest not in freed
                and not (into and (into / dest).exists())
            ):
                break
            n += 1
        old = pl.dest
        pl.name, pl.dest = name, dest
        return old

    writes: list[_Plan] = []
    for pl in plans:
        if pl.prior:
            old = scan.page_id.get(pl.prior)
            if not force and not snapshot:
                pl.page_id = old or ""
                out.skipped.append(
                    {
                        "path": pl.origin,
                        "reason": f"already imported: as {pl.prior}; --force re-imports it there",
                    }
                )
                continue
            if old and old.split(":", 1)[0] == pl.kind:
                pl.page_id = old
            elif old:
                # The kind changed (a guide re-imported as a Runbook): the prefix must follow it; the name stays.
                pl.page_id = unique(pl, f"{pl.kind}:{old.split(':', 1)[1]}", pl.prior)
                retarget(pl, old, pl.page_id)
            else:
                pl.page_id = unique(pl, f"{pl.kind}:{Path(pl.name).stem}", pl.prior)
            # In a snapshot the page moves where ctx now places it, when free; git's rename detection follows.
            moves = (
                snapshot
                and pl.dest not in claimed
                and pl.dest not in freed
                and not (into and (into / pl.dest).exists())
            )
            if pl.prior != pl.dest and pl.dest in freed:
                pl.note = (
                    f"{pl.origin}: stays at {pl.prior} for this run: {pl.dest} is the page of an item this snapshot "
                    "removes, and taking it at once would merge that page's edits into this one; the next import "
                    "moves it"
                )
            elif pl.prior != pl.dest and not moves:
                pl.note = (
                    f"{pl.origin}: re-imported over {pl.prior}, where an earlier import put it; {why_moved(pl)}: "
                    "move it there by hand (git mv)"
                )
            if not moves:
                pl.dest = pl.prior
        else:
            natural = Path(pl.name).stem
            if pl.dest in freed and pl.kind == "table":
                conflict(
                    pl,
                    f"{pl.dest} is the page of an item this snapshot removes, and a Table page is not renamed (its id "
                    "names the table): it is imported on the next run",
                )
                continue
            if pl.dest in freed:
                was = beside(pl, rename_suffix or "new")
                note = (
                    f"{pl.origin}: {was} is the page of an item this snapshot removes; imported as {pl.dest}, with "
                    "an id of its own, so edits made to the removed page do not merge into this one (the next "
                    f"import moves it to {was})"
                )
                pl.note = f"{pl.note}; {note.split(': ', 1)[1]}" if pl.note else note
                taken_why = None
            else:
                natural = ""
                taken_why = taken_by(pl)
            if taken_why and rename_suffix and pl.kind != "table":
                holder = claimed.get(pl.dest)
                was = beside(pl)
                note = (
                    f"{pl.origin}: {was} is taken ({f'by {holder}' if holder else 'a page in the repo'}); "
                    f"imported beside it as {pl.dest}: a possible "
                    "duplicate, so read the two side by side and merge them by hand"
                )
                pl.note = f"{pl.note}; {note.split(': ', 1)[1]}" if pl.note else note
                out.renamed.append(
                    {"path": pl.dest, "source": pl.origin, "beside": was}
                )
            elif taken_why:
                conflict(
                    pl,
                    taken_why
                    if pl.kind != "table" or not rename_suffix
                    else f"{taken_why} (a Table page is not renamed: its id names the table)",
                )
                continue
            # --force over a page this import did not write frees that page's id.
            mine = pl.dest if force and not rename_suffix else None
            base = f"{pl.kind}:{natural or Path(pl.name).stem}"
            held = taken(base, mine)
            if held and pl.kind == "table":
                # A Table id names the table; two pages cannot describe one table, so no prefix makes it unique.
                conflict(
                    pl,
                    f"its id {base} is {held}'s: two pages cannot describe one table",
                )
                continue
            pl.page_id = unique(pl, base, mine)
            if held:
                note = f"{pl.origin}: id {base} is {held}'s; imported as {pl.page_id}"
                pl.note = f"{pl.note}; {note.split(': ', 1)[1]}" if pl.note else note
        owner[pl.page_id] = pl.dest
        claimed[pl.dest] = pl.origin
        writes.append(pl)
    ids = {str(pl.rel): pl.page_id for pl in plans if pl.page_id}

    found_covers = covers_and_missing([pl.body for pl in writes], exists, keep_case)
    recorded, provenance_notes = provenance(writes)
    for pl, (cov, missing) in zip(writes, found_covers, strict=True):
        rel, fm, body, kind, dest, origin = (
            pl.rel,
            pl.fm,
            pl.body,
            pl.kind,
            pl.dest,
            pl.origin,
        )
        ptype, domain = pl.ptype, pl.domain
        notes: list[str] = [pl.note] if pl.note else []
        if missing:
            out.uncovered.append({"path": dest, "source": origin, "tables": missing})
            notes.append(uncovered_note(dest, missing))
        if pl.type_note:
            notes.append(f"{origin}: {pl.type_note}")
        if ptype not in TYPE_KIND:
            notes.append(
                f"{origin}: type {ptype} is not a page type ctx knows ({', '.join(PAGE_TYPES)}); kept, "
                "and placed with the guides"
            )
        if not fm:
            h = HEADING.search(body)
            fm = {
                "title": h.group(1).strip() if h else rel.stem.replace("-", " ").title()
            }
            notes.append(
                f"{origin}: no frontmatter; title taken from the first heading"
            )
        related = []
        for r in fm.get("relatedGuides") or []:
            tries = [r, r + ".md", str(rel.parent / r), str(rel.parent / (r + ".md"))]
            key = next((t for t in tries if t in ids), None)
            if key:
                related.append(ids[key])
            else:
                notes.append(f"{origin}: related guide '{r}' not found")
        todo: list[dict] = []

        def fill(field_: str, detail: str, todo: list = todo, dest: str = dest) -> None:
            todo.append({"kind": "edit", "path": dest, "detail": f"{field_}: {detail}"})

        page_id = pl.page_id
        description = fm.get("description")
        if not description and kind in ("guide", "policy", "routing"):
            description = (
                GUIDE_TODO
                if kind == "guide"
                else f"TODO(owner): what this {kind} is for"
            )
            fill(
                "description",
                f"say {'which question this guide answers' if kind == 'guide' else 'what it is for'} "
                "(it holds a TODO placeholder)",
            )
        extra: dict = {}
        if kind == "table":
            fqn = page_id.split(":", 1)[1]
            if len(fqn.split(".")) != 3 or not all(fqn.split(".")):
                fill(
                    "id",
                    f"{page_id} does not name a table: a Table id is table:<database>.<schema>.<table> (deploy "
                    "builds the dataset URN from it); set it, and name the file to match",
                )
                notes.append(
                    f"{origin}: a Table id names the table as database.schema.table; {fqn} does not, so set "
                    f"id in {dest} by hand"
                )
            if not fm.get("grain"):
                extra["grain"] = "TODO: one row per ..."
                fill("grain", "say what one row is (it holds a TODO placeholder)")
            if not domain and not fm.get("domain"):
                fill(
                    "domain",
                    "a table page belongs to a domain; set it and move the page to domains/<d>/tables/",
                )
        if kind == "policy":
            if not fm.get("owners"):
                extra["owners"] = ["TODO(owner)"]
                fill("owners", "name who owns the policy (it holds a TODO placeholder)")
            if not fm.get("applies_to"):
                extra["applies_to"] = sorted(cov)
                if not cov:
                    fill(
                        "applies_to",
                        "list what the policy applies to (no table it names was found in DataHub)",
                    )
        has_covers = kind not in ("table", "policy")
        if has_covers and not cov and not fm.get("covers"):
            fill(
                "covers",
                "list the tables this page is about (no table it names was found in DataHub)",
            )
        front = {
            "id": page_id,
            "type": ptype,
            "title": fm.get("title") or fm.get("name"),
            **({"description": description} if description else {}),
            **({"domain": f"domain:{domain}"} if domain else {}),
            **({"tags": fm["tags"]} if fm.get("tags") else {}),
            **({"covers": sorted(cov)} if has_covers else {}),
            "related": related,
            **extra,
            **{
                k: v
                for k, v in fm.items()
                if k
                not in ("name", "title", "description", "tags", "relatedGuides", "type")
            },
            "migrated_from": recorded[origin],
        }
        out.files[dest] = page(front, body)
        out.notes.extend(notes)
        out.todo.extend(todo)
        out.imported.append(
            {"path": dest, "source": origin, "type": ptype, "type_from": pl.type_from}
        )
        if pl.type_from == "default":
            out.defaulted.append(dest)
    out.notes.extend(provenance_notes)
    return out


def import_items(
    importer: str,
    items: Iterable[Any],
    exists: ExistsFn,
    page_type: str | None = None,
    into: Path | None = None,
    force: bool = False,
    keep_case: bool = False,
    rename_suffix: str | None = None,
    domain_map: dict[str, str] | None = None,
    snapshot: bool = False,
    freed: Collection[str] = (),
    taken_ids: dict[str, str] | None = None,
) -> ImportResult:
    """An importer plugin's items (plugins.SourceItem) as pages, by the same rules as `ctx import guides`: an item's
    `path` places it as a file's path under --path does (a folder is a domain, a folder named for a page type gives
    the type), and its `type` and `title`, when set, stand in for frontmatter the item lacks. `migrated_from` is
    `<importer>:<id>@<version>`, so a re-import finds the page an earlier one wrote, wherever it sits. An item that
    cannot be a page is in `skipped`, with why."""
    out = ImportResult()
    found: list[_Found] = []
    versions: dict[str, str] = {}
    seen: set[str] = set()

    def skip(where: str, reason: str) -> None:
        out.skipped.append({"path": where, "reason": reason})

    for item in items:
        iid = str(getattr(item, "id", "") or "").strip()
        where = (
            f"{importer}:{iid}"
            if iid
            else f"{importer}:{getattr(item, 'path', '') or '?'}"
        )
        if not iid or any(c in iid for c in "@ \t\n"):
            skip(where, "an item needs an id with no @ or spaces (its importer's bug)")
            continue
        if iid in seen:
            skip(where, "the importer gave this id twice; the first was imported")
            continue
        seen.add(iid)
        raw = str(getattr(item, "path", "") or "").strip().strip("/")
        rel = PurePosixPath(raw)
        if not raw or ".." in rel.parts or rel.name.startswith("."):
            skip(
                where,
                f"path {raw!r} cannot be a page's path (empty, hidden, or with ..)",
            )
            continue
        if rel.suffix.lower() not in IMPORTED_SUFFIXES:
            rel = rel.with_name(rel.name + ".md")
        if (
            rel.name.lower() == "readme.md"
            or rel.name in AGENT_FILES
            or rel.name in LISTINGS
        ):
            skip(
                where,
                f"{rel.name} is not a page name ctx imports (a README, agent instructions or a listing)",
            )
            continue
        body = str(getattr(item, "body", "") or "")
        fm = getattr(item, "frontmatter", None)
        if fm is None or fm == {}:
            try:
                fm, body = split(body)
            except (yaml.YAMLError, ValueError) as e:
                skip(where, f"frontmatter is not valid YAML: {_yaml_error(e)}")
                continue
        if not isinstance(fm, dict):
            skip(where, "frontmatter is not a YAML mapping")
            continue
        if not body.strip():
            skip(where, "empty")
            continue
        fm = dict(fm)
        title = str(getattr(item, "title", "") or "").strip()
        if title and not (fm.get("title") or fm.get("name")):
            fm["title"] = title
        kind_hint = str(getattr(item, "type", "") or "").strip()
        if kind_hint and not fm.get("type"):
            fm["type"] = kind_hint
        key = f"{importer}:{iid}"
        versions[key] = re.sub(
            r"\s+", "-", str(getattr(item, "version", "") or "").strip()
        )
        found.append(_Found(rel, fm, body, key, (key,)))

    def provenance(writes: list[_Plan]) -> tuple[dict[str, str], list[str]]:
        return {
            pl.origin: pl.origin
            + (f"@{versions[pl.origin]}" if versions.get(pl.origin) else "")
            for pl in writes
        }, []

    return import_found(
        found,
        out,
        exists,
        provenance,
        domain_map=domain_map,
        page_type=page_type,
        into=into,
        force=force,
        keep_case=keep_case,
        rename_suffix=rename_suffix,
        snapshot=snapshot,
        freed=freed,
        taken_ids=taken_ids,
    )


def suggest_domain(
    covers: Iterable[str],
    title: str,
    guide_domains: dict[str, collections.Counter],
    guide_words: dict[str, set[str]],
) -> dict[str, str] | None:
    """The domain whose guides cover most of these tables; else the one whose guide names share most title words."""
    votes: collections.Counter = collections.Counter()
    for t in covers:
        votes.update(guide_domains.get(id_key(t), {}))
    top = votes.most_common(2)
    if top and (len(top) == 1 or top[0][1] > top[1][1]):
        return {
            "domain": f"domain:{top[0][0]}",
            "by": "tables",
            "reason": f"guides covering its tables: {dict(votes)}",
        }
    words = set(re.findall(r"[a-z]{4,}", title.lower())) - STOP
    score = collections.Counter({d: len(words & w) for d, w in guide_words.items()})
    best = score.most_common(2)
    if best and best[0][1] >= 2 and (len(best) == 1 or best[0][1] > best[1][1]):
        return {
            "domain": f"domain:{best[0][0]}",
            "by": "title match",
            "reason": f"title shares {best[0][1]} words with {best[0][0]} guide names",
        }
    return None


def guide_index(guides: Iterable) -> tuple:
    """(table -> Counter(domain)), (domain -> words in guide names) from the repo's domain guides."""
    by_table: dict[str, collections.Counter] = {}
    words: dict[str, set[str]] = collections.defaultdict(set)
    for g in guides:
        if not g.domain:
            continue
        for t in g.covers:
            by_table.setdefault(id_key(t), collections.Counter())[g.domain] += 1
        words[g.domain] |= (
            set(
                re.findall(
                    r"[a-z]{4,}",
                    str(g.fm.get("title") or g.fm.get("name") or "").lower(),
                )
            )
            - STOP
        )
    return by_table, words


def import_datahub_docs(
    docs: Sequence[Document],
    exists: ExistsFn,
    tenant: str,
    guides: Iterable,
    keep_case: bool = False,
    as_guide: Iterable[str] = (),
) -> ImportResult:
    """Adopt DataHub documents. They start in shared/ (or runbooks/) with a suggested domain; owners move them.
    A document in `as_guide` (one asked for by URN) with no subtype, or one ctx has no page type for, is adopted as
    a Guide; any other such document is skipped. A semantic anchor or a folder document is never adopted: each one
    not adopted is in `not_adopted`, with why."""
    by_table, words = guide_index(list(guides))
    by_urn = set(as_guide)
    covers = covers_and_missing([d.text for d in docs], exists, keep_case)
    out = ImportResult()
    for d, (cov, missing) in zip(docs, covers, strict=True):
        kind = ADOPT_KIND.get(d.subtype or "")
        never = (
            "a semantic anchor, which stays in DataHub"
            if d.subtype == ANCHOR_SUBTYPE
            else "a folder document (ctx deploy publishes one per folder)"
            if d.folder
            else None
        )
        # A document asked for by URN is named with why it was not adopted (`not_adopted`), not in a note.
        if never:
            out.not_adopted[d.urn] = f"is {never}"
            if d.urn not in by_urn:
                out.notes.append(f"{d.urn}: is {never}; skipped")
            continue
        if not kind and d.urn in by_urn:
            kind = "guide"
            out.notes.append(
                f"{d.urn}: "
                + (
                    "has no subtype in DataHub"
                    if not d.subtype
                    else f"subtype {d.subtype} is not a kind ctx adopts"
                )
                + "; adopted as a Guide"
            )
        if not kind:
            out.not_adopted[d.urn] = f"subtype {d.subtype} is not adoptable"
            out.notes.append(f"{d.urn}: subtype {d.subtype} is not adoptable; skipped")
            continue
        cov = set(unique_ids([*sorted(cov), *d.tables]))
        # A table the document links in DataHub is covered, whatever DataHub's search said of its name.
        linked = {id_key(t) for t in cov}
        missing = [m for m in missing if id_key(f"table:{m}") not in linked]
        common: dict[str, object] = {
            "title": d.title,
            "covers": sorted(cov),
            "source": d.urn,
            "migrated_from": f"{tenant} {d.urn}",
        }
        # A file name cut at a word, as a person would shorten the title.
        name = slug(d.title, 40 if kind == "runbook" else 60, at_word=True)
        if kind == "runbook":
            front, dest = (
                {"id": f"runbook:{name}", "type": "Runbook", **common},
                f"runbooks/{name}.md",
            )
        else:
            sugg = suggest_domain(cov, d.title, by_table, words)
            status = (
                re.search(r"\*{0,2}Status\*{0,2}:?\*{0,2}\s*([A-Za-z]+)", d.text)
                if kind == "decision"
                else None
            )
            if kind == "decision":
                front = {
                    "id": f"decision:{name}",
                    "type": "Decision",
                    **({"decision_status": status.group(1).lower()} if status else {}),
                    **common,
                    "gate": "shared",
                }
                dest = f"shared/decisions/{name}.md"
            else:
                front = {
                    "id": f"guide:{name}",
                    "type": "Guide",
                    "description": "TODO(owner): which question this guide answers",
                    **common,
                }
                dest = f"shared/guides/{name}.md"
            if sugg:
                front["suggested_domain"] = sugg
        out.files[dest] = page(front, "\n" + d.text.strip() + "\n")
        if missing:
            out.uncovered.append({"path": dest, "source": d.urn, "tables": missing})
            out.notes.append(uncovered_note(dest, missing))
        suggested = front.get("suggested_domain")
        out.imported.append(
            {
                "urn": d.urn,
                "title": d.title,
                "path": dest,
                "suggested_domain": suggested.get("domain")
                if isinstance(suggested, dict)
                else None,
                "datahub_domain": d.domain[1] or d.domain[0] if d.domain else None,
            }
        )
    return out


# DataHub platform -> sqlglot dialect, for platforms whose name is not already the dialect's.
PLATFORM_DIALECTS = {
    "mssql": "tsql",
    "mariadb": "mysql",
    "postgresql": "postgres",
    "glue": "athena",
}
SQL_DIALECTS = frozenset(
    {
        "athena",
        "bigquery",
        "clickhouse",
        "databricks",
        "doris",
        "dremio",
        "drill",
        "druid",
        "duckdb",
        "exasol",
        "fabric",
        "hive",
        "materialize",
        "mysql",
        "oracle",
        "postgres",
        "presto",
        "redshift",
        "risingwave",
        "singlestore",
        "snowflake",
        "spark",
        "sqlite",
        "starrocks",
        "teradata",
        "trino",
        "tsql",
    }
)
# Tried in order when the repo has no dialect or its dialect cannot parse the query: sqlglot's default reader,
# then backticked names.
FALLBACK_DIALECTS = ("", "bigquery", "snowflake")
PLATFORM = re.compile(r"urn:li:dataPlatform:([^,()]+)")


def table_template(cfg: object) -> str | None:
    """ctx.yaml's `sync.table_dataset_urn`; None when unset or ctx.yaml is not shaped as ctx writes it."""
    sync = cfg.get("sync") if isinstance(cfg, dict) else None
    value = sync.get("table_dataset_urn") if isinstance(sync, dict) else None
    return str(value) if value else None


def warehouse_platform(cfg: object) -> str | None:
    """The DataHub platform of the repo's warehouse, from ctx.yaml's `sync.table_dataset_urn`."""
    m = PLATFORM.search(table_template(cfg) or "")
    return (m.group(1).strip() or None) if m else None


def keeps_table_case(cfg: object) -> bool:
    """Whether table names keep the case they are written in: only on a warehouse whose DataHub connector keeps it in
    dataset URNs (BigQuery's `my-project.Analytics.Events`). The SQL connectors (Snowflake, Redshift, Postgres,
    Databricks, ...) lower-case names, and so does ctx for them and when no warehouse is named."""
    platform = warehouse_platform(cfg)
    return platform is not None and platform.lower() in KEEP_CASE_PLATFORMS


def sql_dialect(cfg: object) -> str | None:
    """The sqlglot dialect of the repo's warehouse, from the platform in ctx.yaml's `sync.table_dataset_urn`."""
    platform = (warehouse_platform(cfg) or "").lower()
    dialect = PLATFORM_DIALECTS.get(platform, platform)
    return dialect if dialect in SQL_DIALECTS else None


# Where a guide's tables are looked up when ctx.yaml names no warehouse.
DEFAULT_TABLE_PLATFORMS = ("snowflake", "dbt")


def table_platforms(cfg: object) -> tuple[str, ...]:
    """The DataHub platforms a guide's table names are looked up on: the repo warehouse's and dbt (Snowflake's and
    dbt's for a dbt warehouse, as without one)."""
    platform = warehouse_platform(cfg)
    if not platform or platform.lower() == "dbt":
        return DEFAULT_TABLE_PLATFORMS
    return tuple(dict.fromkeys((platform, "dbt")))


def eval_tables(
    sql: str, dialect: str | None = None, keep_case: bool = False
) -> list[str]:
    """Fully qualified tables a reference query reads (CTE names excluded), as `table:db.schema.table` ids.

    Parsed in `dialect`; a query that dialect parses gives its answer, even no table. Only when there is no dialect,
    or it cannot parse the query, is each fallback dialect tried until one finds a table. Names are lower-cased
    unless `keep_case` (`keeps_table_case`)."""
    if dialect:
        found = _tables_in(sql, dialect, keep_case)
        if found is not None:
            return found
    for d in FALLBACK_DIALECTS:
        out = _tables_in(sql, d, keep_case)
        if out:
            return out
    return []


def _tables_in(sql: str, dialect: str, keep_case: bool = False) -> list[str] | None:
    """The `table:` ids in `sql` read as `dialect`; None when it cannot parse it. A name of other than three parts
    (`server.db.schema.table`, `schema.table`) names no table ctx can match."""
    import sqlglot  # optional dependency: only eval import parses SQL

    out: list[str] = []
    try:
        trees = sqlglot.parse(sql, read=dialect or None)
    except Exception:  # noqa: BLE001 - unparseable in this dialect
        return None
    for t in trees:
        if t is None:
            continue
        ctes = {c.alias_or_name.lower() for c in t.find_all(sqlglot.exp.CTE)}
        for tb in t.find_all(sqlglot.exp.Table):
            # One quoted identifier can hold several parts (`project.dataset.table`); split it.
            parts = [p for part in tb.parts for p in part.name.split(".") if p]
            name = ".".join(parts)
            if len(parts) == 3 and name.lower() not in ctes:
                out.append(f"table:{name if keep_case else name.lower()}")
    return unique_ids(out)


def _without_marker(description: str | None) -> str | None:
    """A DataHub eval's description without ctx's marker (any repo's), else as it is."""
    if not description:
        return description
    head, found = split_marker(str(description))
    return head.rstrip() if found else description


# The DataHub eval condition types an eval file can hold (§7.3.3).
EVAL_CONDITIONS = ("LLM_JUDGE", "ASSET_REFERENCE")


def _criteria(
    conditions: Sequence[dict], table_template: str | None
) -> tuple[list[dict], list[str]]:
    """`criteria` for every ASSET_REFERENCE condition: `uses: table:…` for a required dataset the repo's template
    rebuilds exactly, else `references: <urn>`; then `must_not_reference` for each forbidden asset. Also the
    required URNs, in order."""
    must: list[str] = []
    must_not: list[str] = []
    for c in conditions:
        if c.get("type") != "ASSET_REFERENCE":
            continue
        ref = c.get("assetReference") or {}
        must += [u for u in ref.get("mustReference") or [] if u not in must]
        must_not += [u for u in ref.get("mustNotReference") or [] if u not in must_not]
    out: list[dict] = []
    for u in must:
        table = table_of(u)
        rebuilt = (
            table_template.replace("{fqn}", table.split(":", 1)[1])
            if table and table_template
            else None
        )
        out.append({"uses": table} if rebuilt == u else {"references": u})
    out += [{"must_not_reference": u} for u in must_not]
    return out, must


def import_evals(
    evals: Sequence[dict],
    guides: Iterable,
    dialect: str | None = None,
    keep_case: bool = False,
    existing: Iterable[tuple[str, dict]] = (),
    taken: Iterable[str] = (),
    table_template: str | None = None,
    domains: Iterable[str] = (),
) -> ImportResult:
    """Evals start in shared/evals with a suggested domain; a domain adopts them in a later PR.

    Every eval gets a `suggested_domain`: the domain whose guides cover most of its tables; else, for an eval read
    from a file, the domain (of `domains`, the slugs ctx.yaml declares) a folder in its source path is named for;
    else `{domain: null, reason}`, saying why there is none.

    Everything DataHub holds is kept (§7.3.3): every accepted answer (a SQL eval's each in a `.sql` file:
    `<slug>.sql`, `<slug>.2.sql` ...), every LLM_JUDGE condition's guidelines (none: `judge: none`), and the assets
    the answer must and must not reference. One accepted answer and one judge are written as single strings, as
    before. An eval with a condition type ctx does not know is not imported (`not_imported`, with why).

    `dialect` (sqlglot's name) is how reference SQL is parsed for the tables it covers; `table_template` is the
    repo's `sync.table_dataset_urn`. `existing`: (path, eval) of each eval in the repo. One imported before (its
    `provenance.datahub` is the eval's URN) is skipped, wherever it was moved: the repo owns it now (`skipped`). A
    new one gets a name no eval in the repo has, nor a file in `taken` (paths).

    An eval read from a file (`ctx import evals --from`, §7.3.4) carries `ctx`: `slug` (its file name), `names` (a
    name per LLM_JUDGE condition, by position, or None), `extra` and `source`. It may have no `urn`: it then lives
    only in the repo."""
    by_table, _ = guide_index(list(guides))
    mine: dict[str, str] = {}  # URN -> the eval's file
    used: set[str] = {Path(p).stem for p in taken}
    for path, doc in existing:
        name = str(doc.get("id") or "").removeprefix("eval:")
        used |= {name, Path(path).stem} - {""}
        urn = (doc.get("provenance") or {}).get("datahub")
        if isinstance(urn, str) and urn:
            mine.setdefault(urn, path)
    out = ImportResult()
    for e in evals:
        local = e.get("ctx") or {}
        if e.get("urn") in mine:
            out.skipped.append(
                {
                    "name": e["name"],
                    "urn": e["urn"],
                    "path": mine[e["urn"]],
                    "why": "already in the repo",
                }
            )
            continue
        conditions = e.get("conditions") or []
        unknown = sorted(
            {str(c.get("type")) for c in conditions} - set(EVAL_CONDITIONS)
        )
        if unknown:
            out.not_imported.append(
                {
                    "name": e["name"],
                    "urn": e.get("urn"),
                    "path": local.get("path"),
                    "why": f"condition type {', '.join(unknown)}: ctx evals hold "
                    f"{' and '.join(EVAL_CONDITIONS)} only",
                }
            )
            continue
        base = slug(local.get("slug") or e["name"], 56, "_") or "eval"
        sid, k = base, 2
        while sid in used:
            sid, k = f"{base}_{k}", k + 1
        used.add(sid)
        dest = f"shared/evals/{sid}.yaml"
        stem = dest.rsplit(".", 1)[0]
        refs = [str(o.get("output") or "") for o in e.get("referenceOutputs") or []]
        # DataHub Cloud reads a null evalType as SQL.
        kind = str(e.get("evalType") or "SQL")
        is_sql = kind.upper() == "SQL"
        covers = (
            unique_ids(
                [
                    t
                    for r in refs
                    if r.strip()
                    for t in eval_tables(r, dialect, keep_case)
                ]
            )
            if is_sql
            else []
        )
        criteria, must = _criteria(conditions, table_template)
        covers = unique_ids([*covers, *filter(None, (table_of(u) for u in must))])
        sugg = suggest_domain(covers, "", by_table, {}) or _domain_from_folder(
            local.get("path"), covers, by_table, domains
        )
        rubrics = [
            str((c.get("llmJudge") or {}).get("guidelines") or "")
            for c in conditions
            if c.get("type") == "LLM_JUDGE"
        ]
        # One non-empty answer, or one non-empty rubric, is a single string (§7.3.3).
        single = len(refs) == 1 and bool(refs[0].strip())
        sql_names = [
            f"{Path(stem).name}.sql" if i == 1 else f"{Path(stem).name}.{i}.sql"
            for i in range(1, len(refs) + 1)
        ]
        names = list(local.get("names") or [])[: len(rubrics)]
        if not rubrics:
            judge: Any = "none"
        elif any(names):
            judge = {
                "guidelines": [
                    {"name": n, "rubric": r} if n else r
                    for n, r in zip(
                        names + [None] * (len(rubrics) - len(names)),
                        rubrics,
                        strict=True,
                    )
                ]
            }
        elif len(rubrics) == 1 and rubrics[0].strip():
            judge = {"guidelines": rubrics[0]}
        else:
            judge = {"guidelines": rubrics}
        listed = sql_names if is_sql else refs
        doc = {
            "id": f"eval:{sid}",
            "tier": "candidate",
            "owners": ["TODO(owner)"],
            "question": e["question"],
            "eval_type": kind,
            "covers": covers,
            "grading": "query"
            if is_sql and refs
            else "judge_only"
            if not refs
            else "answer",
            "reference_query": (listed[0] if single else listed)
            if is_sql and refs
            else None,
            "reference_answer": (listed[0] if single else listed)
            if refs and not is_sql
            else None,
            "criteria": criteria,
            "judge": judge,
            "gate": "shared",
            "suggested_domain": sugg,
            "target_agent": e.get("agentUrn"),
            "provenance": {
                k: v
                for k, v in {
                    "datahub": e.get("urn"),
                    "origin": e.get("origin"),
                    "name": e["name"] if local.get("named", True) else None,
                    # Without ctx's marker: the deploy writes its own (§5.6).
                    "description": _without_marker(e.get("description")),
                    "source": local.get("source"),
                }.items()
                if v is not None
            },
            "extra": local.get("extra"),
        }
        doc = {k: v for k, v in doc.items() if v not in (None, [], {})}
        # The header first (§5.2), then the eval as before.
        out.files[dest] = ev.HEADER + yaml.safe_dump(
            doc, sort_keys=False, allow_unicode=True, width=110
        )
        if is_sql:
            for name, ref in zip(sql_names, refs, strict=True):
                out.files[f"shared/evals/{name}"] = ref.rstrip() + "\n"
        out.imported.append(
            {
                "name": e["name"],
                "urn": e.get("urn"),
                "path": dest,
                "source": local.get("source"),
                "answers": len(refs),
                "judges": len(rubrics),
                "extra": sorted(local.get("extra") or {}),
                "covers": len(covers),
                "suggested_domain": (sugg or {}).get("domain"),
                "suggested_reason": (sugg or {}).get("reason"),
            }
        )
    return out


def _domain_from_folder(
    path: str | None,
    covers: Sequence[str],
    by_table: dict[str, collections.Counter],
    domains: Iterable[str],
) -> dict[str, Any]:
    """An eval's `suggested_domain` when its tables suggest none: the declared domain a folder in its source path
    (`path`, in the folder it was imported from) is named for, else `{domain: None, reason}`."""
    slugs = {str(d).rsplit(".", 1)[-1].casefold(): str(d) for d in domains}
    for folder in reversed(Path(path).parts[:-1] if path else ()):
        if folder.casefold() in slugs:
            hit = slugs[folder.casefold()]
            return {
                "domain": f"domain:{hit}",
                "by": "folder",
                "reason": f"its source file is in a folder named {folder}",
            }
    votes: collections.Counter = collections.Counter()
    for t in covers:
        votes.update(by_table.get(id_key(t), {}))
    if not covers:
        why = "it covers no table"
    elif not votes:
        why = "no domain's guides cover its tables"
    else:
        why = f"guides of several domains cover its tables equally: {dict(votes)}"
    if path:
        why += f", and no folder in {path} is named for a domain"
    return {"domain": None, "reason": why}


def _glob(pattern: str) -> bool:
    return any(c in pattern for c in "*?[")


def name_matches(name: str, pattern: str) -> bool:
    """`--match`: a glob (`*`, `?`, `[...]`) matches the whole name, other text anywhere in it; case is ignored."""
    name, pattern = name.lower(), pattern.lower()
    return fnmatch.fnmatchcase(name, pattern) if _glob(pattern) else pattern in name


def _urn_or_id(value: str, urn: str, name: str = "") -> bool:
    """`value` names this entity: its URN, the id after the URN's last colon, or its display name (any case)."""
    v = value.strip().lower()
    return v in {urn.lower(), urn.rsplit(":", 1)[-1].lower(), name.strip().lower()} - {
        ""
    }


def in_domain(domain: tuple[str, str] | None, wanted: Sequence[str]) -> bool:
    """`--domain`: the entity's DataHub domain is one of `wanted` (each a URN, the URN's id, or the name)."""
    return domain is not None and any(_urn_or_id(w, *domain) for w in wanted)


def select_evals(
    evals: Sequence[dict],
    urns: Sequence[str] = (),
    matches: Sequence[str] = (),
    domains: Sequence[str] = (),
) -> list[dict]:
    """The evals every given filter keeps (a filter given twice keeps either value). `domains` reads the eval's
    `domain`, which `DataHub.evals(domain=True)` asks for."""
    out = []
    for e in evals:
        if urns and e.get("urn") not in urns:
            continue
        if matches and not any(
            name_matches(str(e.get("name") or ""), m) for m in matches
        ):
            continue
        if domains and not in_domain(domain_of(e), domains):
            continue
        out.append(e)
    return out


def tenant_exists(
    dh: DataHub,
    platforms: Iterable[str] = DEFAULT_TABLE_PLATFORMS,
    template: str | None = None,
) -> ExistsFn:
    """Which names exist as datasets: the repo's `table_template` (platform instance and env), or on these
    platforms (`table_platforms`)."""
    platforms = tuple(platforms)
    return lambda fqns: dh.existing_tables(fqns, platforms, template)
