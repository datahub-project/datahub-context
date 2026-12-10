# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx new`: a page or eval at the right path, with frontmatter that passes `ctx check`.

The body holds the sections the kind expects, with HTML comments saying what goes in each; comments do not
render, so an unfinished page never shows placeholder text to a reader.

A metric is Apache Ossie (SPEC §4.5): `ctx new metric` adds one to the domain's semantic model (writing the model
when the domain has none) or, with `--inline`, writes the guide that defines it; `ctx new semantic-model` writes
another model. Their placeholders (`ossie.EXPRESSION_PLACEHOLDER`, `ossie.SOURCE_PLACEHOLDER`) are NEW001 until
filled, and deploy does not publish a metric whose expression is still one.
"""

import datetime as dt
import json
import re

import yaml

from datahub_context import eval_version as ev
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.builtin.standards.ossie import text as ossie_text

KINDS = (
    "guide",
    "table",
    "eval",
    "decision",
    "runbook",
    "routing",
    "policy",
    "metric",
    "semantic-model",
    "skill",
)
# An Ossie name is an identifier, and the last part of the metric's id (metric:<domain>.<name>).
OSSIE_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


class Conflict(Exception):
    """What `ctx new` would write is already there: exit 1, like an existing file."""


ANSWER_PLACEHOLDER = "TODO(answer)"
EVAL_TIER_NOTE = """\
# tier: candidate reports its result on pull requests but never blocks a merge.
# To make it block, set tier: locked{owner}.
"""
# Owners come from CODEOWNERS (ctx explain owners): a placeholder keeps the folder's, so it is left as written.
NAME_AN_OWNER = (
    "; it blocks once it has an owner: its folder's CODEOWNERS team (leave TODO(owner) as it is), or its own in "
    "owners"
)
EVAL_REFERENCE = {
    "query": """\
# The SQL that answers the question. The grader compares the agent's query to it; it is not run.
reference_query: |
  -- Replace this line with the SQL.
""",
    "answer": f"""\
# The answer a correct response gives, in words. The grader compares the agent's answer to it.
reference_answer: {ANSWER_PLACEHOLDER}
# The date reference_answer was true. Answers about your data change; this says when this one held.
snapshot_date: {{today}}
""",
}


SKILL_DESCRIPTION = (
    "TODO(description): what this skill does, and when an agent should use it."
)
SKILL_BODY = """# {title}

<!-- What this skill produces (a report, a query run, a file, a pull request) and when an agent uses it. -->

## Steps

<!-- Numbered steps the agent takes, naming the tools it calls. -->

## Facts it uses

<!-- The guides, metrics and tables that hold the facts this procedure needs (guide:<slug>, metric:<d>.<slug>,
table:<db.schema.table>), and where the agent reads them. Name them; never copy a definition or its SQL here:
each fact has one home. -->
"""


def skill(
    name: str,
    domain: str | None,
    title: str | None = None,
    domain_path: str | None = None,
) -> tuple[str, str]:
    """A team skill (SPEC §11): `skills/<name>/SKILL.md` at the context root, or in the domain's folder. The
    frontmatter is the Agent Skills specification's (SKL001) and nothing else: ctx adds no keys."""
    slug = slug_of(name)
    if not slug:
        raise ValueError("the name needs letters or digits")
    if len(slug) > 64:
        raise ValueError(
            f"a skill's name is at most 64 characters; {slug} has {len(slug)}"
        )
    folder = (domain_path or "domains/" + domain.replace(".", "/")) if domain else ""
    rel = f"{folder}/skills/{slug}/SKILL.md" if folder else f"skills/{slug}/SKILL.md"
    fm = {"name": slug, "description": SKILL_DESCRIPTION}
    return rel, _md(fm, SKILL_BODY.format(title=title or _title(slug)))


