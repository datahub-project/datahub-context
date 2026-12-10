# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Eval files kept outside ctx (SPEC §7.3.4): each holds a DataHub eval definition, and a map says where it sits.

ctx ships no format. A map (YAML) gives a path per part of the file; everything the map and the definition do not
consume goes to the eval's `extra`, keys unchanged. The definition is converted as `ctx import evals` converts an
eval read from DataHub (`importer.import_evals`).
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from datahub_context import deploy_evals
from datahub_context import eval_version as ev

MAP_KEYS = ("question", "definition", "judges", "judge_names", "name")
# The fields of a DataHub eval definition the import reads; any other key in the definition goes to `extra`.
DEFINITION_KEYS = (
    "urn",
    "name",
    "description",
    "evalType",
    "question",
    "referenceOutputs",
    "conditions",
    "assetReference",
    "agentUrn",
    "origin",
)
SUFFIXES = (".yaml", ".yml", ".json")
# A file under --from that already has `kind: Eval` is a ctx eval, not a definition to import (SPEC §5.2).
ALREADY_CTX = "already a ctx eval: copy it into the repo"
# Fields compared with DataHub's copy before writing (§7.3.4), in canonical form.
COMPARED = (
    "name",
    "description",
    "evalType",
    "question",
    "referenceOutputs",
    "conditions",
)
# Fields a file may leave out: an eval DataHub holds then keeps DataHub's.
FILLED = ("name", "description", "evalType")
_FILTER = re.compile(r"\[([^\[\]=]+)=([^\[\]]*)\]")
_STEP = re.compile(r"([^.\[\]=]+)((?:\[[^\[\]=]+=[^\[\]]*\])*)")


class MapError(ValueError):
    """A map file or path ctx cannot read."""


@dataclass(frozen=True)
class Step:
    key: str
    filters: tuple[tuple[str, str], ...] = ()


def parse_path(text: str) -> tuple[Step, ...]:
    """`a.b[k=v].c`: dot-separated keys, each optionally followed by `[key=value]` filters."""
    segments, depth, cur = [], 0, ""
    for ch in text:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "." and depth == 0:
            segments.append(cur)
            cur = ""
        else:
            cur += ch
    segments.append(cur)
    steps = []
    for seg in segments:
        m = _STEP.fullmatch(seg.strip())
        if not m:
            raise MapError(f"cannot read path {text!r} at {seg!r}")
        steps.append(
            Step(
                m.group(1).strip(),
                tuple((k.strip(), v) for k, v in _FILTER.findall(m.group(2))),
            )
        )
    return tuple(steps)


def load_map(path: Path) -> dict[str, tuple[Step, ...] | None]:
    """The map file: each of MAP_KEYS, all optional, a path or null."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        raise MapError(f"{path}: {e}") from e
    if not isinstance(doc, dict):
        raise MapError(f"{path}: a map is a mapping of {', '.join(MAP_KEYS)}")
    unknown = sorted(set(doc) - set(MAP_KEYS))
    if unknown:
        raise MapError(
            f"{path}: unknown key(s) {', '.join(map(str, unknown))}; a map has {', '.join(MAP_KEYS)}"
        )
    out: dict[str, tuple[Step, ...] | None] = {}
    for k, v in doc.items():
        if v is not None and not isinstance(v, str):
            raise MapError(f"{path}: {k} is a path (text) or null")
        out[k] = parse_path(v) if v else None
    if out.get("judge_names") and not out.get("judges"):
        raise MapError(f"{path}: judge_names names the judges items; give judges too")
    return out


def _scalar(value: Any) -> str:  # noqa: ANN401 - YAML
    """A scalar as YAML prints it (`true`, `false`, `null`, canonical numbers); text as it is."""
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return yaml.safe_dump(value).removesuffix("\n...\n").strip()
    return str(value)


def _filter_value(text: str) -> str:
    """A filter's value read as a YAML scalar (`false`, `1.0`), else as the text it is."""
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    return (
        _scalar(value)
        if value is None or isinstance(value, (str, bool, int, float))
        else text
    )


# What a path consumes: ("key", id(mapping), key), a list item ("item", id(item)), or nothing (()).
Used = tuple


