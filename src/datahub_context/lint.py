# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx test`: static checks over a context repo. Schema and reference errors, typed relationships and stage,
eval anchoring, `stale_after`, writing warnings for guidance pages, and the mixed context+eval change rule."""

import datetime as dt
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import resources
from typing import Any

from jsonschema import Draft202012Validator

from datahub_context import (
    contract_envs,
    deploy_evals,
    deploy_mode,
    drift_diff,
    eval_version,
    lifecycle,
    overlap,
    ruleset,
    standard,
    write_back,
)
from datahub_context.identity import unparseable_urn
from datahub_context.new import ANSWER_PLACEHOLDER
from datahub_context.pages import STANDARD_DIRS, Layout, Page, id_key, id_keys

SCHEMA_FOR = {
    "table": "table-page",
    "guide": "guide",
    "routing": "routing",
    "runbook": "runbook",
    "decision": "decision",
    "policy": "policy",
}
# Phrases that state an observation or a point in time; guidance should hold a year from now.
TIME_BOUND = re.compile(
    r"\b(\d+ of \d+|as of (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|20\d\d)\w*|"
    r"currently|this (?:week|month|quarter)|last (?:week|month)|recently)\b",
    re.IGNORECASE,
)
DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")
# Gradings that compare the answer's value; without an anchor the expected answer drifts with the data.
VALUE_GRADED = {"number", "both", "answer", "judge_only"}


def drifts_with_data(e: dict) -> bool:
    """An eval graded on a value (number, both, answer, judge_only) with no snapshot_date or stable_source: its
    answer can drift with the data. A query eval is graded on the query, so it cannot (EVL002); nor can a METADATA
    eval, whose answer is about the catalog, not the data."""
    if str(e.get("eval_type") or "").strip().upper() == "METADATA":
        return False
    return e.get("grading") in VALUE_GRADED and not (
        e.get("snapshot_date") or e.get("stable_source")
    )


# The standard folders, for callers that cannot read the files (`Repo.change_kind` reads them).
EVAL_PATH = re.compile(r"^(domains/[^/]+|shared)/evals/")
CONTEXT_PATH = re.compile(r"^(domains|shared|semantic|runbooks)/")
# References to these kinds must be pages in the repo. Tables, metrics and other concepts live in DataHub or the
# semantic layer; a page for them is optional.
REPO_KINDS = ("guide", "runbook", "routing", "decision", "policy", "eval")
REFS = ("related", "depends_on", "decided_in", "superseded_by")
# metric:<domain>.<slug> belongs to a domain (everything before the last dot, so nested domains work);
# metric:<slug> is conformed. Likewise segment: and entity:.
CONCEPT = re.compile(r"^(metric|segment|entity):(?:(.+)\.)?([^.]+)$")


@dataclass
class Finding:
    path: str
    level: str  # error | warning
    message: str
    rule: str = ""  # an id in rules.RULES
    line: int | None = None


def _quoted(body: str, offset: int) -> bool:
    """Inside a quotation, a code span or a blockquote: an example question, not the page's own wording."""
    line_start = body.rfind("\n", 0, offset) + 1
    before = body[line_start:offset]
    return (
        body[line_start:].lstrip().startswith(">")
        or before.count('"') % 2 == 1
        or before.count("`") % 2 == 1
        or before.count("\u201c") > before.count("\u201d")
    )


def _line(text: str, offset: int) -> int | None:
    return text[:offset].count("\n") + 1 if offset >= 0 else None


def _validator(name: str) -> Draft202012Validator:
    base = resources.files("datahub_context") / "templates" / "schemas"
    return Draft202012Validator(
        json.loads(base.joinpath(f"{name}.schema.json").read_text())
    )


def _refs(p: Page) -> list[tuple[str, str]]:
    out = []
    extra = {"eval": ("covers",), "policy": ("applies_to",)}.get(p.kind, ())
    for key in REFS + extra:
        value = p.fm.get(key)
        for ref in value if isinstance(value, list) else [value] if value else []:
            out.append((key, str(ref)))
    return out


