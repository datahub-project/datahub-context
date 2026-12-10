# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Build the files of a new context repository (the current profile) as an in-memory map, then write them.

The repo is an OKF 0.2 bundle (every markdown file has a `type`; index.md files are generated listings), its
semantic models are Apache Ossie, and its ontologies are RDF Turtle; see `standards`."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from datahub_context import deploy_mode as dm
from datahub_context import lifecycle as lc
from datahub_context import standard, standards, starters, telemetry
from datahub_context.codeowners import INIT_ADMINS
from datahub_context.ruleset import DEFAULT_PRESET

PROFILE_VERSION = standards.PROFILE_VERSION
DEFAULT_DOCUMENT_URN = "urn:li:document:context-{fqn_dashed}"
# How a page's table id becomes the DataHub dataset it links to; {fqn} is the id after `table:`.
TABLE_DATASET_URN = "urn:li:dataset:(urn:li:dataPlatform:{platform},{{fqn}},PROD)"
SCHEMAS = (
    "table-page",
    "domain-index",
    "eval",
    "eval-v1",
    "recipe",
    "guide",
    "runbook",
    "routing",
    "decision",
    "page",
)


@dataclass
class Domain:
    slug: str
    name: str
    owners: list[str] = field(default_factory=list)
    urn: str | None = None  # the DataHub Domain, when read from the tenant


@dataclass
class InitOptions:
    project: str
    domains: list[Domain]
    document_urn_template: str = DEFAULT_DOCUMENT_URN
    table_platform: str | None = (
        None  # the warehouse the table ids name, e.g. snowflake
    )
    codeowners_team_prefix: str | None = None
    admins_team: str = INIT_ADMINS
    embedded: bool = False
    tenant: str | None = None  # the DataHub the domains were read from
    # Anonymous telemetry's repo id (ctx explain telemetry); random, kept when init runs again on the repo.
    repo_id: str | None = None
    # False when init found that the DataHub it will deploy to has no okfProperties aspect.
    okf: bool = True
    # The standards the repo is written in besides OKF (`ctx init --standard`): only these get a pin and folders.
    standards: tuple[str, ...] = ()


def slugify(text: str) -> str:
    return (
        re.sub(r"[^a-z0-9]+", "_", text.lower().replace("&", "and")).strip("_")
        or "domain"
    )


def parse_domain(spec: str) -> Domain:
    """`slug` or `slug:Display Name`."""
    slug, _, name = spec.partition(":")
    return Domain(
        slug=slugify(slug), name=name.strip() or slug.replace("_", " ").title()
    )


def ctx_spec() -> str:
    """The ctx versions a repo's CI may install: this minor release line, dev builds included."""
    try:
        from importlib.metadata import version

        major, minor = (int(x) for x in version("datahub-context").split(".")[:2])
    except Exception:  # noqa: BLE001 - running from a source tree without metadata
        return ""
    return f">={major}.{minor}.0.dev0,<{major}.{minor + 1}"


def _template(name: str) -> str:
    text = (
        resources.files("datahub_context")
        .joinpath("templates")
        .joinpath(name)
        .read_text(encoding="utf-8")
    )
    return text.replace("{{CTX_SPEC}}", ctx_spec())


# Skills that ship with ctx, written where Claude Code looks for them (the git root, also when embedded).
SKILLS = ("ctx-author", "ctx-connect", "ctx-import")


def claude_md(embedded: bool) -> dict[str, str]:
    """CLAUDE.md at the git root, importing AGENTS.md so Claude Code reads it. Written only when absent: a team
    may add to it."""
    return {"CLAUDE.md": f"@{'context/' if embedded else ''}AGENTS.md\n"}


GATE_ALIAS_MARKER = "  eval-gate:\n"


def with_gate_alias(workflow: str) -> str:
    """ctx-test.yml plus the temporary eval-gate job, for a repo whose branch protection still requires it."""
    return workflow.rstrip("\n") + "\n" + _template("eval-gate-alias.yml")


def skill_files() -> dict[str, str]:
    return {
        f".claude/skills/{s}/SKILL.md": resources.files("datahub_context")
        .joinpath("skills")
        .joinpath(s)
        .joinpath("SKILL.md")
        .read_text(encoding="utf-8")
        for s in SKILLS
    }