def resolve(doc: Any, steps: tuple[Step, ...] | None) -> list[tuple[Any, Used]]:
    """Every match of the path, in order, each with what it consumes: the last key, from its mapping; a path that
    ends in a filter, the items it kept. Past a `[key=value]` step, an item without the next key gives None (and
    consumes nothing), so positions line up across paths through the same items; a filter keeps the items whose
    key equals the value, both as YAML prints a scalar. No match: an empty list (the part is absent)."""
    if not steps:
        return []
    nodes: list[tuple[Any, Used]] = [(doc, ())]
    filtered = False
    for step in steps:
        out: list[tuple[Any, Used]] = []
        wanted = [(k, _filter_value(v)) for k, v in step.filters]
        for value, _ in nodes:
            child_used: Used
            if isinstance(value, dict) and step.key in value:
                child, child_used = value[step.key], ("key", id(value), step.key)
            elif filtered:
                child, child_used = None, ()
            else:
                continue
            if not step.filters:
                out.append((child, child_used))
                continue
            for item in child if isinstance(child, list) else []:
                if isinstance(item, dict) and all(
                    k in item and _scalar(item[k]) == v for k, v in wanted
                ):
                    out.append((item, ("item", id(item))))
        filtered = filtered or bool(step.filters)
        nodes = out
    return nodes


def filtered_items(doc: Any, steps: tuple[Step, ...] | None) -> dict[int, set[str]]:  # noqa: ANN401
    """The items a path's last filter kept (by id), each with the keys that filter compares."""
    last = max((i for i, st in enumerate(steps or ()) if st.filters), default=None)
    if steps is None or last is None:
        return {}
    keys = {k for k, _ in steps[last].filters}
    return {id(item): keys for item, _ in resolve(doc, steps[: last + 1])}


_GONE = object()


def _rest(node: Any, keys: set, items: set, only: dict[int, set[str]]) -> Any:  # noqa: ANN401 - YAML
    """`node` without what was consumed; a mapping or list that consumption empties is gone, and so is a filtered
    item (`only`: its id to the filter's keys) consumption left holding only those keys, such as a grader left with
    its `type`."""
    if isinstance(node, dict):
        kept = {}
        for k, v in node.items():
            if (id(node), k) in keys or id(v) in items:
                continue
            r = _rest(v, keys, items, only)
            if r is not _GONE:
                kept[k] = r
        touched = len(kept) < len(node)
        bare = touched and id(node) in only and set(kept) <= only[id(node)]
        return _GONE if node and (not kept or bare) else kept
    if isinstance(node, list):
        kept_items = [
            r
            for x in node
            if id(x) not in items
            for r in [_rest(x, keys, items, only)]
            if r is not _GONE
        ]
        return _GONE if node and not kept_items else kept_items
    return node


@dataclass
class EvalFile:
    """One file read: the DataHub-shaped record `import_evals` takes, and what ctx adds to it."""

    path: str  # relative to the folder
    record: dict[str, Any]
    names: list[str | None] = field(
        default_factory=list
    )  # per LLM_JUDGE condition, by position
    extra: dict[str, Any] = field(default_factory=dict)
    named: bool = False  # the file gives a name (the map's, or the definition's)

    @property
    def urn(self) -> str | None:
        return self.record.get("urn")

    @property
    def stem(self) -> str:
        return Path(self.path).stem


def _single(hits: list[tuple[Any, Used]], part: str) -> tuple[Any, Used | None]:
    present = [h for h in hits if h[0] is not None]
    if len(present) > 1:
        raise ValueError(
            f"the map's {part} path matches {len(present)} values; it must match one"
        )
    return present[0] if present else (None, None)


def _outputs(value: Any) -> list[dict[str, str]]:  # noqa: ANN401 - YAML
    items = value if isinstance(value, list) else [value]
    out = []
    for i, o in enumerate(items, 1):
        if isinstance(o, dict) and "output" in o:
            out.append({"output": "" if o["output"] is None else str(o["output"])})
        elif isinstance(o, (str, int, float)):
            out.append({"output": str(o)})
        else:
            raise ValueError(
                f"referenceOutputs item {i} is neither a string nor {{output}}"
            )
    return out


