# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Apache Ossie metrics in a context repo, and the DataHub extension that rides on them.

A metric is defined once, in Ossie's shape: in a semantic model under `semantic/` or `domains/<d>/semantic/`, or
inline on the page that explains it (`metric:` in frontmatter, one Ossie `Metric`). Anything DataHub needs that
Ossie does not model (owners, glossary terms, which DataHub dataset a source is) goes in a custom extension with
`vendor_name: DATAHUB`, whose `data` is a mapping. Other Ossie readers ignore it.

Ossie 0.3.0.dev0 names the extension point `nonportable_extensions` and its `data` an object; 0.2.0.dev0, which
repos from earlier ctx pin, named it `custom_extensions` and its `data` a string (here, YAML). ctx reads both, and
checks each model against the version it declares.
"""

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from datahub_context.pages import Layout
from datahub_context.standard import OSSIE

OSSIE_VERSION = OSSIE.version
LEGACY_VERSION = "0.2.0.dev0"
# The extension point by Ossie version: 0.3.0.dev0 renamed it, and made its `data` an object.
EXTENSIONS = "nonportable_extensions"
LEGACY_EXTENSIONS = "custom_extensions"
SEMANTIC = re.compile(r"^(domains/([^/]+)/)?semantic/.+\.(ya?ml|json)$")
SEMANTIC_FILE = re.compile(r"\.(ya?ml|json)$")
VENDOR = "DATAHUB"
# What the DATAHUB extension may carry, by the Ossie object it is on.
EXTENSION_KEYS: dict[str, dict[str, type | tuple[type, ...]]] = {
    "metric": {
        "display_name": str,
        "owners": list,
        "glossary_terms": list,
        "upstream_datasets": list,
        # A person's review of the metric, as OKF's `verified` on a page: {by, at} or a list of them (SPEC §7.9).
        "verified": (dict, list),
    },
    "dataset": {"urn": str, "platform": str, "env": str},
    # `domain` names the model's domain where its folder does not (SPEC §4.5): its metrics are `<domain>.<name>`.
    "model": {"owners": list, "glossary_terms": list, "domain": str},
}
# What `ctx new metric` and `ctx new semantic-model` write until a person fills it in (NEW001; not published).
EXPRESSION_PLACEHOLDER = "TODO(expression)"
SOURCE_PLACEHOLDER = "TODO(database.schema.table)"
# DataHub's metric expression dialects; Ossie's portable `sql` is closest to ANSI SQL.
DATAHUB_DIALECTS = {"ANSI_SQL", "SNOWFLAKE", "MDX", "TABLEAU", "DATABRICKS", "MAQL"}


@cache
def schema(version: str = OSSIE_VERSION) -> dict[str, Any]:
    base = (
        resources.files("datahub_context")
        / "builtin"
        / "standards"
        / "ossie"
        / "schemas"
    )
    return json.loads(base.joinpath(f"ossie-{version}.schema.json").read_text())


@cache
def validator(version: str = OSSIE_VERSION) -> Draft202012Validator:
    return Draft202012Validator(schema(version))


@cache
def metric_validator(version: str = OSSIE_VERSION) -> Draft202012Validator:
    """Validates one Ossie `Metric` object, as written inline on a page."""
    return Draft202012Validator(
        {"$ref": "#/$defs/Metric", "$defs": schema(version)["$defs"]}
    )


def pinned(config: dict[str, Any] | None) -> str:
    """The Ossie version the repo is written in: ctx.yaml's `profile.ossie` when ctx supports it, else this ctx's.
    Inline metrics are checked against it, and `ctx new` writes it."""
    value = str(((config or {}).get("profile") or {}).get("ossie") or "")
    return value if value in OSSIE.supported else OSSIE_VERSION


def version_of(doc: Any, fallback: str) -> str:
    """The Ossie version a model declares, when ctx supports it; else `fallback` (whose schema then reports it)."""
    value = str(doc.get("version")) if isinstance(doc, dict) else ""
    return value if value in OSSIE.supported else fallback


def _release(version: str) -> tuple[tuple[int, ...], int, int] | None:
    """`1.2.3` or `1.2.3.devN` as a sortable key (a dev release before its release); None for anything else."""
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(?:\.dev(\d+))?", version.strip())
    if not m:
        return None
    return (
        tuple(int(x) for x in m.group(1).split(".")),
        0 if m.group(2) else 1,
        int(m.group(2) or 0),
    )


def newer_than_supported(doc: Any) -> str | None:
    """The version a model declares when it is newer than every Ossie this ctx knows; else None."""
    value = str(doc.get("version") or "") if isinstance(doc, dict) else ""
    declared = _release(value)
    known = [k for k in (_release(v) for v in OSSIE.supported) if k]
    return value if declared and known and declared > max(known) else None


def extension_key(version: str) -> str:
    """Where a model in `version` carries vendor extensions."""
    return LEGACY_EXTENSIONS if version == LEGACY_VERSION else EXTENSIONS


def metric_id(domain: str | None, name: str) -> str:
    """The ctx id of an Ossie metric: metric:<domain>.<name> in a domain, metric:<name> in the conformed layer."""
    return f"metric:{domain}.{name}" if domain else f"metric:{name}"


def declared_domain(doc: dict[str, Any]) -> str | None:
    """The domain a semantic model's DATAHUB extension names (`domain: finance` or `domain: domain:finance`)."""
    value = str(extension(doc, "model")[0].get("domain") or "").strip()
    return value.removeprefix("domain:") or None


