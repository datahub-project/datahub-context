# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The eval file's version (SPEC §5.2): the `apiVersion`/`kind` header, which version ctx reads a file as, the
schema it checks the file against (EVL005, SCH001), the findings about the version itself (EVL006, EVL007), and
the text edit that adds the header (`ctx check --fix`, `ctx upgrade`).

    apiVersion: "1.0"
    kind: Eval
    id: eval:daily-active-users

A file with no header is read as 1.0.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

# The newest version of each major this ctx reads.
READS = {1: 0}
CURRENT = "1.0"
KIND = "Eval"
# The two lines `ctx new eval`, both imports, `ctx check --fix` and `ctx upgrade` write first.
HEADER = f'apiVersion: "{CURRENT}"\nkind: {KIND}\n'
SCHEMA_FILE = {1: "eval-v1.schema.json"}
UPGRADE_CTX = "upgrade ctx (pip install -U datahub-context)"

# How ctx reads a file (`Reading.status`).
HEADERLESS = "headerless"  # no apiVersion: 1.0
KNOWN = "known"  # a version ctx reads in full
NEWER = "newer"  # a newer minor of a major ctx reads: best effort
NOT_READ = "not_read"  # a major ctx does not read, a version that does not parse, or a namespace

_VERSION = re.compile(r"^(\d+)\.(\d+)$")


@dataclass(frozen=True)
class Reading:
    """Which version ctx reads an eval file as. `version`: as the file writes it (`1.0` for a file with none).
    `why`: for NEWER and NOT_READ, what EVL006 says."""

    status: str
    version: str
    why: str = ""

    @property
    def read(self) -> bool:
        """ctx tests and publishes it (in full, or best effort for a newer minor)."""
        return self.status != NOT_READ

    @property
    def header(self) -> bool:
        return self.status != HEADERLESS


def _kind(doc: dict[str, Any]) -> str | None:
    value = doc.get("kind")
    return None if value is None else str(value)


def is_eval(doc: Any) -> bool:  # noqa: ANN401 - YAML
    """A YAML document is an eval when its `kind` is `Eval` in any case, or it has no `kind` and its `id` starts
    with `eval:` (§4.1)."""
    if not isinstance(doc, dict):
        return False
    if "kind" in doc:
        return str(doc.get("kind")).strip().casefold() == KIND.casefold()
    return str(doc.get("id") or "").startswith("eval:")


def other_kind(doc: Any) -> str | None:  # noqa: ANN401 - YAML
    """The `kind` of a document with an `eval:` id whose kind is not Eval: not read as an eval (EVL006)."""
    if (
        isinstance(doc, dict)
        and "kind" in doc
        and not is_eval(doc)
        and str(doc.get("id") or "").startswith("eval:")
    ):
        return str(doc.get("kind"))
    return None


def version_text(value: Any) -> str:  # noqa: ANN401 - YAML
    """`apiVersion` as text: a quoted string as written; an unquoted number as YAML read it (1.10 reads as 1.1)."""
    return str(value).strip()


def reading(doc: dict[str, Any]) -> Reading:
    """How ctx reads the eval `doc`."""
    if "apiVersion" not in doc:
        return Reading(HEADERLESS, CURRENT)
    raw = doc.get("apiVersion")
    text = version_text(raw)
    reads = ", ".join(f"{m}.0 to {m}.{n}" if n else f"{m}.0" for m, n in READS.items())
    if "/" in text:
        return Reading(
            NOT_READ,
            text,
            f'apiVersion "{text}" names a format this ctx does not read (it reads ctx\'s own, {reads}): '
            f"{UPGRADE_CTX}",
        )
    m = (
        _VERSION.match(text)
        if isinstance(raw, (str, int, float)) and not isinstance(raw, bool)
        else None
    )
    if not m:
        return Reading(
            NOT_READ,
            text,
            f'apiVersion {json.dumps(text)} is not a version: write it as "<major>.<minor>", e.g. "{CURRENT}"',
        )
    major, minor = int(m.group(1)), int(m.group(2))
    if major not in READS:
        return Reading(
            NOT_READ,
            text,
            f'apiVersion "{text}" is a version this ctx does not read (it reads {reads}): {UPGRADE_CTX}',
        )
    if minor > READS[major]:
        return Reading(
            NEWER,
            text,
            f'apiVersion "{text}" is newer than this ctx reads ({major}.{READS[major]}): it is read as '
            f"{major}.{READS[major]}, and keys {major}.{READS[major]} does not have are not checked; {UPGRADE_CTX}",
        )
    return Reading(KNOWN, text)