def read(
    doc: Any, rel: str, emap: dict[str, tuple[Step, ...] | None] | None
) -> EvalFile:  # noqa: ANN401
    """The eval in a parsed file. Raises ValueError (why) when the file is not one."""
    emap = emap or {}
    if not isinstance(doc, dict):
        raise ValueError("not a mapping")
    keys: set = set()
    items: set = set()

    def consume(used: Used | None) -> None:
        if not used:
            return
        if used[0] == "key":
            keys.add((used[1], used[2]))
        else:
            items.add(used[1])

    definition: dict[str, Any] = {}
    if emap.get("definition"):
        value, used = _single(resolve(doc, emap["definition"]), "definition")
        if value is not None and not isinstance(value, dict):
            raise ValueError("the definition is not a mapping")
        definition = value or {}
    else:
        definition = doc
    for k in DEFINITION_KEYS:
        if k in definition:
            keys.add((id(definition), k))

    question = definition.get("question")
    if emap.get("question"):
        q, used = _single(resolve(doc, emap["question"]), "question")
        if q is not None:
            question = q
            consume(used)
    if not isinstance(question, str) or not question.strip():
        where = "the map's question path" if emap.get("question") else "question"
        raise ValueError(
            f"no question ({where} gives none): not a DataHub eval definition"
        )

    name = definition.get("name")
    if emap.get("name"):
        n, used = _single(resolve(doc, emap["name"]), "name")
        if n is not None:
            name = n
            consume(used)

    conditions = definition.get("conditions") or []
    if not isinstance(conditions, list) or not all(
        isinstance(c, dict) for c in conditions
    ):
        raise ValueError("conditions is not a list of conditions")
    conditions = [dict(c) for c in conditions]
    shorthand = definition.get("assetReference")
    if shorthand:
        if not isinstance(shorthand, dict):
            raise ValueError("assetReference is not a mapping")
        conditions.append(
            {
                "type": "ASSET_REFERENCE",
                "assetReference": {
                    "mustReference": list(shorthand.get("mustReference") or []),
                    "mustNotReference": list(shorthand.get("mustNotReference") or []),
                },
            }
        )
    names: list[str | None] = [None] * sum(
        c.get("type") == "LLM_JUDGE" for c in conditions
    )
    # judges and judge_names pair by position, before either expands: a match that is a list of rubrics gives one
    # item per rubric, named by the matching list of names, or, for a single name, the first item only. A match
    # without a rubric is no judge, and neither it nor its name is consumed.
    name_hits = resolve(doc, emap.get("judge_names"))
    for i, (value, used) in enumerate(resolve(doc, emap.get("judges"))):
        label, label_used = name_hits[i] if i < len(name_hits) else (None, ())
        rubrics = value if isinstance(value, list) else [value]
        labels = (
            list(label)
            if isinstance(label, list)
            else [label]
            if label is not None
            else []
        )
        taken = False
        for j, rubric in enumerate(rubrics):
            if rubric is None:
                continue
            if not isinstance(rubric, str):
                raise ValueError(f"judge item {i + 1} is not text")
            conditions.append({"type": "LLM_JUDGE", "llmJudge": {"guidelines": rubric}})
            n = labels[j] if j < len(labels) else None
            names.append(None if n is None else str(n))
            taken = True
        if taken:
            consume(used)
            consume(label_used)

    refs = definition.get("referenceOutputs")
    record = {
        "urn": definition.get("urn") or None,
        "name": None if name is None else str(name),
        "description": definition.get("description"),
        "question": question,
        "evalType": definition.get("evalType"),
        "referenceOutputs": _outputs(refs) if refs is not None else [],
        "conditions": conditions,
        "agentUrn": definition.get("agentUrn"),
        "origin": definition.get("origin"),
    }
    only: dict[int, set[str]] = {}
    for k in MAP_KEYS:
        only.update(filtered_items(doc, emap.get(k)))
    extra = _rest(doc, keys, items, only)
    return EvalFile(
        rel, record, names, {} if extra is _GONE else extra, named=name is not None
    )


def files(folder: Path) -> list[Path]:
    """YAML and JSON files under `folder`, recursively, in path order; hidden folders (`.git`) left out."""
    return sorted(
        p
        for p in folder.rglob("*")
        if p.is_file()
        and p.suffix.lower() in SUFFIXES
        and not any(part.startswith(".") for part in p.relative_to(folder).parts)
    )


def parse(path: Path) -> Any:  # noqa: ANN401 - YAML
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)


def already_ctx(doc: Any) -> bool:  # noqa: ANN401 - YAML
    """A file `--from` skips as a ctx eval (§5.2): `kind` written exactly `Eval`, as ctx writes it, with an
    `apiVersion` or an `eval:` id. ctx reads `kind` in any case in the repo, but a team's own format may say
    `kind: eval` for its own files, which are definitions to import."""
    return (
        isinstance(doc, dict)
        and doc.get("kind") == ev.KIND
        and ("apiVersion" in doc or str(doc.get("id") or "").startswith("eval:"))
    )


def scan(
    folder: Path, emap: dict | None
) -> tuple[list[EvalFile], list[dict[str, Any]]]:
    """Every eval file under `folder`, and every file that is not one ({path, why})."""
    found: list[EvalFile] = []
    skipped: list[dict[str, Any]] = []
    for p in files(folder):
        rel = p.relative_to(folder).as_posix()
        try:
            doc = parse(p)
            if already_ctx(doc):
                skipped.append({"name": p.stem, "path": rel, "why": ALREADY_CTX})
                continue
            found.append(read(doc, rel, emap))
        except (ValueError, yaml.YAMLError, UnicodeDecodeError) as e:
            skipped.append({"name": p.stem, "path": rel, "why": str(e).splitlines()[0]})
    return found, skipped


