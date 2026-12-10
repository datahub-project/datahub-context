# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx upgrade` for Ossie: semantic models and inline metrics written in 0.2.0.dev0 move to 0.3.0.dev0.

Ossie 0.3.0.dev0 renamed `custom_extensions` to `nonportable_extensions` and made an extension's `data` an object
(it was a string), and rejects `version: 0.2.0.dev0`. ctx rewrites only those lines and keeps the rest, comments
included; a file it cannot rewrite in place so that it reads back as the upgraded model is left as it is."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.builtin.standards.ossie import text as ossie_text
from datahub_context.pages import Repo

OLD, NEW = ossie.LEGACY_VERSION, ossie.OSSIE_VERSION
HEADER = f"# An Apache Ossie {OLD} semantic model."
VERSION = re.compile(r"""^version:\s*(["']?)0\.2\.0\.dev0\1\s*(#.*)?$""")
KEY = re.compile(r"^(\s*(?:-\s+)?)custom_extensions:(\s*(?:#.*)?)$")
FLOW = re.compile(r"^(\s*-\s+)(\{.*\})\s*$")
DATA = re.compile(r"^(\s*(?:-\s+)?)data:\s*(.*)$")
# A plain YAML timestamp (YAML 1.1, as PyYAML reads one) as a mapping value, a sequence item or in flow.
_TIMESTAMP = re.compile(
    r"((?:^|[\[{,]|[:-](?=[ \t]))[ \t]*)"
    r"(\d{4}-\d\d?-\d\d?(?:(?:[Tt]|[ \t]+)\d\d?:\d\d:\d\d(?:\.\d*)?(?:[ \t]*(?:Z|[-+]\d\d?(?::\d\d)?))?)?)"
    r"(?=[ \t]*(?:[,\]}]|#|$))"
)


class NotUpgradable(Exception):
    """Why ctx cannot rewrite a file in place: it stays as it is."""


class _Loader(yaml.SafeLoader):
    """YAML without timestamps: `at: 2026-11-20T10:00:00Z` in the old string stays that text, as JSON data needs."""


_Loader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:timestamp"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _data(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)  # noqa: S506 (a SafeLoader)


def upgraded(doc: Any, version: bool = True) -> Any:
    """The parsed model (or `metric:` block) as 0.3.0.dev0: what the rewritten text must read back as."""
    if isinstance(doc, list):
        return [upgraded(v, False) for v in doc]
    if not isinstance(doc, dict):
        return doc
    out: dict[str, Any] = {}
    for k, v in doc.items():
        if k == ossie.LEGACY_EXTENSIONS and isinstance(v, list):
            exts = []
            for e in v:
                raw = e.get("data") if isinstance(e, dict) else None
                try:
                    data = _data(raw) if isinstance(raw, str) else raw
                except yaml.YAMLError as err:
                    raise NotUpgradable(
                        f"the {e.get('vendor_name')} extension's data is not YAML"
                    ) from err
                if not isinstance(data, dict):
                    raise NotUpgradable(
                        f"the {e.get('vendor_name') if isinstance(e, dict) else ''} extension's data is not a "
                        "mapping, and 0.3.0.dev0 needs one"
                    )
                exts.append({**e, "data": data})
            out[ossie.EXTENSIONS] = exts
        elif version and k == "version" and str(v) == OLD:
            out[k] = NEW
        else:
            out[k] = upgraded(v, False)
    return out


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _dump(data: dict[str, Any], indent: int) -> list[str]:
    """Each key on its own line, a list or mapping in flow style, as `ctx new` writes them."""
    out: list[str] = []
    for k, v in data.items():
        if isinstance(v, (dict, list)):
            key = yaml.safe_dump(k, allow_unicode=True).split("\n")[0]
            text = (
                f"{key}: "
                + yaml.safe_dump(
                    v,
                    default_flow_style=True,
                    sort_keys=False,
                    allow_unicode=True,
                    width=10000,
                ).strip()
            )
        else:
            text = yaml.safe_dump(
                {k: v}, sort_keys=False, allow_unicode=True, width=10000
            ).strip()
        out.extend(" " * indent + ln for ln in text.split("\n"))
    return out


