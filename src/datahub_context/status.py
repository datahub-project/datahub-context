# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx status`: where the repo stands and what to run next. Offline: git and files only, no DataHub calls."""

import shlex
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from datahub_context import (
    agent_skills,
    codeowners,
    eval_version,
    ruleset,
    standard,
    standards,
    starters,
)
from datahub_context import deploy_mode as dm
from datahub_context.answer import visible
from datahub_context.answer.selection import (
    STAGED_KINDS,
    Candidate,
    config_max_evals,
    coverable_ids,
    eval_covers,
    matched_ids,
    page_info,
    pages_covered,
    rank_evals,
    sql_paths,
    staged_pages,
)
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.deploy import (
    datahub_target,
    drift_check_on,
    placeholders,
    split_frontmatter,
)
from datahub_context.lint import lint, mixed_change
from datahub_context.output import next_steps
from datahub_context.pages import Page, Repo, id_key, id_keys
from datahub_context.reconcile import MAP_PATH, load_map


def staged_changes(repo: Repo, changed: list[str]) -> dict[str, dict]:
    """The changed pages ctx test stages, by ctx test's own rule (`selection.staged_pages`): domain and gotcha
    pages included."""
    return staged_pages(repo.read, changed, repo.layout())


def changed_skills(repo: Repo, changed: list[str], base: str | None = None) -> set[str]:
    """The skills (`skill:<name>`) whose bundles the change touches (SPEC §11), at the head or, with `base`, at the
    base too: a change may delete a bundle."""
    roots = set(repo.skill_roots()) | (set(repo.skill_roots(base)) if base else set())
    return agent_skills.touched(changed, roots)


def affected_evals(
    pages: list[Page],
    changed: list[str],
    repo: Repo | None = None,
    base: str | None = None,
) -> list[str]:
    """The evals `ctx test` runs for a change, in the order it runs them (`ranked_evals`)."""
    return [eid for eid, _ in ranked_evals(pages, changed, repo, base)]


def config_at_merge_base(repo: Repo, base: str | None) -> dict:
    """ctx.yaml where the change left `base`, as ctx test reads it (a change cannot alter how it is checked); the
    repo's own when there is no base or no merge base."""
    if not base:
        return repo.config()
    try:
        mb = repo.git("merge-base", base, repo.ref or "HEAD").strip()
        return Repo(repo.path, ref=mb, root=repo.prefix).config()
    except (subprocess.CalledProcessError, OSError, ValueError, yaml.YAMLError):
        return {}


def ranked_evals(
    pages: list[Page],
    changed: list[str],
    repo: Repo | None = None,
    base: str | None = None,
    also: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, list[str]]]:
    """The evals `ctx test` runs for a change, in the order it runs them, each with why, by ctx test's own rule: an
    eval runs when it covers (`eval_covers`) what a changed page is matched on (`page_info`); `rank_evals` orders
    them, offline (no recent results). Evals in `also` (--select) are ranked with them. With `repo`, the changed pages are read as ctx test reads them, domain and
    gotcha pages included; with `base` too, an eval the change edits is told from one it adds."""
    layout = repo.layout() if repo else None
    if repo:
        staged = staged_changes(repo, changed)
    else:
        staged = {
            p.path: info
            for p in pages
            if p.path in changed and (info := page_info(p.fm, p.path, layout))
        }
    tables = id_keys(t for info in staged.values() for t in info["tables"])
    if repo:
        # A change to any file of a skill bundle selects the evals that cover the skill.
        tables |= changed_skills(repo, changed, base)
    touched = set(changed)
    hits = []
    for p in pages:
        # An eval in a version ctx does not read is never run (§5.2).
        if p.kind == "eval" and p.id and not eval_version.not_read_why(p.fm):
            covers = eval_covers(p.fm, p.path, layout)
            overlap = len(tables & covers)
            if overlap or p.id in also:
                edited = p.path in touched or bool(sql_paths(p.fm, p.path) & touched)
                hits.append((p, covers, overlap, edited))
    on_base = (
        repo._read_at(base, [p.path for p, *_, edited in hits if edited])
        if repo and base
        else {}
    )
    ranked = rank_evals(
        [
            Candidate(
                p.id,
                p.fm.get("tier"),
                overlap,
                pages_covered(covers, staged),
                None
                if not edited
                else ("edited" if on_base.get(p.path) else "new")
                if repo and base
                else "changed",
            )
            for p, covers, overlap, edited in hits
        ]
    )
    return [(c.id, why) for c, why in ranked]