def _git(folder: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(folder), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def source_of(folder: Path) -> Any:  # noqa: ANN401 - a function
    """`provenance.source` for a file under `folder`: `<owner>/<repo>/<path>@<full sha>` in a git checkout with
    an origin remote, else the path relative to the folder."""
    top = _git(folder, "rev-parse", "--show-toplevel")
    sha = _git(folder, "rev-parse", "HEAD") if top else None
    url = _git(folder, "remote", "get-url", "origin") if top else None
    hit = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?/?$", url or "")
    if not (top and sha and hit):
        return lambda rel: rel
    offset = folder.resolve().relative_to(Path(top).resolve())
    return lambda rel: f"{hit.group(1)}/{(offset / rel).as_posix()}@{sha}"


def without_commit(source: str) -> str:
    """A `provenance.source` without its commit: the same file at any commit compares equal."""
    head, at, sha = source.rpartition("@")
    return head if at and re.fullmatch(r"[0-9a-f]{7,40}", sha) else source


def filled(record: dict[str, Any], held: dict[str, Any]) -> dict[str, Any]:
    """The file's record, with each FILLED field it leaves empty taken from DataHub's eval."""
    return {
        **record,
        **{k: held.get(k) for k in FILLED if not record.get(k) and held.get(k)},
    }


def differences(file_record: dict[str, Any], held: dict[str, Any]) -> list[str]:
    """The compared fields (COMPARED) where the file's definition and DataHub's differ, in canonical form."""
    mine, theirs = deploy_evals.canonical(file_record), deploy_evals.canonical(held)
    return [k for k in COMPARED if mine.get(k) != theirs.get(k)]


def _field_lines(key: str, value: Any) -> list[str]:  # noqa: ANN401 - a canonical field
    """A canonical field's value as lines to diff: each accepted answer under its number, the conditions as YAML,
    text as its lines."""
    if value is None:
        return []
    if key == "referenceOutputs":
        out: list[str] = []
        for i, o in enumerate(value, 1):
            out.append(f"answer {i}:")
            out += [
                f"  {line}" for line in str(o.get("output", "")).splitlines() or [""]
            ]
        return out
    if isinstance(value, str):
        return value.splitlines() or [""]
    return yaml.safe_dump(
        value, sort_keys=False, allow_unicode=True, width=10**6
    ).splitlines()


def field_diffs(
    file_record: dict[str, Any], held: dict[str, Any], fields: list[str]
) -> dict[str, list[str]]:
    """For each of `fields`, how the file's value differs from DataHub's, in canonical form (as `differences`
    compares them): a unified diff, file first, of the lines that differ with one line around them; nothing cut."""
    mine, theirs = deploy_evals.canonical(file_record), deploy_evals.canonical(held)
    return {
        k: list(
            difflib.unified_diff(
                _field_lines(k, mine.get(k)),
                _field_lines(k, theirs.get(k)),
                "file",
                "DataHub",
                n=1,
                lineterm="",
            )
        )
        for k in fields
    }


def _judges(conditions: list[dict]) -> list[dict]:
    return [c for c in conditions if c.get("type") == "LLM_JUDGE"]


def prefer_datahub(
    record: dict[str, Any], names: list[str | None], held: dict[str, Any]
) -> tuple[dict[str, Any], list[str | None], list[dict[str, Any]]]:
    """`--prefer datahub`: DataHub's value for each field where it has one; the file's judge items unless DataHub has
    LLM_JUDGE conditions of its own, and its asset conditions unless DataHub has some. Judge names apply by position
    when the counts match, else none. Also each file value DataHub's replaced: {field, file}."""
    out = dict(record)
    for k in ("name", "description", "evalType", "question", "referenceOutputs"):
        if held.get(k) not in (None, "", []):
            out[k] = held[k]
    mine = list(record.get("conditions") or [])
    theirs = list(held.get("conditions") or [])
    judges = _judges(theirs) or _judges(mine)
    assets = [c for c in theirs if c.get("type") != "LLM_JUDGE"] or [
        c for c in mine if c.get("type") != "LLM_JUDGE"
    ]
    out["conditions"] = judges + assets
    if _judges(theirs):
        names = names if len(names) == len(judges) else [None] * len(judges)
    a, b = deploy_evals.canonical(record), deploy_evals.canonical(out)
    replaced = [
        {"field": k, "file": a.get(k), "datahub": b.get(k)}
        for k in COMPARED
        if k != "conditions" and a.get(k) != b.get(k)
    ]
    # Conditions: the judge items and the asset references, each listed only when DataHub's replaced the file's.
    for kind, before, after in (
        ("LLM_JUDGE", _judges(mine), judges),
        (
            "ASSET_REFERENCE",
            [c for c in mine if c.get("type") != "LLM_JUDGE"],
            assets,
        ),
    ):
        was = deploy_evals.canonical({"conditions": before}).get("conditions")
        now = deploy_evals.canonical({"conditions": after}).get("conditions")
        if was != now:
            replaced.append(
                {"field": f"conditions ({kind})", "file": was, "datahub": now}
            )
    return out, names, replaced