def _dump(obj: object) -> str:
    return yaml.safe_dump(obj, sort_keys=False, allow_unicode=True, width=110)


def _page(front: dict, body: str) -> str:
    return "---\n" + _dump(front) + "---\n\n" + body.strip() + "\n"


RULES_COMMENT = (
    "  # Which checks ctx check and ctx test run. Nothing is required: `ctx explain rules` lists every rule and\n"
    "  # why it exists. Add rules with select: [STG002], drop them with ignore: [LAY001], or remove extends to\n"
    "  # start from none.\n"
)


# The DataHub versions that have the okfProperties aspect OKF publishing writes.
OKF_SERVERS = "DataHub 1.10 or later, or DataHub Cloud 2.4.4 or later"
OKF_OFF_COMMENT = f"this DataHub has no okfProperties aspect; set true on {OKF_SERVERS}"
# What a page loses without the OKF import; ctx itself still writes its owners, glossary terms, domain and links.
OKF_LOSES = (
    "page tags, the page type (DataHub's subtype) and okfProperties do not reach DataHub, and GitHub sync-back "
    "cannot write DataHub edits back"
)


def okf_enabled(ctx_yaml: str | None) -> bool:
    """Whether a ctx.yaml leaves OKF on: only an explicit `okf: false` on its datahub target turns it off."""
    try:
        cfg = yaml.safe_load(ctx_yaml or "") or {}
        targets = (cfg.get("publish") or {}).get("targets") or []
    except (yaml.YAMLError, AttributeError):
        return True
    for t in targets if isinstance(targets, list) else []:
        if isinstance(t, dict) and isinstance(t.get("datahub"), dict):
            return t["datahub"].get("okf") is not False
    return True


def okf_off(target: dict[str, Any], pages: Iterable[Any]) -> str | None:
    """The warning for a datahub target with okf: false, counting the Markdown pages whose tags DataHub won't get."""
    if target.get("okf") is not False:
        return None
    n = sum(
        1
        for p in pages
        if p.path.endswith(".md")
        and isinstance(p.fm.get("tags"), list)
        and any(isinstance(t, str) and t.strip() for t in p.fm["tags"])
    )
    held = f" ({n} page(s) have tags)" if n else ""
    return (
        f"okf: false in ctx.yaml, so the OKF import is off: {OKF_LOSES}{held}. Owners, glossary terms and domains "
        f"still publish. OKF needs {OKF_SERVERS}: upgrade DataHub, then set okf: true"
    )


LIFECYCLE_COMMENT = (
    "  # Which pages ctx deploy certifies in DataHub (DataHub Cloud): each condition in requires must hold.\n"
    "  # human_verified: a person's verified stamp covers the page's current text. Add stable to also require\n"
    "  # status: stable. Remove requires to certify nothing. `ctx explain lifecycle` has the rest.\n"
)