def _ambiguity_findings(pages: Sequence[Page], homes: dict[str, str]) -> list[Finding]:
    """A name defined more than once (in several domains, or in a domain and the conformed layer) is fine,
    provided a page tells agents which definition to use when."""
    by_name: dict[tuple[str, str], set[str]] = {}
    for concept in homes:
        m = CONCEPT.match(concept)
        if m:
            by_name.setdefault((m.group(1), m.group(3)), set()).add(concept)
    told = [set(p.fm.get("disambiguates") or []) for p in pages]
    out = []
    for (kind, name), ids in sorted(by_name.items()):
        if len(ids) > 1 and not any(ids <= t for t in told):
            out.append(
                Finding(
                    homes[min(ids)],
                    "warning",
                    f"{kind} '{name}' has {len(ids)} definitions ({', '.join(sorted(ids))}); add a page "
                    "in shared/ that lists them under disambiguates and says which to use when",
                    rule="DEF003",
                )
            )
    return out


def _urn_findings(pages: Sequence[Page]) -> list[Finding]:
    """A URN in related_assets or applies_to that DataHub cannot read: deploy leaves it out of the page."""
    out = []
    for p in pages:
        for key in ("related_assets", "applies_to"):
            value = p.fm.get(key)
            for ref in value if isinstance(value, list) else [value] if value else []:
                ref = str(ref)
                if ref.startswith("urn:li:") and (why := unparseable_urn(ref)):
                    out.append(
                        Finding(
                            p.path,
                            "warning",
                            f"{key}: {ref} is not a URN DataHub can read ({why}); ctx deploy leaves it out",
                            rule="REF004",
                        )
                    )
    return out


def _overlap_findings(pages: Sequence[Page]) -> list[Finding]:
    """Two pages of one kind that cover the same tables: possibly one piece of guidance written twice (OVL001)."""
    return [
        Finding(
            o.path,
            "warning",
            f"covers {o.describe()}, as {o.other} does: possibly the same {o.kind} twice; read the two side by "
            "side and merge them, or name each other under related if both are meant",
            rule="OVL001",
        )
        for o in overlap.overlaps(pages)
    ]


def _relation_findings(pages: Sequence[Page]) -> list[Finding]:
    """Typed relationships, `defines` (one home per concept) and `stage`."""
    by_id = {p.id: p for p in pages if p.id}
    out = []
    for p in pages:
        refs = _refs(p)
        for key, ref in sorted({x for x in refs if refs.count(x) > 1}):
            out.append(
                Finding(
                    p.path, "warning", f"{key}: {ref} is listed twice", rule="REF003"
                )
            )
        for key, ref in refs:
            target = by_id.get(ref)
            if target is None and ref.split(":", 1)[0] in REPO_KINDS:
                out.append(
                    Finding(
                        p.path,
                        "error",
                        f"{key}: {ref} is not a page in this repo"
                        + (
                            "; an eval covers the tables a guide is about (table:...), so it can merge before the guide"
                            if p.kind == "eval" and key == "covers"
                            else ""
                        ),
                        rule="REF001",
                    )
                )
            elif key == "depends_on" and target and target.fm.get("superseded_by"):
                out.append(
                    Finding(
                        p.path,
                        "warning",
                        f"depends_on: {ref} is superseded by {target.fm['superseded_by']}",
                        rule="REF002",
                    )
                )
    homes: dict[str, str] = {}
    for p in pages:
        for concept in p.fm.get("defines") or []:
            m = CONCEPT.match(str(concept))
            if m and m.group(2) != p.domain:
                out.append(
                    Finding(
                        p.path,
                        "error",
                        f"defines: {concept} belongs in domain {m.group(2)}"
                        if m.group(2)
                        else f"defines: {concept} is conformed; define it in shared/ or "
                        f"semantic/, or as {m.group(1)}:{p.domain}.{m.group(3)}",
                        rule="DEF001",
                    )
                )
            if concept in homes:
                out.append(
                    Finding(
                        p.path,
                        "error",
                        f"defines: {concept} is already defined in {homes[concept]}; "
                        "a concept has one home",
                        rule="DEF002",
                    )
                )
            homes.setdefault(concept, p.path)
    out.extend(_ambiguity_findings(pages, homes))
    covered = {
        id_key(c)
        for p in pages
        if p.kind == "eval" and p.fm.get("tier") != "retired"
        for c in p.fm.get("covers") or []
    }
    for p in pages:
        stage = p.fm.get("stage")
        if stage == "harvested" and not p.fm.get("derived_from"):
            out.append(
                Finding(
                    p.path,
                    "error",
                    "stage: harvested needs derived_from, the sources the page follows",
                    rule="STG001",
                )
            )
        if stage == "canonical" and not covered & id_keys(
            [p.id, *(p.fm.get("defines") or [])]
        ):
            out.append(
                Finding(
                    p.path,
                    "error",
                    "stage: canonical needs an eval that covers this page or a concept it "
                    "defines; without one nothing catches a regression",
                    rule="STG002",
                )
            )
    return out