def not_read_why(doc: dict[str, Any]) -> str | None:
    """Why ctx cannot read the eval `doc` (it neither tests nor publishes it), or None when it can."""
    r = reading(doc)
    return None if r.read else r.why


def unread_why(doc: Any) -> str | None:  # noqa: ANN401 - YAML
    """Why ctx neither tests nor publishes a YAML document with an `eval:` id or `kind: Eval` (EVL006's error
    cases, and another `kind`), or None when it reads it."""
    kind = other_kind(doc)
    if kind is not None:
        return f"kind: {kind}: not an eval"
    return not_read_why(doc) if is_eval(doc) else None


def schema_text(major: int = 1) -> str:
    return (
        resources.files("datahub_context")
        / "templates"
        / "schemas"
        / SCHEMA_FILE[major]
    ).read_text(encoding="utf-8")


@cache
def schema(major: int = 1) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(schema_text(major))
    return out


@cache
def _validator(major: int) -> Draft202012Validator:
    return Draft202012Validator(schema(major))


@cache
def _legacy_validator() -> Draft202012Validator:
    text = (
        resources.files("datahub_context")
        / "templates"
        / "schemas"
        / "eval.schema.json"
    ).read_text(encoding="utf-8")
    return Draft202012Validator(json.loads(text))


@dataclass(frozen=True)
class Problem:
    """A schema finding: `rule` EVL005 (a key the version does not have), SCH001, or, in a file with no header,
    EVL007 (a v1 failure `eval.schema.json` did not check: the header would make it SCH001). `where` the path in
    the file. `legacy`: for SCH001 in a file with no header, the `eval.schema.json` error it reports as before."""

    rule: str
    where: str
    message: str
    legacy: ValidationError | None = None


def _covers(a: str, b: str) -> bool:
    """One path is the other, or inside it ("" is the top level, which covers only itself)."""
    return (
        a == b
        or (bool(a) and b.startswith(a + "/"))
        or (bool(b) and a.startswith(b + "/"))
    )


def _branches(e: ValidationError) -> list[list[ValidationError]]:
    by_branch: dict[Any, list[ValidationError]] = {}
    for sub in e.context or []:
        by_branch.setdefault(sub.relative_schema_path[0], []).append(sub)
    return list(by_branch.values())


def _fits(errors: list[ValidationError]) -> bool:
    """A branch whose type fits the value: no type error at the value itself, nor a oneOf/anyOf there with no
    branch that fits."""
    for s in errors:
        if s.relative_path:
            continue
        if s.validator == "type":
            return False
        if s.validator in ("oneOf", "anyOf") and not any(
            _fits(b) for b in _branches(s)
        ):
            return False
    return True


def _branch(e: ValidationError) -> list[ValidationError] | None:
    """For a oneOf/anyOf failure, the errors of the one branch whose type fits the value; None when no single
    branch does (the failure is reported as it is)."""
    fits = [b for b in _branches(e) if _fits(b)]
    return fits[0] if len(fits) == 1 else None


def _leaves(errors: list[ValidationError]) -> list[ValidationError]:
    out: list[ValidationError] = []
    for e in errors:
        sub = _branch(e) if e.validator in ("oneOf", "anyOf") else None
        out += _leaves(sub) if sub else [e]
    return out


def _where(e: ValidationError) -> str:
    return "/".join(str(x) for x in e.absolute_path)