def ctx_yaml(opts: InitOptions) -> str:
    domains = {
        d.slug: {"name": d.name, "path": f"domains/{d.slug}"} for d in opts.domains
    }
    cfg = {
        "profile": {
            "name": "context-as-code",
            "version": PROFILE_VERSION,
            **standard.pins(opts.standards),
        },
        "project": opts.project,
        "root": "context" if opts.embedded else ".",
        "domains": domains,
        # Kinds and domains come from frontmatter; `standard` warns (LAY001) on a page outside ctx new's folders.
        "layout": "standard",
        "sync": {
            "table_document_urn": opts.document_urn_template,
            **(
                {
                    "table_dataset_urn": TABLE_DATASET_URN.format(
                        platform=opts.table_platform
                    )
                }
                if opts.table_platform
                else {}
            ),
        },
        "vocabulary": {
            "verbs": {
                "filter": ["restrict to", "limit to", "scope to"],
                "join": ["link", "connect"],
                "deduplicate": ["dedupe", "dedup", "de-duplicate"],
                "remove": ["drop", "exclude"],
                "use": ["utilize", "leverage", "employ"],
            },
            "terms": {
                "soft-deleted row": ["tombstone", "deleted record", "deleted row"]
            },
        },
        # A new repo publishes nothing until the team has seen a dry run and set `deploy: merge`.
        "publish": {"targets": [{"datahub": {"okf": opts.okf, dm.KEY: dm.DRY_RUN}}]},
        "lifecycle": {"certification": {"requires": [lc.HUMAN_VERIFIED]}},
        "rules": {"extends": DEFAULT_PRESET},
        **({"telemetry": {"repo_id": opts.repo_id}} if opts.repo_id else {}),
    }
    text = _dump(cfg).replace("rules:\n", "rules:\n" + RULES_COMMENT, 1)
    text = text.replace(
        f"lifecycle:\n  certification:\n    requires:\n    - {lc.HUMAN_VERIFIED}\n",
        f"lifecycle:\n{LIFECYCLE_COMMENT}  certification:\n    requires: [{lc.HUMAN_VERIFIED}]\n",
        1,
    )
    text = text.replace(
        f"      {dm.KEY}: {dm.DRY_RUN}\n",
        f"      {dm.KEY}: {dm.DRY_RUN}  # {dm.INIT_COMMENT}\n",
        1,
    )
    if not opts.okf:
        text = text.replace(
            "      okf: false\n", f"      okf: false  # {OKF_OFF_COMMENT}\n", 1
        )
    if opts.repo_id:
        text = text.replace(
            "telemetry:\n",
            "telemetry:\n" + telemetry.REPO_ID_COMMENT,
            1,
        )
    if not opts.table_platform:
        # Without it no page links to its tables; shown here so the gap is visible in the file.
        line = f"  table_document_urn: {opts.document_urn_template}\n"
        text = text.replace(
            line,
            line
            + "  # Link pages to the tables they name: set your warehouse's platform and env.\n"
            + f"  # table_dataset_urn: {TABLE_DATASET_URN.format(platform='<platform>')}\n",
            1,
        )
    return text


def codeowners(opts: InitOptions) -> str:
    """Review routing. Embedded, it covers context/ only: the data repo's own owners keep the rest."""
    at = "/context" if opts.embedded else ""
    lines = [
        "# Review routing. Replace the placeholder teams with your GitHub teams.",
        f"{at}/ {opts.admins_team}" if opts.embedded else f"* {opts.admins_team}",
        f"{at}/semantic/ {opts.admins_team}  # conformed metrics and dimensions: the named metric owner must approve",
        f"{at}/ontology/ {opts.admins_team}  # classes and relations every domain shares",
        f"{at}/shared/ {opts.admins_team}",
        f"{at}/runbooks/ {opts.admins_team}",
    ]
    for d in opts.domains:
        team = (
            f"{opts.codeowners_team_prefix}{d.slug.replace('_', '-')}-owners"
            if opts.codeowners_team_prefix
            else f"@TODO/{d.slug.replace('_', '-')}-owners"
        )
        lines.append(f"{at}/domains/{d.slug}/ {team}")
    return "\n".join(lines) + "\n"


def readme(opts: InitOptions) -> str:
    domain_lines = (
        "\n".join(
            f"- [`{d.slug}`](domains/{d.slug}/domain.md): {d.name}"
            for d in opts.domains
        )
        or "- (none yet)"
    )
    return f"""---
type: Readme
title: {opts.project} context
---

# {opts.project} context

Curated context for analytics agents, versioned and reviewed here, served by DataHub.

## Domains

{domain_lines}

## Working here

```bash
ctx status            # where things stand, and what to run next
ctx new guide <slug>  # a new page with valid frontmatter (also: table, eval, decision, runbook)
ctx check             # after every edit: the open standards, schemas, references (offline, under a second)
ctx test              # before you push: do the evals your change affects still pass? (needs DataHub access)
```

Every PR runs both: **`ctx check`** (`.github/workflows/ctx-check.yml`) and **`ctx test`**
(`.github/workflows/ctx-test.yml`), which fails when an eval got worse. DataHub's Context Maintenance Agent
proposes changes as PRs too, routed by `CODEOWNERS`; edits made in DataHub come back as PRs.

## Setup

Set two repository secrets so the evals can run: `DATAHUB_GMS_URL` (for example `https://datahub.example.com/gms`) and
`DATAHUB_GMS_TOKEN`. Without them it skips with a notice. An eval harness asks the questions: set the repository
variable `CTX_PLUGINS` to the package that provides one, and `CTX_HARNESS` to its name so a missing harness fails
the check instead of skipping it (`ctx explain plugins`). On DataHub Cloud, `ctx init --set-secrets` sets them.
"""