def _date(value: object) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    try:
        return dt.date.fromisoformat(str(value))
    except ValueError:
        return None


def _stale_on(fm: dict) -> dt.datetime | None:
    """When the page goes stale: `stale_after` is an absolute instant (OKF §5.5). Its shape is checked in
    `standards`; anything else is None here."""
    raw = fm["stale_after"]
    if isinstance(raw, dt.datetime):
        return raw if raw.tzinfo else None
    if "T" not in str(raw):
        return None
    try:
        on = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return on if on.tzinfo else None


COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _unwritten(p: Page) -> Finding | None:
    """A page still holding only its `ctx new` template, or an eval with no reference query."""
    if p.kind == "eval":
        # Earlier 0.1 builds of `ctx new eval` wrote the reference query as reference_answer: read either.
        ref = str(p.fm.get("reference_query") or p.fm.get("reference_answer") or "")
        if p.fm.get("grading") in ("query", "both") and not any(
            ln.strip() and not ln.strip().startswith("--") for ln in ref.splitlines()
        ):
            level = "error" if p.fm.get("tier") == "locked" else "warning"
            # Name the key that holds it, so the finding points at its line in an older eval too.
            key = (
                "reference_answer"
                if "reference_query" not in p.fm and "reference_answer" in p.fm
                else "reference_query"
            )
            return Finding(p.path, level, f"{key} has no query yet", rule="NEW001")
        if p.fm.get("grading") == "answer" and str(
            p.fm.get("reference_answer") or ""
        ).strip().startswith(ANSWER_PLACEHOLDER):
            level = "error" if p.fm.get("tier") == "locked" else "warning"
            return Finding(
                p.path, level, "reference_answer has no answer yet", rule="NEW001"
            )
        return None
    text = COMMENT.sub("", p.body)
    if not any(
        ln.strip() and not ln.lstrip().startswith("#") for ln in text.splitlines()
    ):
        return Finding(
            p.path, "warning", "the page has headings but no content yet", rule="NEW001"
        )
    if str(p.fm.get("grain") or "").startswith("TODO"):
        return Finding(p.path, "warning", "grain: still TODO", rule="NEW001")
    return None


def _blank(value: Any) -> bool:  # noqa: ANN401 - a YAML value
    return value is None or not str(value).strip()


def list_item_problems(e: dict[str, Any]) -> list[str]:
    """EVL004 (§7.6): in a `reference_query`, `reference_answer` or `judge.guidelines` list, each empty item, each
    `{name, rubric}` item with no rubric and each name used twice. A single string is NEW001's (§5.1)."""
    out = []
    for key in ("reference_query", "reference_answer"):
        items = e.get(key)
        if isinstance(items, list):
            out += [
                f"{key} item {n} is empty" for n, v in enumerate(items, 1) if _blank(v)
            ]
    judge = e.get("judge")
    items = judge.get("guidelines") if isinstance(judge, dict) else None
    if isinstance(items, list):
        seen: set[str] = set()
        for n, v in enumerate(items, 1):
            if isinstance(v, dict):
                if _blank(v.get("rubric")):
                    out.append(f"judge.guidelines item {n} has no rubric")
                name = v.get("name")
                if name is not None and str(name) in seen:
                    out.append(
                        f"judge.guidelines item {n}: the name {name} is used twice"
                    )
                if name is not None:
                    seen.add(str(name))
            elif _blank(v):
                out.append(f"judge.guidelines item {n} is empty")
    return out


