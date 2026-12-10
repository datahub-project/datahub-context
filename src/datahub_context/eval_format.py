# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An eval file's accepted answers and judge items (SPEC §5.1).

`reference_query` and `reference_answer` are each a string, as before, or a list of accepted answers (a list with
one item is a list). Only two single strings join into one answer (§5.6). `judge.guidelines` is a string, a
list of strings and `{name, rubric}` items, or absent (ctx's standard rubric); `judge: none` means no judge item.
Pure functions over the parsed YAML, so pages, selection and deploy read an eval alike.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

ReadSql = Callable[[str], "str | None"]


def sql_names(e: dict[str, Any]) -> list[str]:
    """Every `.sql` file the eval's `reference_query` names (beside the YAML), in order."""
    rq = e.get("reference_query")
    values = rq if isinstance(rq, list) else [rq]
    return [v for v in values if isinstance(v, str) and v.endswith(".sql")]


def accepted(e: dict[str, Any], read: ReadSql) -> list[str]:
    """The eval's accepted answers, in order: the `reference_query` items (a `.sql` name read with `read`), then the
    `reference_answer` items. Two single strings join into one answer (§5.6); an empty list item is kept."""
    rq, ra = e.get("reference_query"), e.get("reference_answer")
    if not isinstance(rq, list) and not isinstance(ra, list):
        query = str(rq or "")
        if query.endswith(".sql"):
            query = read(query) or ""
        joined = "\n".join(x for x in (query, str(ra or "")) if x)
        return [joined] if joined else []

    def text(value: Any, sql: bool) -> str:  # noqa: ANN401 - a YAML value
        s = "" if value is None else str(value)
        return (read(s) or "") if sql and s.endswith(".sql") else s

    out: list[str] = []
    for value, sql in ((rq, True), (ra, False)):
        if isinstance(value, list):
            out += [text(v, sql) for v in value]
        elif value:
            out.append(text(value, sql))
    return out


def _item(value: Any) -> dict[str, Any]:  # noqa: ANN401 - a YAML value
    if isinstance(value, dict):
        name = value.get("name")
        return {
            "name": None if name is None else str(name),
            "rubric": str(value.get("rubric") or ""),
        }
    return {"name": None, "rubric": "" if value is None else str(value)}


def judge_items(e: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The eval's judge items as `{name, rubric}`, in order; [] under `judge: none`; None for ctx's standard rubric
    (no `judge`, or no guidelines)."""
    judge = e.get("judge")
    if isinstance(judge, str) and judge.strip().lower() == "none":
        return []
    guidelines = judge.get("guidelines") if isinstance(judge, dict) else None
    if isinstance(guidelines, list) and guidelines:
        return [_item(g) for g in guidelines]
    if guidelines and not isinstance(guidelines, list):
        return [_item(guidelines)]
    return None


def guidelines_text(e: dict[str, Any]) -> str | None:
    """`EvalCase.meta["guidelines"]`: the rubrics joined by blank lines; "" under `judge: none`; None for the
    standard rubric."""
    items = judge_items(e)
    return None if items is None else "\n\n".join(i["rubric"] for i in items)


# How ctx's marker starts: the last paragraph of each eval description ctx publishes (SPEC §5.6).
MARKER_START = "ctx: published from "


def split_marker(description: str) -> tuple[str, str | None]:
    """(the description without ctx's marker, the marker or None): the marker is its last paragraph."""
    text = description.rstrip()
    head, _, last = text.rpartition("\n\n")
    if last.lstrip().startswith(MARKER_START):
        return head, last.strip()
    return description, None
