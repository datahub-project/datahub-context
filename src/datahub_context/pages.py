# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Read a context repo's pages (from the working tree or a git ref) and classify them by kind: a page's
frontmatter says what it is and which domain it belongs to; its folder is the fallback for the domain."""

import fnmatch
import posixpath
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from datahub_context import standard
from datahub_context.eval_format import sql_names
from datahub_context.eval_version import is_eval, other_kind

# A page's kind comes from its frontmatter `type` (profile 0.8); where the file sits does not matter.
TYPE_KIND = {
    "Table": "table",
    "Guide": "guide",
    "Routing": "routing",
    "Decision": "decision",
    "Runbook": "runbook",
    "Policy": "policy",
}
# Where `ctx new` writes each kind (the standard layout). `{d}` is the page's domain folder.
STANDARD_DIRS = {
    "table": ("{d}/tables",),
    "guide": ("{d}/guides", "shared/guides"),
    "routing": ("shared/routing",),
    "decision": ("{d}/decisions", "shared/decisions"),
    "runbook": ("runbooks",),
    "policy": ("{d}/policies", "shared/policies"),
    "eval": ("{d}/evals", "shared/evals"),
}
# Folders of pages, never a domain's folder: a `skills/` inside one is an ordinary folder (SPEC §11.2).
_NOT_DOMAIN_FOLDERS = frozenset(
    {
        "tables",
        "guides",
        "decisions",
        "policies",
        "evals",
        "routing",
        "runbooks",
        "semantic",
        "ontology",
        "skills",
        "..",
    }
)
# Profile 0.7 classified by these paths; `ctx upgrade` still reads them to migrate older repos.
KINDS = {
    "table": re.compile(r"^domains/[^/]+/tables/[^/]+\.md$"),
    "guide": re.compile(r"^(domains/[^/]+|shared)/guides/[^/]+\.md$"),
    "routing": re.compile(r"^shared/routing/[^/]+\.md$"),
    "decision": re.compile(r"^(domains/[^/]+|shared)/decisions/[^/]+\.md$"),
    "runbook": re.compile(r"^runbooks/[^/]+\.md$"),
    "eval": re.compile(r"^(domains/[^/]+|shared)/evals/[^/]+\.yaml$"),
}


@dataclass
class Page:
    path: str
    kind: str
    fm: dict[str, Any]
    body: str
    text: str
    domain: str | None = None
    covers: list[str] = field(default_factory=list)
    # The domain whose folder holds the file, when that differs from what the page declares (DOM002).
    folder_domain: str | None = None

    @property
    def id(self) -> str:
        return str(self.fm.get("id") or "")

    @property
    def titles(self) -> set:
        return {str(self.fm.get(k)) for k in ("name", "title") if self.fm.get(k)} | {
            Path(self.path).name
        }


# Folder READMEs and the OKF listings (index.md, log.md) describe a folder; they are not pages of its kind.
NOT_PAGES = ("README.md", "index.md", "log.md")
# Instructions for a coding agent working in the repo (CLAUDE.md imports AGENTS.md); they are not context.
AGENT_FILES = ("CLAUDE.md", "GEMINI.md")
# Tooling, not context: the profile's schemas and hidden folders (.github, .ctx, .claude).
NOT_PAGE_DIRS = ("schemas/",)
# A team skill is an Agent Skills bundle (agentskills.io): `skills/<name>/SKILL.md` at the context root or in a
# domain's folder (SPEC §11). Its files are the bundle's, not pages.
SKILL_FILE = "SKILL.md"
SKILLS_FOLDER = "skills"
SKILL_PREFIX = "skill:"


@dataclass(frozen=True)
class Layout:
    """Where each domain lives: `ctx.yaml` `domains.<d>.path`, default `domains/<d>` (`finance.revenue` under
    its parent's folder)."""

    domains: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "Layout":
        specs = config.get("domains") or {}
        out: dict[str, str] = {}
        for key in sorted(map(str, specs), key=lambda k: k.count(".")):
            spec = specs.get(key)
            parent, _, child = key.rpartition(".")
            default = (
                f"{out[parent]}/{child}"
                if parent in out
                else "domains/" + key.replace(".", "/")
            )
            path = spec.get("path") if isinstance(spec, dict) else None
            out[key] = str(path or default).strip("/")
        return cls(out)

    def path_of(self, domain: str) -> str:
        return self.domains.get(domain) or "domains/" + domain.replace(".", "/")

    @property
    def default_domain(self) -> str | None:
        """The domain when `ctx.yaml` declares exactly one: a metric with no domain of its own takes it (SPEC §4.5)."""
        return next(iter(self.domains)) if len(self.domains) == 1 else None

    def domain_at(self, path: str) -> str | None:
        """The domain whose folder holds `path`: the longest declared folder, else `domains/<d>/` for a folder
        `ctx.yaml` does not declare."""
        best = max(
            (d for d, p in self.domains.items() if path.startswith(p + "/")),
            key=lambda d: len(self.domains[d]),
            default=None,
        )
        if best is None and path.startswith("domains/") and path.count("/") >= 2:
            best = path.split("/")[1]
        return best

    def under(self, path: str, folder: str) -> tuple[bool, str | None]:
        """(is `path` in a `<folder>/` of the conformed layer or of a domain, that domain). For `semantic` and
        `ontology`, which keep their folders."""
        if path.startswith(folder + "/"):
            return True, None
        head, sep, _ = path.partition(f"/{folder}/")
        if not sep:
            return False, None
        domain = next((d for d, p in self.domains.items() if p == head), None)
        if domain is None and head.startswith("domains/") and head.count("/") == 1:
            domain = head.split("/")[1]
        return domain is not None, domain

    def standard_dirs(self, kind: str, domain: str | None) -> list[str]:
        """The folders `ctx new` would put a page of this kind in, for this domain."""
        dirs = STANDARD_DIRS.get(kind, ())
        if domain is None:
            return [d for d in dirs if "{d}" not in d]
        return [d.format(d=self.path_of(domain)) for d in dirs]


def skill_roots(paths: Iterable[str], layout: Layout | None = None) -> list[str]:
    """The skill bundles among `paths` (relative to the context root): each folder `skills/<name>` that holds a
    SKILL.md, at the root or in a domain's folder (a declared one, else any folder under `domains/`)."""
    layout = layout or Layout()
    out = set()
    for path in paths:
        root, _, name = path.rpartition("/")
        if name != SKILL_FILE:
            continue
        head, _, bundle = root.rpartition("/")
        if not bundle or posixpath.basename(head) != SKILLS_FOLDER:
            continue
        owner = posixpath.dirname(head)
        if owner == "" or owner in layout.domains.values():
            out.add(root)
        elif owner.startswith("domains/") and not (
            # The domain itself may have any name; a folder below it may not be a folder of pages.
            set(owner.split("/")[2:]) & _NOT_DOMAIN_FOLDERS
        ):
            # A domain's folder, nested too: `ctx new skill --domain finance.ar` writes domains/finance/ar/
            # (`path_of`). A folder of pages (guides/, tables/, ...) is no domain's.
            out.add(root)
    return sorted(out)


def skill_root_of(path: str, roots: Iterable[str]) -> str | None:
    """The bundle that holds `path`, if any."""
    return next((r for r in roots if path.startswith(r + "/")), None)


def skill_id(root: str) -> str:
    """A bundle's id: `skill:` and its folder's name."""
    return SKILL_PREFIX + posixpath.basename(root)


def skill_domain(root: str, layout: Layout | None = None) -> str | None:
    """A bundle's domain, from its folder: None for `skills/<name>` at the root."""
    owner = posixpath.dirname(posixpath.dirname(root))
    if not owner:
        return None
    layout = layout or Layout()
    found = next((d for d, p in layout.domains.items() if p == owner), None)
    # An undeclared folder names its domain as `--domain` does: domains/finance/ar is finance.ar (`path_of`).
    return found or owner.split("/", 1)[1].replace("/", ".")


def id_key(ref: object) -> str:
    """A page id as ids are matched: a table id ignores case, since `ctx new table` keeps the name's case and an
    import writes it lower-case. Other ids match exactly."""
    text = str(ref)
    return text.lower() if text[:6].lower() == "table:" else text


def id_keys(refs: Iterable[object] | None) -> set[str]:
    return {id_key(r) for r in refs or () if r is not None}


def kind_of(path: str) -> str | None:
    """The kind profile 0.7 gave a file by its path. Classification uses `parse`; migrations use this."""
    if path.rsplit("/", 1)[-1] in NOT_PAGES:
        return None
    return next((k for k, rx in KINDS.items() if rx.match(path)), None)


def _domain_id(value: object) -> str | None:
    text = str(value or "").strip()
    return text.removeprefix("domain:") or None


def _not_a_page(path: str) -> bool:
    """A listing, a README, tooling or a hidden folder: never read as a page."""
    return (
        path.rsplit("/", 1)[-1] in NOT_PAGES
        or path.startswith(NOT_PAGE_DIRS)
        or any(part.startswith(".") for part in path.split("/")[:-1])
    )


def reads_frontmatter(path: str, text: str) -> bool:
    """Whether the page loader parses this Markdown file's frontmatter to learn its kind."""
    return (
        path.endswith(".md")
        and not _not_a_page(path)
        and text.startswith("---\n")
        and text.count("---\n") >= 2
    )


def unreadable(path: str, text: str) -> Exception | None:
    """The YAML error that keeps the page loader from reading a file it reads as a page or an eval (frontmatter of
    a Markdown page, an eval file where `ctx new` puts evals), else None."""
    if reads_frontmatter(path, text):
        block = text.split("---\n", 2)[1]
    elif kind_of(path) == "eval" and not _not_a_page(path):
        block = text
    else:
        return None
    try:
        yaml.safe_load(block)
    except (yaml.YAMLError, ValueError) as e:  # ValueError: a date YAML rejects
        return e
    return None


def classify(path: str, text: str) -> tuple[str, dict[str, Any], str] | None:
    """(kind, frontmatter, body) when the file is a page or an eval: a Markdown file whose `type` is a kind's, or
    a YAML file that is an eval (`kind: Eval`, or no `kind` and an `eval:` id; SPEC §5.2)."""
    if _not_a_page(path):
        return None
    if path.endswith((".yaml", ".yml")):
        try:
            doc = yaml.safe_load(text)
        except (yaml.YAMLError, ValueError):
            return None  # an eval's is reported by `ctx check` (OKF002), with the line
        if is_eval(doc):
            return "eval", doc, ""
        return None
    if not reads_frontmatter(path, text):
        return None
    _, fm_text, body = text.split("---\n", 2)
    try:
        fm = yaml.safe_load(fm_text) or {}
    except (yaml.YAMLError, ValueError):  # a date YAML rejects raises ValueError
        # Not a page ctx can read; `ctx check` reports it as OKF002 with the line.
        return None
    if not isinstance(fm, dict):
        return None
    kind = TYPE_KIND.get(str(fm.get("type") or ""))
    return (kind, fm, body) if kind else None


def parse(path: str, text: str, layout: Layout | None = None) -> Page | None:
    found = classify(path, text)
    if found is None:
        return None
    kind, fm, body = found
    at = (layout or Layout()).domain_at(path)
    declared = _domain_id(fm.get("domain"))
    domain = declared or at
    return Page(
        path=path,
        kind=kind,
        fm=fm,
        body=body,
        text=text,
        domain=domain,
        covers=list(fm.get("covers") or []),
        folder_domain=at if at != domain else None,
    )


class Repo:
    """A context repo at a ref (None = the working tree). `root` is the context root inside the git repo."""

    def __init__(self, path: Path, ref: str | None = None, root: str = ""):
        self.path, self.ref, self.prefix = (
            Path(path),
            ref,
            (root.strip("/") + "/" if root.strip("/. ") else ""),
        )
        self._exclude: list[str] | None = None
        self._layout: Layout | None = None
        self._skill_roots: list[str] | None = None

    def excluded(self, rel: str) -> bool:
        """Not context: an agent file, or a path matching ctx.yaml's `exclude`. ctx does not check, list or
        publish it."""
        if rel.rsplit("/", 1)[-1] in AGENT_FILES or rel.startswith(".claude/"):
            return True
        if self._exclude is None:
            self._exclude = [str(p) for p in self.config().get("exclude") or []]
        return any(fnmatch.fnmatchcase(rel, p) for p in self._exclude)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def files(self) -> list[str]:
        if self.ref:
            names = self.git("ls-tree", "-r", "--name-only", self.ref).split("\n")
        else:
            names = [
                str(p.relative_to(self.path))
                for p in self.path.rglob("*")
                if p.is_file() and ".git" not in p.parts
            ]
        return sorted(
            rel
            for n in names
            if n
            and n.startswith(self.prefix)
            and not self.excluded(rel := n[len(self.prefix) :])
        )

    def changed(self, base: str) -> list[str]:
        """Files changed since the merge base with `base`, relative to the context root."""
        names = self.git(
            "diff", "--name-only", "--no-renames", f"{base}...{self.ref or 'HEAD'}"
        ).split("\n")
        return sorted(
            rel
            for n in names
            if n
            and n.startswith(self.prefix)
            and not self.excluded(rel := n[len(self.prefix) :])
        )

    def read(self, rel: str) -> str | None:
        """The file's text; None when it is missing or not UTF-8 text (a binary file)."""
        try:
            if self.ref:
                return self.git("show", f"{self.ref}:{self.prefix}{rel}")
            return (self.path / self.prefix / rel).read_text(encoding="utf-8")
        except (subprocess.CalledProcessError, FileNotFoundError, UnicodeDecodeError):
            return None

    def read_bytes(self, rel: str) -> bytes | None:
        """The file's bytes, for a file that may not be text; None when it is missing."""
        try:
            if self.ref:
                return subprocess.run(
                    [
                        "git",
                        "-C",
                        str(self.path),
                        "show",
                        f"{self.ref}:{self.prefix}{rel}",
                    ],
                    check=True,
                    capture_output=True,
                ).stdout
            return (self.path / self.prefix / rel).read_bytes()
        except (subprocess.CalledProcessError, FileNotFoundError):
            return None

    def skill_roots(self, ref: str | None = None) -> list[str]:
        """The skill bundles in the repo (`skill_roots`), at this Repo's ref or at `ref` (a base to compare to)."""
        if ref is None:
            if self._skill_roots is None:
                self._skill_roots = skill_roots(self.files(), self.layout())
            return self._skill_roots
        try:
            names = self.git("ls-tree", "-r", "--name-only", ref).split("\n")
        except subprocess.CalledProcessError:
            return []
        rels = [n[len(self.prefix) :] for n in names if n.startswith(self.prefix)]
        return skill_roots(rels, self.layout())

    def in_skill(self, rel: str) -> bool:
        """Whether the file is part of a skill bundle: checked by the skill rules, never read as a page."""
        return skill_root_of(rel, self.skill_roots()) is not None

    def pages(self, kinds: set | None = None) -> list[Page]:
        out = []
        layout = self.layout()
        for rel in self.files():
            if not rel.endswith((".md", ".yaml", ".yml")) or rel == "ctx.yaml":
                continue
            if self.in_skill(rel):
                continue
            text = self.read(rel)
            page = parse(rel, text, layout) if text is not None else None
            if page and (kinds is None or page.kind in kinds):
                out.append(page)
        return out

    def unreadable(self) -> list[str]:
        """Files the page loader reads as a page or an eval whose YAML does not parse (OKF002)."""
        out = []
        for rel in self.files():
            if (
                rel.endswith((".md", ".yaml", ".yml"))
                and rel != "ctx.yaml"
                and not self.in_skill(rel)
            ):
                text = self.read(rel)
                if text is not None and unreadable(rel, text) is not None:
                    out.append(rel)
        return out

    def other_kinds(self) -> list[tuple[str, str, str]]:
        """(path, id, kind) of each YAML file with an `eval:` id whose `kind` is not Eval: not read as an eval, so
        ctx neither tests nor publishes it, and a deploy never retires its DataHub eval (SPEC §5.2, EVL006)."""
        out = []
        for rel in self.files():
            if (
                not rel.endswith((".yaml", ".yml"))
                or rel == "ctx.yaml"
                or _not_a_page(rel)
            ):
                continue
            text = self.read(rel)
            if not text or "eval:" not in text:
                continue
            try:
                doc = yaml.safe_load(text)
            except (yaml.YAMLError, ValueError):  # ValueError: a date YAML rejects
                continue
            kind = other_kind(doc)
            if kind is not None:
                out.append((rel, str(doc["id"]), kind))
        return out

    def sql_owners(self, base: str | None = None) -> Callable[[str], str | None]:
        """For a `.sql` file: the eval beside it whose `reference_query` names it, now or at `base` (SPEC §5.1:
        every file a `reference_query` item names belongs to its eval, whatever its name). None: no eval names it.

        Each side's files are listed once and each folder's YAML read once, however many `.sql` files are asked
        about: a change that moves many evals must not read every eval once per moved file."""
        now_files: list[str] | None = None
        base_files: list[str] | None = None
        owners: dict[tuple[bool, str], dict[str, str]] = {}

        def eval_doc(text: str | None) -> dict | None:
            try:
                doc = yaml.safe_load(text) if text else None
            except (yaml.YAMLError, ValueError):  # ValueError: a date YAML rejects
                return None
            ok = is_eval(doc)
            return doc if ok else None

        def listed(at_base: bool) -> list[str]:
            nonlocal now_files, base_files
            if not at_base:
                if now_files is None:
                    now_files = [
                        f for f in self.files() if f.endswith((".yaml", ".yml"))
                    ]
                return now_files
            if base_files is None:
                try:
                    names = self.git("ls-tree", "-r", "--name-only", str(base)).split(
                        "\n"
                    )
                except subprocess.CalledProcessError:
                    names = []
                base_files = [
                    n[len(self.prefix) :]
                    for n in names
                    if n.startswith(self.prefix) and n.endswith((".yaml", ".yml"))
                ]
            return base_files

        def folder_map(at_base: bool, folder: str) -> dict[str, str]:
            key = (at_base, folder)
            if key in owners:
                return owners[key]
            here = [n for n in listed(at_base) if posixpath.dirname(n) == folder]
            ref = str(base) if at_base else self.ref
            texts = self._read_at(ref, here) if ref else {n: self.read(n) for n in here}
            found: dict[str, str] = {}
            for n in here:
                doc = eval_doc(texts.get(n))
                for name in sql_names(doc) if doc else []:
                    found.setdefault(name, n)
            owners[key] = found
            return found

        def owner(rel: str) -> str | None:
            folder, name = posixpath.split(rel)
            for at_base in (False, True) if base else (False,):
                hit = folder_map(at_base, folder).get(name)
                if hit:
                    return hit
            return None

        return owner

    def _read_at(self, ref: str, rels: list[str]) -> dict[str, str | None]:
        """Files at `ref`, read in one `git cat-file --batch`."""
        if not rels:
            return {}
        out: dict[str, str | None] = {}
        data = subprocess.run(
            ["git", "-C", str(self.path), "cat-file", "--batch"],
            input="".join(f"{ref}:{self.prefix}{r}\n" for r in rels).encode(),
            check=True,
            capture_output=True,
        ).stdout
        pos = 0
        for r in rels:
            nl = data.index(b"\n", pos)
            header = data[pos:nl].decode().split()
            pos = nl + 1
            if len(header) < 3 or header[1] == "missing":
                out[r] = None
                continue
            size = int(header[2])
            out[r] = data[pos : pos + size].decode("utf-8", "replace")
            pos += size + 1
        return out

    def sql_owner(self, rel: str, base: str | None = None) -> str | None:
        """The eval whose `reference_query` names this `.sql` file (see `sql_owners`)."""
        return self.sql_owners(base)(rel)

    def change_kind(self, base: str | None = None) -> Callable[[str], str | None]:
        """For CHG001: whether a changed file is an eval, context, or neither, from its content (at `base` when
        the change deleted it). A `.sql` file an eval's `reference_query` names goes with that eval."""
        layout = self.layout()
        sql_owner = self.sql_owners(base)
        folders = standard.folders(self)
        bundles = self._skill_roots_now_and(base)

        def text_of(rel: str) -> str | None:
            text = self.read(rel)
            if text is None and base:
                try:
                    text = self.git("show", f"{base}:{self.prefix}{rel}")
                except subprocess.CalledProcessError:
                    return None
            return text

        def kind(rel: str) -> str | None:
            name = rel.rsplit("/", 1)[-1]
            if name in (*NOT_PAGES, "AGENTS.md") or any(
                part.startswith(".") for part in rel.split("/")[:-1]
            ):
                return None
            if skill_root_of(rel, bundles):
                return "context"
            if rel.endswith(".sql"):
                return "eval" if sql_owner(rel) else None
            if any(layout.under(rel, f)[0] for f in folders):
                return "context"
            text = text_of(rel)
            if text is None:
                return None
            found = classify(rel, text)
            if found:
                return "eval" if found[0] == "eval" else "context"
            return (
                "context" if rel.endswith(".md") and text.startswith("---\n") else None
            )

        return kind

    def change_scope(
        self, base: str | None = None
    ) -> Callable[[str], tuple[bool, frozenset[str]]]:
        """For CHG001: whether a changed file existed at `base`, and the ids it touches there and now. An eval
        touches its `covers`; a context page its id, `covers` and `applies_to` (what ctx test reads to pick
        evals). A `.sql` file speaks for the eval whose `reference_query` names it."""
        layout = self.layout()
        sql_owner = self.sql_owners(base)
        bundles = self._skill_roots_now_and(base)

        def page_at(rel: str, at_base: bool) -> Page | None:
            if at_base:
                if not base:
                    return None
                try:
                    text: str | None = self.git("show", f"{base}:{self.prefix}{rel}")
                except subprocess.CalledProcessError:
                    return None
            else:
                text = self.read(rel)
            return parse(rel, text, layout) if text is not None else None

        def scope(rel: str) -> tuple[bool, frozenset[str]]:
            bundle = skill_root_of(rel, bundles)
            if bundle:
                # Any file of a skill bundle speaks for the skill (an eval covers `skill:<name>`).
                return False, frozenset({skill_id(bundle)})
            if rel.endswith(".sql"):
                owner = sql_owner(rel)
                return scope(owner) if owner else (False, frozenset())
            then, now = page_at(rel, True), page_at(rel, False)
            ids: set[str] = set()
            for p in (then, now):
                if p is None:
                    continue
                ids |= id_keys(p.covers)
                if p.kind != "eval":
                    ids |= id_keys([p.id, *(p.fm.get("applies_to") or [])]) - {""}
            return then is not None, frozenset(ids)

        return scope

    def _skill_roots_now_and(self, base: str | None) -> list[str]:
        """The skill bundles now and, with `base`, at the base too (a change may delete one)."""
        now = self.skill_roots()
        return sorted(set(now) | set(self.skill_roots(base))) if base else now

    def layout(self) -> Layout:
        if self._layout is None:
            self._layout = Layout.from_config(self.config())
        return self._layout

    def config(self) -> dict[str, Any]:
        text = self.read("ctx.yaml")
        return (yaml.safe_load(text) or {}) if text else {}
