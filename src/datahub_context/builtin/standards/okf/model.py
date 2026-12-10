# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""OKF 0.2 frontmatter as ctx reads it: the block between the first two `---` lines, timestamps kept as written,
and the shapes of the trust and lifecycle fields. Plain functions: any module can import them."""

import datetime as dt
import re
from typing import Any

import yaml

RESERVED = ("index.md", "log.md")
STATUS = ("draft", "stable", "deprecated")
ACTOR = re.compile(r"^(human|process):\S+$|^[^\s:/]+/\S+$")


class _Loader(yaml.SafeLoader):
    """Keeps timestamps as written, as OKF readers do (YAML 1.2 core schema), so shapes are checked on the text."""


_Loader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


class FrontmatterError(ValueError):
    """A frontmatter block ctx cannot read. `line` is the file's line (1-based) where YAML stopped, when known."""

    def __init__(self, message: str, line: int | None = None):
        super().__init__(message)
        self.line = line


def _bad_value_line(text: str) -> int | None:
    """The 0-based line of the first scalar YAML resolves to a value it cannot build (a date such as 2026-13-01).
    The node tree is composed without building values, so each scalar is tried on its own."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except yaml.YAMLError:
        return None
    stack = [root] if root is not None else []
    while stack:
        node = stack.pop(0)
        if isinstance(node, yaml.ScalarNode):
            try:
                yaml.SafeLoader("").construct_object(node, deep=True)
            except ValueError:
                return node.start_mark.line
            except (
                yaml.YAMLError
            ):  # a scalar that has no value of its own, such as the merge key `<<`
                continue
        elif isinstance(node, yaml.SequenceNode):
            stack.extend(node.value)
        elif isinstance(node, yaml.MappingNode):
            stack.extend(n for pair in node.value for n in pair)
    return None


def yaml_problem(
    e: Exception, first_line: int = 1, text: str | None = None
) -> tuple[str, int | None]:
    """(one-line reason, file line) for a YAML error in `text`, which starts at `first_line` of its file."""
    mark = getattr(e, "problem_mark", None)
    problem = (
        getattr(e, "problem", None) or (str(e).splitlines() or [type(e).__name__])[0]
    )
    at = mark.line if mark is not None else None
    if at is None and isinstance(e, ValueError) and text is not None:
        at = _bad_value_line(text)
    line = at + first_line if at is not None else None
    if problem == "mapping values are not allowed here":
        problem += ' (a value holding `: ` needs quotes: key: "a: b")'
    return problem, line


def split_frontmatter(
    text: str, strict: bool = False
) -> tuple[dict[str, Any] | None, str]:
    """(frontmatter, body). Frontmatter is None when the file has no block; raises FrontmatterError (a ValueError)
    when it is broken. `strict`: also as ctx's page loader reads it, dates as dates (for a file it reads as a
    page), so a date YAML rejects is broken too."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise FrontmatterError("frontmatter block is not closed with ---", 1)
    block = "\n".join(lines[1:end])
    try:
        fm = yaml.load(block, Loader=_Loader) or {}
        if strict:
            yaml.safe_load(block)
    except (yaml.YAMLError, ValueError) as e:
        problem, line = yaml_problem(e, first_line=2, text=block)
        raise FrontmatterError(f"frontmatter is not valid YAML: {problem}", line) from e
    if not isinstance(fm, dict):
        raise FrontmatterError("frontmatter must be a YAML mapping", 2)
    return fm, "\n".join(lines[end + 1 :])


def okf_datetime(value: object) -> bool:
    """An ISO 8601 datetime with an explicit UTC offset (OKF §5)."""
    raw = str(value)
    if "T" not in raw:
        return False
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).tzinfo is not None
    except ValueError:
        return False


def _events(value: object) -> list[object]:
    return value if isinstance(value, list) else [value]