def slug_of(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _title(slug: str) -> str:
    return slug.replace("-", " ").replace("_", " ").strip().capitalize()


def _md(fm: dict, body: str) -> str:
    return (
        "---\n"
        + yaml.safe_dump(fm, sort_keys=False, allow_unicode=True, width=110)
        + "---\n\n"
        + body
    )


GUIDE_BODY = """# {title}

<!-- One question this guide answers, and when an agent should use it. -->

## Rules

<!-- What to do, one command per line: which table, which filter, which join. -->

## Cautions

<!-- A command, then the wrong result it prevents. -->
"""

TABLE_BODY = """# {title}

<!-- What one row is, what the table is for, and what it is not for. -->

## Gotchas

<!-- Filters an agent must apply, columns that mislead, known gaps. -->
"""

DECISION_BODY = """# {title}

## Context

<!-- What forced a decision. -->

## Decision

<!-- What we decided, in one or two sentences. -->

## Consequences

<!-- What this binds pages and agents to. -->
"""

RUNBOOK_BODY = """# {title}

## How it works

<!-- The system or process, briefly. -->

## Steps

<!-- Numbered steps to diagnose or operate it. -->
"""

POLICY_BODY = """# {title}

<!-- What the policy governs and why it exists. -->

## Rules

<!-- One per line: "must" or "must not", then the reason where it is not obvious. -->
"""

ROUTING_BODY = """# {title}

<!-- Where an agent should look first for this kind of question, and when to escalate. -->
"""


def ossie_name(name: str, what: str = "a metric") -> str:
    if not OSSIE_NAME.match(name):
        raise ValueError(
            f"{what} name is lowercase letters, digits, _ or -, starting with a letter (got {name!r})"
        )
    return name


def semantic_folder(domain: str | None, domain_path: str | None = None) -> str:
    """Where a domain's semantic models live (`semantic/` for the conformed layer)."""
    if not domain:
        return "semantic"
    return (domain_path or "domains/" + domain.replace(".", "/")) + "/semantic"


def _tables(covers: list[str]) -> list[str]:
    out = []
    for c in covers:
        if not c.startswith("table:") or c.count(".") != 2:
            raise ValueError(
                f"--covers {c}: a semantic model's datasets are tables (table:database.schema.table)"
            )
        out.append(c.removeprefix("table:"))
    return out


# How a metric's expression names what it reads (Ossie name resolution): one scoped to a dataset reads that
# dataset's table, a model's reads the fields its datasets declare.
DATASET_MEASURE = (
    "  # The measure: an aggregate over this dataset's rows, its table's columns named source.<column>, such as\n"
    "  # COUNT(DISTINCT source.account_id). A worked query belongs in ai_context.examples.\n"
)
MODEL_MEASURE = (
    "  # The measure: an aggregate over the model's datasets, naming fields a dataset declares under its fields:\n"
    "  # as <dataset>.<field>, such as COUNT(DISTINCT accounts.account_id). A worked query belongs in\n"
    "  # ai_context.examples.\n"
)


def metric_item(
    name: str,
    title: str,
    version: str = ossie.OSSIE_VERSION,
    scoped: bool = False,
) -> str:
    """One Ossie Metric, as a YAML sequence item at column 0: the placeholder expression, and the DATAHUB extension
    with its display name and a placeholder owner, in `version`'s shape (0.2.0.dev0: `custom_extensions` with
    string data). `scoped`: it is one dataset's metric, reading that dataset's table."""
    data = yaml.safe_dump(
        {"display_name": title, "owners": ["TODO(owner)"]},
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=None,
        width=1000,
    )
    return (
        f"- name: {name}\n"
        + (DATASET_MEASURE if scoped else MODEL_MEASURE)
        + "  expression:\n"
        f"    sql: {ossie.EXPRESSION_PLACEHOLDER}\n"
        f"  {ossie.extension_key(version)}:\n"
        "    # What DataHub needs and Ossie does not model: display_name, owners, glossary_terms, upstream_datasets.\n"
        "    - vendor_name: DATAHUB\n"
        + ("      data: |\n" if version == ossie.LEGACY_VERSION else "      data:\n")
        + "".join(f"        {ln}\n" for ln in data.splitlines())
    )


def semantic_model(
    model: str,
    metric: str,
    title: str,
    covers: list[str],
    domain: str | None = None,
    domain_path: str | None = None,
    version: str = ossie.OSSIE_VERSION,
) -> tuple[str, str]:
    """(path, text) of a new Ossie semantic model in `version`: a dataset per table in `covers` (one placeholder
    without), and one metric. With one table the metric is that dataset's, reading its columns; with several it is
    the model's, reading the fields the datasets declare."""
    ossie_name(model, "a semantic model")
    ossie_name(metric)
    tables = _tables(covers)
    datasets = (
        "".join(
            f"  - name: {n}\n    source: {t}\n"
            for n, t in zip(dataset_names(tables), tables, strict=True)
        )
        if tables
        else f"  - name: main\n    source: {ossie.SOURCE_PLACEHOLDER}\n"
    )
    # Reading a table's columns as source.<column> is 0.3.0.dev0's: a 0.2.0.dev0 model keeps its metric on the model.
    scoped = len(tables) <= 1 and version != ossie.LEGACY_VERSION
    item = metric_item(metric, title, version, scoped=scoped)
    if scoped:
        datasets += (
            "    # Its metrics: each reads this table alone. One that combines datasets goes under the model's\n"
            "    # metrics:, reading fields the datasets declare.\n"
            "    metrics:\n" + "".join(f"      {ln}\n" for ln in item.splitlines())
        )
    text = (
        f"# An Apache Ossie {version} semantic model. ctx check validates it; ctx deploy publishes it\n"
        "# as a DataHub Semantic Model and each metric as a DataHub Metric.\n"
        f'version: "{version}"\n'
        f"name: {model}\n"
        "datasets:\n"
        "  # One per table the metrics read: source is the table's database.schema.table, linked to its DataHub\n"
        "  # dataset through sync.table_dataset_urn in ctx.yaml.\n"
        + datasets
        + (
            ""
            if scoped
            else "metrics:\n" + "".join(f"  {ln}\n" for ln in item.splitlines())
        )
    )
    return f"{semantic_folder(domain, domain_path)}/{model}.yaml", text


def dataset_names(tables: list[str]) -> list[str]:
    """A dataset name per database.schema.table: the table's name, with its schema (then its database) in front
    where two tables share it, since a model's dataset names are unique."""
    out = [t.rsplit(".", 1)[-1] for t in tables]
    for parts in (2, 3):
        clash = {n for n in out if out.count(n) > 1}
        out = [
            re.sub(r"\W+", "_", "_".join(t.split(".")[-parts:])) if n in clash else n
            for n, t in zip(out, tables, strict=True)
        ]
    return out


class Unappendable(Exception):
    """The model's `metrics:` is written in a way ctx new cannot add to without rewriting the file."""


def add_metric(text: str, path: str, name: str, title: str) -> str:
    """The model text with a new metric at the end of `metrics:`, its other lines and comments untouched, written
    in the model's own Ossie version."""
    try:
        doc = json.loads(text) if path.endswith(".json") else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        raise Unappendable(path) from e
    # A model of one dataset takes the metric on that dataset, reading its table, unless its metrics are already
    # the model's: then it joins them.
    datasets = doc.get("datasets") if isinstance(doc, dict) else None
    version = ossie.version_of(doc, ossie.OSSIE_VERSION)
    scoped = (
        version != ossie.LEGACY_VERSION
        and isinstance(datasets, list)
        and not doc.get("metrics")
        and len(datasets) == 1
        and isinstance(datasets[0], dict)
        and isinstance(datasets[0].get("metrics") or [], list)
    )
    item = metric_item(name, title, version, scoped)
    expected = yaml.safe_load(item)[0]
    # Keep the file's line endings: work in \n, write back in what it used.
    eol = "\r\n" if "\r\n" in text else "\n"
    text = text.replace("\r\n", "\n")
    if path.endswith(".json"):
        if not isinstance(doc, dict) or not isinstance(doc.get("metrics") or [], list):
            raise Unappendable(path)
        owner = doc["datasets"][0] if scoped else doc
        owner["metrics"] = (owner.get("metrics") or []) + [expected]
        return (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").replace("\n", eol)
    if scoped:
        try:
            docs = list(yaml.safe_load_all(text))
            out = ossie_text.append_under_dataset(
                text.rstrip("\n") + "\n", 0, "metrics", [item]
            )
            after = yaml.safe_load(out) or {}
        except (yaml.YAMLError, ossie_text.NotInPlace) as e:
            raise Unappendable(path) from e
        want = dict(docs[0]) if len(docs) == 1 and isinstance(docs[0], dict) else None
        if want is None:
            raise Unappendable(path)
        d0 = dict(want["datasets"][0])
        d0["metrics"] = (d0.get("metrics") or []) + [expected]
        want["datasets"] = [d0]
        if after != want:
            raise Unappendable(path)
        return out.replace("\n", eol)
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError as e:
        raise Unappendable(path) from e
    if len(docs) != 1 or not isinstance(docs[0], dict):
        raise Unappendable(path)
    before = docs[0]
    if not isinstance(before.get("metrics") or [], list):
        raise Unappendable(path)
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    at = next((i for i, ln in enumerate(lines) if re.match(r"metrics\s*:", ln)), None)
    if at is None:
        lines += ["metrics:\n"] + [f"  {ln}\n" for ln in item.splitlines()]
    else:
        rest = lines[at].split(":", 1)[1].split("#", 1)[0].strip()
        if rest == "[]":
            lines[at] = "metrics:\n"
        elif rest:
            raise Unappendable(path)
        end, indent = at + 1, None
        for j in range(at + 1, len(lines)):
            ln = lines[j]
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            if not ln.startswith((" ", "- ")):
                break
            if indent is None:
                m = re.match(r"( *)- ", ln)
                indent = m.group(1) if m else "  "
            end = j + 1
        pad = "  " if indent is None else indent
        lines[end:end] = [f"{pad}{ln}\n" for ln in item.splitlines()]
    out = "".join(lines)
    after = yaml.safe_load(out) or {}
    if after.get("metrics") != (before.get("metrics") or []) + [expected] or {
        k: v for k, v in after.items() if k != "metrics"
    } != {k: v for k, v in before.items() if k != "metrics"}:
        raise Unappendable(path)
    return out.replace("\n", eol)


METRIC_BODY = """# {title}

<!-- What the metric measures, in a sentence or two. DataHub shows it as the metric's description. -->

## Rules

<!-- How to compute it right: which events or rows count, which filters always apply. -->

## Cautions

<!-- A command, then the wrong number it prevents. -->
"""


def metric_page(
    name: str,
    domain: str | None,
    covers: list[str],
    title: str | None = None,
    domain_path: str | None = None,
) -> tuple[str, str]:
    """(path, text) of a guide that defines the metric inline: `defines: [metric:...]` and one Ossie Metric under
    `metric:`. Its owners, glossary terms and covered tables are the metric's in DataHub."""
    ossie_name(name)
    slug = slug_of(name)
    title = title or _title(slug)
    folder = (
        (domain_path or "domains/" + domain.replace(".", "/")) if domain else "shared"
    )
    fm = {
        "id": f"guide:{slug}",
        "type": "Guide",
        "title": title,
        "description": f"What {title.lower()} measures, and how to compute it.",
        **({"domain": f"domain:{domain}"} if domain else {}),
        **({"covers": covers} if covers else {}),
        "defines": [ossie.metric_id(domain, name)],
        "metric": {"name": name, "expression": {"sql": ossie.EXPRESSION_PLACEHOLDER}},
    }
    return f"{folder}/guides/{slug}.md", _md(fm, METRIC_BODY.format(title=title))


def build(
    kind: str,
    name: str,
    domain: str | None,
    covers: list[str],
    title: str | None = None,
    question: str | None = None,
    owner: str | None = None,
    grain: str | None = None,
    domain_path: str | None = None,
    grading: str = "query",
) -> tuple[str, str]:
    """(path relative to the context root, text). `name` is a slug, or for a table its database.schema.table.
    `domain_path` is the domain's folder (ctx.yaml `domains.<d>.path`), default `domains/<d>`."""
    if kind == "skill":
        if covers:
            raise ValueError(
                "a skill takes no --covers: an eval names the skill it tests (--covers skill:<name>)"
            )
        return skill(name, domain, title, domain_path)
    folder = (
        (domain_path or "domains/" + domain.replace(".", "/")) if domain else "shared"
    )
    fm: dict[str, object]
    dom = {"domain": f"domain:{domain}"} if domain else {}
    cov = {"covers": covers} if covers else {}
    if kind == "table":
        fqn = name.removeprefix("table:")
        if fqn.count(".") != 2:
            raise ValueError("a table is named database.schema.table")
        if not domain:
            raise ValueError("a table page belongs to a domain: pass --domain")
        fm = {
            "id": f"table:{fqn}",
            "type": "Table",
            "title": fqn.rsplit(".", 1)[-1],
            **dom,
            "grain": grain or "TODO: one row per ...",
            "hygiene_filter": [],
            "required_filters": [],
            "join_keys": [],
        }
        return f"{folder}/tables/{fqn}.md", _md(
            fm, TABLE_BODY.format(title=fm["title"])
        )
    slug = slug_of(name)
    if not slug:
        raise ValueError("the name needs letters or digits")
    title = title or _title(slug)
    if kind == "guide":
        fm = {
            "id": f"guide:{slug}",
            "type": "Guide",
            "title": title,
            "description": f"How to answer questions about {title.lower()}.",
            **dom,
            **cov,
        }
        return f"{folder}/guides/{slug}.md", _md(fm, GUIDE_BODY.format(title=title))
    if kind == "decision":
        fm = {
            "id": f"decision:{slug}",
            "type": "Decision",
            "title": title,
            "decision_status": "proposed",
            **dom,
            **cov,
        }
        return f"{folder}/decisions/{slug}.md", _md(
            fm, DECISION_BODY.format(title=title)
        )
    if kind == "runbook":
        return f"runbooks/{slug}.md", _md(
            {
                "id": f"runbook:{slug}",
                "type": "Runbook",
                "title": title,
            },
            RUNBOOK_BODY.format(title=title),
        )
    if kind == "policy":
        if not covers:
            raise ValueError(
                "a policy names what it applies to: pass --covers with table:, metric:, domain: ids or URNs"
            )
        fm = {
            "id": f"policy:{slug}",
            "type": "Policy",
            "title": title,
            "description": f"What {title.lower()} requires.",
            "owners": [owner or "TODO(owner)"],
            "applies_to": covers,
            "policy_status": "proposed",
            **dom,
        }
        return f"{folder}/policies/{slug}.md", _md(fm, POLICY_BODY.format(title=title))
    if kind == "routing":
        fm = {
            "id": f"routing:{slug}",
            "type": "Routing",
            "title": title,
            "description": f"Where to look for {title.lower()}.",
        }
        return f"shared/routing/{slug}.md", _md(fm, ROUTING_BODY.format(title=title))
    if kind == "eval":
        if not question:
            raise ValueError(
                "an eval needs --question, the question as a person would ask it"
            )
        if grading not in EVAL_REFERENCE:
            raise ValueError(f"--grading is {' or '.join(EVAL_REFERENCE)}")
        sid = slug

        def dump(d: dict) -> str:
            return yaml.safe_dump(d, sort_keys=False, allow_unicode=True, width=110)

        return f"{folder}/evals/{sid}.yaml", (
            ev.HEADER
            + dump({"id": f"eval:{sid}"})
            + EVAL_TIER_NOTE.format(owner="" if owner else NAME_AN_OWNER)
            + dump(
                {
                    "tier": "candidate",
                    "owners": [owner or "TODO(owner)"],
                    "question": question,
                    **cov,
                    "grading": grading,
                }
            )
            + EVAL_REFERENCE[grading].format(today=dt.date.today().isoformat())
        )
    raise ValueError(f"no kind {kind}; one of {', '.join(KINDS)}")
