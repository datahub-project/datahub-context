# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What ctx test's evals test, read from git: the changed pages, each arm's version of them, and the evals.

A page is matched by its frontmatter `type` (profile 0.8: a page's type says what it is, not its folder); an eval
is any YAML whose id is `eval:…`. Every page kind agents read is staged: Table, Guide, Policy, Decision, Runbook,
Routing, Domain and Gotcha. An eval is affected when its `covers` names a changed page, a table a changed guide,
decision, runbook or gotcha covers, what a changed policy applies to, or the domain of a changed domain or gotcha
page; an eval's domain is its declared `domain:`, else its folder's (SPEC §8.1). Everything here is deterministic and offline.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from datahub_context import codeowners
from datahub_context import eval_format as ef
from datahub_context import eval_version as ev
from datahub_context.answer import visible
from datahub_context.identity import file_urn
from datahub_context.pages import (
    TYPE_KIND,
    Layout,
    id_keys,
    skill_id,
    skill_root_of,
    skill_roots,
)

# What the check stages, by frontmatter `type`: every page kind, and the domain and gotcha pages agents read too.
STAGED = {**TYPE_KIND, "Domain": "domain", "Gotcha": "gotcha"}
STAGED_KINDS = frozenset(STAGED.values())

# A repo eval with no judge guidelines of its own is graded on its reference, as DataHub's evals are.
DEFAULT_GUIDELINES = """[EVAL_CRITERIA:v1]

Evaluate the agent response against ALL applicable sections below.
When failing, your justification MUST name which section(s) failed:
Expected answer.

The expected answer is provided separately as reference output. Compare the agent response for substantive
equivalence (not exact string match). When the reference output is a SQL query, the agent's query must read the
same tables and apply the same filters, joins and aggregation, so that it returns the same numbers."""


class Git:
    def __init__(self, repo: Path):
        self.repo = repo

    def __call__(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def show(self, ref: str, path: str) -> str | None:
        try:
            return self("show", f"{ref}:{path}")
        except subprocess.CalledProcessError:
            return None  # not at this ref

    def yaml_at(self, ref: str, path: str) -> Any:
        text = self.show(ref, path)
        try:
            return yaml.safe_load(text) if text is not None else None
        except (yaml.YAMLError, ValueError):  # ValueError: a date YAML rejects
            return None


def origin_repo(git: Git) -> str:
    """owner/name from the origin remote: a local run has no GITHUB_REPOSITORY, and without the repo every page's
    connector URN is wrong, so the check would stage pages DataHub does not hold."""
    try:
        url = git("remote", "get-url", "origin").strip()
    except subprocess.CalledProcessError:
        return ""
    hit = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", url)
    return hit.group(1) if hit else ""


def frontmatter_at(git: Git, ref: str, path: str) -> dict | None:
    return _frontmatter(git.show(ref, path))


# What an eval's `covers` may name (eval.schema.json): any page id but a domain's, a metric, segment or entity, or
# a skill.
COVERABLE = re.compile(
    r"^(table|guide|runbook|routing|decision|policy|metric|segment|entity|skill):"
)


def domain_of(fm: dict, rel: str, layout: Layout | None = None) -> str | None:
    """A page's or an eval's domain as ctx test matches it, `domain:<d>`: its declared `domain:`, else the domain
    whose folder holds it (`rel` is relative to the context root). One rule for pages and evals, everywhere."""
    declared = str(fm.get("domain") or "").strip().removeprefix("domain:")
    at = declared or (layout or Layout()).domain_at(rel)
    return f"domain:{at}" if at else None


def matched_ids(kind: str, fm: dict, domain: str | None = None) -> list:
    """The ids an eval's `covers` is matched on when this page changes: the page's own id; for a policy, also what it
    applies to; for a guide, decision, runbook or domain page, also the tables it covers; for a gotcha page, also its
    domain (`domain`, else its declared one) and the tables it covers. A table or routing page: its id only."""
    if kind == "policy":
        extra = fm.get("applies_to")
    elif kind in ("guide", "decision", "runbook", "domain"):
        extra = fm.get("covers")
    elif kind == "gotcha":
        extra = [domain or fm.get("domain"), *(fm.get("covers") or [])]
    else:
        extra = None
    return [fm.get("id"), *(extra or [])]


def coverable_ids(kind: str, fm: dict) -> list[str]:
    """The `matched_ids` an eval can name in its `covers`: what an eval for this page should cover."""
    return [str(i) for i in matched_ids(kind, fm) if i and COVERABLE.match(str(i))]


def page_info(fm: dict, rel: str = "", layout: Layout | None = None) -> dict | None:
    """{id, kind, tables} for a page the check stages; tables = what evals are matched on (`matched_ids`). A gotcha
    with no `domain:` takes its folder's."""
    kind = STAGED.get(str(fm.get("type") or ""))
    if not kind:
        return None
    domain = domain_of(fm, rel, layout) if kind == "gotcha" else None
    return {"id": fm.get("id"), "kind": kind, "tables": matched_ids(kind, fm, domain)}


def _frontmatter(text: str | None) -> dict | None:
    if text is None or not text.startswith("---\n") or text.count("---\n") < 2:
        return None
    try:
        fm = yaml.safe_load(text.split("---\n")[1])
    except (yaml.YAMLError, ValueError):  # ValueError: a date YAML rejects
        return None
    return fm if isinstance(fm, dict) else None


def staged_pages(
    read: Callable[[str], str | None],
    paths: Iterable[str],
    layout: Layout | None = None,
    prefix: str = "",
) -> dict[str, dict]:
    """The changed paths ctx test stages, {path: page_info}: every Markdown file under the context root whose
    `type` is a staged kind, as `read` gives it at the change (None: deleted, or not a page). ctx test, its dry run
    and ctx status all select from this."""
    out = {}
    for path in paths:
        if not context_file(path, prefix, (".md",)):
            continue
        fm = _frontmatter(read(path))
        info = page_info(fm, path[len(prefix) :], layout) if fm else None
        if info:
            out[path] = info
    return out


def eval_covers(fm: dict, rel: str, layout: Layout | None = None) -> set[str]:
    """What an eval covers, as ids are matched (`id_keys`): its `covers`, and its domain (`domain_of`)."""
    covers = id_keys(fm.get("covers"))
    domain = domain_of(fm, rel, layout)
    return covers | {domain} if domain else covers


MAX_EVALS = 6  # ctx test's cap on affected evals, unless ctx.yaml `test.max_evals` or a flag says otherwise


def config_max_evals(cfg: dict) -> int:
    """ctx.yaml `test.max_evals`, else MAX_EVALS. A value that is not a whole number of at least 1 counts as unset."""
    test = cfg.get("test") if isinstance(cfg, dict) else None
    v = test.get("max_evals") if isinstance(test, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 1 else MAX_EVALS


@dataclass
class Candidate:
    """An affected eval as ranking sees it. `pages`: the changed pages it covers (by id, or path when a page has
    none). `fresh`: "new" or "edited" when the change adds or edits the eval."""

    id: str
    tier: object
    overlap: int
    pages: frozenset[str] = frozenset()
    fresh: str | None = None


def risk(results: list[str] | None) -> tuple[int, str | None]:
    """How likely an eval is to catch something, from its recent results on main, newest first: 2 when the last
    failed or errored, 1 when they flip, else 0; with why."""
    rs = [str(r).upper() for r in results or [] if r]
    if not rs:
        return 0, None
    if rs[0] in ("FAIL", "ERROR"):
        return 2, "failed on main last run" if rs[
            0
        ] == "FAIL" else "errored on main last run"
    if len(set(rs)) > 1:
        return 1, f"flipped on main in its last {len(rs)} runs"
    return 0, None


def rank_evals(
    candidates: list[Candidate], recent: dict[str, list[str]] | None = None
) -> list[tuple[Candidate, list[str]]]:
    """The order ctx test runs (and caps) evals in, each with why it ranks there (SPEC §8.1 step 2): locked first;
    then evals the change adds or edits, which have never run as they are; then one covering a changed page no
    eval above it covers, so every changed page gets an eval before any gets a second; then the most ids shared
    with the change; then the riskiest on main (`recent`: results newest first, by eval id, from the harness);
    then by id."""
    recent = recent or {}
    left = list(candidates)
    covered: set[str] = set()
    out = []
    while left:
        c = min(
            left,
            key=lambda c: (
                c.tier != "locked",
                c.fresh is None,
                -len(c.pages - covered),
                -c.overlap,
                -risk(recent.get(c.id))[0],
                c.id,
            ),
        )
        left.remove(c)
        why = ["locked"] if c.tier == "locked" else []
        if c.fresh:
            why.append(f"{c.fresh} in this change")
        if first := sorted(c.pages - covered):
            why.append(f"first eval for {', '.join(f'`{p}`' for p in first)}")
        why.append(
            f"shares {c.overlap} id{'' if c.overlap == 1 else 's'} with the change"
        )
        if r := risk(recent.get(c.id))[1]:
            why.append(r)
        covered |= c.pages
        out.append((c, why))
    return out


def ranked(
    evals: list[dict],
    staged: dict[str, dict],
    recent: dict[str, list[str]] | None = None,
) -> list[dict]:
    """`affected_evals`' evals in ctx test's run order (`rank_evals`), each with `why`."""
    by_id = {e["id"]: e for e in evals}
    order = rank_evals(
        [
            Candidate(
                e["id"],
                e["meta"]["tier"],
                e["overlap"],
                pages_covered(e["covers"], staged),
                "new"
                if e["new_in_pr"]
                else "edited"
                if e.get("edited_in_pr")
                else None,
            )
            for e in evals
        ],
        recent,
    )
    return [{**by_id[c.id], "why": why} for c, why in order]


def pages_covered(covers: set[str], staged: dict[str, dict]) -> frozenset[str]:
    """The changed pages (`staged`: path to `page_info`) whose matched ids meet an eval's covers, by page id."""
    return frozenset(
        str(info.get("id") or path)
        for path, info in staged.items()
        if covers & id_keys(info["tables"])
    )


def context_file(path: str, prefix: str, ext: tuple[str, ...]) -> bool:
    """Under the context root, not in a hidden folder (.github, .ctx), with one of these extensions."""
    if not path.startswith(prefix) or not path.endswith(ext):
        return False
    return not any(part.startswith(".") for part in path[len(prefix) :].split("/")[:-1])


def touched_pages(
    git: Git, base: str, head: str, prefix: str = "", layout: Layout | None = None
) -> dict[str, dict]:
    """Pages the change touches: {path: {id, kind, tables}}."""
    paths = git("diff", "--name-only", f"{base}...{head}").split()
    return staged_pages(lambda p: git.show(head, p), paths, layout, prefix)


def touched_skills(
    git: Git, base: str, head: str, prefix: str = "", layout: Layout | None = None
) -> set[str]:
    """The skills (`skill:<name>`) whose bundles the change touches: any file of a bundle, at the head or the base
    (a change may delete one). An eval that covers the skill is affected (SPEC §8.1, §11)."""
    paths = [
        p[len(prefix) :]
        for p in git("diff", "--name-only", f"{base}...{head}").split()
        if p.startswith(prefix)
    ]
    if not paths:
        return set()
    roots: set[str] = set()
    for ref in (head, base):
        names = git("ls-tree", "-r", "--name-only", ref).split()
        roots |= set(
            skill_roots(
                [n[len(prefix) :] for n in names if n.startswith(prefix)], layout
            )
        )
    return {skill_id(r) for p in paths if (r := skill_root_of(p, roots))}


def unseen_changes(git: Git, base: str, head: str, pages: dict[str, dict]) -> list[str]:
    """Touched pages an agent would be served unchanged (a key rename, YAML or whitespace only): nothing to test."""
    return sorted(
        p for p in pages if visible.reads_the_same(git.show(base, p), git.show(head, p))
    )


def render(page: str) -> str:
    """The document body a sync publishes for a table page: structured fields as text, then the body."""
    _, fm_text, body = page.split("---\n", 2)
    fm = yaml.safe_load(fm_text)
    out = [f"**Table:** `{fm['title']}`"]
    if fm.get("grain"):
        out.append(f"**Grain:** {fm['grain']}")
    hyg = [
        h["sql"] if isinstance(h, dict) else h for h in fm.get("hygiene_filter") or []
    ]
    if hyg:
        out.append("**Always filter:** " + "; ".join(f"`{h}`" for h in hyg))
    for r in fm.get("required_filters") or []:
        out.append(
            f"**Required filter:** `{r['sql']}`"
            + (f" ({r['why']})" if r.get("why") else "")
        )
    for j in fm.get("join_keys") or []:
        tgt = j["references"].split(":", 1)[1] + (
            f".{j['references_column']}" if j.get("references_column") else ""
        )
        out.append(f"**Join:** `{j['column']}` → `{tgt}`")
    if fm.get("superseded_by"):
        out.append(f"**Use instead:** `{fm['superseded_by']}`")
    return "\n\n".join(out) + "\n\n" + body.strip() + "\n"


def body_for(info: dict, page: str) -> str:
    """What DataHub serves: a table page as rendered fields + body; any other page as the file (the connector's form)."""
    return render(page) if info["kind"] == "table" else page


def document_urn(
    path: str, info: dict, identity: dict, template: str | None, repo: str, prefix: str
) -> str:
    """Identity map first; else the table template for table pages; else the connector's URN for the file."""
    entry = (identity.get("pages") or {}).get(path[len(prefix) :])
    if entry and entry.get("urn"):
        return entry["urn"]
    if info["kind"] == "table" and template:
        fqn = info["id"].split(":", 1)[1]
        return template.format(fqn=fqn, fqn_dashed=fqn.replace(".", "-"))
    return file_urn(repo, path)


def _is_eval(doc: dict) -> bool:
    return ev.is_eval(doc)


def _not_read(doc: dict | None) -> bool:
    """A file ctx cannot read as an eval (§5.2: a version it does not read, or an `eval:` id with another `kind`):
    listed as not run, never graded."""
    return bool(doc) and ev.unread_why(doc) is not None


def not_read_evals(git: Git, head: str, prefix: str = "") -> list[dict[str, str]]:
    """The eval files at `head` ctx cannot read (§5.2: a version it does not read, or an `eval:` id with another
    `kind`), each {id, path, why}: never run, so never a pass or a fail."""
    out = []
    for p in git("ls-tree", "-r", "--name-only", head).split():
        if not context_file(p, prefix, (".yaml", ".yml")):
            continue
        doc = git.yaml_at(head, p)
        why = ev.unread_why(doc)
        if why:
            out.append(
                {"id": str(doc.get("id") or ""), "path": p[len(prefix) :], "why": why}
            )
    return out


def eval_at(git: Git, ref: str, path: str) -> dict | None:
    """The eval at `ref`, with `_references` (its accepted answers, §5.1) and `_reference` (the first, or "")."""
    e = git.yaml_at(ref, path)
    if not isinstance(e, dict):
        return None
    folder = os.path.dirname(path)
    # An eval graded on its answer carries the expected answer (often SQL) inline instead.
    e["_references"] = ef.accepted(
        e, lambda name: git.show(ref, os.path.join(folder, name))
    )
    e["_reference"] = e["_references"][0] if e["_references"] else ""
    return e


def sql_paths(e: dict, path: str) -> set[str]:
    """The `.sql` files beside the eval at `path` that its `reference_query` names: each belongs to the eval."""
    return {os.path.join(os.path.dirname(path), n) for n in ef.sql_names(e)}


def eval_type(e: dict) -> str:
    """`eval_type` in upper case (any case is accepted), else from `grading`: SQL for query and both, else METADATA
    (SPEC §5.4)."""
    return (
        str(
            e.get("eval_type")
            or ("SQL" if e.get("grading") in ("query", "both") else "METADATA")
        )
        .strip()
        .upper()
    )


def graded_on_answer(e: dict) -> bool:
    """A metadata eval: its reference is an answer in words, not a query. A number eval is METADATA by default, but
    its reference is the query whose result it compares, so it counts as a query eval. Where the reference sits does
    not decide: an earlier 0.1 query eval keeps its SQL under reference_answer and is still a query eval. With
    neither key, nothing says it is a metadata eval, so it counts as a query eval."""
    if not (e.get("eval_type") or e.get("grading")):
        return False
    return eval_type(e) == "METADATA" and e.get("grading") != "number"


def judge_conditions(e: dict) -> list[dict]:
    """One LLM_JUDGE condition per judge item, in order; none under `judge: none`; else ctx's standard rubric."""
    items = ef.judge_items(e)
    rubrics = [DEFAULT_GUIDELINES] if items is None else [i["rubric"] for i in items]
    return [{"type": "LLM_JUDGE", "llmJudge": {"guidelines": g}} for g in rubrics]


def codeowners_at(git: Git, ref: str) -> list[codeowners.Rule]:
    """The CODEOWNERS rules at `ref`, as GitHub reads them; [] when the repo has none."""
    return codeowners.rules_from(lambda rel: git.show(ref, rel))


def case_meta(
    e: dict, path: str = "", rules: list[codeowners.Rule] | None = None
) -> dict:
    """What a plugin gets as `EvalCase.meta` (§8.4, §5.1): `guidelines` stays a string (None: the standard
    rubric); `judge_items` lists each judge condition's `{name, rubric}`. `owners` is as the file writes it;
    `effective_owners` the owners a deploy gives the eval at `path` (its own, else CODEOWNERS' from `rules`), and
    `owners_from_codeowners` whether they come from CODEOWNERS."""
    items = ef.judge_items(e)
    owners, inherited = codeowners.effective(e.get("owners"), rules or [], path)
    return {
        "tier": e.get("tier"),
        "owners": e.get("owners"),
        "effective_owners": owners,
        "owners_from_codeowners": inherited,
        "grading": e.get("grading"),
        "eval_type": e.get("eval_type"),
        "snapshot_date": e.get("snapshot_date"),
        "stable_source": e.get("stable_source"),
        "target_agent": e["target_agent"]
        if isinstance(e.get("target_agent"), str) and e["target_agent"]
        else None,
        "guidelines": ef.guidelines_text(e),
        "judge_items": [{"name": None, "rubric": DEFAULT_GUIDELINES}]
        if items is None
        else items,
    }


def local_definition(e: dict, path: str) -> dict:
    """An eval from the repo, in the shape DataHub serves (EvalDefinition), under a local URN."""
    slug = re.sub(
        r"[^a-z0-9-]+", "-", str(e.get("id") or path).split(":", 1)[-1].lower()
    ).strip("-")
    outputs = e.get("_references")
    if outputs is None:
        outputs = [e["_reference"]] if e.get("_reference") else []
    return {
        "urn": f"urn:li:eval:local-{slug}"[:200],
        "name": str(e.get("id") or path),
        "question": e.get("question") or "",
        "evalType": eval_type(e),
        "referenceOutputs": [{"output": o} for o in outputs],
        "conditions": judge_conditions(e),
        # The agent the eval is written for: the harness answers as it, or says (per try) it could not.
        **(
            {"agentUrn": e["target_agent"]}
            if isinstance(e.get("target_agent"), str) and e["target_agent"]
            else {}
        ),
    }


def affected_evals(
    git: Git,
    base: str,
    head: str,
    tables: set,
    prefix: str = "",
    evals_from: str = "datahub",
    also: set[str] | frozenset[str] = frozenset(),
    layout: Layout | None = None,
) -> tuple[list[dict], list[str]]:
    """Evals whose `covers` meets the tables, or whose id is in `also` (--select), and the ids of those that cannot
    run.

    Both sides grade against the same yardstick: main's version of the eval, or the change's when it is new. An
    eval published to DataHub runs by its URN; one that lives only in the repo runs from its YAML, under a local
    URN. With evals_from="repo", every eval runs from its YAML. A table id matches in any case (`id_key`). An eval
    also covers its domain (`eval_covers`), so a changed domain or gotcha page selects it."""
    tables = id_keys(tables)
    evals, new = [], []
    changed = set(git("diff", "--name-only", f"{base}...{head}").split())
    rules = {base: codeowners_at(git, base), head: codeowners_at(git, head)}
    listing = git("ls-tree", "-r", "--name-only", head).split()
    # A bundle's files are the skill's, never an eval: `Repo.pages` skips them too.
    bundles = skill_roots(
        [p[len(prefix) :] for p in listing if p.startswith(prefix)], layout
    )
    for p in listing:
        if not context_file(p, prefix, (".yaml", ".yml")):
            continue
        if skill_root_of(p[len(prefix) :], bundles):
            continue
        at_head = eval_at(git, head, p) or {}
        if not _is_eval(at_head) and not _is_eval(eval_at(git, base, p) or {}):
            continue
        # The change decides (§5.2): one ctx cannot read at its head is listed as not run (`not_read_evals`); one
        # main has in a version ctx cannot read is graded as new in the change, from its YAML there.
        if _not_read(at_head):
            continue
        on_base = eval_at(git, base, p)
        if _not_read(on_base) or not _is_eval(on_base or {}):
            on_base = None
        e = on_base or at_head
        covers = eval_covers(
            {**e, "covers": e.get("covers") or at_head.get("covers")},
            p[len(prefix) :],
            layout,
        )
        if not covers & tables and (e.get("id") not in also):
            continue
        urn = (e.get("provenance") or {}).get("datahub")
        local = None
        if not urn or evals_from == "repo":
            if not e.get("question"):
                new.append(at_head.get("id") or p)
                continue
            local = local_definition(e, p)
            urn = local["urn"]
        evals.append(
            {
                "id": e["id"],
                "urn": urn,
                "local": local,
                "question": e.get("question", ""),
                "reference": e["_reference"],
                "references": e["_references"],
                "meta": case_meta(e, p, rules[base if on_base else head]),
                "overlap": len(covers & tables),
                "covers": covers,
                # Not an eval on main: the PR adds it, so both sides grade with its YAML from the PR.
                "new_in_pr": on_base is None,
                "changed_in_pr": p in changed
                or bool((sql_paths(at_head, p) | sql_paths(e, p)) & changed),
                # Edited as an agent could notice (ranking): a reformatted eval is not (`visible.same_yaml`).
                "edited_in_pr": bool(
                    (sql_paths(at_head, p) | sql_paths(e, p)) & changed
                )
                or (
                    p in changed
                    and not visible.same_yaml(git.show(base, p), git.show(head, p))
                ),
            }
        )
    return evals, new


def changed_evals(git: Git, base: str, head: str, prefix: str = "") -> list[dict]:
    """Evals a change adds or edits, as the change has them: in an eval-only change, each runs once on main. A
    change to a `.sql` file an eval's `reference_query` names is a change to that eval (§5.1)."""
    changed = git("diff", "--name-only", "--diff-filter=AM", f"{base}...{head}").split()
    sql = {p for p in changed if context_file(p, prefix, (".sql",))}
    candidates = list(changed)
    for folder in sorted({os.path.dirname(p) for p in sql}):
        listing = git(
            "ls-tree", "--name-only", head, "--", f"{folder}/" if folder else "."
        )
        candidates += [p for p in listing.split() if p not in candidates]
    out = []
    rules = codeowners_at(git, head)
    for p in candidates:
        if not context_file(p, prefix, (".yaml", ".yml")):
            continue
        e = eval_at(git, head, p) or {}
        if not _is_eval(e) or _not_read(e):
            continue
        if not sql_paths(e, p) & sql and (
            p not in changed or visible.same_yaml(git.show(base, p), git.show(head, p))
        ):
            continue  # not changed, or reformatted only
        if not e.get("id") or not e.get("question"):
            continue
        local = local_definition(e, p)
        out.append(
            {
                "id": e["id"],
                "urn": local["urn"],
                "local": local,
                "question": e["question"],
                "reference": e["_reference"],
                "references": e["_references"],
                "meta": case_meta(e, p, rules),
                "overlap": 0,
                "changed_in_pr": True,
            }
        )
    return out


def copies_of(identity: dict) -> dict[str, str]:
    """{copy urn: page path} for every copy the identity map lists under `supersedes`."""
    return {
        x["urn"]: path
        for path, e in (identity.get("pages") or {}).items()
        for x in e.get("supersedes") or []
    }


def map_changed_pages(
    git: Git,
    base_map: dict,
    head_map: dict,
    head: str,
    prefix: str,
    layout: Layout | None = None,
) -> dict[str, dict]:
    """Pages whose copies this change hides or shows again: they are tested like a changed page."""
    b, h = copies_of(base_map), copies_of(head_map)
    out = {}
    for urn in set(b) ^ set(h):
        path = prefix + (h.get(urn) or b[urn])
        fm = frontmatter_at(git, head, path)
        info = page_info(fm, path[len(prefix) :], layout) if fm else None
        if info:
            out[path] = info
    return out


def selected(path: str | Path | None, echo=print) -> set[str]:
    """Eval ids a selection file adds to those `covers` picks ({"evals": [...]}, JSON). It can only add: an eval
    whose `covers` meets a changed page always runs. A missing or unreadable file adds nothing."""
    if not path:
        return set()
    try:
        with open(path) as f:
            ids = (json.load(f) or {}).get("evals") or []
    except (OSError, ValueError, AttributeError) as e:
        echo(f"ignoring --select {path}: {e}")
        return set()
    return {str(i) for i in ids}