def _eval_findings(p: Page) -> list[Finding]:
    grading, tier = p.fm.get("grading"), p.fm.get("tier")
    out = [
        Finding(p.path, "error", why, rule="EVL004") for why in list_item_problems(p.fm)
    ]
    if "snapshot_date" in p.fm and not _date(p.fm["snapshot_date"]):
        out.append(
            Finding(
                p.path, "error", "snapshot_date: not a date (YYYY-MM-DD)", rule="EVL001"
            )
        )
    if tier != "retired" and drifts_with_data(p.fm):
        out.append(
            Finding(
                p.path,
                # Locked evals gate PRs, so an unanchored one fails the build.
                "error" if tier == "locked" else "warning",
                f"grading: {grading} with no snapshot_date or stable_source",
                rule="EVL002",
            )
        )
    return out


def eval_file_findings(p: Page) -> list[Finding]:
    """SPEC §5.2: the eval checked against the schema of its version (EVL005, SCH001), and its version itself
    (EVL006: one ctx cannot fully read; EVL007: no header, or one not written as ctx writes it)."""
    r = eval_version.reading(p.fm)
    found = eval_version.problems(p.fm, r)
    out = []
    for x in found:
        if x.legacy is not None:
            # A file with no header: what `eval.schema.json` reported before, as it reported it.
            where = x.where
            message = f"{where + ': ' if where else ''}{_schema_message(p, x.legacy)}"
        else:
            message = x.message
        # With the header an unknown key is an error; a file without keeps today's leniency.
        level = {"EVL005": "error" if r.header else "warning", "EVL007": "warning"}.get(
            x.rule, "error"
        )
        out.append(Finding(p.path, level, message, rule=x.rule))
    if r.status in (eval_version.NEWER, eval_version.NOT_READ):
        level = "warning" if r.status == eval_version.NEWER else "error"
        why = r.why + (
            ""
            if r.read
            else "; until then ctx test does not run it and ctx deploy leaves its DataHub eval as it is"
        )
        out.append(Finding(p.path, level, why, rule="EVL006"))
    issues = eval_version.header_issues(p.fm)
    if issues:
        blocked = not r.header and found
        fix = (
            f"fix {eval_version.blocking(found)} first, then ctx check --fix adds it"
            if blocked
            else "ctx check --fix"
        )
        out.append(
            Finding(p.path, "warning", f"{'; '.join(issues)} ({fix})", rule="EVL007")
        )
    return out


def other_kind_findings(other: Sequence[tuple[str, str, str]]) -> list[Finding]:
    """EVL006 for each YAML file with an `eval:` id whose `kind` is not Eval (`Repo.other_kinds`)."""
    return [
        Finding(
            path,
            "warning",
            f"kind: {kind} with the id {eval_id}: not read as an eval, so ctx test does not run it and ctx deploy "
            "neither publishes nor retires it. Write `kind: Eval`, or give it an id that is not `eval:`",
            rule="EVL006",
        )
        for path, eval_id, kind in other
    ]


# A standard folder name cannot be a nested domain's slug: its folder would collide with its parent's.
RESERVED_SLUGS = (
    "guides",
    "tables",
    "decisions",
    "evals",
    "policies",
    # Every standard's folders, opt-in ones included: a repo may name the standard later.
    *(f for m in standard.manifests() for f in m.folders),
    "routing",
)


