# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Apply findings to pages. Pages get guidance only: no markers, no evidence. Curated lines are never changed.

Table pages: gotchas under `## Gotchas`, column notes under `## Columns`, join keys in frontmatter.
Guides: lines at the end of the page's own section that fits, or under one of the agent's sections
(`## Canonical sources`, `## Rules`, `## Pitfalls`); a missing section is added at the end, so the author's own text
is never reflowed. A link to the page that owns a piece of guidance goes in frontmatter `depends_on`.
"""

import re
from collections import defaultdict
from typing import Any

import yaml

from datahub_context.proposals.style import observation

GUIDE_SECTIONS = ("Canonical sources", "Rules", "Pitfalls")
TABLE_SECTIONS = {"gotcha": "Gotchas", "column_note": "Columns"}


def bullet(f: dict[str, Any]) -> str:
    if f["kind"] == "column_note":
        return f"- `{f['column']}`: {f['text']}"
    label = {"caution": "**Caution:** ", "note": "**Note:** "}.get(
        f.get("line_type") or "", ""
    )
    return f"- {label}{f['text']}"


def section_span(lines: list[str], name: str):
    """(start, end) of the section headed `name` at level 2 or 3, case-insensitive; end is exclusive."""
    head = re.compile(rf"^(#{{2,3}})\s+{re.escape(name)}\s*$", re.IGNORECASE)
    for i, line in enumerate(lines):
        m = head.match(line)
        if m:
            level = len(m.group(1))
            j = i + 1
            while j < len(lines) and not re.match(rf"^#{{1,{level}}}\s", lines[j]):
                j += 1
            return i, j
    return None


def add_to_section(body: str, name: str | None, bullets: list[str]) -> str:
    if not bullets:
        return body
    lines = body.rstrip("\n").split("\n")
    span = section_span(lines, name) if name else None
    if span is None:
        tail = ([""] if lines and lines[-1].strip() else []) + (
            [f"## {name}", ""] if name else []
        )
        return "\n".join(lines + tail + bullets) + "\n"
    start, end = span
    at = end
    while at > start + 1 and not lines[at - 1].strip():
        at -= 1
    return "\n".join(lines[:at] + bullets + lines[at:]) + "\n"


def _join_keys(fm_lines: list[str], findings: list[dict[str, Any]]) -> list[str]:
    new = []
    for f in findings:
        new += [f"- column: {f['column']}", f"  references: {f['references']}"]
        if f.get("references_column"):
            new.append(f"  references_column: {f['references_column']}")
    if not new:
        return fm_lines
    if any(line.startswith("join_keys:") for line in fm_lines):
        i = (
            next(i for i, line in enumerate(fm_lines) if line.startswith("join_keys:"))
            + 1
        )
        while i < len(fm_lines) and (
            fm_lines[i].startswith("- ") or fm_lines[i].startswith("  ")
        ):
            i += 1
        return fm_lines[:i] + new + fm_lines[i:]
    at = next(
        (
            i
            for i, line in enumerate(fm_lines)
            if line.split(":")[0] in ("related", "last_reviewed", "migrated_from")
        ),
        len(fm_lines),
    )
    return fm_lines[:at] + ["join_keys:"] + new + fm_lines[at:]


def _depends_on(fm_lines: list[str], findings: list[dict[str, Any]]) -> list[str]:
    """Append links to a block `depends_on` list, at its own indent. An inline or single-value `depends_on` cannot
    grow without changing a curated line; the caller does not propose links to such a page."""
    new = [str(f["references"]) for f in findings]
    if not new:
        return fm_lines
    at = next(
        (i for i, line in enumerate(fm_lines) if line.startswith("depends_on:")), None
    )
    if at is None:
        return fm_lines + ["depends_on:"] + [f"- {r}" for r in new]
    i, indent = at + 1, ""
    while (
        i < len(fm_lines)
        and fm_lines[i].lstrip().startswith("- ")
        and fm_lines[i][:1] in ("-", " ")
    ):
        indent = fm_lines[i][: len(fm_lines[i]) - len(fm_lines[i].lstrip())]
        i += 1
    return fm_lines[:i] + [f"{indent}- {r}" for r in new] + fm_lines[i:]


def render(findings: list[dict[str, Any]], read) -> dict[str, str]:
    """{path: new text} for the pages these findings touch. `read(path)` returns the page at the base ref."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in findings:
        groups[f["path"]].append(f)
    out = {}
    for path, fs in groups.items():
        _, fm_text, body = read(path).split("---\n", 2)
        fm_lines = _join_keys(
            fm_text.rstrip("\n").split("\n"), [f for f in fs if f["kind"] == "join_key"]
        )
        fm_lines = _depends_on(fm_lines, [f for f in fs if f["kind"] == "depends_on"])
        lines = [f for f in fs if f["kind"] not in ("join_key", "depends_on")]
        if path.endswith("/gotchas.md"):
            body = add_to_section(body, None, [bullet(f) for f in lines])
        else:
            for section in dict.fromkeys(f["section"] for f in lines):
                body = add_to_section(
                    body, section, [bullet(f) for f in lines if f["section"] == section]
                )
        out[path] = "---\n" + "\n".join(fm_lines) + "\n---\n" + body
    return out


def validate(files: dict[str, str], read) -> list[dict[str, Any]]:
    """Checks every agent PR must pass before it opens."""
    res = []
    for path, new in files.items():
        old = read(path)
        it = iter(new.split("\n"))
        checks = [
            (
                "additions only (curated lines kept, in order)",
                all(any(o == n for n in it) for o in old.split("\n")),
            )
        ]
        fm, old_fm = (
            yaml.safe_load(new.split("---\n")[1]) or {},
            yaml.safe_load(old.split("---\n")[1]) or {},
        )
        stripped = dict(fm)
        if "join_keys" in stripped:
            stripped["join_keys"] = [
                j for j in stripped["join_keys"] if j in (old_fm.get("join_keys") or [])
            ]
            if not stripped["join_keys"] and "join_keys" not in old_fm:
                stripped.pop("join_keys")
        if "depends_on" in stripped:
            stripped["depends_on"] = [
                d
                for d in stripped["depends_on"]
                if d in (old_fm.get("depends_on") or [])
            ]
            if not stripped["depends_on"] and not old_fm.get("depends_on"):
                # the links were all that was added: as it was (absent, or a key with no value)
                if "depends_on" in old_fm:
                    stripped["depends_on"] = old_fm["depends_on"]
                else:
                    stripped.pop("depends_on")
        checks.append(
            (
                "curated frontmatter unchanged (links and join keys added only)",
                stripped == old_fm,
            )
        )
        added = [
            line
            for line in new.split("\n")
            if line not in set(old.split("\n")) and line.startswith("- ")
        ]
        checks.append(
            (
                "added text is guidance (no observation language)",
                not any(observation(a) for a in added),
            )
        )
        checks.append(
            ("no machine markers in the page", not re.search(r"\[e-[0-9a-f]{6}\]", new))
        )
        res.append(
            {
                "file": path,
                "checks": [{"check": c, "pass": bool(ok)} for c, ok in checks],
            }
        )
    return res