def seen_changes(repo: Repo, base: str | None, changed: list[str]) -> list[str]:
    """The changes an agent could notice, by ctx test's rule: a page that reads the same as at the base
    (a title key rename, YAML formatting or whitespace, a verified stamp only) and a reformatted eval drop out."""
    if not base:
        return changed
    out = []
    for rel in changed:
        same = (
            visible.reads_the_same
            if rel.endswith(".md")
            else visible.same_yaml
            if rel.endswith((".yaml", ".yml"))
            else None
        )
        if same:
            try:
                old = repo.git("show", f"{base}:{repo.prefix}{rel}")
            except subprocess.CalledProcessError:
                old = None
            if same(old, repo.read(rel)):
                continue
        out.append(rel)
    return out


def _base(repo: Repo) -> str | None:
    for ref in ("origin/HEAD", "origin/main", "main"):
        try:
            return repo.git("merge-base", "HEAD", ref).strip()
        except subprocess.CalledProcessError:
            continue
    return None


def _changed(repo: Repo, base: str | None) -> list[str]:
    """Files this branch changes, committed or not, relative to the context root. Git reports paths from the
    repo's top level, so the context prefix (context/ in an embedded repo) is stripped here, once."""
    raw: set[str] = set()
    try:
        if base:
            raw |= set(
                repo.git("diff", "--name-only", "--no-renames", f"{base}...HEAD").split(
                    "\n"
                )
            )
        # -uall lists each untracked file, not just its new directory
        for line in repo.git("status", "--porcelain", "-uall").splitlines():
            if line.strip():
                raw.add(line[3:].split(" -> ")[-1].strip('"'))
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass  # not a git repo (yet)
    prefix = repo.prefix
    return sorted(
        n[len(prefix) :] for n in raw if n and n.startswith(prefix) and n != prefix
    )


# Why a workflow is out of date: ctx upgrade rewrites it as this ctx writes it.
NEWER = "this ctx writes a different version"


def _tooling(repo_path: Path, root: str) -> list[str]:
    """What `ctx upgrade` would refresh, each file with why."""
    from datahub_context import scaffold

    embedded = bool(root.strip("/. "))
    fresh = scaffold.build(
        scaffold.InitOptions(
            project="",
            domains=[],
            embedded=embedded,
            standards=scaffold.chosen_in(repo_path / ("context" if embedded else "")),
        )
    )
    stale = []
    for wf in (
        ".github/workflows/ctx-check.yml",
        ".github/workflows/ctx-test.yml",
        # Refreshed only where present: upgrading never starts publishing a repo.
        ".github/workflows/ctx-deploy.yml",
    ):
        f = repo_path / wf
        if not f.exists():
            continue
        text = f.read_text(encoding="utf-8")
        # The temporary eval-gate job (ctx upgrade keeps it until branch protection moves on) is not staleness.
        want = {fresh[wf]} | (
            {scaffold.with_gate_alias(fresh[wf])}
            if wf.endswith("ctx-test.yml")
            else set()
        )
        if text not in want:
            stale.append(f"{wf} ({NEWER})")
    if (repo_path / ".github/workflows/eval-gate.yml").exists():
        stale.append(".github/workflows/eval-gate.yml")
    drift_wf = repo_path / ".github/workflows/ctx-drift.yml"
    on = drift_check_on(repo_path / root.strip("/. ") / "ctx.yaml")
    if (repo_path / ".github/workflows/ctx-deploy.yml").exists() and on:
        if not drift_wf.exists():
            stale.append(".github/workflows/ctx-drift.yml (missing)")
        elif (
            drift_wf.read_text(encoding="utf-8")
            != fresh[drift_wf.relative_to(repo_path).as_posix()]
        ):
            stale.append(f".github/workflows/ctx-drift.yml ({NEWER})")
    if (repo_path / ".github" / "ctx-gate").exists():
        stale.append(".github/ctx-gate/ (CI runs ctx test now)")
    prefix = "context/" if embedded else ""
    agents = repo_path / prefix / "AGENTS.md"
    if agents.exists():
        text = agents.read_text(encoding="utf-8")
        # the same test ctx upgrade uses to refresh it: ctx wrote it, and it is not what ctx writes now
        if (
            "Context-as-Code profile" in text or scaffold.AGENTS_MD_MARK in text
        ) and text != fresh[f"{prefix}AGENTS.md"]:
            stale.append(f"AGENTS.md ({NEWER})")
    cfg_path = (
        repo_path / root.strip("/. ") / "ctx.yaml"
        if root.strip("/. ")
        else repo_path / "ctx.yaml"
    )
    if cfg_path.exists():
        from datahub_context.migrate import ctx_yaml_changes, kept_pins

        text = cfg_path.read_text(encoding="utf-8")
        # A pin ctx upgrade cannot move (it says why) is not out of date: running it again would change nothing.
        changes = ctx_yaml_changes(text, kept_pins(repo_path, root))
        if changes:
            stale.append(f"ctx.yaml ({'; '.join(changes)})")
    return stale