# ctx recognizes an AGENTS.md it wrote by this line (or, from older ctx, "Context-as-Code profile") and refreshes it.
AGENTS_MD_MARK = "A context repository managed with `ctx`"

AGENTS_MD = """---
type: Agent Instructions
title: Working in this repo
---

# Working in this repo

A context repository managed with `ctx` (`pip install datahub-context`).
Change context by opening a PR; never edit DataHub copies directly.

## The loop

1. `ctx status --json` to see where things stand. Its `next` list says what to run.
2. Create pages with `ctx new <kind> <slug>`; never invent frontmatter.
3. After each edit, `ctx check --json`. Apply `ctx check --fix` when a finding's `fix.safe` is true; for any other
   rule, `ctx explain <RULE>` says why it exists and how to fix it. Which rules run is the repo's choice
   (`ctx.yaml` `rules:`, `ctx explain rules`); never change that block to make a check pass.
4. Before you open a PR, `ctx test --json` (needs DataHub credentials). It runs evals straight from the repo,
   so an eval you just wrote counts. Exit 1 means an eval got worse: read the
   queries in the results directory it names, fix the page, and run it again.
5. Never edit `index.md`; `ctx check --fix` writes it.
6. A page and the eval that tests it go in one PR. An eval covers the tables a guide is about
   (`--covers table:db.schema.table`), or names a guide about no table (`--covers guide:<slug>`). ctx test grades
   a change with the default branch's version of each existing eval, so editing one does not help a change pass;
   when you do change an existing eval's question or answer, say why in the PR. A new eval is `tier: candidate`
   (it informs PRs); make it `locked` (it blocks them) once its owner trusts it.
7. A rule that is wrong for one page can be silenced there: `ctx_ignore: [WRD001]` in its frontmatter; say why
   in the PR. `ctx explain <RULE>` first.
8. `todo` items in JSON output are work for you (edit, review, create); `next` items are commands to run.
   Longer workflows are skills: `.claude/skills/ctx-author/SKILL.md` (a page and its eval),
   `.claude/skills/ctx-connect/SKILL.md` (link the repo to DataHub: domains, copies, cutover, deploy) and
   `.claude/skills/ctx-import/SKILL.md` (bring in context the team already has: a YAML semantic layer, docs, a
   wiki export). `ctx explain <topic>` explains a concept from the
   installed ctx (start, model, layout, domains, owners, policies, skills, identity-map, deploy, lifecycle, output, import); a plain `ctx explain`
   lists them.
9. Never write or update a `human:` stamp in `verified`: it is a person's review, and on DataHub Cloud it
   can certify the page. Ask the page's owner to add it in the pull request. `status: draft` and the ctx.yaml
   `lifecycle` policy (which pages publish and get certified) are the owner's and installer's calls; never
   change them to make a page publish. `ctx explain lifecycle` says more.

Exit codes: 0 ok, 1 findings or a regression, 2 usage, 3 environment (credentials, a harness that cannot run), 4 inconclusive.

## The layout

- Files follow open standards. Every markdown file is an OKF concept: YAML frontmatter with at least `type`
  (and `title`, `description`, `tags`); `index.md` files are listings that `ctx index` writes, never edited by hand.
{STANDARDS}
- A page's `type` says what it is (Table, Guide, Policy, Decision, Runbook, Routing) and `domain:` which domain
  owns it; the folder is the fallback for the domain. The folders below are where `ctx new` writes each kind;
  with `layout: standard` in ctx.yaml, `ctx check` warns on a page elsewhere (LAY001). Domains can nest
  (`finance.revenue` lives in `domains/finance/revenue/`). `ctx explain layout` has the details.

- `domains/<domain>/`: everything for one business domain. `domain.md` (owner, scope), `tables/` (one page per
  governed table: grain, hygiene filter, required filters and join keys in frontmatter), `guides/` (how to answer
  a kind of question across tables: canonical sources, definitions, procedure; `covers` lists the tables),
  `gotchas.md`, `evals/`, `decisions/` (ADRs that bind this domain).
{OSSIE_LAYOUT}- When a name has more than one definition, a page in `shared/` lists them with `disambiguates` and says which
  to use when.
- `shared/`: cross-domain glossary, entities and disambiguation; `shared/guides/` for cross-domain guides;
  `shared/routing/` for instructions to agents (which tool or source to use first, when to escalate);
  `shared/decisions/` and `shared/evals/` for ADRs and evals with no domain yet (`suggested_domain` says where
  they probably belong; the domain owner moves them).
{RDF_LAYOUT}- `runbooks/`: procedure for one system or operation, step by step (how it works, how to diagnose it).
- `domains/<domain>/policies/` (or `shared/policies/`): what is required or not allowed, with `applies_to` naming
  the tables, metrics or domains it governs.
- A guide answers a kind of question over tables; a runbook operates a process; routing tells an agent where to
  look; a decision records why something is the way it is.
- `skills/<name>/` (or `domains/<domain>/skills/<name>/`): a procedure an agent carries out, as an Agent Skills
  bundle (`SKILL.md` with only `name` and `description`, plus the specification's optional keys; never add ctx
  keys to it). `ctx new skill <name>` writes one; an eval tests it with `--covers skill:<name>`. The line: if an
  agent consults it to answer, it is a guide; if an agent does it, it is a skill; a runbook is for people. A
  skill references facts and never copies them: it names the guide, metric or table that holds each one.
  `ctx explain skills`.
- Reference other entries by `id` (`table:`, `guide:`, `runbook:`, `routing:`, `decision:`, `metric:`, `segment:`,
  `entity:`, `eval:`, `skill:`). Say how they relate (`schemas/page.schema.json`): `defines` (this page is the home of a
  metric, segment or entity; one home each), `depends_on`, `decided_in`, `superseded_by` (on the old entry), and
  `related` when nothing more specific fits. Write one direction only; `ctx` derives the other.
- A page harvested from DataHub descriptions or documents lists them in `derived_from` with `stage: harvested`
  (the sources lead). The owner promotes it to `stage: canonical` (the page leads) once an eval covers it.
- Write guidance, not observations: what to do, when, and what goes wrong otherwise. Evidence belongs in the PR.
- A changed eval says why in its PR: an eval is what grades later changes. Eval results and query history are not committed.
- Table pages: `hygiene_filter` holds filters every query on the table must apply (rows that are never real data,
  such as `is_test = false`); `required_filters` holds filters a question must choose (a date range, a region).
- Owners come from `CODEOWNERS`, one line per folder; `owners.map` in ctx.yaml maps a GitHub handle or team
  whose DataHub user or group differs. A page's own `owners` is the exception, for that page alone: leave
  `TODO(owner)` as `ctx new` writes it, and never copy a folder's owners into a page. `ctx explain owners`.
"""


