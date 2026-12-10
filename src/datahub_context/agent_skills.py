# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Team skills: procedures an agent carries out, kept in the context repo as Agent Skills bundles (agentskills.io),
SPEC §11.

A bundle is a folder `skills/<name>/` (at the context root, or in a domain's folder) holding a `SKILL.md`. Its id is
`skill:<name>` and its domain comes from the folder. `SKILL.md` stays valid for every host that reads the format:
ctx adds no keys to it. The bundle's other files (`references/`, `scripts/`, `assets/`) are not pages.

Not to be confused with `datahub_context/skills/`: the agent files ctx ships for working in a repo (§2.3).

The rules here (SKL001-SKL004, SKL006, SKL008, and REF001 for `skill:` ids) are static and offline. They follow the
specification and the reference validator (`skills-ref`) without vendoring it.
"""

from __future__ import annotations

import json
import posixpath
import re
import subprocess
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from datahub_context.builtin.standards.okf.model import split_frontmatter
from datahub_context.lint import REFS, Finding
from datahub_context.pages import (
    SKILL_FILE,
    SKILL_PREFIX,
    Page,
    Repo,
    skill_domain,
    skill_id,
    skill_root_of,
)

# The Agent Skills specification's frontmatter: these keys and no others (skills-ref ALLOWED_FIELDS).
ALLOWED_KEYS = (
    "name",
    "description",
    "license",
    "allowed-tools",
    "metadata",
    "compatibility",
)
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_COMPATIBILITY = 500
# Caps on what a bundle holds: reviewable text, not padding that hides a payload from a scanner.
MAX_FILE_BYTES = 256 * 1024
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
# A run of base64 this long in prose is an encoded payload, not words.
BASE64_RUN = 200

# Magic numbers of executables and archives (SKL004). NUL bytes and invalid UTF-8 catch the rest.
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\x7fELF", "an ELF executable"),
    (b"\xfe\xed\xfa\xce", "a Mach-O executable"),
    (b"\xfe\xed\xfa\xcf", "a Mach-O executable"),
    (b"\xce\xfa\xed\xfe", "a Mach-O executable"),
    (b"\xcf\xfa\xed\xfe", "a Mach-O executable"),
    (b"\xca\xfe\xba\xbe", "a Mach-O universal binary or Java class"),
    (b"PK\x03\x04", "a zip archive"),
    (b"PK\x05\x06", "a zip archive"),
    (b"PK\x07\x08", "a zip archive"),
    (b"\x1f\x8b", "a gzip archive"),
    (b"\xfd7zXZ\x00", "an xz archive"),
    (b"7z\xbc\xaf\x27\x1c", "a 7z archive"),
    (b"\x28\xb5\x2f\xfd", "a zstd archive"),
)
_BZIP2 = re.compile(rb"^BZh[1-9]1AY&SY")

# Characters a reader cannot see that change what the text says (SKL006): bidirectional controls, zero-width
# characters, Unicode tags, and the word joiner. Not ZWNJ or ZWJ (U+200C, U+200D): Persian, Indic scripts and
# emoji sequences need them.
_HIDDEN = re.compile(
    "[\u061c\u180e\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\U000e0000-\U000e007f]"
)
_BASE64 = re.compile(rf"[A-Za-z0-9+/]{{{BASE64_RUN},}}={{0,2}}")

# Relative references in SKILL.md (SKL003): Markdown links and images, reference definitions, and bare paths into
# the spec's folders (`scripts/build.py`).
_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_REF_DEF = re.compile(r"^\s{0,3}\[[^\]\n]+\]:\s*<?(\S+?)>?(?:\s|$)", re.MULTILINE)
_BARE = re.compile(r"(?<![\w./-])((?:scripts|references|assets)/[\w.\-/]*[\w-])")
_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass
class Skill:
    """One bundle. `fm` is None when SKILL.md has no frontmatter ctx can read (`problem` says why)."""

    root: str  # the bundle's folder, relative to the context root
    domain: str | None
    text: str
    fm: dict[str, Any] | None
    body: str
    problem: str | None = None
    problem_line: int | None = None
    files: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return skill_id(self.root)

    @property
    def dir_name(self) -> str:
        return posixpath.basename(self.root)

    @property
    def path(self) -> str:
        return f"{self.root}/{SKILL_FILE}"

    @property
    def name(self) -> str | None:
        value = (self.fm or {}).get("name")
        return value if isinstance(value, str) and value.strip() else None

    @property
    def description(self) -> str | None:
        value = (self.fm or {}).get("description")
        return value if isinstance(value, str) and value.strip() else None


def skills(repo: Repo) -> list[Skill]:
    """Every bundle in the repo, by path."""
    files = repo.files()
    layout = repo.layout()
    out = []
    for root in repo.skill_roots():
        text = repo.read(f"{root}/{SKILL_FILE}") or ""
        try:
            # A leading BOM is no reason to miss the frontmatter (SKL006 allows one).
            fm, body = split_frontmatter(text.removeprefix("\ufeff"))
            problem, line = (None, None) if fm is not None else ("no frontmatter", 1)
        except ValueError as e:
            fm, body, problem, line = None, "", str(e), getattr(e, "line", None)
        out.append(
            Skill(
                root=root,
                domain=skill_domain(root, layout),
                text=text,
                fm=fm,
                body=body,
                problem=problem,
                problem_line=line,
                files=_bundle_files(repo, files, root),
            )
        )
    return out


def _bundle_files(repo: Repo, files: list[str], root: str) -> list[str]:
    """The bundle's files git would commit: no hidden file or folder, no `__pycache__`, and, in a working tree,
    nothing git ignores (an editor's or OS's leftovers would otherwise fail SKL004)."""
    mine = [
        f
        for f in files
        if f.startswith(root + "/")
        and not any(
            p.startswith(".") or p == "__pycache__"
            for p in f[len(root) + 1 :].split("/")
        )
    ]
    if repo.ref or not mine:
        return mine
    try:
        done = subprocess.run(
            ["git", "-C", str(repo.path), "check-ignore", "--stdin"],
            input="\n".join(repo.prefix + f for f in mine),
            capture_output=True,
            text=True,
        )
    except OSError:
        return mine
    if done.returncode not in (0, 1):  # not a git repo: nothing is ignored
        return mine
    ignored = {n[len(repo.prefix) :] for n in done.stdout.splitlines()}
    return [f for f in mine if f not in ignored]


def ids(repo: Repo) -> set[str]:
    """Every `skill:` id in the repo."""
    return {skill_id(r) for r in repo.skill_roots()}


def touched(paths: Iterable[str], roots: Iterable[str]) -> set[str]:
    """The skills whose bundles hold any of `paths` (relative to the context root): a change to any file of a
    bundle is a change to its skill (SPEC §8.1)."""
    roots = list(roots)
    return {skill_id(r) for p in paths if (r := skill_root_of(p, roots))}


def name_problems(name: Any) -> list[str]:
    """What is wrong with a skill's `name`, by the specification: 1-64 lowercase letters, digits and hyphens, not
    starting or ending with a hyphen, no two hyphens in a row."""
    if not isinstance(name, str) or not name.strip():
        return ["name must be a non-empty string"]
    name = unicodedata.normalize("NFKC", name.strip())
    out = []
    if len(name) > MAX_NAME:
        out.append(f"name is {len(name)} characters; the limit is {MAX_NAME}")
    if name != name.lower():
        out.append(f"name {name!r} must be lowercase")
    if name.startswith("-") or name.endswith("-"):
        out.append("name must not start or end with a hyphen")
    if "--" in name:
        out.append("name must not hold two hyphens in a row")
    if not all(c.isalnum() or c == "-" for c in name):
        out.append(f"name {name!r} may hold only letters, digits and hyphens")
    return out


def frontmatter_problems(fm: dict[str, Any]) -> list[str]:
    """SKL001: what breaks the Agent Skills specification in SKILL.md's frontmatter."""
    out = []
    extra = [str(k) for k in fm if k not in ALLOWED_KEYS]
    if extra:
        out.append(
            f"{', '.join(sorted(extra))}: not an Agent Skills key (only {', '.join(ALLOWED_KEYS)}); put team "
            "data under metadata, as strings"
        )
    if "name" not in fm:
        out.append("name is required")
    else:
        out += name_problems(fm["name"])
    if "description" not in fm:
        out.append("description is required: what the skill does and when to use it")
    elif not isinstance(fm["description"], str) or not fm["description"].strip():
        out.append("description must be a non-empty string")
    elif len(fm["description"]) > MAX_DESCRIPTION:
        out.append(
            f"description is {len(fm['description'])} characters; the limit is {MAX_DESCRIPTION}"
        )
    if "compatibility" in fm:
        value = fm["compatibility"]
        if not isinstance(value, str) or not value.strip():
            out.append("compatibility must be a non-empty string")
        elif len(value) > MAX_COMPATIBILITY:
            out.append(
                f"compatibility is {len(value)} characters; the limit is {MAX_COMPATIBILITY}"
            )
    if "license" in fm and not isinstance(fm["license"], str):
        out.append("license must be a string: a license name or a file in the bundle")
    if "allowed-tools" in fm and not isinstance(fm["allowed-tools"], str):
        out.append("allowed-tools must be one string of space-separated tools")
    if "metadata" in fm:
        meta = fm["metadata"]
        if not isinstance(meta, dict):
            out.append("metadata must map strings to strings")
        else:
            bad = sorted(
                str(k)
                for k, v in meta.items()
                if not isinstance(k, str) or not isinstance(v, str)
            )
            if bad:
                out.append(
                    f"metadata must map strings to strings: quote the value of {', '.join(bad)}"
                )
    return out


def _frontmatter_findings(s: Skill) -> list[Finding]:
    if s.fm is None:
        return [
            Finding(
                s.path,
                "error",
                f"{s.problem}: SKILL.md starts with YAML frontmatter holding name and description "
                "(Agent Skills)",
                rule="SKL001",
                line=s.problem_line,
            )
        ]
    return [
        Finding(s.path, "error", problem, rule="SKL001")
        for problem in frontmatter_problems(s.fm)
    ]


def _name_findings(found: Sequence[Skill], pages: Sequence[Page]) -> list[Finding]:
    """SKL002: `name` is the folder's name, and no two bundles (or a page) share an id."""
    out = []
    seen: dict[str, str] = {p.id: p.path for p in pages if p.id}
    for s in found:
        name = (s.fm or {}).get("name")
        if isinstance(name, str) and name.strip():
            if unicodedata.normalize("NFKC", name.strip()) != unicodedata.normalize(
                "NFKC", s.dir_name
            ):
                out.append(
                    Finding(
                        s.path,
                        "error",
                        f"name {name.strip()!r} differs from its folder {s.dir_name!r}; Agent Skills "
                        "requires them to match (rename one)",
                        rule="SKL002",
                    )
                )
        if s.id in seen:
            out.append(
                Finding(
                    s.path,
                    "error",
                    f"id {s.id} is also used by {seen[s.id]}; skill names are unique in the repo",
                    rule="SKL002",
                )
            )
        else:
            seen[s.id] = s.path
    return out


def references(body: str) -> list[tuple[str, int]]:
    """Relative file references in a SKILL.md body: (target, offset)."""
    out = []
    for rx in (_LINK, _REF_DEF, _BARE):
        for m in rx.finditer(body):
            target = m.group(1)
            if _SCHEME.match(target) or target.startswith(("#", "/", "~")):
                continue
            target = target.split("#", 1)[0].split("?", 1)[0]
            if target:
                out.append((target, m.start(1)))
    return out


def _reference_findings(s: Skill) -> list[Finding]:
    """SKL003: each relative file reference in SKILL.md names a file inside the bundle."""
    if s.fm is None:
        return []
    # The body's first line, counted from the closing `---` (the body is rebuilt with "\n", so it cannot be found
    # in a CRLF file by searching for it).
    lines = s.text.splitlines()
    first = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0) + 1
    inside = {f[len(s.root) + 1 :] for f in s.files}
    folders = {posixpath.dirname(f) for f in inside}
    out, seen = [], set()
    for target, at in references(s.body):
        clean = posixpath.normpath(target.removeprefix("./"))
        if clean in seen:
            continue
        seen.add(clean)
        line = first + s.body[:at].count("\n") + 1
        if clean == ".." or clean.startswith("../"):
            out.append(
                Finding(
                    s.path,
                    "error",
                    f"{target} is outside the bundle; a skill references only its own files",
                    rule="SKL003",
                    line=line,
                )
            )
        elif clean not in inside and not any(
            d == clean or d.startswith(clean + "/") for d in folders
        ):
            out.append(
                Finding(
                    s.path,
                    "error",
                    f"{target} is not in the bundle ({s.root}/)",
                    rule="SKL003",
                    line=line,
                )
            )
    return out


