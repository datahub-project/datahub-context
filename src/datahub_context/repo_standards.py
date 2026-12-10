# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx standards add` and `remove`: a standard's pin in ctx.yaml's `profile`, edited in place so the rest of the
file (comments, order, quoting) stays as the team left it, and the folders a standard starts with."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

from datahub_context import scaffold, standard

PIN_KEYS = ("okf", *(m.name for m in standard.choosable()))
# The `profile:` key of a block mapping, with an optional trailing comment.
PROFILE_LINE = re.compile(r"^profile:[ \t]*(#.*)?$")


class ProfileLayoutError(ValueError):
    """ctx.yaml's profile is not a block of `key: value` lines that ctx can edit in place (flow style, say)."""


def _block(lines: list[str]) -> tuple[int, int]:
    """(the `profile:` line, the line after its block)."""
    start = next((i for i, ln in enumerate(lines) if PROFILE_LINE.match(ln)), None)
    if start is None:
        raise ProfileLayoutError(
            "ctx.yaml's profile is not a block of `key: value` lines"
        )
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i] and not lines[i].startswith((" ", "\t", "#"))
        ),
        len(lines),
    )
    return start, end


def _edit(text: str, change: Callable[[list[str]], list[str]]) -> str:
    """`text` with its lines changed, in its own line endings (LF or CRLF)."""
    crlf = "\r\n" in text
    lines = change(text.replace("\r\n", "\n").split("\n"))
    out = "\n".join(lines)
    return out.replace("\n", "\r\n") if crlf else out


def _pin(name: str, version: str, indent: str = "  ") -> str:
    return indent + yaml.safe_dump({name: version}, default_flow_style=False).strip()


def set_pin(text: str, name: str, version: str) -> str:
    """ctx.yaml with `profile.<name>: <version>`. A pin already there (or an empty or false one) is replaced on its
    line; a new one goes after the last standard's pin. Raises ProfileLayoutError when the profile is not a block
    mapping ctx can edit in place."""

    def change(lines: list[str]) -> list[str]:
        start, end = _block(lines)
        # A comment after the old value stays on the line.
        key = re.compile(rf"^(\s+){re.escape(name)}:.*?(\s+#.*)?$")
        for i in range(start + 1, end):
            if m := key.match(lines[i]):
                lines[i] = _pin(name, version, m.group(1)) + (m.group(2) or "")
                return lines
        pinned = re.compile(rf"^(\s+)({'|'.join(PIN_KEYS)}):")
        last = [
            (i, m.group(1))
            for i in range(start + 1, end)
            if (m := pinned.match(lines[i]))
        ]
        at, indent = (last[-1][0] + 1, last[-1][1]) if last else (end, "  ")
        lines.insert(at, _pin(name, version, indent))
        return lines

    return _edit(text, change)


def drop_pin(text: str, name: str) -> str:
    """ctx.yaml without `profile.<name>`. Raises ProfileLayoutError when the profile is not a block mapping, or
    holds no `<name>:` line to remove."""

    def change(lines: list[str]) -> list[str]:
        start, end = _block(lines)
        key = re.compile(rf"^\s+{re.escape(name)}:")
        kept = [
            ln for i, ln in enumerate(lines) if not (start < i < end and key.match(ln))
        ]
        if len(kept) == len(lines):
            raise ProfileLayoutError(
                f"ctx.yaml's profile has no `{name}:` line ctx can remove"
            )
        return kept

    return _edit(text, change)


def domain_paths(ctx_dir: Path, cfg: Mapping[str, Any]) -> list[str]:
    """The folders of ctx.yaml's domains that exist, relative to the context root: each one's `path`, else
    `domains/<slug>` (dots for nesting), as the layout places them."""
    domains = cfg.get("domains")
    out = []
    for slug, spec in domains.items() if isinstance(domains, dict) else []:
        path = spec.get("path") if isinstance(spec, dict) else None
        if not isinstance(path, str) or not path.strip("/"):
            path = "domains/" + str(slug).replace(".", "/")
        if (ctx_dir / path).is_dir():
            out.append(path.strip("/"))
    return out


def starting_files(ctx_dir: Path, cfg: Mapping[str, Any], name: str) -> dict[str, str]:
    """The files that lay out the standard's folders and are not there yet."""
    return {
        rel: text
        for rel, text in scaffold.standard_files(
            name, domain_paths(ctx_dir, cfg)
        ).items()
        if not (ctx_dir / rel).exists()
    }


def files_under(ctx_dir: Path, cfg: Mapping[str, Any], name: str) -> list[str]:
    """The standard's files: its suffixes under one of its folders at the root (`semantic/`) or in a domain
    (`domains/<d>/semantic/`), not its READMEs or listings. Hidden folders are never walked."""
    m = standard.get(name)
    bases = [f for f in m.folders] + [
        f"{d}/{f}" for d in domain_paths(ctx_dir, cfg) for f in m.folders
    ]
    out: set[str] = set()
    for base in bases:
        for dirpath, dirnames, filenames in os.walk(ctx_dir / base):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if fn.endswith(m.suffixes) and fn not in ("README.md", "index.md"):
                    out.add((Path(dirpath) / fn).relative_to(ctx_dir).as_posix())
    return sorted(out)