def problems(doc: dict[str, Any], r: Reading | None = None) -> list[Problem]:
    """The eval checked against the schema of the version ctx reads it as (§5.2). A newer minor is checked with
    unknown keys allowed; a version ctx does not read is not checked."""
    r = r or reading(doc)
    if not r.read:
        return []
    out = []
    errors = sorted(
        _validator(1).iter_errors(doc),
        key=lambda e: (list(map(str, e.absolute_path)), e.message),
    )
    for e in _leaves(errors):
        where = _where(e)
        if e.validator == "additionalProperties":
            if r.status == NEWER:
                continue
            known = set((e.schema or {}).get("properties") or {})  # type: ignore[union-attr]
            for key in sorted(map(str, e.instance)):
                if key not in known:
                    at = f"{where}/{key}" if where else key
                    out.append(
                        Problem(
                            "EVL005",
                            at,
                            f"eval {r.version}: {at}: a key {r.version} does not have, so ctx would ignore it. "
                            "Fix its spelling, or put a team's own data under `extra`",
                        )
                    )
            continue
        if e.validator == "dependentRequired":
            message = "apiVersion and kind come together: write both, as the file's first two lines"
        elif e.validator == "required" and not e.absolute_path:
            m = re.match(r"^'([^']+)' is a required property$", e.message)
            message = f"`{m.group(1)}:` is required" if m else e.message
        else:
            message = e.message
        out.append(
            Problem(
                "SCH001",
                where,
                f"eval {r.version}: {where + ': ' if where else ''}{message}",
            )
        )
    return out if r.header else _headerless(doc, out)


def _headerless(doc: dict[str, Any], found: list[Problem]) -> list[Problem]:
    """A file with no header stays as valid as it was (SPEC §5.2): SCH001 only where `eval.schema.json`, which ctx
    checked evals against before, fails too, with its message as before; a v1 failure it did not check is an EVL007
    warning, since adding the header would make it SCH001. Where only `eval.schema.json` fails, v1 loosened it."""
    v1 = [p for p in found if p.rule == "SCH001"]
    old = sorted(
        _legacy_validator().iter_errors(doc),
        key=lambda e: (list(map(str, e.absolute_path)), e.message),
    )
    out = [p for p in found if p.rule != "SCH001"]
    out += [
        Problem("SCH001", _where(e), e.message, e)
        for e in old
        if any(_covers(_where(e), p.where) for p in v1)
    ]
    out += [
        Problem(
            "EVL007",
            p.where,
            f"{p.message}: an error (SCH001) once the file has the header; fix it first",
        )
        for p in v1
        if not any(_covers(_where(e), p.where) for e in old)
    ]
    return out


def blocking(found: list[Problem]) -> str:
    """The keys that keep EVL007's fix from adding a header, each with its rule: `refrence_query (EVL005)`."""
    return ", ".join(
        dict.fromkeys(
            f"{p.where or 'the top level'} ({p.rule if p.rule != 'EVL007' else 'v1 schema'})"
            for p in found
        )
    )


# ---------------------------------------------------------------- the header, as text

_TOP_KEY = re.compile(r"^(?P<key>apiVersion|kind)[ \t]*:(?P<rest>.*)$")
_SCALAR = re.compile(
    r"^(?P<lead>[ \t]*)(?P<value>[^\s#'\"][^#]*?)(?P<tail>[ \t]*(?:#.*)?)$"
)


def header_issues(doc: dict[str, Any]) -> list[str]:
    """What EVL007 says of an eval: no header, an unquoted `apiVersion`, or `kind` not written `Eval`."""
    if "apiVersion" not in doc and "kind" not in doc:
        return [
            f'no header: add `apiVersion: "{CURRENT}"` and `kind: {KIND}` as the first two lines'
        ]
    out = []
    if "apiVersion" in doc and not isinstance(doc["apiVersion"], str):
        text = version_text(doc["apiVersion"])
        out.append(
            f'apiVersion {text} is unquoted: write "{text}" (YAML reads 1.10 as 1.1)'
        )
    if "kind" in doc and is_eval(doc) and doc["kind"] != KIND:
        out.append(f"kind {doc['kind']}: write it {KIND}")
    return out