def binary_kind(data: bytes) -> str | None:
    """Why a file is not reviewable text, or None: an executable or archive by its magic number, a NUL byte, or
    bytes that are not UTF-8."""
    for magic, what in _MAGIC:
        if data.startswith(magic):
            return what
    if data.startswith(b"MZ") and b"PE\x00\x00" in data[:4096]:
        return "a Windows executable"
    if _BZIP2.match(data):
        return "a bzip2 archive"
    if len(data) > 262 and data[257:262] == b"ustar":
        return "a tar archive"
    if b"\x00" in data:
        return "a binary file (it holds NUL bytes)"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "not UTF-8 text"
    return None


def _content_findings(repo: Repo, s: Skill) -> list[Finding]:
    """SKL004 (binary files, size caps), SKL006 (hidden characters, base64 runs), SKL008 (notebook outputs)."""
    out = []
    total = 0
    for f in s.files:
        data = repo.read_bytes(f)
        if data is None:
            continue
        total += len(data)
        what = binary_kind(data)
        if what:
            out.append(
                Finding(
                    f,
                    "error",
                    f"{what}: a skill bundle holds only text; name a binary or tool as a pinned package in "
                    "compatibility instead",
                    rule="SKL004",
                )
            )
            continue
        if len(data) > MAX_FILE_BYTES:
            out.append(
                Finding(
                    f,
                    "error",
                    f"{len(data)} bytes, over the {MAX_FILE_BYTES // 1024} KB a file in a skill bundle may hold",
                    rule="SKL004",
                )
            )
        rel = f[len(s.root) + 1 :]
        text = data.decode("utf-8")
        if rel == SKILL_FILE or rel.startswith("references/"):
            out += _hidden_findings(f, text)
        if f.endswith(".ipynb"):
            out += _notebook_findings(f, text)
    if total > MAX_BUNDLE_BYTES:
        out.append(
            Finding(
                s.path,
                "error",
                f"the bundle holds {total} bytes, over the {MAX_BUNDLE_BYTES // (1024 * 1024)} MB a skill bundle "
                "may hold",
                rule="SKL004",
            )
        )
    return out