def _parsed(raw: Any) -> dict[str, Any] | None:
    try:
        data = _data(raw) if isinstance(raw, str) else None
    except yaml.YAMLError:
        return None
    return data if isinstance(data, dict) else None


def _comment(rest: str) -> str | None:
    """The comment after a `data:` value on its own line (`data: "a: 1"  # why`, `data: |  # why`), if any."""
    text = "x: " + rest
    try:
        tokens = list(yaml.scan(text))
    except yaml.YAMLError:
        return None
    scalars = [t for t in tokens if isinstance(t, yaml.ScalarToken)]
    if not scalars:
        return None
    # A block scalar's token runs to its end; its header ends at the indicator and any chomping or indent digits.
    last = scalars[-1]
    end = (
        len(re.match(r"x: [|>][-+0-9]*", text).group(0))  # type: ignore[union-attr]
        if rest[:1] in ("|", ">")
        else last.end_mark.index
    )
    tail = text[end:].strip()
    return tail if tail.startswith("#") else None


def _quote_timestamps(line: str) -> str:
    """A YAML line with each plain timestamp quoted, so it reads as the text it is (0.3.0.dev0 data is JSON)."""
    return _TIMESTAMP.sub(lambda m: f'{m.group(1)}"{m.group(2)}"', line)


def _literal(
    rest: str, body: list[str], data: dict[str, Any], indent: int
) -> list[str] | None:
    """A literal block string's own lines, moved to `indent`, when they read as exactly `data`: the mapping
    as the person wrote it, comments and layout included. None when they do not (a folded string, say)."""
    if not re.fullmatch(r"\|[-+]?(\s+#.*)?", rest) or not any(
        ln.strip() for ln in body
    ):
        return None
    cut = min(_indent(ln) for ln in body if ln.strip())
    moved = [
        _quote_timestamps(" " * indent + ln[cut:]) if ln.strip() else "" for ln in body
    ]
    try:
        back = yaml.safe_load("\n".join(ln[indent:] for ln in moved))
    except yaml.YAMLError:
        return None
    return moved if back == data else None