def _start(lines: list[str]) -> int:
    """Where the document's content starts: after leading comments, blank lines, `%` directives and a `---`
    marker, when the file has a marker; else the top of the file."""
    i = 0
    while i < len(lines) and (lines[i].startswith(("%", "#")) or not lines[i].strip()):
        i += 1
    if i < len(lines) and re.match(r"^---(\s|$)", lines[i]):
        return i + 1
    return 0


def _rewrite_line(line: str) -> str:
    """A top-level `apiVersion:` line with its value quoted, or a `kind:` line written `Eval`; others as they are."""
    m = _TOP_KEY.match(line.rstrip("\r\n"))
    if not m:
        return line
    end = line[len(line.rstrip("\r\n")) :]
    rest = m.group("rest")
    s = _SCALAR.match(rest)
    if m.group("key") == "apiVersion":
        if not s:
            return line
        value = s.group("value").strip()
        return f'apiVersion:{s.group("lead")}"{value}"{s.group("tail")}{end}'
    # kind: written Eval, quoted or not.
    q = re.match(
        r"^(?P<lead>[ \t]*)(?P<value>'[^']*'|\"[^\"]*\"|[^\s#]+)(?P<tail>[ \t]*(?:#.*)?)$",
        rest,
    )
    if not q:
        return line
    return f"kind:{q.group('lead')}{KIND}{q.group('tail')}{end}"


def _same_but_header(before: dict[str, Any], after: Any) -> bool:  # noqa: ANN401 - YAML
    """`after` is `before` with the header written: every other key, its value and its place unchanged."""
    if not isinstance(after, dict):
        return False

    def rest(d: dict[str, Any]) -> list[tuple[str, Any]]:
        return [(k, v) for k, v in d.items() if k not in ("apiVersion", "kind")]

    return (
        rest(after) == rest(before)
        and isinstance(after.get("apiVersion"), str)
        and after.get("kind") == KIND
    )


def with_header(text: str) -> str | None:
    """The eval file `text` with the header EVL007 asks for, as a text edit (comments, key order and `extra` stay
    byte for byte): the two lines inserted at the top when it has neither key, an unquoted `apiVersion` quoted,
    `kind` written `Eval`. The text unchanged when there is nothing to do; None when ctx cannot make the edit
    safely (it does not read the same after)."""
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        return None
    if not is_eval(doc):
        return None
    if not header_issues(doc):
        return text
    lines = text.splitlines(keepends=True)
    if "apiVersion" not in doc and "kind" not in doc:
        at = _start(lines)
        newline = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
        new = "".join(lines[:at]) + HEADER.replace("\n", newline) + "".join(lines[at:])
    elif "apiVersion" in doc and "kind" in doc:
        new = "".join(_rewrite_line(line) for line in lines)
    else:
        return (
            None  # one without the other is SCH001: which to write is the author's call
        )
    try:
        after = yaml.safe_load(new)
    except (yaml.YAMLError, ValueError):
        return None
    if not _same_but_header(doc, after) or header_issues(after):
        return None
    # A quoted version reads as the number did (1.0), or as the text the file wrote (1.10).
    if "apiVersion" in doc and version_text(after["apiVersion"]) not in (
        version_text(doc["apiVersion"]),
        _raw_version(text),
    ):
        return None
    return new


def _raw_version(text: str) -> str | None:
    for line in text.splitlines():
        m = _TOP_KEY.match(line)
        if m and m.group("key") == "apiVersion":
            s = _SCALAR.match(m.group("rest"))
            return s.group("value").strip() if s else None
    return None


def fix(text: str) -> tuple[str | None, str | None]:
    """EVL007's safe fix for one eval file: (the new text, or None when nothing changes; why it cannot, or None).
    A header is added only to a file with no EVL005 or SCH001 finding: the header would turn EVL005's warnings into
    errors."""
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        return None, None  # ctx check reports it (OKF002)
    if not is_eval(doc) or not header_issues(doc):
        return None, None
    if "apiVersion" not in doc and "kind" not in doc:
        found = problems(doc)
        if found:
            return (
                None,
                f"no header added: fix {blocking(found)} first, since the header makes them errors",
            )
    new = with_header(text)
    if new is None:
        return None, "ctx could not add the header as a text edit: add it by hand"
    return (new if new != text else None), None