# What AGENTS.md says about each choosable standard, where the repo is written in it.
STANDARD_LINES = {
    "ossie": "Semantic models and metrics are Apache Ossie YAML (`semantic/`).",
    "rdf": "Ontologies are RDF Turtle (`ontology/`).",
    "odcs": "Data contracts are ODCS YAML (`contracts/`).",
}
OSSIE_LAYOUT = """- `domains/<domain>/semantic/`: the domain's own semantic models (Apache Ossie YAML) and metrics (`metric:<domain>.<slug>`). Domains
  may define the same name differently (`metric:sales.revenue`, `metric:finance.revenue`); that is expected.
- `semantic/`: the conformed layer, in Apache Ossie: entities and dimensions that views join on, and metrics the organization
  agreed to define once (`metric:<slug>`). Semantic changes are human-owned and never auto-merged.
"""
RDF_LAYOUT = """- `ontology/`: RDF Turtle (`.ttl`) for the classes and relations domains share; `domains/<domain>/ontology/`
  for a domain's own.
"""


def agents_md(chosen: Iterable[str]) -> str:
    """AGENTS.md for a repo written in OKF and the `chosen` standards."""
    on = set(chosen)
    lines = [STANDARD_LINES[n] for n in STANDARD_LINES if n in on]
    ask = (
        "  The repo's standards are ctx.yaml's `profile` (`ctx standards list`); turning another on is the team's "
        "call\n  (`ctx standards add <name>`), so ask before you do."
    )
    said = (
        "  " + " ".join([*lines, "`ctx check` checks each one."]) + "\n"
        if lines
        else ""
    )
    return (
        AGENTS_MD.replace("{STANDARDS}", said + ask)
        .replace("{OSSIE_LAYOUT}", OSSIE_LAYOUT if "ossie" in on else "")
        .replace("{RDF_LAYOUT}", RDF_LAYOUT if "rdf" in on else "")
    )