def _hidden_findings(path: str, text: str) -> list[Finding]:
    out = []
    # A byte-order mark at the very start is an encoding marker, not hidden text.
    start = 1 if text.startswith("﻿") else 0
    m = _HIDDEN.search(text, start)
    if m:
        out.append(
            Finding(
                path,
                "error",
                f"an invisible character (U+{ord(m.group(0)):04X}): bidirectional controls and zero-width "
                "characters make text read differently than it runs; remove it",
                rule="SKL006",
                line=text[: m.start()].count("\n") + 1,
            )
        )
    b = _BASE64.search(text)
    if b:
        out.append(
            Finding(
                path,
                "error",
                f"a run of {len(b.group(0))} base64 characters: an encoded payload a reviewer cannot read; keep "
                "the content as plain text",
                rule="SKL006",
                line=text[: b.start()].count("\n") + 1,
            )
        )
    return out


def _notebook_findings(path: str, text: str) -> list[Finding]:
    try:
        doc = json.loads(text)
    except ValueError:
        return [
            Finding(path, "error", "not a notebook ctx can read (JSON)", rule="SKL008")
        ]
    cells = doc.get("cells") if isinstance(doc, dict) else None
    listed = cells if isinstance(cells, list) else []
    with_output = sum(1 for c in listed if isinstance(c, dict) and c.get("outputs"))
    if with_output:
        return [
            Finding(
                path,
                "error",
                f"{with_output} cell(s) keep their outputs, which can hold query results; clear them "
                "(`jupyter nbconvert --clear-output --inplace`)",
                rule="SKL008",
            )
        ]
    return []


def ref_findings(pages: Sequence[Page], known: set[str]) -> list[Finding]:
    """REF001 for `skill:` ids: a page's related, depends_on, decided_in or superseded_by, or an eval's covers,
    names a skill the repo has."""
    out = []
    for p in pages:
        keys = REFS + (("covers",) if p.kind == "eval" else ())
        for key in keys:
            value = p.fm.get(key)
            for ref in value if isinstance(value, list) else [value] if value else []:
                ref = str(ref)
                if ref.startswith(SKILL_PREFIX) and ref not in known:
                    out.append(
                        Finding(
                            p.path,
                            "error",
                            f"{key}: {ref} is not a skill in this repo (skills/<name>/SKILL.md)",
                            rule="REF001",
                        )
                    )
    return out


def findings(repo: Repo) -> list[Finding]:
    """Every skill rule's findings. Nothing in a repo without skills or `skill:` references."""
    found = skills(repo)
    pages = repo.pages()
    out = ref_findings(pages, {s.id for s in found})
    if not found:
        return out
    out += _name_findings(found, pages)
    for s in found:
        out += _frontmatter_findings(s)
        out += _reference_findings(s)
        out += _content_findings(repo, s)
    return out