def _layout_findings(
    pages: Sequence[Page], config: dict | None, where: "Placement | None" = None
) -> list[Finding]:
    """KND001 (id and type agree), DOM001-DOM003 (domains), LAY001 (standard folders)."""
    config = config or {}
    declared = {str(d) for d in config.get("domains") or {}}
    layout = Layout.from_config(config)
    out = []
    for d in sorted(declared):
        parent, _, slug = d.rpartition(".")
        if (parent and parent not in declared) or slug in RESERVED_SLUGS:
            out.append(
                Finding(
                    "ctx.yaml",
                    "error",
                    f"domains: {d} "
                    + (
                        f"is nested under {parent}, which ctx.yaml does not declare"
                        if parent and parent not in declared
                        else f"uses {slug}, a standard folder name"
                    ),
                    rule="DOM003",
                )
            )
    standard = (config.get("layout") or "standard") == "standard"
    links: dict[str, set[str]] | None = None
    for p in pages:
        prefix = p.id.split(":", 1)[0] if ":" in p.id else ""
        if prefix and prefix != p.kind:
            out.append(
                Finding(
                    p.path,
                    "error",
                    f"id {p.id} names a {prefix}, but type says {p.kind}",
                    rule="KND001",
                )
            )
        named = str(p.fm.get("domain") or "").removeprefix("domain:")
        if named and declared and named not in declared:
            out.append(
                Finding(
                    p.path,
                    "error",
                    f"domain: {named} is not declared in ctx.yaml ({', '.join(sorted(declared))})",
                    rule="DOM001",
                )
            )
        if p.folder_domain and named:
            out.append(
                Finding(
                    p.path,
                    "warning",
                    f"in {p.folder_domain}'s folder but declares domain {named}",
                    rule="DOM002",
                )
            )
        dirs = _misplaced(p, layout) if standard else []
        if dirs:
            if links is None:
                links = link_names(pages)
            dest, _ = relocation(p, pages, config, links, where)
            how = (
                f"`ctx check --fix --move {p.path}` moves it to {dest}"
                if dest
                else f"move it to {dirs[0]}/{p.path.rpartition('/')[2]}"
            )
            out.append(
                Finding(
                    p.path,
                    "warning",
                    f"a {p.kind} page belongs in {' or '.join(d + '/' for d in dirs)}; {how}, or set layout: "
                    "custom in ctx.yaml",
                    rule="LAY001",
                )
            )
    return out


# What to write for a required field, so a page retyped by hand says what its new type needs.
_REQUIRED_HINT = {
    "grain": "what one row is, e.g. `grain: one row per order`",
    "domain": "the domain it belongs to, e.g. `domain: sales`; ctx.yaml `domains:` lists them",
    "description": "one line: which question the page answers",
    "owners": 'who maintains it, e.g. `owners: ["@data-team"]`',
    "applies_to": "the ids or URNs it governs, e.g. `applies_to: [table:db.s.orders]`",
    "title": "its display name",
}


_REQUIRED = re.compile(r"^'([^']+)' is a required property$")


def _schema_message(p: Page, e: Any) -> str:
    """The schema error, and for a missing required field, the field to add and what it holds."""
    m = (
        _REQUIRED.match(e.message)
        if e.validator == "required" and not e.absolute_path
        else None
    )
    if not m:
        return e.message
    missing = m.group(1)
    kind = str(p.fm.get("type") or p.kind)
    hint = _REQUIRED_HINT.get(missing)
    article = "an" if kind[:1].lower() in "aeiou" else "a"
    return f"{article} {kind} page needs `{missing}:`; add it to the frontmatter" + (
        f" ({hint})" if hint else ""
    )


def _misplaced(p: Page, layout: Layout) -> list[str]:
    """The standard folders of a page that is in none of them (LAY001); empty when it is in one."""
    dirs = layout.standard_dirs(p.kind, p.domain)
    return dirs if dirs and p.path.rpartition("/")[0] not in dirs else []


_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)")
_REF_LINK = re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)", re.M)