# The files a standard's folders start with: a README at the root, and an empty folder in each domain.
STANDARD_READMES = {
    "semantic": "---\ntype: Readme\ntitle: Conformed semantic layer\n---\n\n# Conformed semantic layer\n\nApache Ossie semantic models (`*.yaml`). Entities and dimensions that domain views join on, "
    "and metrics the organization defines once (`metric:<slug>`). A domain's own metrics live in "
    "`domains/<domain>/semantic/` (`metric:<domain>.<slug>`). Changes need the named metric owner and never "
    "auto-merge.\n",
    "ontology": "---\ntype: Readme\ntitle: Ontology\n---\n\n# Ontology\n\nRDF 1.1 Turtle (`*.ttl`): the classes and relations every domain shares. A domain's own go in "
    "`domains/<domain>/ontology/`. `ctx check` parses each file.\n",
    "contracts": "---\ntype: Readme\ntitle: Data contracts\n---\n\n# Data contracts\n\nOpen Data Contract Standard (ODCS) YAML: one contract per file, each naming its version in "
    "`apiVersion`. A domain's own go in `domains/<domain>/contracts/`. `ctx check` validates each one.\n",
}
# The domain folders a standard starts with (ctx new writes there); the rest appear when a file needs them.
STANDARD_DOMAIN_FOLDERS = {"ossie": ("semantic",)}


# Keys only a ctx.yaml ctx wrote has: another tool's ctx.yaml chooses no standards.
CTX_KEYS = ("profile", "layout", "domains", "sync", "publish")