def domain_of(declared: str | None, folder: str | None) -> str | None:
    """A model's metrics' domain, which names them globally (`<domain>.<name>`): the one the model declares, else
    the domain folder it sits in, else none (a company-wide metric in the conformed layer). SPEC §4.5."""
    return declared or folder


def extension(obj: dict[str, Any], level: str) -> tuple[dict[str, Any], str | None]:
    """The DATAHUB extension on an Ossie object: (data, problem). Missing is ({}, None)."""
    for ext in [
        *(obj.get(EXTENSIONS) or []),
        *(obj.get(LEGACY_EXTENSIONS) or []),
    ]:
        if (
            not isinstance(ext, dict)
            or str(ext.get("vendor_name", "")).upper() != VENDOR
        ):
            continue
        raw = ext.get("data")
        if isinstance(raw, dict):
            data = raw
        else:
            # 0.2.0.dev0: a string, which ctx reads as YAML.
            try:
                data = yaml.safe_load(str(raw or "")) or {}
            except yaml.YAMLError as e:
                return {}, f"DATAHUB extension data is not YAML: {e}"
        if not isinstance(data, dict):
            return {}, "DATAHUB extension data must be a mapping"
        allowed = EXTENSION_KEYS[level]
        for key, value in data.items():
            if key not in allowed:
                return (
                    {},
                    f"DATAHUB extension on a {level}: unknown key {key!r} (allowed: {', '.join(allowed)})",
                )
            kinds = allowed[key]
            if not isinstance(value, kinds):
                names = " or ".join(
                    {"dict": "mapping"}.get(k.__name__, k.__name__)
                    for k in (kinds if isinstance(kinds, tuple) else (kinds,))
                )
                return {}, f"DATAHUB extension on a {level}: {key} must be a {names}"
        if "verified" in data and (why := _verified_problem(data["verified"])):
            # Only the stamp is unusable: the metric keeps its owners, terms and name (check reports OSS004).
            rest = {k: v for k, v in data.items() if k != "verified"}
            return rest, f"DATAHUB extension on a {level}: {why}"
        return data, None
    return {}, None


def _verified_problem(value: Any) -> str | None:
    """Why a `verified` value is not OKF's shape: a {by, at} mapping, or a list of them."""
    for ev in value if isinstance(value, list) else [value]:
        if not isinstance(ev, dict) or not ev.get("by") or not ev.get("at"):
            return "verified must be {by, at} or a list of them (by: human:<DataHub user id>)"
    return None


def metrics_of(doc: Any) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """A model's metrics with the dataset each is scoped to: the model's own (`metrics:`, None), then each
    dataset's (`datasets[].metrics`, which read that dataset's fields and its source's columns as `source.<c>`)."""
    if not isinstance(doc, dict):
        return []
    out: list[tuple[dict[str, Any], dict[str, Any] | None]] = [
        (m, None) for m in doc.get("metrics") or [] if isinstance(m, dict)
    ]
    for d in doc.get("datasets") or []:
        if isinstance(d, dict):
            out += [(m, d) for m in d.get("metrics") or [] if isinstance(m, dict)]
    return out


def model_metric(
    text: str | None, path: str, name: str
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """The metric `name` in a semantic model file's text, with the datasets it can read (the model's, or the one
    it is scoped to); None when there is no such metric or the file does not parse."""
    if not text:
        return None
    try:
        doc = json.loads(text) if path.endswith(".json") else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError):
        return None
    if not isinstance(doc, dict):
        return None
    datasets = [d for d in doc.get("datasets") or [] if isinstance(d, dict)]
    for m, scope in metrics_of(doc):
        if str(m.get("name")) == name:
            return m, [scope] if scope else datasets
    return None


def metric_view(
    found: tuple[dict[str, Any], list[dict[str, Any]]] | None,
) -> tuple[str, str]:
    """What a person reviews when they verify a metric, as (title, text): its display name, and its definition:
    everything Ossie says about it, and the datasets it reads (each one's source, and which DataHub dataset it is),
    since pointing a metric at another table changes what it computes. The DATAHUB extension's owners, terms,
    upstream datasets and stamps are not the definition, as a page's frontmatter is not its text, so a stamp added
    later still covers it."""
    if found is None:
        return "", ""
    metric, datasets = found
    ext = extension(metric, "metric")[0]
    rest: dict[str, Any] = {
        k: v for k, v in metric.items() if k not in (EXTENSIONS, LEGACY_EXTENSIONS)
    }
    rest["datasets read"] = [
        {
            "name": d.get("name"),
            "source": d.get("source"),
            **{
                k: v
                for k, v in extension(d, "dataset")[0].items()
                if k in ("urn", "platform", "env")
            },
        }
        for d in used_datasets(metric, datasets)
    ]
    return str(ext.get("display_name") or ""), json.dumps(
        rest, sort_keys=True, default=str
    )