def _relative_links(body: str) -> list[str]:
    """The paths of the Markdown links in `body` (inline and reference-style) that are relative to the file and
    so break when it moves; without their #fragment or ?query."""
    out = []
    for t in _LINK.findall(body) + _REF_LINK.findall(body):
        if t.startswith(("/", "mailto:")) or "://" in t:
            continue
        t = re.split(r"[#?]", t, maxsplit=1)[0]
        if t:
            out.append(t)
    return out


def link_names(pages: Sequence[Page]) -> dict[str, set[str]]:
    """Per page, the file names its relative links point at."""
    return {
        o.path: {t.rsplit("/", 1)[-1] for t in _relative_links(o.body)} for o in pages
    }


@dataclass(frozen=True)
class Placement:
    """What a move needs to know beyond the pages: whether a path exists in the repo (a file or a folder), and
    whether a page's DataHub document can be pinned at its new path (an identity-map entry, or the GitHub repo)."""

    exists: Callable[[str], bool]
    pinnable: Callable[[str], bool]


NOT_PINNABLE = "can't pin its DataHub document: set publish.repo in .ctx/datahub.yaml (or add the GitHub origin remote)"


def relocation(
    p: Page,
    pages: Sequence[Page],
    config: dict | None,
    links: dict[str, set[str]] | None = None,
    where: Placement | None = None,
) -> tuple[str | None, str | None]:
    """Where `ctx check --fix --move` would move a page LAY001 reports: (destination, None), or (None, why it
    cannot), or (None, None) when the page is not misplaced. The destination is one of its type's folders, in its
    domain; a page is never moved out of a subfolder (that would flatten it), over another file, away from
    relative links, or where its DataHub document cannot follow. `where` adds what only the repo knows."""
    config = config or {}
    if (config.get("layout") or "standard") != "standard":
        return None, None
    layout = Layout.from_config(config)
    dirs = _misplaced(p, layout)
    if not dirs:
        return None, None
    _, _, name = p.path.rpartition("/")
    prefix = p.id.split(":", 1)[0] if ":" in p.id else ""
    declared = {str(d) for d in config.get("domains") or {}}
    named = str(p.fm.get("domain") or "").removeprefix("domain:")
    if p.kind == "eval":
        return None, "an eval moves with its reference query: move it by hand"
    if prefix not in ("", p.kind):
        return None, f"its id names a {prefix}: make the id and type agree first"
    if (named and declared and named not in declared) or (p.folder_domain and named):
        return None, "fix its domain first (DOM001/DOM002)"
    standard = sorted(
        {
            d
            for kind in STANDARD_DIRS
            for d in layout.standard_dirs(kind, p.domain)
            + layout.standard_dirs(kind, None)
        },
        key=len,
        reverse=True,
    )
    under = next((d for d in standard if p.path.startswith(d + "/")), None)
    if under and "/" in p.path[len(under) + 1 :]:
        return None, "it is in a subfolder: move it by hand (a move would flatten it)"
    dest = f"{dirs[0]}/{name}"
    if p.domain and not named and not dest.startswith(layout.path_of(p.domain) + "/"):
        return None, f"its domain comes from its folder: add `domain: {p.domain}` first"
    if any(o.path == dest for o in pages) or (where and where.exists(dest)):
        return None, f"{dest} already exists"
    if (
        p.domain
        and not declared
        and where
        and not where.exists(layout.path_of(p.domain))
    ):
        return (
            None,
            f"{layout.path_of(p.domain)}/ does not exist and ctx.yaml declares no domains: declare it first",
        )
    if _relative_links(p.body):
        return (
            None,
            "it links files by relative path: move it and fix its links by hand",
        )
    links = link_names(pages) if links is None else links
    linking = next(
        (path for path, names in links.items() if path != p.path and name in names),
        None,
    )
    if linking:
        return (
            None,
            f"{linking} links it by relative path: move it and fix the link by hand",
        )
    if where and not where.pinnable(p.path):
        return None, NOT_PINNABLE
    return dest, None