def untested_pages(pages: Any, paths: Any) -> list[str]:
    """The changed pages no eval covers: ctx test has no eval to run for them. An eval covers a page by the ids
    `matched_ids` gives it. A page with no id an eval's `covers` may name is left out: no eval could test it."""
    covered = {
        id_key(c) for p in pages if p.kind == "eval" for c in p.fm.get("covers") or []
    }
    by_path = {p.path: p for p in pages}
    return sorted(
        path
        for path in set(paths)
        if (pg := by_path.get(path))
        and pg.kind in STAGED_KINDS
        and coverable_ids(pg.kind, pg.fm)
        and not id_keys(matched_ids(pg.kind, pg.fm)) & covered
    )


def eval_for(pg: Page) -> str:
    """The `ctx new eval` command that would cover an untested page."""
    # Quoted: warehouse identifiers can hold `$` or spaces, which a pasted command would otherwise mangle.
    cov = " ".join(
        f"--covers {shlex.quote(str(i))}" for i in coverable_ids(pg.kind, pg.fm)
    )
    dom = f" --domain {shlex.quote(str(pg.domain))}" if pg.domain else ""
    return f'ctx new eval <name>{dom} {cov} --question "..."'


def ossie_counts(repo: Repo, pages: list[Page]) -> tuple[int, int]:
    """(metrics, semantic models): each model's metrics and each page's inline `metric:` block."""
    if not standard.applies(standard.OSSIE, repo):
        return 0, 0
    models = list(ossie.models(repo.files(), repo.read, repo.layout()))
    metrics = sum(len(ossie.metrics_of(model.doc)) for model in models) + sum(
        isinstance(p.fm.get("metric"), dict) for p in pages
    )
    return metrics, len(models)