def _rewrite(text: str, version: bool = True) -> str:
    lines = text.split("\n")
    out: list[str] = []
    block: int | None = None  # the indent of the extension key we are under
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if version and line.startswith(HEADER):
            # The header `ctx new` wrote names the version too.
            out.append(line.replace(OLD, NEW, 1))
            i += 1
            continue
        if version and VERSION.match(line):
            # Only the version: its quoting and any comment stay as written.
            out.append(line.replace(OLD, NEW, 1))
            i += 1
            continue
        if m := KEY.match(line):
            out.append(f"{m.group(1)}{ossie.EXTENSIONS}:{m.group(2)}")
            block = len(m.group(1))
            i += 1
            continue
        if block is not None and stripped and not stripped.startswith("#"):
            ind = _indent(line)
            if not (ind > block or (ind == block and stripped.startswith("- "))):
                block = None
        if block is not None and (m := FLOW.match(line)):
            try:
                item = yaml.safe_load(m.group(2))
            except yaml.YAMLError:
                item = None
            data = _parsed(item.get("data")) if isinstance(item, dict) else None
            if isinstance(item, dict) and data is not None:
                flow = yaml.safe_dump(
                    {**item, "data": data},
                    default_flow_style=True,
                    sort_keys=False,
                    allow_unicode=True,
                    width=10000,
                )
                out.append(m.group(1) + flow.strip())
                i += 1
                continue
        if block is not None and (m := DATA.match(line)):
            lead, rest = m.group(1), m.group(2).strip()
            col = len(lead)
            j = i + 1
            if rest[:1] in ("|", ">"):
                while j < len(lines) and (
                    not lines[j].strip() or _indent(lines[j]) > col
                ):
                    j += 1
                while j > i + 1 and not lines[j - 1].strip():
                    j -= 1
            try:
                raw = yaml.safe_load("x: " + "\n".join([rest, *lines[i + 1 : j]]))["x"]
            except yaml.YAMLError:
                raw = None
            data = _parsed(raw)
            if data is None:
                out.append(line)
                i += 1
                continue
            note = _comment(rest)
            head = f"{lead}data:" + (f"  {note}" if note else "")
            body = lines[i + 1 : j]
            kept = _literal(rest, body, data, col + 2)
            if kept is not None:
                out.extend([head, *kept])
            elif any("#" in ln for ln in body):
                # Writing it as a mapping would drop what a person wrote between its lines.
                raise NotUpgradable(
                    f"line {i + 1}: an extension's data has comments ctx cannot keep when it writes the data "
                    "as a mapping"
                )
            elif data:
                out.extend([head, *_dump(data, col + 2)])
            else:
                out.append(f"{lead}data: {{}}" + (f"  {note}" if note else ""))
            i = j
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def _fields(doc: Any) -> dict[int, list[dict[str, Any]]]:
    """The fields a model's own metrics name but its datasets do not declare (OSS006), by dataset index, each as
    the column of the same name: what the metric read before Ossie resolved those names as fields."""
    out: dict[int, list[dict[str, Any]]] = {}
    for _, at, name in ossie.undeclared_fields(doc):
        out.setdefault(at, []).append({"name": name, "expression": {"sql": name}})
    return out


def _validates(
    before: Any, after: Any, validator: Callable[[str], Draft202012Validator]
) -> None:
    """Refuse an upgrade that the 0.3.0.dev0 schema rejects where 0.2.0.dev0 did not (0.3.0.dev0 also wants a
    primary key's fields named once, say): the file and the pin stay, so `ctx check` stays as it was."""
    was = len(list(validator(ossie.version_of(before, OLD)).iter_errors(before)))
    errors = list(validator(NEW).iter_errors(after))
    if len(errors) > was:
        where = "/".join(str(x) for x in errors[0].absolute_path)
        raise NotUpgradable(
            f"as {NEW} it would not validate ({where + ': ' if where else ''}{errors[0].message})"
        )


def upgrade_model(text: str, path: str) -> str:
    """A semantic model's text in 0.3.0.dev0, with the fields its own metrics read declared. Raises
    NotUpgradable."""
    if path.endswith(".json"):
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as e:
            raise NotUpgradable("it is not valid JSON") from e
        target = upgraded(doc)
        for at, fields in _fields(target).items():
            ds = target["datasets"][at]
            ds["fields"] = (ds.get("fields") or []) + fields
        _validates(doc, target, ossie.validator)
        return json.dumps(target, indent=2, ensure_ascii=False) + "\n"
    try:
        before = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise NotUpgradable("it is not valid YAML") from e
    target = upgraded(before)
    new = _rewrite(text)
    if yaml.safe_load(new) != target:
        raise NotUpgradable(
            "its extensions are written in a way ctx cannot rewrite in place"
        )
    for at, fields in sorted(_fields(target).items()):
        ds = target["datasets"][at]
        items = [
            f"- name: {f['name']}\n  expression: {{sql: {f['name']}}}" for f in fields
        ]
        try:
            new = ossie_text.append_under_dataset(new, at, "fields", items)
        except ossie_text.NotInPlace as e:
            raise NotUpgradable(
                f"its metrics read columns of dataset {ds.get('name')} that it does not declare as fields, "
                f"and ctx cannot add them in place ({e})"
            ) from e
        ds["fields"] = (ds.get("fields") or []) + fields
    if yaml.safe_load(new) != target:
        raise NotUpgradable("ctx cannot add the fields its metrics read in place")
    _validates(before, target, ossie.validator)
    return new


