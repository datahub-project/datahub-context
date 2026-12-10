# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The starter pages `ctx init` writes for each domain, and how `ctx deploy` tells one nobody has written yet.

Each domain gets `domain.md` (type Domain: owners, scope) and `gotchas.md` (type Gotcha: cross-table gotchas).
Their text says what belongs there, not anything about the domain, so until a person writes the page it is a
placeholder: `ctx deploy` holds it back, published as UNPUBLISHED like a page the lifecycle policy holds back
(SPEC.md 7.5), and publishes it once its text is no longer init's.

A page is init's placeholder only when its `type` is the starter's and its body is, line for line, the text some
`ctx init` wrote for it (with the domain's name in it); blank lines and spacing within a line do not count. Any other
text, a line added, a word changed, publishes it. The body decides: owners or other frontmatter alone do not, since
a page with real owners and init's text still says nothing to a reader.
"""

from __future__ import annotations

import re
from typing import Any

HELD = "still init's starter text: write the page's text, or delete the file"
# The file names `ctx init` gives them.
FILES = ("domain.md", "gotchas.md")


def domain_body(name: str) -> str:
    """The body `ctx init` writes in a domain's `domain.md`."""
    return f"# {name}\n\nBusiness context, scope and owners for the {name} domain. Its pages are listed in index.md."


def gotchas_body(name: str) -> str:
    """The body `ctx init` writes in a domain's `gotchas.md`."""
    return f"# {name} gotchas\n\nCross-table gotchas for this domain. Table-specific gotchas live on each table page."


_GOTCHAS_LINE = "Cross-table gotchas for this domain. Table-specific gotchas live on each table page."


def _domain(lines: list[str]) -> bool:
    """init's domain.md: the heading names the domain, and the text names it again. Earlier builds ended it with an
    empty `## Tables` section."""
    head = re.fullmatch(r"# (.+)", lines[0])
    if not head:
        return False
    text = f"Business context, scope and owners for the {head.group(1)} domain."
    return lines[1:] in (
        [f"{text} Its pages are listed in index.md."],
        [text, "## Tables", "(none yet)"],
    )


def _gotchas(lines: list[str]) -> bool:
    """init's gotchas.md: a `# <name> gotchas` heading and the one line saying what goes there."""
    return (
        len(lines) == 2
        and bool(re.fullmatch(r"# .+ gotchas", lines[0]))
        and lines[1] == _GOTCHAS_LINE
    )


_STARTERS = {"Domain": _domain, "Gotcha": _gotchas}


def placeholder(fm: dict[str, Any] | None, body: str) -> bool:
    """Whether a page is still the starter `ctx init` wrote: its type's, and its body init's line for line (blank
    lines and spacing within a line aside)."""
    starter = _STARTERS.get(str((fm or {}).get("type") or ""))
    lines = [" ".join(ln.split()) for ln in body.splitlines() if ln.strip()]
    return bool(starter and lines and starter(lines))