def _datahub_target(config: dict | None) -> dict | None:
    for t in ((config or {}).get("publish") or {}).get("targets") or []:
        if isinstance(t, dict) and isinstance(t.get("datahub"), dict):
            return t["datahub"]
    return None


def _datahub_target_shape(config: dict | None) -> list[str]:
    """The datahub target, when its settings are something other than a mapping (a list, a string)."""
    targets = ((config or {}).get("publish") or {}).get("targets") or []
    for t in targets if isinstance(targets, list) else []:
        if isinstance(t, dict) and "datahub" in t:
            settings = t["datahub"]
            if settings is not None and not isinstance(settings, dict):
                return [deploy_mode.NOT_A_MAPPING]
    return []


def lint(
    pages: Sequence[Page],
    today: dt.date | None = None,
    config: dict | None = None,
    placement: Placement | None = None,
) -> list[Finding]:
    """Every page check. `config` is ctx.yaml, for the domain settings; `placement`, what the repo knows that LAY001
    needs to say whether `ctx check --fix --move` can move a page."""
    today = today or dt.date.today()
    validators = {k: _validator(v) for k, v in SCHEMA_FOR.items()}
    common = _validator("page")
    out: list[Finding] = []
    ids: dict[str, str] = {}
    for p in pages:
        if p.kind == "eval":
            out.extend(eval_file_findings(p))
            errors = []
        else:
            errors = list(validators[p.kind].iter_errors(p.fm))
            errors += common.iter_errors(p.fm)
        for e in errors:
            where = "/".join(str(x) for x in e.absolute_path)
            out.append(
                Finding(
                    p.path,
                    "error",
                    f"{where + ': ' if where else ''}{_schema_message(p, e)}",
                    rule="SCH001",
                )
            )
        if p.id:
            if p.id in ids:
                out.append(
                    Finding(
                        p.path,
                        "error",
                        f"id {p.id} is also used by {ids[p.id]}",
                        rule="SCH002",
                    )
                )
            ids[p.id] = p.path
    # An eval in a version ctx does not read (§5.2) is only EVL006: its keys may mean something else there, so the
    # checks across pages report nothing from it. Its id still counts (SCH002), and other pages may name it.
    unread = {
        p.path
        for p in pages
        if p.kind == "eval" and not eval_version.reading(p.fm).read
    }
    across = _relation_findings(pages) + _urn_findings(pages)
    # Comparing every pair costs time on a large repo, so only when the repo runs the rule.
    if ruleset.resolve_or_default(config)[0].runs("OVL001"):
        across += _overlap_findings(pages)
    across += _layout_findings(pages, config, placement)
    out.extend(f for f in across if f.path not in unread)
    out.extend(
        Finding("ctx.yaml", "error", problem, rule="LIF001")
        for problem in lifecycle.problems(config)
    )
    out.extend(
        Finding("ctx.yaml", "warning", note, rule="LIF001")
        for note in lifecycle.notes(config)
    )
    out.extend(
        Finding("ctx.yaml", "error", problem, rule="DPL002")
        for problem in write_back.problems(_datahub_target(config))
        + deploy_evals.problems(_datahub_target(config))
        + deploy_mode.problems(_datahub_target(config))
        + drift_diff.problems(_datahub_target(config))
        + contract_envs.problems(_datahub_target(config))
        + _datahub_target_shape(config)
    )
    for p in pages:
        if p.kind == "eval" and not eval_version.reading(p.fm).read:
            continue  # a version ctx does not read: EVL006 says so, and nothing else is checked
        unwritten = _unwritten(p)
        if unwritten:
            out.append(unwritten)
        if p.kind == "eval":
            out.extend(_eval_findings(p))
        elif p.fm.get("stale_after") is not None:
            on = _stale_on(p.fm)
            if on and on.date() <= today:
                out.append(
                    Finding(
                        p.path,
                        "warning",
                        f"stale since {on.date()}: re-verify the page and move stale_after",
                        rule="STL001",
                    )
                )
        if p.kind in ("guide", "table", "routing", "policy"):
            start = p.text.find(p.body)
            m = next(
                (
                    x
                    for x in TIME_BOUND.finditer(p.body)
                    if not _quoted(p.body, x.start())
                ),
                None,
            )
            if m:
                out.append(
                    Finding(
                        p.path,
                        "warning",
                        f"time-bound wording '{m.group(0)}'",
                        rule="WRD001",
                        line=_line(p.text, start + m.start()),
                    )
                )
            d = next(
                (x for x in DATE.finditer(p.body) if not _quoted(p.body, x.start())),
                None,
            )
            if d:
                out.append(
                    Finding(
                        p.path,
                        "warning",
                        f"a date in guidance ({d.group(0)})",
                        rule="WRD002",
                        line=_line(p.text, start + d.start()),
                    )
                )
    return out