def upgrade_page(text: str) -> str:
    """A page whose inline `metric:` uses `custom_extensions`, with only that rewritten. Raises NotUpgradable."""
    lines = text.split("\n")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if not lines or lines[0].strip() != "---" or end is None:
        return text
    block = "\n".join(lines[1:end])
    try:
        before = yaml.safe_load(block) or {}
    except yaml.YAMLError as e:
        raise NotUpgradable("its frontmatter is not valid YAML") from e
    if not isinstance(before, dict) or not isinstance(before.get("metric"), dict):
        return text
    target = {**before, "metric": upgraded(before["metric"], False)}
    # Only the metric: block: the rest of the frontmatter is the page's, whatever its keys are called.
    fm = lines[1:end]
    start = next((k for k, ln in enumerate(fm) if re.match(r"metric\s*:", ln)), None)
    if start is None:
        raise NotUpgradable("ctx cannot find its metric: block")
    stop = next(
        (k for k in range(start + 1, len(fm)) if fm[k][:1] not in ("", " ", "#")),
        len(fm),
    )
    new = "\n".join(
        [*fm[:start], _rewrite("\n".join(fm[start:stop]), version=False), *fm[stop:]]
    )
    if yaml.safe_load(new) != target:
        raise NotUpgradable(
            "its metric's extensions are written in a way ctx cannot rewrite in place"
        )
    _validates(before["metric"], target["metric"], ossie.metric_validator)
    return "\n".join([lines[0], new, *lines[end:]])


def legacy(doc: Any) -> bool:
    """A model or metric block written in Ossie 0.2.0.dev0's shape."""
    if isinstance(doc, list):
        return any(legacy(v) for v in doc)
    if not isinstance(doc, dict):
        return False
    return (
        str(doc.get("version")) == OLD
        or ossie.LEGACY_EXTENSIONS in doc
        or any(legacy(v) for v in doc.values())
    )


def upgrade_repo(
    repo: Path, root: str = "", write: bool = True
) -> tuple[list[str], list[str]]:
    """Rewrite the repo's Ossie 0.2.0.dev0 files as 0.3.0.dev0: (paths written, `path: why` for each that cannot
    be). When one cannot, none is written, so the repo stays on the version it pins and nothing breaks. With
    `write` false, only what it would do."""
    r = Repo(repo, root=root)
    base = repo / root.strip("/. ") if root.strip("/. ") else repo
    layout = r.layout()
    writes: dict[str, str] = {}
    refused: list[str] = []
    for rel in r.files():
        inside, _ = layout.under(rel, "semantic")
        model = inside and bool(ossie.SEMANTIC_FILE.search(rel))
        if not model and not rel.endswith(".md"):
            continue
        with open(base / rel, encoding="utf-8", newline="") as f:
            raw = f.read()
        eol = "\r\n" if "\r\n" in raw else "\n"
        text = raw.replace("\r\n", "\n")
        if ossie.LEGACY_EXTENSIONS not in text and OLD not in text:
            continue
        try:
            if model:
                try:
                    doc = (
                        json.loads(text)
                        if rel.endswith(".json")
                        else yaml.safe_load(text)
                    )
                except (json.JSONDecodeError, yaml.YAMLError):
                    continue  # OSS001 reports it; nothing to upgrade
                new = upgrade_model(text, rel) if legacy(doc) else text
            else:
                new = upgrade_page(text)
        except NotUpgradable as e:
            refused.append(f"{rel}: {e}")
            continue
        if new != text:
            writes[rel] = new.replace("\n", eol)
    if refused:
        return [], refused
    if not write:
        return sorted(writes), []
    for rel, new in writes.items():
        with open(base / rel, "w", encoding="utf-8", newline="") as f:
            f.write(new)
    return sorted(writes), []
