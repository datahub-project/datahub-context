# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""OKF index files (§8): the listing `ctx check --fix` writes in the root, each top-level folder and each domain.
A skill bundle's files are not concepts: the listing of the folder that holds its `skills/` names the skill, with
its description, and nothing inside it (SPEC §11)."""

import posixpath
from collections.abc import Mapping

from datahub_context import standard
from datahub_context.builtin.standards.okf.model import RESERVED, split_frontmatter
from datahub_context.pages import Layout, skill_root_of, skill_roots

OKF_VERSION = standard.OKF.version

TOP_INDEXED = ("domains", "shared", "runbooks", *standard.folders())


def indexed_dirs(paths: list[str]) -> list[str]:
    """Directories that get an index.md: the root, the top-level folders and each domain ('' is the root)."""
    dirs = {""}
    for path in paths:
        parts = path.split("/")[:-1]
        if parts and parts[0] in TOP_INDEXED:
            dirs.add(parts[0])
            if parts[0] == "domains" and len(parts) > 1:
                dirs.add("/".join(parts[:2]))
    return sorted(dirs)


def _listed_in(root: str, indexed: list[str]) -> str:
    """The index that lists a skill bundle: the nearest indexed folder holding its `skills/` folder."""
    owner = posixpath.dirname(posixpath.dirname(root))
    while owner and owner not in indexed:
        owner = posixpath.dirname(owner)
    return owner


def render_index(
    directory: str,
    files: Mapping[str, str],
    indexed: list[str],
    layout: Layout | None = None,
) -> str:
    """An OKF index.md for `directory`: its concepts grouped by type, then its subdirectories, in the layout of
    the OKF reference generator. `files` maps bundle paths to text; the root index declares okf_version. Skills
    are listed under `Skill` by their SKILL.md `name` and `description`."""
    prefix = directory + "/" if directory else ""
    groups: dict[str, list[tuple[str, str, str]]] = {}
    subdirs: dict[str, str] = {}
    bundles = skill_roots(files, layout)
    for root in bundles:
        if _listed_in(root, indexed) != directory:
            continue
        try:
            fm, _ = split_frontmatter(files.get(f"{root}/SKILL.md") or "")
        except ValueError:
            fm = None
        fm = fm if isinstance(fm, dict) else {}
        name = fm.get("name")
        groups.setdefault("Skill", []).append(
            (
                str(name)
                if isinstance(name, str) and name
                else posixpath.basename(root),
                f"{root[len(prefix) :]}/SKILL.md",
                " ".join(str(fm.get("description") or "").split()),
            )
        )
    for path in sorted(files):
        if not path.startswith(prefix) or any(
            x.startswith(".") for x in path.split("/")
        ):
            continue
        rest = path[len(prefix) :]
        if "/" in rest:
            sub = rest.split("/", 1)[0]
            subdirs.setdefault(
                sub, f"{sub}/index.md" if f"{prefix}{sub}" in indexed else f"{sub}/"
            )
            continue
        if not rest.endswith(".md") or rest in RESERVED or skill_root_of(path, bundles):
            continue
        try:
            fm, _ = split_frontmatter(files[path])
        except ValueError:
            fm = None
        fm = fm or {}
        title = str(fm.get("title") or fm.get("name") or rest[:-3])
        groups.setdefault(str(fm.get("type") or "Other"), []).append(
            (title, rest, " ".join(str(fm.get("description") or "").split()))
        )
    sections = []
    for typ in sorted(groups):
        lines = [f"# {typ}", ""]
        for title, link, desc in sorted(groups[typ], key=lambda e: e[0].lower()):
            lines.append(f"* [{title}]({link})" + (f" - {desc}" if desc else ""))
        sections.append("\n".join(lines))
    if subdirs:
        sections.append(
            "\n".join(
                ["# Subdirectories", ""]
                + [f"* [{d}]({link})" for d, link in sorted(subdirs.items())]
            )
        )
    head = f'---\nokf_version: "{OKF_VERSION}"\n---\n\n' if not directory else ""
    return head + "\n\n".join(sections) + "\n"


def indexes(files: Mapping[str, str], layout: Layout | None = None) -> dict[str, str]:
    """Every index.md for a bundle given as {path: text}. `layout` says where the domains are, for their skills."""
    dirs = indexed_dirs(list(files))
    return {
        (d + "/" if d else "") + "index.md": render_index(d, files, dirs, layout)
        for d in dirs
    }