def expressions(expr: dict[str, Any]) -> list[tuple[str, str]]:
    """(DataHub dialect, expression) for each of an Ossie expression's forms."""
    out = []
    if expr.get("sql"):
        out.append(("ANSI_SQL", str(expr["sql"])))
    for d in expr.get("dialects") or []:
        name = str(d.get("dialect") or "").upper()
        dialect = (
            "ANSI_SQL"
            if name == "OSSIE_SQL_2026"
            else name
            if name in DATAHUB_DIALECTS
            else "OTHER"
        )
        if (dialect, str(d.get("expression"))) not in out:
            out.append((dialect, str(d.get("expression"))))
    return out


def unwritten(metric: dict[str, Any]) -> bool:
    """The metric's expression is still the placeholder `ctx new` wrote."""
    expr = metric.get("expression")
    return isinstance(expr, dict) and any(
        EXPRESSION_PLACEHOLDER in e for _, e in expressions(expr)
    )


def ai_context(value: Any) -> dict[str, Any] | None:
    """Ossie's ai_context (a string or {instructions, synonyms, examples}) as those three fields."""
    if isinstance(value, str):
        return {"instructions": value}
    if isinstance(value, dict):
        out = {
            k: value[k]
            for k in ("instructions", "synonyms", "examples")
            if value.get(k)
        }
        return out or None
    return None


@dataclass(frozen=True)
class Model:
    path: str
    # Its metrics' domain (`domain_of`): declared, else its folder's.
    domain: str | None
    doc: dict[str, Any]
    text: str


def models(
    files: list[str], read: Any, layout: Layout | None = None
) -> Iterator[Model]:
    """The semantic models in the repo that parse (OSS001 reports the rest). `layout` places
    each domain's `semantic/` folder; without it, `domains/<d>/semantic/`."""
    for path in files:
        if layout is not None:
            inside, folder = layout.under(path, "semantic")
            if not inside or not SEMANTIC_FILE.search(path):
                continue
        else:
            m = SEMANTIC.match(path)
            if not m:
                continue
            folder = m.group(2)
        text = read(path) or ""
        try:
            doc = json.loads(text) if path.endswith(".json") else yaml.safe_load(text)
        except (json.JSONDecodeError, yaml.YAMLError):
            continue
        if isinstance(doc, dict):
            yield Model(path, domain_of(declared_domain(doc), folder), doc, text)


# A reference `<dataset>.<name>` in an expression (not after `:`, a semi-structured path); strings, quoted
# identifiers (`"a.b"` is one name) and comments are dropped first.
_REFERENCE = re.compile(r"(?<![\w.:])([A-Za-z_]\w*)\.([A-Za-z_]\w*)\b")
_STRING = re.compile(
    r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|--[^\n]*|/\*.*?\*/", re.S
)


def undeclared_fields(doc: Any) -> list[tuple[str, int, str]]:
    """(metric, dataset index, name) for each `<dataset>.<name>` a model's own metric names that the dataset does
    not declare as a field (or as its metric, which `AGG(<dataset>.<metric>)` reads). Ossie resolves those names
    as the dataset's fields, case-insensitively, not as its table's columns; a dataset that declares none exposes
    nothing to the model's metrics."""
    if not isinstance(doc, dict):
        return []
    datasets = doc.get("datasets") or []
    exposed: dict[str, tuple[int, set[str]]] = {}
    for i, d in enumerate(datasets):
        if isinstance(d, dict) and d.get("name"):
            names = {
                str(x.get("name")).lower()
                for x in [*(d.get("fields") or []), *(d.get("metrics") or [])]
                if isinstance(x, dict) and x.get("name")
            }
            exposed.setdefault(str(d["name"]).lower(), (i, names))
    out: list[tuple[str, int, str]] = []
    for m, scope in metrics_of(doc):
        if scope is not None or not m.get("name") or unwritten(m):
            continue
        seen: set[tuple[int, str]] = set()
        for _, text in expressions(m.get("expression") or {}):
            for ds, name in _REFERENCE.findall(_STRING.sub(" ", text)):
                hit = exposed.get(ds.lower())
                if (
                    hit
                    and name.lower() not in hit[1]
                    and (hit[0], name.lower()) not in seen
                ):
                    seen.add((hit[0], name.lower()))
                    out.append((str(m["name"]), hit[0], name))
    return out


def used_datasets(
    metric: dict[str, Any], datasets: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The model's datasets a metric's expressions name (`<dataset>.`); all of them when it names none."""
    text = " ".join(e for _, e in expressions(metric.get("expression") or {}))
    named = [
        d for d in datasets if re.search(rf"\b{re.escape(str(d.get('name')))}\.", text)
    ]
    return named or datasets