def _by_path(rel: str) -> str | None:
    return (
        "eval"
        if EVAL_PATH.match(rel)
        else "context"
        if CONTEXT_PATH.match(rel)
        else None
    )


def split_plan(
    changed: Sequence[str], kind: Callable[[str], str | None] | None = None
) -> tuple[list[str], list[str]]:
    """(eval files, context files) in a change. `kind` says which a file is (`Repo.change_kind`, from its
    content); without it, the standard folders decide. Placeholders (.gitkeep) and the generated listings
    (index.md, log.md) belong to neither: adding a domain's first eval regenerates its index.md."""
    kind = kind or _by_path
    changed = [
        c
        for c in changed
        if not c.rsplit("/", 1)[-1].startswith(".")
        and c.rsplit("/", 1)[-1] not in ("index.md", "log.md")
    ]
    kinds = {c: kind(c) for c in changed}
    return [c for c in changed if kinds[c] == "eval"], [
        c for c in changed if kinds[c] == "context"
    ]


Scope = Callable[[str], tuple[bool, frozenset[str]]]


def entangled(
    changed: Sequence[str],
    kind: Callable[[str], str | None] | None = None,
    scope: Scope | None = None,
    owner: Callable[[str], str | None] | None = None,
) -> list[tuple[str, list[str]]]:
    """Each existing eval the change edits or removes, with the context it covers that the change also edits.
    A new eval is not one: it has no earlier answer to loosen. `scope` (`Repo.change_scope`) says whether a file
    existed at the base and which ids it touches; without it, every eval counts and covers all the context."""
    evals, context = split_plan(changed, kind)
    if not (evals and context):
        return []

    # A .sql file is reported with its eval when the eval changed too. `owner` (`Repo.sql_owners`) says which
    # eval names it (§5.1); without it, the eval beside it with the same stem.
    def owned(sql: str) -> list[str]:
        if owner is not None:
            return [o] if (o := owner(sql)) else []
        return [sql[: -len(".sql")] + ext for ext in (".yaml", ".yml")]

    evals = [
        e
        for e in evals
        if not (e.endswith(".sql") and any(o in evals for o in owned(e)))
    ]
    if scope is None:
        return [(e, context) for e in evals]
    reach = {c: scope(c)[1] for c in context}
    out = []
    for e in evals:
        existed, covers = scope(e)
        touched = [c for c in context if covers & reach[c]]
        if existed and touched:
            out.append((e, touched))
    return out


def mixed_change(
    changed: Sequence[str],
    kind: Callable[[str], str | None] | None = None,
    scope: Scope | None = None,
    owner: Callable[[str], str | None] | None = None,
) -> list[Finding]:
    """CHG001: a change edits an existing eval and the context that eval grades. ctx test still grades the change
    with the default branch's version of the eval; the edit itself is for a reviewer to judge."""
    return [
        Finding(
            e,
            "warning",
            f"edits an existing eval and the context it covers ({', '.join(touched[:3])}"
            f"{', ...' if len(touched) > 3 else ''}): check the eval change corrects it rather than "
            "loosening it, or open it as its own PR",
            rule="CHG001",
        )
        for e, touched in entangled(changed, kind, scope, owner)
    ]
