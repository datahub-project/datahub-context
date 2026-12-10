# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Adding to a semantic model's YAML text without rewriting it: the lines and comments a person wrote stay. The
callers check that the result reads back as the model they meant, and refuse otherwise."""

import re

DATASETS = re.compile(r"^datasets\s*:\s*(#.*)?$")


class NotInPlace(Exception):
    """The model is written in a way these edits cannot extend line by line (flow style, say)."""


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _content(line: str) -> bool:
    return bool(line.strip()) and not line.lstrip().startswith("#")


def _items(lines: list[str], start: int) -> list[tuple[int, int, int]]:
    """The block sequence under the key on line `start`: (first line, end line, key column) per item."""
    out: list[tuple[int, int, int]] = []
    dash: int | None = None
    for j in range(start + 1, len(lines)):
        ln = lines[j]
        if not _content(ln):
            continue
        m = re.match(r"( *)-( +|$)", ln)
        if dash is None:
            if not m:
                raise NotInPlace("not a block sequence")
            dash = len(m.group(1))
        ind = _indent(ln)
        if m and ind == dash:
            if out:
                out[-1] = (out[-1][0], j, out[-1][2])
            out.append((j, len(lines), len(m.group(0)) if m.group(2) else dash + 2))
        elif ind <= dash:
            if out:
                out[-1] = (out[-1][0], j, out[-1][2])
            break
    # An item ends at its last content line, so a following comment stays with what follows.
    trimmed = []
    for first, end, col in out:
        last = max(k for k in range(first, end) if _content(lines[k]))
        trimmed.append((first, last + 1, col))
    return trimmed


def append_under_dataset(text: str, index: int, key: str, items: list[str]) -> str:
    """The model text with `items` (each a YAML sequence item at column 0) appended to `datasets[index].<key>`,
    a block sequence, written where it is or added at the end of the dataset."""
    lines = text.split("\n")
    at = next((i for i, ln in enumerate(lines) if DATASETS.match(ln)), None)
    if at is None:
        raise NotInPlace("no block datasets:")
    found = _items(lines, at)
    if index >= len(found):
        raise NotInPlace(f"no dataset {index}")
    first, end, col = found[index]
    own = re.compile(rf"^( {{{col}}}|\s*-\s+){re.escape(key)}\s*:\s*(.*)$")
    hit = next(
        (
            k
            for k in range(first, end)
            if own.match(lines[k]) and (_indent(lines[k]) == col or k == first)
        ),
        None,
    )
    if hit is None:
        new = [" " * col + f"{key}:"] + [
            " " * (col + 2) + ln for it in items for ln in it.split("\n") if ln
        ]
        return "\n".join(lines[:end] + new + lines[end:])
    rest = own.match(lines[hit]).group(2).split("#", 1)[0].strip()  # type: ignore[union-attr]
    if rest == "[]":
        lines[hit] = lines[hit][: lines[hit].index(key)] + f"{key}:"
        new = [" " * (col + 2) + ln for it in items for ln in it.split("\n") if ln]
        return "\n".join(lines[: hit + 1] + new + lines[hit + 1 :])
    if rest:
        raise NotInPlace(f"{key} is written inline")
    seq = _items(lines, hit)
    if not seq:
        raise NotInPlace(f"{key} is empty")
    pad = _indent(lines[seq[0][0]])
    after = seq[-1][1]
    new = [" " * pad + ln for it in items for ln in it.split("\n") if ln]
    return "\n".join(lines[:after] + new + lines[after:])