def chosen_in(ctx_dir: Path) -> tuple[str, ...]:
    """The choosable standards the ctx.yaml in `ctx_dir` applies. None when there is no ctx.yaml ctx can read, or
    it is another tool's."""
    try:
        cfg = yaml.safe_load((ctx_dir / "ctx.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return ()
    if not isinstance(cfg, dict) or not set(CTX_KEYS) & set(cfg):
        return ()
    return standard.chosen(cfg)


def standard_files(name: str, domain_paths: Iterable[str]) -> dict[str, str]:
    """The files that lay out a standard's folders, relative to the context root: each folder's README, and the
    domain folders `ctx new` writes to."""
    m = standard.get(name)
    files = {f"{f}/README.md": STANDARD_READMES[f] for f in m.folders}
    for base in domain_paths:
        for f in STANDARD_DOMAIN_FOLDERS.get(name, ()):
            files[f"{base}/{f}/.gitkeep"] = ""
    return files


PRE_COMMIT = """# `pre-commit install` once, and `ctx check` runs on the files you changed before every commit.
repos:
  - repo: local
    hooks:
      - id: ctx-check
        name: ctx check
        entry: ctx check --changed -q
        language: system
        pass_filenames: false
"""


def _identity_map(opts: InitOptions, root: str) -> dict[str, str]:
    """The DataHub Domains the repo's domains were read from, so `ctx deploy` can set them before the first
    `ctx reconcile` (which writes the rest of the map)."""
    from datahub_context.reconcile import MAP_PATH, dump_map

    linked = {d.slug: {"urn": d.urn, "match": "name"} for d in opts.domains if d.urn}
    if not linked:
        return {}
    doc = {"version": 1, "tenant": opts.tenant, "domains": linked}
    return {f"{root}{MAP_PATH}": dump_map(doc)}


# Embedded, every ctx command in the workflows runs with --root context, and the workflows that only need to run
# when context changes look under context/. Each edit must match its template: `embed_workflow` fails otherwise.
_ROOT = ("ctx check --repo .", "ctx check --repo . --root context")
EMBEDDED_EDITS: dict[str, tuple[tuple[str, str], ...]] = {
    "ctx-check.yml": (_ROOT,),
    "ctx-test.yml": (
        ('      - "**"\n      - "!.github/**"\n', '      - "context/**"\n'),
        (
            '--out "$RUNNER_TEMP/gate"',
            '--out "$RUNNER_TEMP/gate" \\\n            --root context',
        ),
    ),
    "ctx-deploy.yml": (
        (
            "    branches: [main]\n",
            '    branches: [main]\n    paths:\n      - "context/**"\n      - ".github/workflows/ctx-deploy.yml"\n',
        ),
        _ROOT,
        ("ctx deploy --repo .", "ctx deploy --repo . --root context"),
    ),
    "ctx-drift.yml": (
        ("ctx deploy --repo .", "ctx deploy --repo . --root context"),
        ("ctx status --repo .", "ctx status --repo . --root context"),
    ),
}


def embed_workflow(text: str, edits: tuple[tuple[str, str], ...]) -> str:
    """A workflow for an embedded repo. Raises when a template no longer has the text an edit replaces, so a
    changed template cannot ship a workflow that looks at the wrong root."""
    for old, new in edits:
        if old not in text:
            raise ValueError(f"workflow template changed: {old!r} not found")
        text = text.replace(old, new)
    return text


def build(opts: InitOptions) -> dict[str, str]:
    """Every file of the new repo, keyed by path relative to the repo root."""
    root = "context/" if opts.embedded else ""
    files: dict[str, str] = {
        **_identity_map(opts, root),
        f"{root}ctx.yaml": ctx_yaml(opts),
        f"{root}AGENTS.md": agents_md(opts.standards),
        f"{root}README.md": readme(opts),
        f"{root}runbooks/README.md": "---\ntype: Readme\ntitle: Runbooks\n---\n\n# Runbooks\n\nProcedure for one system or operation: how it works, how to "
        "diagnose it, how to fix it.\n",
        f"{root}shared/README.md": "---\ntype: Readme\ntitle: Shared\n---\n\n# Shared\n\nCross-domain glossary, entities, disambiguation, routing, and the "
        "decisions and evals that no domain owns yet.\n",
        f"{root}shared/evals/.gitkeep": "",
        f"{root}shared/guides/.gitkeep": "",
        f"{root}shared/routing/.gitkeep": "",
        f"{root}shared/decisions/.gitkeep": "",
        ".github/workflows/ctx-test.yml": _template("ctx-test.yml"),
        ".pre-commit-config.yaml": PRE_COMMIT,
        ".github/workflows/ctx-check.yml": _template("ctx-check.yml"),
        ".github/workflows/ctx-deploy.yml": _template("ctx-deploy.yml"),
        ".github/workflows/ctx-drift.yml": _template("ctx-drift.yml"),
        "CODEOWNERS" if not opts.embedded else ".github/CODEOWNERS": codeowners(opts),
    }
    files.update(skill_files())
    for s in SCHEMAS:
        files[f"{root}schemas/{s}.schema.json"] = _template(f"schemas/{s}.schema.json")
    for d in opts.domains:
        base = f"{root}domains/{d.slug}"
        files[f"{base}/domain.md"] = _page(
            {
                "id": f"domain:{d.slug}",
                "type": "Domain",
                "title": d.name,
                "owners": d.owners or ["TODO(owner)"],
            },
            starters.domain_body(d.name),
        )
        files[f"{base}/gotchas.md"] = _page(
            {
                "id": f"gotchas:{d.slug}",
                "type": "Gotcha",
                "title": f"{d.name} gotchas",
                "domain": f"domain:{d.slug}",
            },
            starters.gotchas_body(d.name),
        )
        files[f"{base}/tables/.gitkeep"] = ""
        files[f"{base}/evals/.gitkeep"] = ""
        files[f"{base}/guides/.gitkeep"] = ""
        files[f"{base}/decisions/.gitkeep"] = ""
    for name in opts.standards:
        for rel, text in standard_files(
            name, [f"domains/{d.slug}" for d in opts.domains]
        ).items():
            files[f"{root}{rel}"] = text
    bundle = {k[len(root) :]: v for k, v in files.items() if k.startswith(root)}
    for path, text in standards.indexes(bundle).items():
        files[f"{root}{path}"] = text
    if opts.embedded:
        for name, edits in EMBEDDED_EDITS.items():
            rel = f".github/workflows/{name}"
            files[rel] = embed_workflow(files[rel], edits)
    # After the listings: CLAUDE.md is a coding agent's file, not context, so no index lists it.
    files.update(claude_md(opts.embedded))
    return files


# Where GitHub looks for CODEOWNERS, in its order; it uses the first it finds.
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


def keep_team_files(target: Path, files: dict[str, str]) -> list[str]:
    """Leave the files a repo already has at its git root alone (CLAUDE.md, CODEOWNERS, .pre-commit-config.yaml):
    they are the team's. Removes them from `files` and returns `todo:` lines saying what to add to each."""
    lines: list[str] = []
    for t in team_file_todos(target, files):
        lines.append(f"todo: {t['detail']}")
        lines += t["lines"]
    return lines


def team_file_todos(
    target: Path,
    files: dict[str, str],
    ours: Callable[[str], bool] | None = None,
    clean: Callable[[str], bool] | None = None,
) -> list[dict[str, Any]]:
    """keep_team_files as todo items: {kind: edit, path, detail, lines (what to add)}.

    A file that already says, byte for byte, what ctx would write needs no todo. It leaves `files` only when
    `clean(rel)` says it is tracked and matches HEAD; otherwise it stays, so ctx commits it (a retry after a
    commit that failed). `ours(rel)` (passed on --force) says a file is ctx's own copy, tracked, unchanged since
    HEAD and last committed by ctx init: it stays in `files` to be rewritten, with no todo. Any other existing
    file is the team's and is never overwritten, --force or not. Files are compared as bytes, so one that is not
    UTF-8 is simply the team's."""
    todo: list[dict[str, Any]] = []
    rewrite: set[str] = set()
    for rel in ("CLAUDE.md", *CODEOWNERS_PATHS, ".pre-commit-config.yaml"):
        if rel in files and (target / rel).exists():
            if (target / rel).read_bytes() == files[rel].encode("utf-8"):
                if clean is not None and clean(rel):
                    files.pop(rel)
                else:
                    rewrite.add(
                        rel
                    )  # the same bytes: writing changes nothing, committing adds it
            elif ours is not None and ours(rel):
                rewrite.add(rel)
    claude = files.get("CLAUDE.md")
    if (
        claude is not None
        and (target / "CLAUDE.md").exists()
        and "CLAUDE.md" not in rewrite
    ):
        files.pop("CLAUDE.md")
        line = claude.strip()
        if line.encode("utf-8") not in (target / "CLAUDE.md").read_bytes():
            todo.append(
                {
                    "kind": "edit",
                    "path": "CLAUDE.md",
                    "detail": f"add this line to CLAUDE.md so Claude Code reads the context's AGENTS.md: {line}",
                    "lines": [],
                }
            )
    owners_rel = next((p for p in CODEOWNERS_PATHS if p in files), None)
    existing = next((p for p in CODEOWNERS_PATHS if (target / p).exists()), None)
    if owners_rel and existing and not (existing == owners_rel and existing in rewrite):
        # GitHub reads only the first CODEOWNERS it finds, so a second one would replace the team's routing.
        owners = files.pop(owners_rel)
        todo.append(
            {
                "kind": "edit",
                "path": existing,
                "detail": f"add these lines to {existing} (it exists, so ctx left it alone):",
                "lines": [f"  {ln}" for ln in owners.splitlines()[1:]],
            }
        )
    if (
        ".pre-commit-config.yaml" in files
        and (target / ".pre-commit-config.yaml").exists()
        and ".pre-commit-config.yaml" not in rewrite
    ):
        hook = files.pop(".pre-commit-config.yaml")
        todo.append(
            {
                "kind": "edit",
                "path": ".pre-commit-config.yaml",
                "detail": "add this hook under repos: in .pre-commit-config.yaml (it exists, so ctx left it alone):",
                "lines": hook.splitlines()[2:],
            }
        )
    return todo


def write(target: Path, files: dict[str, str], force: bool = False) -> list[str]:
    clashes = [p for p in files if (target / p).exists()]
    if clashes and not force:
        raise FileExistsError(
            f"{len(clashes)} file(s) already exist, e.g. {clashes[0]}; use --force to overwrite"
        )
    for rel, content in files.items():
        path = target / rel
        if path.is_file() and path.read_bytes() == content.encode("utf-8"):
            continue  # the same bytes: leave the file alone
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return sorted(files)