def collect(repo_path: Path, root: str = "") -> dict[str, Any]:
    repo = Repo(repo_path, root=root)
    cfg = repo.config()
    pages = repo.pages()
    kinds = Counter(p.kind for p in pages if p.kind != "eval")
    metrics, models = ossie_counts(repo, pages)
    tiers = Counter(str(p.fm.get("tier") or "?") for p in pages if p.kind == "eval")
    rules, rules_error = ruleset.resolve_or_default(cfg)
    found = ruleset.apply(standards.findings(repo) + lint(pages, config=cfg), rules)
    base = _base(repo)
    changed = _changed(repo, base)
    affected = affected_evals(pages, seen_changes(repo, base, changed), repo, base)
    mixed = ruleset.apply(
        mixed_change(
            changed,
            repo.change_kind(base),
            repo.change_scope(base),
            repo.sql_owners(base),
        ),
        rules,
    )
    m = load_map(repo.read(MAP_PATH))
    entries = (m.get("pages") or {}).values()
    review_items = [
        {
            "page": path,
            "urn": r.get("urn"),
            "title": r.get("title"),
            "match": r.get("match"),
        }
        for path, e in (m.get("pages") or {}).items()
        for r in e.get("review") or []
    ]
    copies = {
        "mapped_pages": len(entries),
        "supersedes": sum(len(e.get("supersedes") or []) for e in entries),
        "review": sum(len(e.get("review") or []) for e in entries),
        "keep": sum(len(e.get("keep") or []) for e in entries),
    }
    stale = _tooling(repo_path, root)
    from datahub_context import integrations

    # Found the way every other command finds it (the datahub CLI's order); nothing is sent.
    try:
        conn: integrations.Connection | None = integrations.datahub_connection(
            refresh=False
        )
    except RuntimeError:
        conn = None
    creds_from = conn.source if conn else None
    creds = conn is not None
    steps = next_steps(found + mixed)
    todo: list[dict[str, Any]] = []
    if stale and "ctx upgrade" not in steps:
        steps.append("ctx upgrade")
    if rules_error:
        todo.append(
            {
                "kind": "edit",
                "path": "ctx.yaml",
                "detail": f"{rules_error}; until it is fixed, ctx check and ctx test stop, and this status uses "
                f"{ruleset.DEFAULT_PRESET}",
            }
        )
    if copies["review"]:
        todo.append(
            {
                "kind": "review",
                "path": MAP_PATH,
                "detail": f"{copies['review']} possible copies under `review:`: move each to `supersedes` "
                "or `keep`",
                "items": review_items,
            }
        )
    if mixed:
        todo.append(
            {
                "kind": "review",
                "path": None,
                "detail": "this branch edits existing evals and the context they grade: say in the PR why "
                "each eval changed, or move the eval edits to their own PR",
            }
        )
    if affected and not any(f.level == "error" for f in found + mixed):
        steps += ["ctx test"] if creds else ["datahub init", "ctx test"]
    by_path = {p.path: p for p in pages}
    untested = untested_pages(pages, changed)
    for path in untested:
        todo.append(
            {
                "kind": "create",
                "path": path,
                "detail": "no eval covers this page, so ctx test has nothing to run: "
                + eval_for(by_path[path]),
            }
        )
    stubs = [p.removeprefix(repo.prefix) for p in placeholders(repo)]
    owner_rules = codeowners.load(repo)[1]
    for d in sorted(cfg.get("domains") or {}):
        domain_page = f"{repo.layout().path_of(d)}/domain.md"
        text = repo.read(domain_page)
        fm = split_frontmatter(text)[0] if text is not None else None
        # Its owners as a deploy gives them: its own, else CODEOWNERS' (a placeholder team names no one).
        if (
            fm is not None
            and not codeowners.effective(
                fm.get("owners"), owner_rules, repo.prefix + domain_page
            )[0]
        ):
            held = domain_page in stubs
            if held:
                stubs.remove(domain_page)
            todo.append(
                {
                    "kind": "edit",
                    "path": domain_page,
                    "detail": "name the domain's owners"
                    + (
                        f"; ctx deploy holds this page back: {starters.HELD}"
                        if held
                        else ""
                    ),
                }
            )
    for path in stubs:
        todo.append(
            {
                "kind": "edit",
                "path": path,
                "detail": f"ctx deploy holds this page back: {starters.HELD}",
            }
        )
    # Once the repo is reconciled, each domain should link to a DataHub Domain; ctx never creates one. Status does
    # not look in DataHub, so an unlinked domain may well exist there: reconcile looks, and links it or says so.
    linked = {d for d, e in (m.get("domains") or {}).items() if (e or {}).get("urn")}
    for d in sorted(cfg.get("domains") or {}) if m else []:
        if d not in linked:
            todo.append(
                {
                    "kind": "review",
                    "path": MAP_PATH,
                    "detail": f"domain {d} isn't linked yet: run `ctx reconcile --write` (it links the DataHub "
                    "Domain of the same name, or tells you none exists)",
                }
            )
    if not changed and (not any(k != "eval" for k in kinds) or not tiers):
        doms = list((cfg.get("domains") or {}).keys())
        dom = f" --domain {doms[0]}" if doms else ""
        if not any(k != "eval" for k in kinds):
            todo.append(
                {"kind": "create", "path": None, "detail": f"ctx new guide <name>{dom}"}
            )
        if not tiers:
            todo.append(
                {
                    "kind": "create",
                    "path": None,
                    "detail": f'ctx new eval <name>{dom} --question "..."',
                }
            )
    errors = sum(f.level == "error" for f in found + mixed)
    try:
        target = datahub_target(cfg)
    except (AttributeError, TypeError, ValueError):
        target = None  # not a mapping ctx can read: ctx check reports it
    if target is not None and dm.mode(target) == dm.DRY_RUN:
        todo.append(
            {
                "kind": "review",
                "path": "ctx.yaml",
                "detail": f"deploy is dry_run: {dm.STATUS_NOTE} (once a dry run's summary looks right)",
            }
        )
    return {
        "root": repo.prefix.rstrip("/") or ".",
        "project": cfg.get("project"),
        "profile": cfg.get("profile") or {},
        "pages": dict(sorted(kinds.items())),
        "metrics": metrics,
        "semantic_models": models,
        "evals": dict(sorted(tiers.items())),
        "check": {"errors": errors, "warnings": len(found) + len(mixed) - errors},
        "branch": {
            "base": base,
            "changed": changed,
            "affected_evals": affected,
            "mixed": bool(mixed),
            "untested": untested,
        },
        "copies": copies if m else None,
        "test": {
            "affected": len(affected),
            "runs": min(
                len(affected), config_max_evals(config_at_merge_base(repo, base))
            ),
        },
        "tooling": {"current": not stale, "stale": stale},
        # What a merge to main does (ctx.yaml `deploy`); None without a datahub target.
        "deploy_mode": None if target is None else dm.mode(target),
        "rules": {
            "source": rules.source,
            "presets": list(rules.presets),
            "active": len(rules.active),
            "summary": ruleset.describe(rules),
            "error": rules_error,
        },
        "access": {
            "datahub_credentials": creds,
            "credentials_from": creds_from,
            "datahub_url": conn.url if conn else None,
            "datahub_profile": conn.profile if conn else None,
            "gh": bool(shutil.which("gh")),
        },
        "next": steps,
        "todo": todo,
    }
