# `ctx`: repository conventions and command interface

**Status:** authoritative for `datahub-context` 0.1.x, repo profile 0.8, JSON schema `ctx/v1`.
**Audience:** people and agents that build on a context repo or on `ctx`: tools that read or write the repo, CI,
DataHub ingestion.
**Not covered:** why the product exists, who it is for, and the roadmap. This
document says what is true of the files and the tool; when it and the code disagree, the code is wrong or this
document is out of date, and either is a bug.

Words: *must* is enforced by `ctx check` or `ctx test` (a rule id is named); *should* is a convention ctx relies
on but does not enforce. *Stable* parts change only with a new profile or schema version (§9).

## 1. Model

A **context repo** is a git repository of plain files that an analytics agent answers from. It holds:

- **Pages**: Markdown with YAML frontmatter. Guidance (guides, gotchas, routing, runbooks, policies), table pages,
  domain pages and decision records. Every page is an OKF 0.2 concept.
- **Semantic models**: Apache Ossie YAML or JSON. Computable metrics, dimensions and entities.
- **Ontologies**: RDF 1.1 Turtle.
- **Skills**: Agent Skills bundles (`skills/<name>/SKILL.md`). Procedures an agent carries out (§11).
- **Evals**: YAML. A question a person would ask, how to grade an answer, and the pages or tables it tests.
- **The identity map**: `.ctx/datahub.yaml`. Which DataHub document each page publishes to, and which existing
  DataHub documents are copies of it.

Git is the system of record for this content; DataHub serves it to agents (search, MCP, the Ask DataHub agent)
and holds lineage, usage and evidence. Changes reach `main` only through pull requests. Two checks guard every
pull request: `ctx check` (static, offline) and `ctx test` (static tests, then the evals the change affects: did
any answer get worse).

Three rules shape everything below:

1. **A change cannot loosen the test that grades it.** `ctx test` grades a change with the default branch's version
   of each eval; a new eval, added with its page, grades both sides. Editing an existing eval is a reviewer's call
   (CHG001, opt-in).
2. **One home per fact.** Each id has one page (SCH002); each metric, segment or entity is defined once (DEF002).
   The repo references facts other systems own (a dbt model, a DataHub dataset); it does not copy them.
3. **Agents propose, people merge.** Automation opens pull requests; it never pushes to `main`.

## 2. Repository layout

A context repo is **standalone** (the repo root is the context root) or **embedded** (`context/` inside a data
repo; `ctx.yaml` sets `root: context`). Paths below are relative to the context root.

```
ctx.yaml                       profile, layout, domains, publish targets, vocabulary, the rules this repo runs
AGENTS.md                      the working loop for agents in this repo (generated; `ctx upgrade` refreshes it, §2.3)
CLAUDE.md                      `@AGENTS.md`, so Claude Code loads it (§2.3)
.claude/skills/ctx-*/SKILL.md  ctx's longer workflows for agents (generated, §2.3)
README.md, CODEOWNERS
index.md                       OKF listing of the bundle (generated; carries okf_version)
.ctx/datahub.yaml              identity map (§6), written by `ctx reconcile --write`
schemas/*.schema.json          the profile's JSON schemas (copied in by `ctx init`)
domains/<d>/                   a domain's folder: its `path` in ctx.yaml, `domains/<d>` by default (§3)
  domain.md                    the domain page: id domain:<d>, title, owners (a starter from `ctx init`)
  gotchas.md                   cross-cutting cautions for the domain (a starter from `ctx init`)
  guides/<slug>.md             Guide pages
  tables/<db.schema.table>.md  Table pages
  decisions/<slug>.md          Decision records
  policies/<slug>.md           Policy pages
  semantic/                    the domain's Ossie models (when the repo uses Ossie)
  ontology/                    the domain's Turtle files (when the repo uses RDF)
  evals/<slug>.yaml [+ .sql]   evals, with an optional reference query beside them
  skills/<name>/SKILL.md       the domain's skills: Agent Skills bundles (§11)
  index.md                     OKF listing (generated)
shared/                        cross-domain: guides/, routing/, decisions/, policies/, evals/, disambiguation pages
semantic/                      the conformed layer (org-wide metrics, entities), when the repo uses Ossie
ontology/                      shared ontologies, when the repo uses RDF
contracts/                     data contracts, when the repo uses ODCS (§4.6)
runbooks/<slug>.md             procedures people follow
skills/<name>/SKILL.md         procedures agents carry out, company-wide: Agent Skills bundles (§11)
.github/workflows/ctx-check.yml  runs `ctx check` on every PR (check name `ctx-check`)
.github/workflows/ctx-test.yml   runs `ctx test` on every PR that touches context (check name `ctx-test`)
.github/workflows/ctx-deploy.yml runs `ctx deploy` on every merge to main (§7.7); `ctx upgrade` refreshes it only where present
.github/workflows/ctx-drift.yml  runs `ctx deploy --check` hourly and tracks the result in one issue, and the repo's tooling in another (§7.7); with ctx-deploy.yml
.pre-commit-config.yaml        runs `ctx check --changed -q`
```

`index.md` and `log.md` are OKF listings: ctx writes them (`ctx check --fix`, rule IDX001) and they take no
frontmatter, except that the root `index.md` carries `okf_version` (OKF004). Nobody edits them by hand.
A `README.md` with no frontmatter is OKF001: add `type: Readme` (`--fix` does not add it), then run `ctx check
--fix` to refresh the listings, which include the README (IDX001 until then).

`ctx` finds the context root by walking up from the working directory to the first `ctx.yaml` or
`context/ctx.yaml`; `-C <dir>` starts elsewhere.

**Embedded.** The `.github/`, `.claude/`, `CLAUDE.md` and `.pre-commit-config.yaml` files above live at the git
root, and CODEOWNERS is `.github/CODEOWNERS` with paths under `/context/`. Every ctx command in the workflows runs
with `--root context`; `ctx-test.yml` and `ctx-deploy.yml` run only when `context/**` (or the workflow itself)
changes, and `ctx-check.yml` runs on every PR, since a change to the data repo can break a page's references.
`ctx init` never replaces a file the data repo already has: an existing `CLAUDE.md`, `.pre-commit-config.yaml`
or CODEOWNERS (GitHub reads the first of `.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`) is left alone,
and init prints, as `todo:` lines, what to add to it.

### 2.1 Standards

A repo is written in OKF (every page) and in the other standards it chooses: Apache Ossie for semantic models and
metrics (`semantic/`), RDF for ontologies (`ontology/`), ODCS for data contracts (`contracts/`, §4.6). The choice is
ctx.yaml's `profile` (§3): a standard it names has its folders, at the root and in each domain, and `ctx check`
reads, `ctx deploy` publishes and `ctx status` counts what is in them. One it does not name has no folders from ctx,
and a folder of that name is an ordinary folder.

- `ctx init` creates OKF alone unless `--standard <name>` (repeatable) adds one; running init again keeps what
  ctx.yaml already names.
- `ctx standards list` shows each standard: on or off, its pinned version, what it is for and its folders.
- `ctx standards add <name> [--version V]` pins it in `profile` (edited in place: comments and order stay), writes
  the folders it starts with (a README at the root; for Ossie, `semantic/` in each domain), and rewrites the
  listings, and AGENTS.md when it is exactly what this ctx wrote. It never overwrites a file; run again, it changes
  nothing.
- `ctx standards remove <name>` drops the pin and rewrites AGENTS.md likewise. The standard's files stay, as ordinary
  files; it says how many.
- A command that needs a standard the repo does not use says how to turn it on (`ctx new metric`: `ctx standards
  add ossie`), and never turns it on itself.
- A legacy profile (none, one without `version`, or an older version) applies Ossie and RDF whatever it names;
  `ctx upgrade` pins both and writes the profile's `version` (or the whole profile), so upgrading turns nothing off, and `ctx standards
  add`/`remove` say to run it first (`ctx standards list` says so in `next`).
- `ctx upgrade` otherwise re-pins only the standards the profile names (read as ctx reads them: an empty, `false` or
  `no` pin is off), and leaves an off pin as it is.
- `ctx standards` edits a block-style profile in place, in the file's own line endings. A profile it cannot edit
  that way (flow style) is an error that says what to change by hand.

### 2.2 Layout is a convention

`ctx init`, `ctx new` and `ctx import` write the layout above. A page's kind and domain come from the file, not
its folder (§4.1), so the folders are a convention. `ctx.yaml` `layout` says whether ctx holds a repo to it:

| `layout` | Meaning |
|---|---|
| `standard` (default) | A page outside its kind's folders above is LAY001 (warning); the message names the path `ctx new` would use. `ctx check --fix --move <page>...` moves the pages named there, and no others (`git mv` when git tracks them); plain `ctx check --fix` never moves a file. The message offers `--move` only for a page it can move: not an eval, its id prefix agrees with its type, its domain is declared and agrees with its folder (a domain that comes from the folder stays: the destination is in that domain; with no domains declared, the domain's folder must exist), it is not in a subfolder of a standard folder (a move would flatten it), no file is at the destination, no relative link (inline or reference-style) leads to or from it, and its DataHub document can be pinned. Paths are read from the current directory (a page's name in its folder, an absolute path, `context/...` from the repo root), else from the context root. A named page already in its type's folder is reported and is not a failure. |
| `custom` | No layout warnings. For a repo that keeps its own layout. |

With kind and domain read from the file, a Table page may sit in `shared/` or a nested domain, and a Runbook in a
domain.

**Moving a page keeps its document.** A document's URN follows its file's path (§6.2), so a moved page would
publish as a new document, and the old one, with its usage and any edits made in DataHub, would be removed.
`ctx check` reports a page whose id now sits at another path (IDN001), and `ctx check --fix` moves its
identity-map entry to the new path, or, when it had none, pins the old path's URN there (`identity: backlink`).
A page `ctx check --fix --move` moves keeps its document the same way, even when its id changed with its type (a
Guide retyped as a Table): its entry, else the URN of its old path, is pinned at the new path. With neither an entry
nor the GitHub repo (publish.repo in the map, or the origin remote), the page is not moved.
`ctx deploy` publishes a page with a `backlink` entry to that URN. The map changes only in the working tree, in
the pull request that moves the file; `ctx deploy` reads the map and never writes the repo.

### 2.3 Agent files

An agent that drives ctx (a coding agent such as Claude Code) installs `datahub-context` and works in a
ctx-managed repo. It never sees this document or ctx's source. Everything it needs comes from the installed
package, as command output or as files ctx writes into the repo:

| File (from the context root, or the git root in embedded mode) | Written by | Holds |
|---|---|---|
| `AGENTS.md` | `ctx init`, refreshed by `ctx upgrade` | The working loop: status, new, check, test, PRs. Short; read every session. |
| `CLAUDE.md` | `ctx init`, `ctx upgrade` when absent | `@AGENTS.md` (`@context/AGENTS.md` embedded), so Claude Code loads it. Never overwritten: a team may add to it; when one exists, `ctx init` says what line to add. |
| `.claude/skills/ctx-*/SKILL.md` | `ctx init`, refreshed by `ctx upgrade` | Longer workflows, loaded on demand: `ctx-author` (a page and its eval), `ctx-connect` (reconcile, domains, cutover, deploy), `ctx-import` (adopting existing content). |

Rules for ctx itself:

1. **Every workflow step reaches the agent through ctx's output.** A step a person or agent must take appears in
   `next` (a command) or `todo` (work needing judgment) of some command's JSON. Skills explain why; they are never
   the only place a step is written.
2. **Outside a repo, ctx says how to start.** `ctx status` where no `ctx.yaml` is found exits 3 with
   `next: ["ctx init <dir> --from-datahub"]` (`ctx init . --embedded --from-datahub` inside a git repo) and a
   `todo` to read `ctx explain start`.
3. **`ctx explain` covers topics as well as rules** (`ctx explain domains`, `ctx explain layout`): the why and the
   steps, from the installed package.
4. **The files match the installed ctx.** They ship in the package and `ctx upgrade` rewrites them (except
   `CLAUDE.md`), so an agent never follows instructions from another version.

## 3. `ctx.yaml`

| Key | Stable | Meaning |
|---|---|---|
| `profile.name` | yes | `context-as-code` |
| `profile.version` | yes | Profile version, `"0.8"`. Older: PRF003 (warning), `ctx upgrade` moves it. |
| `profile.okf` | yes | The OKF version, `"0.2"`. OKF is every page's format and always applies. Others: PRF002. |
| `profile.ossie`, `profile.rdf` | yes | The repo's choice: a version names the standard, so its folders are read and checked (Apache Ossie `0.3.0.dev0` or `0.2.0.dev0`; RDF `"1.1"`). Absent, empty or `false`: the standard does not apply and its folders are ordinary folders (empty or `false`: PRF002). A legacy profile applies both (§2.1). `ctx init --standard` and `ctx standards add`/`remove` set them (§2.1). Others: PRF002. |
| `profile.odcs` | no | Opt-in: names the Open Data Contract Standard, so files under `contracts/` are read as contracts (§4.6). A version DataHub reads, `3.0.0` to `3.2.0`; others: PRF002. Empty or `false`: ODCS does not apply (PRF002). |
| `project` | yes | Display name. |
| `root` | yes | `.` (standalone) or `context` (embedded). |
| `layout` | yes | `standard` (the default) or `custom`: whether ctx holds the repo to the folders in §2 (§2.2). |
| `domains.<d>` | yes | `{name, path}` for each domain. `path` is the domain's folder from the context root, `domains/<d>` by default (a nested domain's: below). A page's domain comes from the file, then from the longest `path` holding it (§4.1). |
| `sync.table_document_urn` | yes | URN template for table pages with no identity-map entry; `{fqn}` and `{fqn_dashed}` expand. |
| `sync.table_dataset_urn` | yes | The DataHub dataset a `table:` id names, e.g. `urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)`. `ctx deploy` links pages to datasets through it (§7.7); without it, table ids are not linked. `ctx init --table-platform <platform>` writes it; without the flag, `ctx init` writes it commented out. |
| `vocabulary` | no | Preferred terms for agent-written lines (`verbs`, `terms`: preferred word to the words to avoid). |
| `rules` | yes | Which rules `ctx check` and `ctx test` report (§7.6): `extends`, `select`, `ignore`, `severity`. Absent: the default preset. |
| `publish.targets` | no | Where `ctx deploy` publishes: `datahub` (§7.7), with its settings: `deploy` (what a merge to main does: `dry_run`, which `ctx init` writes, or `merge`, the default), `okf`, `import_mode`, `parent`, `write_back`, `evals` (on by default: publish the evals as DataHub Cloud's hosted evals, §5.6), `drift_check`, `drift_diff` (what the drift issue may show of DataHub's text: `private_only`, the default, `always` or `never`), `related_asset_types`, `metric_platform`, `contract_envs` (each data contract `servers[].environment` to the DataHub env its tables are under, §4.6). |
| `lifecycle`, `domains.<d>.lifecycle` | no | What a page with no `status` means, which pages `ctx deploy` publishes, and when a page is certified (`certification.requires`, §7.9). |
| `owners.map` | no | Each CODEOWNERS entry (`@org/team`, `@user`, an email; case ignored) mapped to the DataHub user or group URN it names, for an entry the lookup by name cannot settle (§7.8). |
| `test.max_evals` | no | How many affected evals `ctx test` runs, the highest ranked (§8.1 step 2): a whole number of at least 1, default 6 (anything else counts as unset). Read at the merge base, so a change cannot raise its own cap. `--max-evals` and `--all-evals` override it. |
| `telemetry.repo_id` | no | The id telemetry counts the repo by, without naming it (§12). `ctx init` writes a random one to a new repo (kept when init runs again); `ctx upgrade` adds one to a ctx.yaml with no `telemetry` key: the hash of the repo's first commit; a random one only when there is no history (not a git repo, or no commits yet), and none in a shallow clone or when git fails. Removing it leaves the repo counted by its first commit, or not at all; it never affects anything else. |
| `exclude` | no | Paths that are not context, as shell patterns from the context root (`*` also crosses folders), e.g. `["notes/*"]`. ctx does not check, list or publish them. `CLAUDE.md` and `GEMINI.md`, which a coding agent reads, never are context. |

**Nested domains.** A domain key may be dotted: `finance.revenue` is a child of `finance`, which must also be
declared. Its `path` defaults to `<parent path>/<child>`, e.g. `domains/finance/revenue`. A missing parent, or a
child slug that is a standard folder name (`guides`, `tables`, `decisions`, `evals`, `policies`, `semantic`,
`ontology`): DOM003.

- Inherited by a child unless it sets its own: `lifecycle` (§7.9).
- Not inherited: owners. Each domain names its own on its domain page; CODEOWNERS works by path anyway (§7.8).
- Ids: in `metric:<domain>.<slug>` the domain is everything before the last dot, e.g.
  `metric:finance.revenue.net-revenue`. Published metrics and models use the full domain key (§7.7).

## 4. Pages

### 4.1 Ids, kinds and domains

Every page and eval has one `id`, unique in the repo (SCH002). The prefix is the kind:

| Prefix | Kind | Standard folder (§2.2) |
|---|---|---|
| `table:<database>.<schema>.<table>` | Table page | `domains/<d>/tables/` |
| `guide:<slug>` | Guide | `domains/<d>/guides/`, `shared/guides/` |
| `routing:<slug>` | Routing | `shared/routing/` |
| `runbook:<slug>` | Runbook | `runbooks/` |
| `decision:<slug>` | Decision record | `domains/<d>/decisions/`, `shared/decisions/` |
| `policy:<slug>` | Policy | `domains/<d>/policies/`, `shared/policies/` |
| `domain:<slug>` | Domain page | `domains/<d>/domain.md` |
| `eval:<slug>` | Eval | `domains/<d>/evals/`, `shared/evals/` |
| `metric:<slug>` / `metric:<domain>.<slug>` | Metric (conformed / a domain's own) | `semantic/`, `shared/` / that domain (DEF001) |
| `segment:…`, `entity:…` | As metric | As metric |
| `skill:<name>` | Skill: an Agent Skills bundle, not a page (§11) | `skills/<name>/`, `domains/<d>/skills/<name>/` |

`domains/<d>` stands for the domain's `path` (§3). A slug is lowercase letters, digits and hyphens (an eval's
may also hold `_`, §5.2). Table ids use
the warehouse's three-part name. Ids resolve to DataHub URNs through the identity map (§6), never by string
convention, except table URNs and the connector's URN rule (§6.2).

**Kind comes from the file.**

- A Markdown file is a page of kind K when its frontmatter `type` is K's type in §4.3. Where the file sits does
  not matter.
- A YAML file is an eval when its `kind` is `Eval` (in any case), or it has no `kind` and its `id` starts with
  `eval:` (§5.2).
- A page's `id` prefix must agree with its `type`: `type: Guide` takes `guide:`, and so on (KND001).
- A Markdown file whose `type` is none of these is an OKF concept: checked for OKF conformance and published, not a
  page of any kind.
- Semantic models and ontologies keep their folders (§4.5). An Ossie or Turtle file has no field that says what
  it is.
- Never pages: `README.md`, `index.md`, `log.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, the `.claude/`,
  `.github/`, `.ctx/` and `schemas/` folders, and paths matching `exclude`.

**Domain comes from the file, then the folder.** A page's domain is, in order:

1. its frontmatter `domain` (`domain:<d>`);
2. else the domain whose `path` (§3) is the longest one containing the file;
3. else none: the page is shared, and a metric it defines is conformed (§4.5).

`domain` naming a domain that `ctx.yaml` does not declare: DOM001. A file under one domain's path that declares
another: DOM002 (warning). A domain's page is the page with `type: Domain` and `id: domain:<d>`; by convention
`<path>/domain.md`.

### 4.2 Frontmatter common to every page

From `schemas/page.schema.json`. OKF 0.2 requires only `type`; the profile adds the rest.

| Field | Type | Meaning |
|---|---|---|
| `id` | string | §4.1. |
| `type` | string | OKF concept type: `Guide`, `Table`, `Decision`, `Runbook`, `Routing`, `Policy`, `Domain`, `Readme`. Required on every concept (OKF001, OKF003). |
| `title` | string | Display name (OKF `title`). |
| `description` | string | One line; required on guides and routing. |
| `domain` | `domain:<d>` | Owning domain (§4.1). |
| `owners` | list | Who approves changes, for this page alone: the exception to the owners CODEOWNERS gives its path (§7.8). |
| `covers` | list of ids | The tables (or other pages) the guidance is about. Drives which evals `ctx test` runs. |
| `defines` | list of ids | Concepts this page is the home of (DEF001, DEF002). |
| `disambiguates` | list of ids | Same-name definitions this page chooses between (DEF003). |
| `depends_on`, `decided_in`, `related` | list of ids | Typed references (REF001, REF003). `depends_on` a superseded page: REF002. |
| `superseded_by` | id | Set on the old page. Store one direction; ctx derives the inverse. |
| `derived_from` | list | DataHub URNs or URLs the page was harvested from. |
| `related_assets` | list of URNs | DataHub entities the page is about (datasets, dashboards, metrics). `ctx deploy` links the page's document to them. |
| `glossary_terms` | list | Glossary terms the page uses, by URN or term name. Published as the document's terms. |
| `metric` | map | The metric the page defines, as one Apache Ossie `Metric` (§4.5): `name` (the slug of the page's one `metric:` in `defines`), `expression`, `description` (default: the body), `ai_context`, `nonportable_extensions` (`custom_extensions` where the repo pins Ossie 0.2.0.dev0). Nothing else (OSS003). |
| `stage` | `harvested` \| `canonical` | `harvested`: the sources lead (needs `derived_from`, STG001). `canonical`: the page leads (needs an eval, STG002). |
| `status` | `draft` \| `stable` \| `deprecated` | OKF lifecycle (OKF005). Absent means `lifecycle.default_status`: stable unless `ctx.yaml` says otherwise (§7.9). |
| `stale_after` | ISO 8601 datetime with offset | OKF §5.5 (OKF006). Past it: STL001. |
| `verified` | `{by, at}` or a list | OKF §5.2 (OKF007). `by` is `human:<id>`, `process:<id>` or `<producer>/<version>` (OKF008). Only a `human:` actor counts as human review. For certification (§7.9) `<id>` is the person's DataHub user id. |
| `generated` | `{by, at}` | OKF §5.2. |
| `ctx_ignore` | list of rule ids | Rules `ctx check` does not report for this file. Say why in the PR. |

Unknown keys are allowed (OKF readers ignore what they do not understand). Typed relationships between
concepts (is-a, part-of, derives, measures) are not frontmatter references: RDF under `ontology/` carries them
(§4.5).

### 4.3 Kinds

| Kind | Schema | Required beyond `id`, `type` | Notes |
|---|---|---|---|
| Guide | `guide.schema.json` | `title`, `description` | How to answer a class of question: rules, then cautions. |
| Table | `table-page.schema.json` | `title`, `domain`, `grain` | `hygiene_filter`, `required_filters`, `join_keys` (lists), `superseded_by: table:…`, `tier` (raw, staging, canonical, mart: the team's own names), `freshness` (a sync interval or schedule). `status: stable` is a curated page. |
| Decision | `decision.schema.json` | `title` | `decision_status` (the ADR's own state: proposed, accepted, superseded); `status` stays OKF's lifecycle. |
| Runbook | `runbook.schema.json` | `title` | Procedure. |
| Routing | `routing.schema.json` | `title`, `description` | Where an agent looks first for a kind of question. |
| Policy | `policy.schema.json` | `title`, `description`, `owners`, `applies_to` | What is required or not allowed (below). |
| Domain | `domain-index.schema.json` | `title`, `owners` | `domains/<d>/domain.md`. |

The body is Markdown. Agent-written lines take three shapes: a *rule* is an optional condition and one command; a
*caution* is a command and the wrong result it prevents; a *note* is information. A repo that wants guidance to hold
for a year selects WRD001 and WRD002 (time-bound wording, dates), which send dated facts to decision records.

**Policy.** A Policy says what is required or not allowed (access, use, retention, disclosure), as a Guide says how
to answer a class of question. Its own fields:

| Field | Meaning |
|---|---|
| `applies_to` | Ids or URNs the policy governs: tables, metrics, domains, pages, DataHub assets. `ctx deploy` links them as related assets, as for `covers` (§7.7). |
| `policy_status` | `proposed`, `in-force`, `retired`: the policy's own state. `status` stays OKF's lifecycle, as for decisions. |
| `effective_from` | Date the policy applies from. A date in frontmatter is not guidance wording; WRD002 does not apply to it. |
| `enforced_by` | URN or URL of the control that enforces it, when one exists. |
| `authority` | Where the policy comes from: a URL to the governing document or ticket. |

The body's lines are rules ("must", "must not"), each with its reason where one is not obvious. Unknown keys are
allowed (§4.2), so a team with its own policy schema keeps its fields.

### 4.4 Content beyond analytics

The kinds are not analytics-only. Guidance about no table (messaging, process) is a Guide in its own domain (`ctx
init --domain sales`, `ctx new guide … --domain sales`), and what is required or not allowed is a Policy (§4.3).
Evals test either by naming it in `covers` (§8.1). Two limits: WRD001/WRD002 warn on dated or time-bound wording,
so dated facts belong in decision records or need `ctx_ignore` with a reason; and evals are answered through the
installed eval harness (§8.4), which may be built for analytics questions, so check a non-analytics eval live
before relying on it.

### 4.5 Semantic models and ontologies

Files under `semantic/` and `domains/<d>/semantic/` are Apache Ossie semantic models (YAML or JSON) and must
validate against the Ossie core schema of the version they declare, vendored at
`builtin/standards/ossie/schemas/ossie-<version>.schema.json` (OSS001, OSS002): `0.3.0.dev0` or `0.2.0.dev0`. A model that declares neither, and an inline metric, are checked against the version `profile.ossie`
pins. A model that declares a newer Ossie than this ctx vendors is not checked, and says so (OSS007, a warning): an older schema would report errors in a valid file. Where OSS007 does not run (it is not in `recommended-2026.11`), the model is checked against the pinned schema (OSS002). Either way `ctx deploy` does not publish it and lists it as unresolved. `ctx new` writes the pinned version. Files under `ontology/` and `domains/<d>/ontology/` are RDF 1.1 Turtle and must parse (RDF001; RDF002
when rdflib is not installed).

`ctx upgrade` moves `0.2.0.dev0` semantic models and inline metrics to `0.3.0.dev0` with `profile.ossie`: the
version line, `custom_extensions` renamed `nonportable_extensions`, each `data` string written as its mapping, and
each field a model's metric reads but its dataset does not declare added as the column of the same name (what the
metric read before; OSS006), the rest of the file as it was (a `data` string's own lines and comments become the
mapping's). When one cannot be rewritten in place, or would not validate as `0.3.0.dev0`, none moves, the pin
stays, a review item names it, and `ctx status` does not count the pin as out of date.

ctx reads an ontology's terms as DataHub's `rdf` source does: a SKOS Concept or an OWL Class named by a label
of three characters or more (`skos:prefLabel`, else `rdfs:label`) that is not also an ontology, a property or an RDFS Class, named
`urn:li:glossaryTerm:<host>.<path segments>`. `ctx deploy` does not publish them: that naming gives every term of one
`#` namespace the same URN, so publishing waits for DataHub's source to tell them apart.

**Metrics are Ossie, only.** A metric is defined in one place (DEF002), in Ossie's shape: in a semantic model, or
inline on the page that explains it (`metric:`, one Ossie `Metric`, OSS003). A model's metric `<name>` has the id
`metric:<domain>.<name>`, and `metric:<name>` when it has no domain: a company-wide metric in the conformed layer.
The id names the metric globally, whichever repo defines it. Its domain is the model's DATAHUB extension `domain`
(an inline metric: its page's domain, §4.1), else the domain folder it is in (`domains/<d>/semantic/`); a model
under `semantic/` with neither is conformed, in every repo. A declared domain `ctx.yaml` does not declare is DOM001;
one other than the domain folder's is DOM002 (a warning).
There is no ctx- or DataHub-shaped metric format.

**The DATAHUB extension.** What DataHub needs and Ossie does not model rides in Ossie's own extension point, a
`nonportable_extensions` entry with `vendor_name: DATAHUB` whose `data` is a mapping (OSS004). Other Ossie readers
ignore it. In Ossie 0.2.0.dev0 the extension point was `custom_extensions` and its `data` a string, which ctx reads
as YAML; ctx reads both.

| On | Keys |
|---|---|
| Metric | `display_name` (Ossie's `name` is an identifier), `owners`, `glossary_terms`, `upstream_datasets` (dataset URNs), `verified` (OKF's `{by, at}` or a list of them: a person's review of the metric, §7.9) |
| Dataset | `urn`, or `platform` and `env` (default `PROD`) with the dataset's `source` |
| Semantic model | `owners`, `glossary_terms`, `domain` (its metrics' domain, where its folder does not say) |

```yaml
metrics:
  - name: mau
    expression:
      dialects: [{dialect: SNOWFLAKE, expression: "COUNT(DISTINCT user_events.user_id)"}]
    ai_context: {synonyms: [MAU]}
    nonportable_extensions:
      - vendor_name: DATAHUB
        data:
          owners: [engagement-lead@example.com]
          glossary_terms: [engagement.active_user]
```

An Ossie `expression` is the measure, not a whole query; a worked query belongs in the page body or
`ai_context.examples`. **A metric is the model's or one dataset's.** A model's own metric (`metrics:`) may combine
datasets, and reads the fields they declare, named `<dataset>.<field>` (Ossie resolves those names as fields, not as
the table's columns; a dataset that declares no fields exposes nothing to it). A dataset's metric
(`datasets[].metrics`) reads that dataset alone: its fields by name, its table's columns as `source.<column>`. ctx
reads both the same way: each is `metric:<domain>.<name>`, with one home (DEF002), and publishes as a DataHub Metric
whose upstream is its dataset (a model's metric: the datasets its expression names). A model's metric naming a
field its dataset does not declare is OSS006 (a warning, selected in `rules:`).

**Starting one by hand** (§7.1). `ctx new metric <name> --domain <d>` adds the metric to the domain's semantic model
in `domains/<d>/semantic/`, and writes `<d>.yaml` when there is none. Without `--domain` it is the repo's one domain
when `ctx.yaml` declares exactly one; otherwise, or with `--conformed`, the metric is company-wide, in
`semantic/conformed.yaml`; `--model` names the model when there are several. `ctx new metric <name> --inline` writes a guide instead,
with `defines: [metric:…]` and the `metric:` block. `ctx new semantic-model <name> --metric <m>` writes another
model, one dataset per `--covers` table (named for the table, with its schema in front when two tables share a name). A
model of one table gets the metric on that dataset (reading `source.<column>`); one of several tables, on the model
(reading declared fields). `ctx new metric` adds to a model the same way: on its one dataset while the model has no
metrics of its own, else with them. A `0.2.0.dev0` model, which has no `source.<column>`, keeps its metrics on the model. The new metric has the expression `sql: TODO(expression)` and a DATAHUB
extension with its `display_name` and `owners: [TODO(owner)]`; a model with no `--covers` table has one dataset with
`source: TODO(database.schema.table)`. Both placeholders are NEW001 (a warning) until replaced, and `ctx deploy`
does not publish a metric whose expression is still the placeholder (it lists it as unresolved). `ctx new metric`
and `ctx new semantic-model` refuse a metric already defined (DEF002, exit 1).

### 4.6 Data contracts (ODCS, opt-in)

A repo whose `profile` names `odcs` keeps data contracts in the Open Data Contract Standard (ODCS) v3: one YAML file
per contract, under `contracts/` or `domains/<d>/contracts/`. In a repo that does not name it, `contracts/` is an
ordinary folder and nothing in it is read as a contract.

ctx reads a contract as DataHub's `odcs` ingestion source does: the same YAML reading, versions and JSON Schemas.
DataHub then also reads the contract into its own model; a contract it cannot read that way it skips, with a
warning.

- One YAML mapping per file (ODC001). Unquoted dates stay strings, and only plain decimals are integers (`0777`
  stays `0777`).
- `apiVersion` is a version DataHub reads, `v3.0.0` to `v3.2.0` (ODC002).
- The contract validates against the ODCS JSON Schema for its version (ODC003), vendored at
  `builtin/standards/odcs/schemas/`. A contract without `apiVersion` is checked against v3.2.0 and fails, since
  the schema requires it.
- Each contract has its own `id` (ODC004): DataHub names each `schema[]` entry's logical dataset
  `<id>.<schema name>`.
- A YAML file in any other `contracts/` folder, such as a team folder inside a domain that `ctx.yaml` does not
  declare (`domains/ads/teamx/contracts/`), is not read as a contract, so it is reported (ODC005) rather than left
  unchecked and unpublished. Move it to a read folder, or declare its folder as a domain. A file ctx reads as
  something else there (an eval) is not reported.

ODCS has its own trust and lifecycle fields (`status`); ctx reads the contract as written and adds no frontmatter
to it.

**Publishing.** `ctx deploy` hands each contract that `ctx check` passes to DataHub's own `odcs` source, which
builds what DataHub stores for it: per `schema[]` entry, a logical dataset on the `odcs` platform named
`<id>.<schema name>` with its schema and owners, assertions from `quality`, and a data contract. When the contract's
`servers[]` name the physical table, the source links that table to the logical dataset (`logicalParent`). A
contract with an error is not published and is listed as unresolved, with its rule. A contract removed from the
repo is removed from DataHub on the next deploy, as a page is.

**Environments.** DataHub's source links a contract's table under env `PROD`. A team whose tables are ingested
under other envs (one DataHub, `DEV` and `PROD` in the dataset URN) maps each `servers[].environment` its contracts
use to that env with `contract_envs` on the datahub target:

```yaml
publish:
  targets:
    - datahub:
        contract_envs: {dev: DEV, prod: PROD}
```

The environment is matched without regard to case, so two keys that differ only in case are DPL002. The env is one
DataHub has: DPL002 where acryl-datahub is installed (the `deploy` extra); without it, ctx deploy, which needs it,
refuses the contract. ctx deploy passes, for each contract, each of its servers with a mapped environment to the source as a `server_overrides` entry, so a server
named the same in two contracts can be `dev` in one and `prod` in the other. With the setting, a server whose
environment it leaves out is an error (ODC006), since its table would be linked under `PROD`. Without it, ctx reads
no env from `environment`, which ODCS leaves free text. DataHub's source links the table of a contract's first
server it can map to a platform, so a contract that lists a dev and a prod server is linked to the first only.


## 5. Evals

### 5.1 Format

`domains/<d>/evals/<slug>.yaml` or `shared/evals/<slug>.yaml`, schema `eval-v1.schema.json` (§5.2):

| Field | Required | Meaning |
|---|---|---|
| `apiVersion`, `kind` | should | `"1.0"` and `Eval`: the format version and what the file is (§5.2). Absent: 1.0. |
| `id` | yes | `eval:<slug>`. |
| `question` | yes | As a person would ask it. The only thing the answering agent sees. |
| `tier` | yes | `locked` (guards a launch; blocks), `candidate` (informs; never blocks), `retired`. |
| `grading` | yes | `query` (compare the agent's SQL to the reference), `number`, `both`, `answer`, `judge_only`. |
| `covers` | should | Ids the eval tests (`table:`, `guide:`, `metric:` …). How `ctx test` picks it (§8.1). |
| `reference_query` | for `query`/`both` | Inline SQL, or a `.sql` file name beside the YAML. Or a **list**: each item inline SQL or a `.sql` file name, each one accepted answer. |
| `reference_answer` | for `answer` | The expected answer, inline, or a **list** of accepted answers. With `query`/`both` it is read as the reference query, and a list's items as accepted queries. |
| `judge` | no | `none`: the eval has no judge condition, and the deploy adds no standard rubric. Absent: ctx's standard rubric. |
| `judge.guidelines` | no | The grading rubric. Absent: the standard rubric (`[EVAL_CRITERIA:v1]`, graded on the reference). A string, or a **list**: each item is one judge condition, a string (the rubric) or `{name, rubric}`; names are unique within the eval, and a name labels the item's result (§5.5). An item without a name has the name `None` wherever ctx hands items on (`meta["judge_items"]`, `Grade.items` names). |
| `criteria` | no | Assets the answer must reference: `{uses: table:…}`, `{references: urn}`; and must not reference: `{must_not_reference: urn}` (§5.6). |
| `eval_type` | no | `SQL` or `METADATA`, in any case (read as upper case); selects the judge's rubric family. Default from `grading`. |
| `owners` | should | Who owns the eval: its `owners`, else the entries CODEOWNERS gives its file (§7.8). Without an owner the eval never blocks (§8.2). |
| `snapshot_date` / `stable_source` | for value grading | Anchor so the expected value does not drift (EVL001, EVL002). Not for a METADATA eval (`eval_type: METADATA`): its answer is about the catalog, which does not drift with the data, so EVL002 does not report it. |
| `provenance.datahub` | no | The DataHub eval URN this eval is published as. Absent: the eval lives only in the repo. |
| `gate` | no | `shared` or `domain`: whose launch gate it counts toward. |
| `target_agent` | no | The agent URN the eval was written for. |
| `extra` | no | Any YAML. ctx keeps it as written and never reads it (§5.3). |

An eval with no reference is unwritten (NEW001; an error when `locked`). A list with one item is a list. EVL003 and
EVL004 (§7.6) check list items; a single string is checked by NEW001.

`ctx new eval` writes `tier: candidate` and the owner `TODO(owner)`; `--grading query` (default) writes
`reference_query`, `--grading answer` writes `reference_answer` (a metadata question) and today's `snapshot_date`.

**Every file a `reference_query` item names belongs to its eval**, whatever its name (`<slug>.sql`, `<slug>.2.sql`,
any other): a change to it is a change to the eval. That holds for selecting evals and `changed_in_pr` (§8.1), for
a change that touches only evals (the §8.2 baseline: the eval runs once on main), and for CHG001 (an eval edited
with the context it grades), as for a single `.sql` file. A `.sql` file no eval names belongs to none.

**Grading follows DataHub.** Each judge condition is given the answer and every accepted answer, and grades the
answer on its own; the eval passes when every condition passes. ctx's built-in `sql-match` judge, which grades an
answer the harness did not grade, passes when the answer's query matches any accepted query. A judge reads the
accepted answers from `EvalCase.references` (§8.4), in order; `EvalCase.reference` is the single reference (for a
list, the first accepted answer). `EvalCase.meta["guidelines"]` is a string (a list's rubrics joined by blank lines;
under `judge: none`, the empty string, which the summary does not describe as the standard rubric);
`meta["judge_items"]` holds the list, as `{name, rubric}`.

### 5.2 The eval file's version

Each eval file says which version of the eval format it uses, so ctx, an agent and a team's own harness (§5.3)
can tell which keys it may have and check it against the schema for that version.

**The header.** An eval file starts with two keys:

```yaml
apiVersion: "1.0"
kind: Eval
id: eval:daily-active-users
tier: candidate
question: How many distinct users had an event on 2026-06-01?
...
```

- `apiVersion` is the format's version, `"<major>.<minor>"`, as OKF numbers its versions (OKF §12). A minor only
  adds optional keys. A major changes when a file valid under one version is invalid, or means something else,
  under the next. It is a quoted string: unquoted, YAML reads `1.0` as a number and `1.10` as `1.1`.
- `kind` is `Eval`, capitalized like OKF's page types and ODCS's `kind: DataContract`. ctx reads it in any case.
- `apiVersion`, `kind` and `id` mean the same in every version, so a reader that cannot read a version can still
  say which eval a file is.
- The two come together: one without the other is SCH001.
- The version is per file; `ctx.yaml` holds none. A repo can hold files of two versions.

The header follows ODCS, which ctx reads (§4.6): `apiVersion` names the format's version, and `kind` names what the
file is.

**1.0** is the format of §5.1. A file with no `apiVersion` is read as 1.0. Below, v1 means any 1.x. The header
changes nothing `ctx test` grades or `ctx deploy` publishes: the definition, canonical form and digest (§5.7) are
the same with or without it.

**The schema.** `eval-v1.schema.json` (JSON Schema 2020-12) ships in the package with the other schemas. `ctx init`
copies it into the repo's `schemas/`, and `ctx upgrade` refreshes it. It lists every key v1 has
(`additionalProperties: false`): at the top level, and in `judge`, its items, `criteria` entries, `provenance` and
`suggested_domain`. `extra` holds anything. The schema accepts everything ctx reads: a number answer, an empty
`judge` or answer key, an id or `domain` that is not a slug, and the header in any spelling, which EVL007 rewrites.
`ctx check` reads the header first, then checks the eval against the package's schema for that version. A newer
minor is checked with unknown keys allowed (EVL006 warns instead). A version ctx does not read is not checked
against any schema (EVL006). The repo's copy is for editors and other tools. A key the schema does not list is
EVL005. Any other failure is SCH001, with the version first in the message (`eval 1.0: judge/guidelines/0: ...`),
as ODC003 names the ODCS version. A file with no header is checked against the looser `eval.schema.json`, which
also ships: SCH001 there is only a failure `eval.schema.json` reports, with its message (a missing required key, a
`tier`, `grading`, `gate` or `covers` value it does not allow). A v1 failure it does not check (a `question` that is
not a string, `judge: "Be strict"`, a number `title`, a mapping `reference_query`, an `eval_type`, `criteria` or
`provenance.datahub` v1 does not allow) is an EVL007 warning that names the key: adding the header would make it
SCH001, so the fix does not add the header until it is fixed. A failure only `eval.schema.json` reports (a
single-string `owners`, a bare `suggested_domain` slug) is no failure: v1 accepts it.

**Unknown keys.** In a file with the header, a key v1 does not have is an error (EVL005). ctx would ignore it, and
an ignored key in an eval changes what is graded or published without anyone seeing it. In a file without the
header, EVL005 is a warning. A team's own data goes under `extra` (§5.3), the one place ctx neither reads nor
checks. Keys starting with `x-` are not extensions. They are unknown keys like any other, so a team's data has one
home.

**Which version ctx reads.** A YAML file is an eval when its `kind` is `Eval` in any case, or when it has no `kind`
and its `id` starts with `eval:` (§4.1).

| The file | Read as | `ctx check` | `ctx test` | `ctx deploy` |
|---|---|---|---|---|
| No header, `id: eval:…` | 1.0 | EVL007 (warning), also for a v1 failure `eval.schema.json` did not check; SCH001 only as `eval.schema.json` reported it | runs it | publishes it |
| `apiVersion: "1.x"` that ctx knows, `kind: Eval` | that version | checked against that version's schema | runs it | publishes it |
| `apiVersion: "1.x"` newer than ctx knows | 1.x, best effort | EVL006 (warning), saying to upgrade ctx; unknown keys are not errors | runs it | publishes it |
| `apiVersion` 2 or later, one that does not parse, or a `namespace/version` ctx does not know | not read | EVL006 (error), naming the version and saying to upgrade ctx | lists it as not run, with why: never a pass or a fail | writes nothing to its DataHub eval and never retires it; lists it as `not_read` |
| A `kind` other than `Eval` with an `eval:` id | not an eval | EVL006 (warning): not read as an eval | not run | not published, never retired |

An eval ctx cannot read degrades, and the run goes on: `ctx check` fails on it, which is the check that guards the
pull request, and every other eval is tested and published as usual. The deploy reads the eval's `id` and leaves
the DataHub eval with this repo's marker for that id as it is: it hands the ids of the evals it cannot read to the
hook that publishes evals (`DeployContext.evals_not_read`), which writes nothing to them and never retires them.

**Identity and naming.** `id` is the eval's identity: unique in the repo (SCH002), `eval:` and a name. The name
should be a slug of lowercase letters, digits, `-` and `_` (`ctx new eval` writes `-`, `ctx import evals` writes
`_`). v1 does not require it. The file should be `<slug>.yaml`, beside the `.sql` files it names (§5.1), in the
folders of §2. ctx does not require that (§2.2). The id leads to the DataHub URN as §5.6 says:
`provenance.datahub`, else the eval with this repo's marker for the id, else a new eval. Moving or renaming the
file keeps the eval. Changing the id publishes a new DataHub eval and retires the old one, whose run history stays
with it.

**Found from ctx.** `ctx explain evals` is a topic (§2.3, rule 3): the format, the header, each key, `extra`, and
where the schema is. `ctx explain evals --json` carries the schema as `schema`, so an agent with only the installed
package can check a file against it.

**Writers.** `ctx new eval` and both imports (`ctx import evals`, from DataHub and `--from`) write the header as the
file's first two lines (§7.3.3, §7.3.4). A file under `--from` that already has `kind: Eval` is a ctx eval, not a
definition: it is skipped, with "already a ctx eval: copy it into the repo". The `--map` file takes no header: it
is input to one command, not a file the repo keeps.

**Adding the header.**

- `ctx check --fix` (EVL007, safe) inserts the two lines at the top of each eval that has no header, quotes an
  unquoted `apiVersion` and writes `kind` as `Eval`. It edits text, and does not rewrite the YAML, so comments, key
  order and `extra` stay byte for byte. It adds a header only to a file with no EVL005 or SCH001 finding, since the
  header would turn EVL005's warnings into errors. For any other file, the finding says to fix those first. It writes
  the header only where the repo runs EVL007 and the file does not ignore it (`ctx_ignore`).
- `ctx upgrade` does the same for every eval, and lists the files it could not change as `todo`.
- A repo with no header on any eval is valid.

### 5.3 `extra`: what ctx carries but does not grade

A ctx eval tests context: a question asked of DataHub's agent, graded on its answer or its SQL against the accepted
answers and the judge items. ctx carries checks of a plugin's or an agent's behaviour (a regular expression over
the reply, a tool that must be called, a skill that must be used) but never runs them; they stay with the team's
own harness, in `extra`.

`extra` holds what the source format had that ctx does not grade: regular-expression graders, "tool used" and
"skill used" graders, a number of runs, the source format's own fields. (It is not `harness`: an eval harness is a
plugin, §8.4.) ctx copies it into the eval on import, keeps it byte for byte through `ctx check --fix`, `ctx
upgrade` and every other command that rewrites the file, never publishes it to DataHub, never hands it to a plugin
(`EvalCase` has none of it), and never reports a finding about its content. A team's own harness reads the eval
file and `extra`; ctx's grading is the same with or without it.

### 5.4 Where an eval's definition comes from

An eval **with** `provenance.datahub` runs by that URN, with the definition DataHub holds. An eval **without**
it (one written in the repo and not yet published) runs from its YAML: ctx builds the definition (question,
reference, rubric, in DataHub's EvalDefinition shape) and hands it to the harness with the eval (§8.4), under
the URN `urn:li:eval:local-<slug>`. `ctx test --evals-from repo` runs every eval from its YAML, so git is the
only source of evals. Either way the harness and the grader are the same, and `ctx test` writes nothing to
DataHub. A pull request's new or edited eval is not in DataHub yet, so `ctx test` keeps running it from the YAML
even when `ctx deploy` publishes evals (§5.6).

### 5.5 Results per judge item

Each judge item is graded on its own (§5.1), so its result is reported on its own. A grade may carry one result
per judge item (`Grade.items`: a list of `{rubric, result, note}`, one per `LLM_JUDGE` condition of the definition
graded, in its order; `rubric` is the condition's guidelines; `result` is PASS or FAIL as for the grade). An
`ASSET_REFERENCE` verdict is not a judge item. ctx names each result by the eval's item whose rubric it was graded
on (whitespace aside), since DataHub's definition can order or word its conditions unlike the YAML; a result whose
rubric matches no item or several, or that another result shares, is `item <n>`, n its position among the
grader's items. Position alone never names one. ctx writes each as `{name, result, note}`. `results.jsonl` writes
the items on each try as `items`; `verdicts.json` and `ctx test --json` carry each eval's items per side (the try
that matches the side's majority); and the summary's block for each eval lists each item's pass or fail on main and
with the PR.

A try that errored carries no items (it was not graded), and a grader that gives none leaves `items` empty: the
eval's result stands alone. The summary's answers block for an eval opens with a table, one row per item
(`Judge item | main | this PR`); an eval with a single unnamed item gets none, since its item's result is the
eval's; a caption says the results are those of the try each side shows. DataHub Cloud's harness fills
`Grade.items` from DataHub's per-condition verdicts.

### 5.6 Hosted evals (`ctx deploy`)

On DataHub Cloud, `ctx deploy` publishes the repo's evals as DataHub's hosted evals, after the pages. DataHub then
runs them on its own schedule and keeps their run history; the repo stays the one place an eval is defined and
reviewed. The datahub target's `evals` setting turns it on or off: `true` (the default) or `false`. Anything else
is DPL002. `false` stops publishing and leaves DataHub's evals as they are, the ones published before included.

ctx builds each eval's definition and hands it to a deploy hook that declares it handles `evals` (§8.4); DataHub
Cloud's plugin for ctx is that hook. With no such hook installed, the deploy publishes the pages and says, in one
line, that the evals were not published (`evals_skipped` in the JSON). With the hook on a DataHub that has no
hosted evals, the hook says so (`skipped`). Neither is an error.

**Privileges.** The deploy token needs the Manage Evals platform privilege (to create, update and retire evals),
Edit Owners on evals (a policy made with `datahub graphql`, since DataHub's policy screen has no Evals type), and
view access to users, groups and evals, to look owners up. Owners are added from an eval's own `owners`, else from
CODEOWNERS (§7.8); an entry that names no DataHub user or group needs no privilege. With `evals` unset or `true`,
a token without Edit Owners on evals fails the deploy (exit 3). When `evals` is unset and the token cannot manage
evals, or is refused looking up or reading owners, the deploy warns and publishes the evals without owners; with
`evals: true` it fails (exit 3). With `evals: false` nothing is checked. The deploy asks first, as `ctx doctor`
does, so a privilege DataHub says is missing stops it before anything is written; one DataHub cannot answer for
beforehand (Edit Owners on a DataHub instance with no eval yet) fails it after the pages.

**Domains.** An eval belongs to a domain: its `domain` (`domain:<slug>` or the slug), else the domain whose folder
(ctx.yaml `domains.<slug>.path`) holds the file; a `shared/` eval belongs to none. The deploy puts it in the DataHub
Domain that domain links to in the identity map (§6.1, `ctx reconcile --write`). Like owners, the Domain is
compared on every deploy, an otherwise unchanged eval included: an eval set to another Domain in DataHub is put back
(git wins), and one with no domain is left as it is. Only the catalog `domains` aspect is written, never the eval's retrieval scope,
which would change what it is graded on. Setting a Domain needs Edit Domain on evals (`EDIT_DOMAINS_PRIVILEGE`, or
Edit Entity); it is optional: a domain linked to no DataHub Domain, a token without the privilege, or one refused
reading Domains is a warning and the evals still publish. `ctx doctor` reports the privilege as a note (`pending`,
§8.4), with the grant to make, never as a failure. The domain is the one a page in the same folder would have
(nested domains, and an undeclared `domains/<d>/` folder, included). Unlinked domains are one warning per domain.

**Mapping.** ctx builds the definition `ctx test` grades a repo eval with (§5.4), so DataHub and the pull request
grade alike:

| Eval field | DataHub eval |
|---|---|
| `question` | `question` |
| `reference_query` (the `.sql` file read), `reference_answer` | `referenceOutputs`: each accepted answer is one entry, in order: the `reference_query` items, then the `reference_answer` items. Only an eval whose `reference_query` and `reference_answer` are both single strings joins them into one output; when either is a list, each item is one output. |
| `judge.guidelines` | one `LLM_JUDGE` condition per item, in order, with the item's rubric as its guidelines (the name is not published); a single string stays one condition. Absent: ctx's standard rubric (`[EVAL_CRITERIA:v1]`). `judge: none`: no `LLM_JUDGE` condition. |
| `criteria` | one `ASSET_REFERENCE` condition after the judge conditions: `uses: table:…` (the table's dataset through `sync.table_dataset_urn`) and `references: urn` its `mustReference`, `must_not_reference` its `mustNotReference`, each in the order written. One that names nothing is listed as a warning and left out. |
| `eval_type`, else `grading` | `evalType`: `SQL` for `query`/`both`, else `METADATA` |
| `provenance.name`, else `title`, else the `id` as words (`eval:weekly-active-users`: `Weekly active users`; `eval:nested_fields_count`: `Nested fields count`). One rule for every eval: an eval DataHub holds (or an imported file that names it) keeps its name; any other is named by its `title`, else its id. Not its question, which can repeat, span lines and change. | `name` |
| `description`, else `provenance.description` | `description`, followed by ctx's marker (below) |
| `target_agent` | `agentUrn`, at creation. DataHub fixes an eval's agent when it is created; a later change is a warning. |
| `owners` | owners (technical), added and never removed, as §7.8 says for evals. |
| `tier` | `locked` and `candidate` publish alike (DataHub has no blocking tier); the tier is written in the marker. `retired` is not published, and retires the eval this repo published. |

Not mapped: `covers`, `gate`, `snapshot_date`, `stable_source`, `suggested_domain`, `extra` (DataHub has no field for
them). A new eval is `NATIVE` (DataHub answers and grades it); an existing eval keeps its executor, origin and agent.

**Identity.** `createEval` mints the URN, and `ctx deploy` runs in CI on `main`, where it cannot commit the URN
back. So the last paragraph of each published eval's description is a marker: `ctx: published from <owner>/<repo>
as <eval id> (tier <tier>; <path>; digest <digest>). …` (the digest: §5.7). An eval's DataHub URN is, in order:
`provenance.datahub` (an eval imported with `ctx import evals` is updated in place, and gains the marker); else the
eval carrying this repo's marker for its id; else a new eval. An eval carrying another repo's marker is never
written. A marker removed in DataHub disowns the eval: the repo publishes a new one and leaves that one alone.

**Removal.** An eval whose marker names this repo, but that the repo no longer has (or now has as `tier:
retired`), is retired: soft-deleted, so it leaves DataHub's evals and its runs, and its run history stays
(reversible). Evals made in DataHub carry no marker and are never touched. When DataHub holds several evals
with this repo's marker for one id, the oldest (by created time, then URN) is the eval and the newer copies are
retired: DataHub's eval listing lags by seconds, so a deploy right after another (or two at once) can create a
copy, which the next deploy retires. A run that would retire more than `--max-retire` evals writes no
eval and fails (exit 1, after the pages).

**Unchanged evals are not written**: the name, description, question, type, references and conditions are
compared with DataHub's (§5.7), so a second deploy writes nothing. A changed field, including one edited in
DataHub, is written back from the repo: git wins, as for pages. `--dry-run` says what it would create, update and
retire. `--check` compares them and reports the ones edited in DataHub before a deploy overwrites them (§5.8).

### 5.7 Comparing an eval with DataHub's

The deploy's "unchanged evals are not written" (§5.6), `--check` and the drift check (§5.8), and the import's
disagreements (§7.3.4) compare the canonical form `deploy_evals.canonical` gives:

- `name` and `question` as they are; `evalType`, a null one read as `SQL`; `description` without ctx's marker,
  and without leading or trailing whitespace (the deploy publishes it stripped).
- `referenceOutputs` in order, each without trailing whitespace (a `.sql` file ends in a newline DataHub's answer
  may not have). Files keep their text as it is. A deploy publishes a `.sql` file's text without its trailing
  newlines, so an imported answer goes back to DataHub exactly as it came; one published with the newline before
  compares equal and is not rewritten for it.
- `conditions`: the `LLM_JUDGE` conditions in order, then one `ASSET_REFERENCE` with every condition's
  `mustReference`, then `mustNotReference`, in order, without repeats. Requiring assets in one condition or several
  grades alike, so the grouping and where asset conditions sit among the judges do not count. Null guidelines read
  as the empty string.

`deploy_evals.digest(definition)` is the SHA-256, in hex, of the canonical form as JSON (`json.dumps` with
`sort_keys=True`, `separators=(",", ":")`, `ensure_ascii=False`, encoded as UTF-8); `DeployEval.digest` is the
digest of its definition. DataHub's eval and the repo's have the same digest exactly when they compare equal.

**What a deploy writes.** A deploy writes an eval when its canonical form differs from DataHub's, or when the
marker it would write (§5.6, with the digest) differs from the one DataHub's description ends with: a marker-only
update, reported as such (`marker`). `deploy_evals.marker(e, owner_repo)` builds the marker, and
`deploy_evals.changes(current, e, owner_repo)` gives the fields a deploy writes, `marker` included; `--check` and
the drift check compare the canonical form only, so a marker-only update is never an edit made in DataHub.

**The round trip.** For any eval DataHub holds whose conditions are `LLM_JUDGE` and `ASSET_REFERENCE`, `ctx import
evals` then `ctx deploy --dry-run` reports at most a marker-only update to it (the marker an imported eval gains on
its first deploy, §5.6), and a second deploy after that one reports nothing: the definition ctx builds from the
imported files has DataHub's canonical form and digest. Outside the round trip: the agent, origin and executor
(fixed when DataHub creates the eval); owners (added, never removed, §7.8); and the grouping and position of asset
conditions, null `evalType`, null guidelines and the description's surrounding whitespace, which the canonical form
reads as above.

### 5.8 Edits made in DataHub

Git still wins: a deploy writes the repo's eval over an edit made in DataHub (§5.6). The edit must not be lost
silently, so `ctx deploy --check` compares evals, and the hourly drift check (§7.7) reports them before the next
deploy overwrites them.

**Telling an edit in DataHub from a change in the repo.** The marker (§5.6) carries the digest of the definition
published (`DeployEval.digest`: SHA-256 of the canonical form, §5.7), as a page's published hash does. A DataHub
eval whose canonical form no longer has the marker's digest was edited in DataHub. A repo eval whose definition no
longer has it, while DataHub's still does, changed in the repo and is not deployed yet: listed
(`not_deployed_evals`), not counted, as for pages. A change only to what the marker itself says (tier, path) is
neither. An eval changed in both places (DataHub's no longer has the digest, and the repo's differs too) is edited
in DataHub, and every field that differs from the repo's is listed as edited there. An eval that has no marker
(matched only by `provenance.datahub`) and that differs from the repo's cannot be told apart: it is listed
(`unknown_evals`, as pages' `unknown`), not counted and not in the drift issue as an edit; the issue says in one
line how many cannot be compared until the next deploy records a digest.

Not deployed also lists the evals the repo adds (not in DataHub yet) and the ones it removed or retired that
DataHub still has. An eval imported from DataHub (`provenance.datahub`) that DataHub no longer has was deleted
there (`deleted`), and an eval DataHub holds without a marker, with a repo eval's name and question, had its
marker removed there (`marker`, the deploy would publish a second one): both are edited in DataHub, and counted.
An eval this repo published and DataHub then deleted cannot be seen (DataHub lists no deleted eval): it shows as
one the repo adds.

**`--check`** runs each deploy hook that handles `evals` as a dry run, which reads DataHub and writes nothing (the
one hook `--check` runs, §7.7). The hook returns `DeployHookResult.edited_in_datahub` (each repo eval edited in
DataHub, with the fields that differ: `name`, `description`, `question`, `evalType`, `referenceOutputs`,
`conditions`, or `deleted`, `marker` as above), `DeployHookResult.not_deployed` (repo evals changed and not
deployed yet), `DeployHookResult.no_baseline` (the evals it cannot tell) and, optionally,
`DeployHookResult.edited_values` (per edited eval, DataHub's value of each field that differs, in canonical form).
The check hands the hook the evals without owners, so it looks none up. With no hook that handles evals
installed or loaded, the check says the evals were not compared; a hook that skips (a DataHub without hosted
evals, a token that may not read them) is listed as `evals not compared: <why>`. Neither changes the exit.
`--check` lists them under the pages, one line per eval (`<path> (eval: <fields>)`); puts them in the JSON as
`edited_in_datahub.evals` (eval path to fields) and `edited_in_datahub.not_deployed_evals` (apart from the pages'
`not_deployed`); counts the edited ones toward exit 1; and writes them in the drift issue, one line per eval with
its fields (DataHub's values shown only where `drift_diff` allows, as for a page). With `--diff`, or in GitHub
Actions, `edited_in_datahub.diff` carries each eval's entry beside the pages', marked `eval: true`. A hook that
fails during `--check` is a check that could not finish: exit 3. `--check` compares the evals only when the target
publishes them: with `evals: false`, or under `deploy: dry_run` (which compares nothing, §7.7), it compares none,
since a deploy would write none and DataHub's evals carry no marker to tell an edit made there from a change in
the repo.

`write_back` brings edits made in DataHub back to git for pages (§7.7), not for evals.

## 6. DataHub identity

### 6.1 The identity map

`.ctx/datahub.yaml`, written by `ctx reconcile --write` (and, for a page it adopts, `ctx import datahub`), reviewed
in pull requests:

```yaml
version: 1
tenant: https://<tenant>
publish: {connector: github-documents-cloud, repo: <owner>/<name>}   # DataHub Cloud's GitHub documents connector
pages:
  <path relative to the context root>:
    urn: urn:li:document:…        # the document this page publishes to
    identity: backlink | adopted | new
    supersedes: [{urn, title, match}]   # copies: hidden by ctx test, unpublished at cutover
    review:     [{urn, title, match}]   # possible copies: the owner moves each to supersedes or keep
    keep:       [{urn, title}]          # decided not a copy; never proposed again
skills:                               # optional (§11.5)
  skill:<name>: {urn: urn:li:agentSkill:…}   # pins the agentSkill a skill publishes to
domains:                              # each repo domain's DataHub Domain (below)
  finance:         {urn: urn:li:domain:7f3c…, match: name}
  finance.revenue: {urn: urn:li:domain:a91e…, match: name}
```

`publish.repository_urn`, when set, names the DataHub repository entity of the git repo: a skill's
`sourceRepository` carries it (§11.5).

`identity`: `backlink` keeps the connector's URN; `adopted` keeps an existing DataHub document's URN (cutover
stamps the connector's source id on it); `new` lets the connector mint one at cutover. `ctx deploy` publishes a
`backlink` or `adopted` page onto its `urn`, so the page replaces that document rather than publishing beside it;
any other page publishes to the connector's URN for its file. `ctx import datahub` records each page it adopts as
`identity: adopted` with the document's URN, unless the map's `tenant` is another DataHub than the one it read the
document from (the page then publishes as a new document), the map already gives that URN to another page, or
lists it under a page's `supersedes` or `review` (each said in a note). A later `ctx reconcile --write` adds an
entry for each page the map lacks whose document it found (`backlink` or `adopted`), by the same rules: not when it
read another DataHub than the map's `tenant`, nor for a document the map gives another page or lists as a copy, which
would make deploy refuse the map (each said in a note). A page adopted and moved before
its first commit keeps its entry through `ctx check --fix`, which finds it by its `source:` (IDN001). `ctx reconcile --check`
exits 1 when DataHub holds a copy the map does not account for; run it on a schedule. A document published from
another git repo, such as another context repo on the same DataHub instance, is out of scope and never a copy: that repo
retires it.

`ctx reconcile`'s report says first what needs action (copies to retire, possible copies for owners to decide,
DataHub documents worth adopting), then what is for information. It squares its page count with what `ctx deploy`
publishes, and notes the DataHub document kinds `adopt.subtypes` and `adopt.ambient` leave unclassified (nothing
happens to those documents).

**Domains.** A repo domain is linked to a DataHub Domain by URN, never by name. DataHub domain URNs are usually
generated ids, and the same domain has a different URN on each DataHub instance, so the URN lives in the identity
map, not in `ctx.yaml`.

- **`ctx reconcile`** keeps each `match: name` link whose Domain is still there (under the same parent), so a
  link once made is not dropped when a name changes. A domain with no link matches a DataHub Domain by name: its
  `name` exactly, trimmed and ignoring case; when none matches exactly (or no `name` is declared), its name or slug
  ignoring case and punctuation, and a match found that way is linked with a note naming the Domain, for a person
  to check. A top-level domain matches only among DataHub's top-level Domains (no parent domain; a DataHub that
  cannot say is asked without it), a nested one only among the children of its parent's match. More than one match
  is listed with the URN of each. `--write` records matches (`match:
  name`). A domain with no match, or more than one, is listed as `unmatched` and becomes a `todo` (`review`); an
  owner sets its `urn` by hand (`match: manual`), which reconcile then keeps.
- **`ctx init --from-datahub`** records the URNs of the domains it reads.
- **`ctx deploy`** sets the DataHub `domains` aspect of each document from the page's domain (§4.1), and of each
  Metric and Semantic Model from its model's domain. DataHub holds one domain per entity: a page in
  `finance.revenue` names the Revenue domain, whose parent is Finance. A domain with no URN in the map is listed as
  `unresolved` and nothing is set. Shared pages get no domain.
- **ctx never creates, renames or moves DataHub Domains.** They are governance objects with their own owners. A
  repo domain DataHub lacks is reported; an admin creates it, and the next `ctx reconcile` picks it up.

A repo retires by saying so in its own map, at the top level:

```yaml
moved_to: <owner>/<name>   # the repo that took over; its pages live there now
retired: true              # or: done, with no successor (moved_to implies it)
```

With either set, `ctx deploy` publishes nothing and sets every document the repo's connector published (URNs
under `github.<owner>.<name>.`, folders and the repo root included, except a document that records a different
`github_repo`) to UNPUBLISHED. It is reversible, idempotent, honors `--dry-run` and `--max-retire`, and refuses a
repo that still has pages to publish. A run that finds no pages without the declaration still fails: an empty
checkout is likelier to be a mistake than a decision, and DataHub's stale removal will not act on one. Retire
the repo's deploy workflow after the run.

### 6.2 URN resolution

A page's document URN is, in order: its identity-map `urn`; for a table page, `sync.table_document_urn`; else the
URN the GitHub documents connector mints for the file (`github.<owner>.<repo>.<path without extension>`, with a
16-hex-digit hash suffix, as the connector computes it).


### 6.3 Edits made in DataHub

Git is the system of record only for edits made in git. An edit made in DataHub (the UI, or the MCP tools
`update_document`, `save_document`, or an approved `propose_document_edit`) changes the DataHub document at once
and opens no pull request. `ctx deploy` puts the repo's version back, and `ctx deploy --check` reports the edit
without writing (§7.7, requirement 2); with `write_back` set, DataHub's sync-back brings edits back to the repo as
pull requests (§7.7, **Write-back**). Without `write_back`, change governed pages in git.

## 7. The `ctx` CLI

### 7.1 Commands

| Section | Command | Does | Network |
|---|---|---|---|
| Author | `ctx new <kind> <name>` | Creates a page or eval at the right path with frontmatter that passes `ctx check`. Kinds: guide, table, eval, decision, runbook, routing, policy, metric, semantic-model (§4.5), skill (§11.2); an eval as §5.1 says. Exits 1 if the file exists. | none |
| | `ctx check [PATHS]` | Static checks (§7.6). PATHS limits the report to those files or folders; `--fix` applies safe fixes, `--changed` checks only branch-changed files, `--strict` fails on warnings (§7.6). | none |
| | `ctx test` | Static tests, then the evals (§8), through an installed eval harness (§8.4). `--static`: the static tests only, offline. `--dry-run` lists the evals it would run, offline. | what the harness needs |
| Inspect | `ctx status` | Checks, the branch and its affected evals, untested pages, copies, tooling, access, and `next`/`todo`. A domain page is a `todo` ("name the domain's owners") only when it has no owner as the deploy reads them (§7.8). | none |
| | `ctx explain [RULE]` | A rule's why, fix and a before/after example; also topics (§2.3). | none |
| | `ctx plugins` | The installed eval harnesses, judges, checks and reporters (§8.4), and whether each can run here. Exits 1 when one failed to load. | none |
| Adopt | `ctx init` | A new repo, or `context/` with `--embedded`, written in OKF and each `--standard` (§2.1), whose merges to `main` only dry-run until the team says otherwise (§7.7). It can also create the GitHub repo, set CI's secrets and protect `main` (§7.2). | optional |
| | `ctx import guides\|datahub\|evals\|<importer>` | Brings in existing content as pages and evals: Markdown files, documents that live only in DataHub, evals, or an importer plugin's source (§7.3). | DataHub (`datahub` and `evals` read it; `guides` only to look up the tables its pages name) |
| | `ctx reconcile` | Builds the identity map (§6). Reads DataHub, never writes it. | DataHub |
| | `ctx cutover plan` | The admin steps that make git the source of truth in DataHub. | DataHub |
| Publish | `ctx doctor` | Whether the DataHub token can do what `ctx deploy` will do for this repo, asked of DataHub; writes nothing (§7.10). Says when merges only dry-run (`deploy: dry_run`). Outside a context repo it checks the token alone. Exits 3 when something is missing or could not be checked. | DataHub |
| | `ctx deploy` | Publishes the pages to DataHub with DataHub's GitHub documents source, read from the clone (§7.7). `--dry-run`; `--on-merge` does what ctx.yaml `deploy` says a merge does; `--check` (`--diff` shows what differs). | DataHub |
| Maintain | `ctx upgrade` | Moves pages, `ctx.yaml`, `AGENTS.md` and workflows to this ctx's profile (§9), and Ossie `0.2.0.dev0` models to `0.3.0.dev0` (§4.5). `--dry-run`, `--stat`. Idempotent. | none |
| | `ctx standards list\|add\|remove <name>` | The standards the repo is written in (§2.1). `add` pins one and writes its starting folders; `remove` unpins it and leaves its files. `--dry-run`, `--json`. Idempotent. | none |

Commands that read a repo take `-C <dir>`; every command
takes `--json` except `ctx reconcile`, `ctx import datahub` and `ctx cutover plan`.

### 7.2 `ctx init`

`ctx init` writes a new repo, or `context/` with `--embedded`, in OKF and each `--standard` (§2.1). Its ctx.yaml
sets `deploy: dry_run` (§7.7): merges to `main` only dry-run until the team sets `merge`. Options: `--from-datahub`,
`--table-platform` (§3), `--github`, `--set-secrets`, `--protect`, `--dry-run`, `--json`.

**Files.** Init commits only the files it wrote, adding ones `.gitignore` matches anyway (`git add -f`, with a
warning). An existing file is rewritten only with `--force`, and only when it is tracked, unchanged since HEAD and
last committed by ctx init (with `--embedded`, never); a missing ctx file is recreated only when git shows it never
existed in the repo, and a note says how to restore one the team deleted or moved. A repo whose ctx.yaml (one ctx
wrote: a mapping with `profile`, `layout`, `domains`, `sync` or `publish`) is under `context/` needs `--embedded`,
and one with such a ctx.yaml at its root must not have it (exit 2); another tool's `ctx.yaml` does not count.

**Secrets.** `--set-secrets` stores CI's secrets, and on DataHub Cloud also the variables the evals need (§8.4). It
stores the token init runs with, so that should be a service account's, and init notes who CI will deploy as when
DataHub does not mark that user a service account (§7.10). With no datahub target nothing is checked or said.

**GitHub.** `--github` pushes only what init itself committed: with no origin it creates the private repo; it
pushes to `main` only when the remote has no commits and the local history is init's own; it skips the push when
the remote's `main` already is the local commit; otherwise (and always with `--embedded`) it pushes nothing and
says what to push. An origin, push URL or host that is not that github.com repo stops it (exit 3). `--protect` acts
only once `main` is on GitHub: a repo init created gets the whole rule, an existing rule is only added to, and a
refusal is a warning with what to set by hand.

**Running again.** Re-run with `--set-secrets` or `--protect` (no `--force`) on a repo init already made (its
ctx.yaml exists, `--embedded` or not) whose `origin` is the `--github` repo, init only sets or refreshes the
secrets and variables (`--set-secrets`) and main's protection (`--protect`; alone, it needs no DataHub credentials
and stores no token): it writes and commits nothing, and pushes only when the remote has no `main` yet (as a first
init would), asks DataHub for no domains, its `steps` say so, and a note names the options it ignored (`--name`,
`--domain`, `--from-datahub`, `--table-platform`, ...). Without that origin it runs as a first init does, creating
and pushing the repo.

**Exit codes.** 3 on credentials, git or gh, 1 when existing files differ from what ctx would write, 2 on a usage
error.

### 7.3 Imports

`ctx import` brings existing content into the repo: Markdown files (`guides`, §7.3.1), documents that live only in
DataHub (`datahub`, §7.3.2), evals from DataHub or from files (`evals`, §7.3.3, §7.3.4), and an installed importer
plugin's source (`<importer>`, §7.3.5). Each import (`guides`, `datahub`, `evals`) stages the files it writes with
`git add`, those files only, when the repo is a git repo, so `git mv` moves them at once, and says so. An
importer plugin commits to its snapshot branch instead, never to the working tree.

#### 7.3.1 `ctx import guides`

**What it reads.** The `.md` files under `--path` (default `guides`; relative to `--from`, `.` for the whole
checkout, or absolute inside it), bodies byte for byte. A subfolder is a domain, except one named for a page type,
which gives the type. The type is `--type` (Table, Guide, Routing, Decision, Runbook, Policy), else the source's
`type:`, else that folder, else Guide; the pages typed Guide by default are listed.

**Where a page lands.** Each page lands where `ctx new` puts its kind; two files that would land on one page get
their domain in front of the name and id (`runbooks/finance-restart.md`, `runbook:finance-restart`).

**`migrated_from`** is `<owner/name>/<repo-relative path>@<commit>`: the commit where the checkout's HEAD meets its
default branch (`origin/HEAD`, else `origin/main`, `origin/master`, `main`, `master`; HEAD when it has none), so
with `--from .` on a setup branch the commit is one the default branch has, not ctx's own; a file the default
branch does not have as imported (changed on the branch, or never committed) gets no `@<commit>`, with a note.

**Already imported and conflicts.** A source a page in the repo was already imported from (by its
`migrated_from`, ignoring the commit, wherever the page is) is skipped as already imported; `--force` re-imports it
over that page, in place, with a note when ctx would now place it elsewhere. A destination taken by a page this
import did not write, or by another file of the same run, is a conflict: the file is skipped and the run exits 1
(`--force` overwrites a page this import did not write). Two sources with one page name are expected, so the run
ends with a `note:`, not an error: how many files were not imported, and to merge each into the page that is there
by hand (`--json`: `ok` false and `error`). `--rename-on-conflict` (or `--suffix <s>`, which implies it) imports
such a file beside that page instead, as `<name>-<suffix>.md` with its own id and a note to merge the two (the
suffix defaults to the `--source-repo`'s name; a number follows it when that name is taken too); a Table page keeps
its conflict, as its id names the table.

**Tables.** The tables a text names are its `db.schema.table` names: in upper case or in backticks anywhere, in
lower case inside SQL blocks and the first heading, and in lower case anywhere else (`order_db.sales.orders` in a
sentence) only when DataHub has the dataset, since a dotted word in prose may be anything; such a name DataHub
lacks is neither covered nor listed. Its `covers` are the ones DataHub has. A written page whose text names tables
DataHub has no dataset for lists them in a note, as they are left out of its `covers` (`ctx import datahub` says
the same). After writing, the pairs of pages of one kind that cover the same tables (OVL001, §7.6), where this
import wrote one of the two, are listed in a note: a possible duplicate, never an error.

**Files left out.** Every file left out is reported with why (not Markdown, empty, a README, agent instructions, a
listing name OKF reserves (`index.md`, `log.md`), a hidden file or folder, the context root when it sits under
`--path` (reported once, not walked), unreadable, frontmatter is not valid YAML (a value YAML cannot read, such as
the date `2024-13-45`, included), frontmatter is not a YAML mapping, already imported, conflict); `.git` is not
walked, and git's own files (`.git`, `.gitkeep`, `.gitignore`, `.gitattributes`, `.gitmodules`) are not reported.

**Ids.** Every id is unique across the repo, and a page's id stays once imported. A re-import in place keeps the
page's id; when the kind changes (`--type Runbook` over a Guide) the prefix follows it and the name stays
(`guide:restart` -> `runbook:restart`), with a note and a `todo` item (`kind: edit`) on each page or eval whose
`related`, `depends_on`, `decided_in`, `superseded_by`, `covers` or `applies_to` names the old id. A new page whose
id another page already has (in the repo or in this run) gets its domain in front (`guide:mkt-x`), else a number
after it; a Table id already taken is a conflict, since two pages cannot describe one table. A page in the repo
whose frontmatter cannot be read is noted and not checked. A Table page whose name is not `database.schema.table`
keeps it as its id with a `todo` to fix it. Required fields the source lacks get a TODO placeholder and a `todo`
item. A page gets no `owners`: the deploy takes its owners from CODEOWNERS (§7.8), and the import says so.

**JSON and exit codes.** With `guides` and `evals`, `--json` adds `source`, `path`, `imported` (`path`, `source`,
`type`, `type_from`: `--type`, `frontmatter`, `folder` or `default`), `skipped` (`path`, `reason`), `defaulted`,
`staged` (how many files it staged), `uncovered` (`path`, `source`, `tables`: the names DataHub has no dataset for),
`renamed` (`path`, `source`, `beside`) and `overlaps` (`path`, `other`, `kind`, `tables`). Exits 2 when `--path` is
not a folder in the checkout, 1 when it holds no `.md` page or a file conflicts, 3 when DataHub is needed and cannot
be reached.

#### 7.3.2 `ctx import datahub`

Adopts documents that live only in DataHub. `--urn` reads each named document by its URN, not through search, so
one search has not indexed yet is found, and adopts it as it is: as a Guide when it has no subtype or one ctx has no
page type for, with a note. `--from-map` takes the list `ctx reconcile` wrote and adopts only the kinds ctx has a
page type for (Decision, Runbook, Norm, Definition), noting the rest. A semantic anchor or a folder document is
never adopted. Each `--urn` not adopted (not in DataHub, unreadable, an anchor or folder) is named with why on
stderr, and the run exits 1, `--dry-run` included.

Each page it writes, from `--urn` or `--from-map`, is recorded in `.ctx/datahub.yaml` as `identity: adopted` with
its document's URN (§6.1: not when that document was read from another DataHub than the map's `tenant`), so `ctx
deploy` publishes the page onto that document and DataHub holds one copy; importing again replaces the entry,
never adds a second, and `--dry-run` says what it would record and writes nothing.

#### 7.3.3 `ctx import evals`

ctx reads one eval format, the one in §5.1: one file per question in the context repo. A team with evals in DataHub
or in another format converts them once, with `ctx import evals` (from DataHub) or `ctx import evals --from`
(§7.3.4), in the pull request that moves them into the repo; from then on the repo's files are the evals, `ctx
deploy` is the one writer of their DataHub evals, and the old files and the tool that uploaded them are retired.
ctx does not read other formats in place: that would leave two tools writing the same DataHub eval, and no home for
what ctx adds to an eval (`covers`, `tier`, `owners`, `gate`). What another format has that ctx does not grade
moves with the eval, unchanged, in `extra` (§5.3).

Imported evals are written into `shared/evals/`, with a suggested domain and `tier: candidate`; blocking is as for
any eval (§8.2).

**Everything DataHub holds is kept.**

- Every `referenceOutputs` entry becomes an item, kept as it is, an empty one included (EVL004 then reports it).
  SQL evals get a `.sql` file per item: `<slug>.sql`, then `<slug>.2.sql`, `<slug>.3.sql` … (a dot, so no file
  can be another eval's `<slug>_2.sql`).
- Every `LLM_JUDGE` condition's guidelines become an item of `judge.guidelines`, in DataHub's order; null or empty
  guidelines become an empty item (EVL004 reports it). An eval with no `LLM_JUDGE` condition gets `judge: none`.
- A null `evalType` is written `eval_type: SQL`, as DataHub Cloud reads it.
- Every `ASSET_REFERENCE` condition's `mustReference` becomes `criteria` (`uses: table:…` when the repo's
  `sync.table_dataset_urn` rebuilds that exact URN from the table, else `references: <urn>`), and its
  `mustNotReference` `must_not_reference` entries.
- An eval with one accepted answer and one `LLM_JUDGE` condition is written with single strings, not lists.
- An eval with a condition type ctx does not know is not imported, and is listed with why.

**Evals on.** Both imports (`ctx import evals`, from DataHub or `--from`) set `evals: true` on the datahub target
when it does not set `evals`, so the deploy publishes what was imported. A target that sets `evals` keeps it. The
import's output says when it turns `evals` on.

**Suggested domain.** Every imported eval has a `suggested_domain`: the domain whose guides cover most of its
tables; else the domain `ctx.yaml` declares that a folder in the file's path (in `--from`) is named for (`by:
folder`); else `{domain: null, reason: <why>}`.

**Staging.** The import stages every file it writes (`git add`, those files and `ctx.yaml` when it turned evals on,
nothing else) when the repo is a git repo, so `git mv` moves them, and says so (`staged` in `--json`). `ctx.yaml`
is not staged when it had changes not staged before the import; a file git ignores is not staged; each is said
(`staging_notes` in `--json`), as is a failure to stage.

**Output** lists each eval written (file, accepted answers, judge items, covers, suggested domain), each skipped
with why, each field that went to `extra`, and whether the import turned `evals` on. With `--json` (`ctx/v1`), both
imports give `imported` (each eval written: `name`, `path`, `urn`, `source`), `skipped` (each with `name`, `path`
and `why`), `differences` (each eval that differs: `path` of its file, `urn`, the `fields` that differ, `settled`:
the `--prefer` that settled it or null, and under `--prefer datahub` `replaced`: each `{field, file, datahub}`: the
file's value DataHub's replaced, and DataHub's) and `evals_turned_on` (true when the import set `evals: true`). `ok`
is false when a difference is unsettled (§7.3.4). An error that stops the run (files already there, DataHub
failing) is a ctx/v1 error envelope (`ok: false`, `error`).

#### 7.3.4 `ctx import evals --from <folder>`

Reads eval files from a folder and its subfolders (a checkout of the team's eval repo) instead of DataHub, and
writes ctx evals as `ctx import evals` does (§7.3.3), with `--match`, `--urn`, `--type` and `--dry-run` as for
DataHub (`--match` also matches the file name; `--domain` and `--agent` are DataHub's filters and are usage errors
with `--from`).

**ctx bakes in no format.** Each file (YAML, or JSON for a `.json` file; one eval per file; folders starting with
`.` left out) holds a **DataHub eval definition**: the shape `ctx import evals` reads from DataHub, `urn`, `name`,
`description`, `evalType`, `question`, `referenceOutputs` (each a string or `{output}`), `conditions` (`LLM_JUDGE`
with `llmJudge.guidelines`, `ASSET_REFERENCE` with `assetReference`), and the shorthand `assetReference:
{mustReference, mustNotReference}` for one more `ASSET_REFERENCE` condition (also `agentUrn` and `origin`). It is
converted to a ctx eval exactly as an eval read from DataHub (§7.3.3). `--map <file>` says where the definition and
the other parts sit in the team's layout. ctx ships no map.

**The map** is YAML. Every key is optional and its value is a path (or null, as absent):

| Key | Where the file holds | Absent |
|---|---|---|
| `question` | the question | the definition's `question` |
| `definition` | the block holding the DataHub definition | the file's top level |
| `judges` | more judge items (each a rubric), in order, after the definition's `LLM_JUDGE` conditions | none |
| `judge_names` | a name for each `judges` item, by position | the items are unnamed |
| `name` | a display name | the definition's `name`, else DataHub's name for its `urn`, else none: the deploy names the eval by its id as words, as it does any eval without a name or `title` (§5.6) |

A key the map does not know, and `judge_names` without `judges`, is a usage error (exit 2). A `judges` path that
gives a list of rubrics gives one item per rubric. `judges` and `judge_names` pair by position before either
expands: a list of rubrics is named by a list of names, item by item, or by a single name on its first item only. A
match with no rubric (an `llm` grader without one) is no judge item; it, and its name, stay in `extra`.

**Paths.** Dot-separated keys: `datahub.question` is the `question` key of the `datahub` mapping. A key may be
followed by `[key=value]` filters: a list kept to the items (mappings) whose `key` equals `value`
(`graders[type=llm]`), both compared as YAML prints a scalar (`[match=false]` matches `false`, `[w=1]` matches `1`). A path with a filter gives every match, in order; after a filter, an item without
the next key gives null, so `judges` and `judge_names` through the same items line up. No expressions, no
wildcards. A path that matches nothing is absent. `question`, `definition` and `name` must match one value; a file
where one matches several is skipped, with why.

**What the map and the definition do not consume goes to `extra`** (§5.3), keys unchanged. Consumed: the
definition's fields above (other keys in its block stay, under the block's key), and the key each map path ends
at. A path through a filter consumes, in each item it matched, only that key: the item's other keys stay in
`extra`, in place, and an item left holding only the filter's keys (`type`) leaves its list; the rest keep their
order. A path that ends at a filter consumes the items. A mapping or list that consumption empties is dropped.

**Without `--map`**, the file's top level is the definition. In either case a file with no question (not a string,
or empty) is not an eval definition: it is listed as skipped, with why; so is a file that does not parse, and a file
that already has `kind: Eval` (§5.2).

The file name, without its extension, is the eval's slug. `provenance` holds `datahub` (the definition's `urn`),
`name` (above, when there is one: an eval DataHub holds keeps its name, since `ctx deploy` publishes `provenance.name`, §5.6),
`description`, and `source`: `<owner>/<repo>/<path>@<sha>`, the path from the checkout's top and the full
40-character commit, or, when the folder is not a git checkout or has no `origin` remote, the path relative to the
folder, with no commit.

Two files whose definitions have the same `urn`: the first, in path order, is imported, and the others are skipped
with "same DataHub eval as <path>".

**Worked example.** A team keeps one question per file, with the DataHub eval it is uploaded as in a `datahub`
block and its own graders beside it:

```yaml
# daily_active_users.yaml
prompt: How many distinct users had an event on 2026-06-01?
runs: 5
graders:
  - {name: counts_distinct_users, type: llm, rubric: The answer counts distinct user_id values, not rows.}
  - {name: no_select_star, type: regex, pattern: '(?i)select\s+\*', match: false}
datahub:
  urn: urn:li:eval:daily-active-users
  evalType: SQL
  assetReference:
    mustReference: ["urn:li:dataset:(urn:li:dataPlatform:bigquery,my-project.analytics.events,PROD)"]
  referenceOutputs:
    - SELECT COUNT(DISTINCT user_id) FROM `my-project.analytics.events` WHERE event_date = '2026-06-01'
```

```yaml
# evals.map.yaml
question: prompt
definition: datahub
judges: graders[type=llm].rubric
judge_names: graders[type=llm].name
```

`ctx import evals --from ../team-evals --map evals.map.yaml` writes `shared/evals/daily_active_users.yaml`
(and `daily_active_users.sql`): the question from `prompt`, `provenance.datahub: urn:li:eval:daily-active-users`,
one judge item `{name: counts_distinct_users, rubric: ...}`, `criteria` and `covers` from `mustReference` and the
reference SQL, and `extra: {runs: 5, graders: [the regex grader]}`.

**Files with no DataHub eval.** A file whose definition has no `urn` becomes an eval that lives only in the repo (no
`provenance.datahub`); `ctx deploy` publishes it as a new DataHub eval unless the team moves it to `tier: retired`.
`--only-datahub` skips such files, and files whose `urn` DataHub does not hold. Without `--only-datahub`, a file
whose `urn` DataHub does not hold is imported the same way, with a warning that names the URN. A `urn` missing from
DataHub's list of evals is read by URN before it counts as missing. If that read fails, the `urn` is kept and the
file is handled as when DataHub is unreachable.

**Running again.** An eval already in the repo is skipped: by `provenance.datahub`, as for DataHub, or by
`provenance.source` (the same `<owner>/<repo>/<path>`, any commit; or the same path, for a folder that is not a git
checkout). So running the import again, as after an unsettled difference (below), writes only what is not there
yet. `--force` means what it means for an import from DataHub: it overwrites a new eval's files that collide with
files already there, and never an eval the repo already has.

**When DataHub and the file disagree.** A file whose definition has a `urn` names an eval DataHub also holds, and DataHub's
can be newer (people edit expected answers in DataHub). Before writing, the import reads each such eval from
DataHub and compares name, description, type, question, accepted answers, guidelines and references (canonical
form, §5.7); a name, description or type the file leaves out is DataHub's, and is no difference. A difference is
listed per field, each with how the file's value and DataHub's differ (a unified diff of the canonical form, file
first, with one line of context: each accepted answer as `answer <n>:` and its lines, the conditions as YAML; never
cut short; `--json` has it per field as `differences[].diff`), and the eval is not imported unless `--prefer
datahub` or `--prefer file` says which wins.
`--prefer datahub` takes DataHub's value for each field where DataHub has a non-empty one; it replaces the file's
judge items only when DataHub has `LLM_JUDGE` conditions of its own (else the file's are kept), and its asset
references only when DataHub has some. It keeps the file's `extra`, and the file's judge item names by position
when the counts match (else the items have no names). Every file value DataHub's replaced is listed per eval
(`conditions (LLM_JUDGE)` and `conditions (ASSET_REFERENCE)` apart, each only when DataHub's replaced the file's).
Nothing is written for an eval with an unsettled difference; the rest import, and the run then exits 1. That is
an expected outcome, not an error: the output lists those evals under `Held back:`, with each difference and what
to run next (`--prefer datahub` to keep DataHub's version, `--prefer file` to keep the file's).
Without DataHub credentials the import compares nothing and says so in a warning: a file with a `urn` is skipped
unless it gives its name (from the map or the definition), description and `evalType` itself, with "needs DataHub
to read its <fields> (a deploy would overwrite them)" naming the missing ones; files that give all three, or have
no `urn`, import as written.

#### 7.3.5 Importer plugins: the snapshot branch

`ctx import <name>` runs the installed importer of that name (§8.4) and makes the pages by the rules of `ctx import
guides` (§7.3.1). It commits them to its snapshot branch, `ctx-import/<name>`, never to the working tree; run
again, git merges the source's changes.

`ctx import <name>` writes no page to the working tree: it renders the whole source and
commits it to `refs/heads/ctx-import/<name>`, the snapshot branch, which only ctx writes. The commit is built with
git plumbing on a temporary index and work tree, so the person's working tree, index and HEAD are untouched. Each
snapshot's parent is the previous snapshot; the first one's is HEAD (`--base <ref>` names another commit, only for
the first). A snapshot is its parent's tree with the source's pages rendered again over it, plus the `index.md`
listings those pages change, as `ctx check --fix` writes them, so the pull request passes `ctx check` (a listing
is not a page: the report and `changes` leave it out); the pages the previous
snapshot had and the source no longer lists (or no longer makes a page) are deleted in it. Placement and ids are
decided from the source and the parent snapshot's tree, never the working tree: a page the parent has from this
importer (by `migrated_from`) is rendered again with its id kept, and moves to where ctx now places it when that
place is free there (so a page moved or renamed in the source moves, and git's rename detection carries edits made
in git along); a page in the parent another source wrote is a conflict, as in `ctx import guides`
(`--rename-on-conflict` applies). A clash with a page that exists only in the person's branch is an add/add conflict
when the snapshot is merged. A place or id freed in a snapshot (its item left the source) is not taken again in that
snapshot, so git sees a delete and an add, never one page modified, and edits made to the removed page never merge
into another document: a new page that would land there is placed beside it (`<name>-<suffix>.md`, the
`--suffix` else `new`) with an id of its own, and the next import moves it there; a page that would move there
stays, and moves on the next import; a Table page that would land there is skipped as a conflict and imported on the
next run (its id names the table). A new id is also unique against the ids of the pages in HEAD; an id once given
never changes, whatever HEAD holds. `<root>/.ctx/imports/<name>.yaml` rides in each snapshot: per item id, the page's
`path`, the item's `source` path and its `version`. It is a record, not merge state, and holds nothing that changes
without the source changing, so an unchanged source makes no commit: the run says so and exits 0. When there is an
`origin` remote, `origin`'s snapshot branch is fetched first, and the run continues from the newer of it and the
local branch (a missing local branch, or one behind `origin`'s, continues from `origin`'s); the two having diverged
stops the run (exit 3). A fetch that fails for another reason than a missing branch (`origin` unreachable) goes on
from the local branch with a note, in the report too, that the snapshot may be behind `origin`'s
(`may_be_behind_origin`); with no local branch it stops the run (exit 3), as does a HEAD that has the record file
when no snapshot branch exists here or on `origin` (`--base HEAD` starts a new history anyway): a new history never
starts silently, nor forks one that moved on. The branch is updated only if it still holds what the
run started from, so a concurrent run fails rather than overwrites. Record paths that are absolute or have `..`
stop the run (exit 2). Before
the first snapshot, a parent with pages whose `migrated_from` names the importer stops the run (exit 2) and asks for
`--adopt`: `--adopt` writes the first snapshot and records
it as merged into the current branch (`git merge -s ours`, plus the record file), so those pages, edits included,
are the merge base and the next snapshot brings only what the source changes after; it needs a clean working tree
and a branch checked out, and refuses when the snapshot branch exists. When its commit fails (a hook refuses it), the
merge is aborted and the snapshot branch it wrote deleted, so no snapshot is left to merge unadopted. `--force` is an error (exit 2): to take the source's side over an edit,
resolve that page's conflict with the snapshot's version.

The source's changes reach the person's branch through a pull request from `ctx-import/<name>-<run>` (`<run>`: the
snapshot's short commit id) merged with a merge commit, so git's merge base is the last merged snapshot: an edit made
in git on other lines merges, an edit on the same lines conflicts, a page gone from the source is deleted (a
modify/delete conflict when it was edited), a page a person deleted stays deleted unless the source changes it (then
it conflicts). The pull request's branch is separate from the snapshot branch because resolving a conflict (GitHub's
"Resolve conflicts" merges the base into the pull request's branch) must never land on the snapshot branch. When
HEAD has the record file but no snapshot is an ancestor of HEAD (the merge base of HEAD and the last snapshot does
not have the record), an import pull request was squashed or rebased: the run warns, in a note, with the fix (`git
merge -s ours <last snapshot>`), and goes on. The run prints the next steps: `git push origin ctx-import/<name>
ctx-import/<name>:ctx-import/<name>-<run>`, open the pull request from that branch, merge it with a merge commit.
`--report <file>` writes the pull request's body in Markdown (nothing when there is no new snapshot): the pages
added, changed, removed and moved since the previous snapshot (`git diff -M`, outside `.ctx/`), the pages that will
conflict when merged into HEAD (`git merge-tree --write-tree`, nothing written; with git older than 2.38 it says
they were not checked), the items not imported, and to merge with a merge commit. A `todo` item is listed only for
a page this snapshot added, changed or moved. `--json` adds `snapshot`: `branch`, `commit` (null when nothing
changed), `parent`, `from_origin`, `adopted`, `pr_branch`, `changes` (`added`, `changed`, `removed`: paths;
`moved`: `from`, `path`, `changed`: the text changed with the move; the report adds "(and changed)"), `conflicts` (paths, or null when not checked), `squashed` and `may_be_behind_origin`; `next` holds the commands.

### 7.4 JSON output (`ctx/v1`, stable)

Every command with `--json` prints one object:

```json
{"schema": "ctx/v1", "command": "check", "ok": false,
 "...": "command-specific fields",
 "next": ["ctx check --fix", "ctx upgrade"],
 "todo": [{"kind": "edit", "path": "domains/revenue/domain.md", "detail": "name the domain's owners"}]}
```

- `next`: only commands, in the order to run them. An agent can run them as given.
- `todo`: work that is not a command. `kind` is `edit`, `review`, `read`, `split` or `create`; `path` may be null.
- A finding: `{"rule", "level": "error"|"warning", "path", "line", "message", "fix": {"cmd", "safe"} | null,
  "docs": "ctx explain <RULE>"}`. When `fix.safe` is true, `ctx check --fix` applies it without review.
- `ctx test --json` carries `status`: `static`, `pass`, `fail`, `inconclusive`, `baseline`, `skipped` (no eval
  harness installed, §8.4) or `checks` (§8.2); `harness`, `judge`, `harnesses`, `checks` (each `name`, `status`: `checked` or `not checked`,
  `skipped`, `findings`) and `findings`.
- `ctx status --json` carries `root`, `profile`, `pages`, `metrics` and `semantic_models` (counted as `ctx check`
  counts them; the text output adds a `metrics` row when there are any), `evals`, `check`, `branch` (`base`, `changed`,
  `affected_evals`, `mixed`, `untested`), `copies`, `test`, `tooling` (`current`, and `stale`: each file `ctx upgrade`
  would change, with why: a workflow this ctx writes differently, or, for ctx.yaml, each change, such as `profile:
  ossie 0.2.0.dev0 → 0.3.0.dev0` or `unused keys removed (style)`), `access`, `deploy_mode` (ctx.yaml
  `deploy` on the datahub target, §7.7: `dry_run`, `merge` (also when absent), or an invalid value as written;
  null without a target).

`ok` says the command succeeded, not only that it ran to the end: as `ctx check` with findings is not ok, neither is
`ctx deploy --check` that finds DataHub differs from the repo (exit 1, §7.7).

New fields may be added within `ctx/v1`; existing fields keep their meaning.

### 7.5 Exit codes (stable)

| Code | Meaning |
|---|---|
| 0 | OK. For `ctx test`, also when no eval harness is installed (§8.2, `skipped`). |
| 1 | Findings (errors, or warnings with `--strict`), a regression, or a state conflict (the file exists; a copy is unaccounted for). |
| 2 | Usage error, including several eval harnesses installed and none chosen (§8.4). |
| 3 | Environment: no credentials, an eval harness or judge that cannot run or is not installed (§8.4), no identity map, not a context repo. |
| 4 | Inconclusive: a blocking eval gave no result or mixed results (a candidate's never decides), or the evals stopped before it compared anything (the harness failed: no model, DataHub down), or every eval errored (§8.1). Never read it as a pass, or as a regression. |

### 7.6 Rules

ctx ships a manual of rules and requires none of them. Each rule has a stable id (never renumbered or reused), a
reason, and a fix: `ctx explain <ID>`. A repo chooses which rules `ctx check`, `ctx test`,
`ctx new` and `ctx status` report, in `ctx.yaml`:

```yaml
rules:
  extends: recommended-2026.11   # one preset or a list; absent: start from no rule
  select: [STG002, WRD]          # an id, or a prefix for every rule in that family
  ignore: [LAY001]
  severity: {DPL001: error}      # error or warning
```

- **Presets** are pinned: once released, a preset's rules never change, and a newer preset is a new name that
  `ctx upgrade` offers. `recommended-2026.11` is every rule below except WRD001–WRD002, STG001–STG002, DEF001,
  DEF003 and CHG001, which are practices and style rather than format or mechanics, and OSS005–OSS007, REF004,
  EVL003–EVL007 and OVL001. The ODC and SKL rules are in no preset: they run wherever their standard applies
  (ODCS, §4.6) or the repo has skills (§11.3), when the rules block starts from a preset or there is none. `all` is
  every rule, including ones a later ctx adds.
- **Default.** A `ctx.yaml` without `rules:` runs `recommended-2026.11`; `ctx init` and `ctx upgrade` write the
  block. `rules: {}` runs none.
- **Order.** Presets, then `select`, then `ignore`; `severity` sets the level of a rule that runs. `ctx_ignore`
  in a page's frontmatter then silences a rule for that page.
- **Plugins.** A plugin check's ids are not in the registry; they run unless `ignore` names them. An id in
  `select`, `ignore` or `severity` that is not a ctx rule is a warning (a plugin's id, or a typo).
- **A block ctx cannot apply** (an unknown preset or key, a level other than error or warning) stops `ctx check`
  and `ctx test` with exit 2; `ctx status` reports it and uses the default.

The table gives each rule's level when it runs.

| Rules | Checks | Level |
|---|---|---|
| OKF001–OKF008 | OKF 0.2 conformance (§4.2) | error |
| OSS001–OSS004, RDF001–RDF002 | Ossie schema; an inline metric is one Ossie Metric named for the metric its page defines; the DATAHUB extension parses; Turtle syntax | error (RDF002 warning) |
| OSS005 | Two datasets with one name in a semantic model (not in `recommended-2026.11`) | warning |
| OSS006 | A model's metric names a field its dataset does not declare (§4.5; not in `recommended-2026.11`) | warning |
| OSS007 | A semantic model in a newer Ossie than this ctx knows: not checked (not in `recommended-2026.11`) | warning |
| ODC001–ODC006 | A data contract in a repo whose `profile` names `odcs` (§4.6): one YAML mapping, a version DataHub reads, valid against its ODCS schema, its own `id`, in a folder ctx reads, each server's environment mapped where `contract_envs` is set. In no preset | error |
| PRF001–PRF003 | Profile and standard versions in `ctx.yaml` | error (PRF003 warning) |
| KND001 | A page's `id` prefix disagrees with its `type` (§4.1) | error |
| DOM001 | `domain` names a domain `ctx.yaml` does not declare (§4.1) | error |
| DOM002 | A file under one domain's path declares another domain (§4.1) | warning |
| DOM003 | A nested domain's parent is not declared, or its slug is a standard folder name (§3) | error |
| LAY001 | A page outside its kind's standard folders, with `layout: standard` (§2.2) | warning |
| IDN001 | A page moved without its identity-map entry (§2.2; safe fix: `ctx check --fix`) | warning |
| IDX001 | `index.md` listing out of date (safe fix) | error |
| SCH001–SCH002 | Frontmatter against the schemas; duplicate ids | error |
| REF001–REF003 | Missing targets; depends on superseded; listed twice | error; warning |
| REF004 | A URN in `related_assets` or `applies_to` DataHub cannot read (not in `recommended-2026.11`) | warning |
| OVL001 | Two pages of one kind (guide, decision, runbook, routing) whose `covers` share at least two tables and at least 80% of the tables either covers, unless one names the other (`related`, `depends_on`, `decided_in`, `superseded_by`, `supersedes`): a possible duplicate. Compares covers, never text (not in `recommended-2026.11`) | warning |
| DEF001–DEF003 | One home per concept, in the right domain; disambiguation | error; warning |
| STG001–STG002 | `harvested` needs `derived_from`; `canonical` needs an eval | error |
| NEW001 | Unwritten page or eval; a metric expression or dataset source `ctx new` left as a placeholder | warning (error when `locked`) |
| EVL001–EVL002 | Eval anchors | error when `locked`, else warning |
| EVL003 | A `reference_query` list item that names a `.sql` file not beside the YAML (§5.1; not in `recommended-2026.11`) | error |
| EVL004 | In a `reference_query`, `reference_answer` or `judge.guidelines` list: an empty item, a `{name, rubric}` item with no rubric, or a name used twice (§5.1; not in `recommended-2026.11`) | error |
| EVL005 | A key the eval's version does not have, outside `extra` (§5.2; not in `recommended-2026.11`) | error in a file with the header; warning without |
| EVL006 | An eval file ctx cannot fully read (§5.2; not in `recommended-2026.11`): a newer minor, or an `eval:` id with another `kind` (warning); a newer major, or an unparseable or unknown `namespace/version` `apiVersion` (error) | warning; error |
| EVL007 | An eval with no header, an unquoted `apiVersion`, or `kind` not written `Eval` (safe fix: `ctx check --fix`); in a file with no header, a v1 schema failure `eval.schema.json` did not check (§5.2; not in `recommended-2026.11`) | warning |
| STL001 | Past `stale_after` | warning |
| WRD001–WRD002 | Time-bound wording, dates in guidance | warning |
| CHG001 | The change edits an existing eval and the context it covers (not in `recommended-2026.11`) | warning |
| LIF001 | An invalid `lifecycle` setting in `ctx.yaml` (§7.9) | error |
| DPL001 | `ctx test`: a reference `ctx deploy` would leave unlinked (the `deploy-plan` check, §8.4) | warning |
| DPL002 | An invalid `write_back`, `evals`, `deploy`, `drift_diff` or `contract_envs` setting on the datahub target, or settings that are not a mapping (§4.6, §5.6, §7.7) | error |
| SKL001 | SKILL.md follows the Agent Skills specification (§11.3): YAML frontmatter with `name` (1-64 characters: lowercase letters, digits and hyphens, no hyphen at either end, no two in a row) and `description` (non-empty, at most 1024 characters); `compatibility` at most 500 characters; `license` and `allowed-tools` strings; `metadata` strings to strings; no key but those six. In no preset | error |
| SKL002 | `name` equals the folder's name, and no other bundle or page has the id. In no preset | error |
| SKL003 | Each relative file reference in SKILL.md (a Markdown link or image, a reference definition, a bare `scripts/`, `references/` or `assets/` path) names a file in the bundle; one outside it is an error too. In no preset | error |
| SKL004 | No binary file (an ELF, Mach-O or PE executable, a zip, gzip, tar, bzip2, xz, 7z or zstd archive, NUL bytes, bytes that are not UTF-8); no file over 256 KB, no bundle over 2 MB. Only files git would commit count: hidden files, `__pycache__` and gitignored files are skipped. In no preset | error |
| SKL006 | No bidirectional control, zero-width character (ZWNJ and ZWJ, which scripts and emoji need, are allowed) or Unicode tag, and no run of 200 or more base64 characters, in SKILL.md or `references/`. In no preset | error |
| SKL008 | No notebook (`.ipynb`) with a cell that keeps its outputs. In no preset | error |

**Running `ctx check`.** PATHS limits the report to those files or folders. `--fix` applies safe fixes across the
whole repo, not only PATHS, then reports what is left in the whole repo, as a plain `ctx check` would (with
`--move`, PATHS are the pages to move, §2.2). Besides the rules' safe fixes, `--fix` writes `domain:
domain:<d>`, after the id, into each page under a declared domain's folder (its `path`, default `domains/<d>`)
whose frontmatter has no `domain` key, so a page moved into a domain's folder says its domain; a page with the key,
even empty, is left as it is, and a file keeps its line endings; the pages it writes change, so the next deploy
republishes them. `--changed` checks only branch-changed files; `--base/--ref` a committed range; `--strict` fails
on warnings. After the summary it notes, never as a finding, the starter pages `ctx deploy` will hold back
(`held_back` in `--json`, §7.9) and the placeholder teams `ctx init` wrote that CODEOWNERS still names
(`codeowners_placeholders`).

Without `--base`, a change is measured from the merge base with the default branch, uncommitted files included,
so CHG001 reports locally exactly what CI would. An eval counts when it existed at the base and its `covers`
meets a changed page's id, `covers` or `applies_to`; a new eval does not. `index.md` and `log.md` count as neither
context nor eval.

### 7.7 `ctx deploy`

`ctx deploy` publishes the repo's pages to DataHub from CI, on merge to `main`, after `ctx check` and `ctx test`.
`ctx init` writes `.github/workflows/ctx-deploy.yml`, which installs `datahub-context[deploy]` (from
`CTX_INDEX_URL` when set, else PyPI) and runs it with the secrets `DATAHUB_GMS_URL` and `DATAHUB_GMS_TOKEN`: a
service account that can create and edit documents (the `MANAGE_DOCUMENTS` platform privilege; the default
Editor role can edit documents but not create them, and a metadata-scoped `CREATE_ENTITY` policy on documents is
not honored for creating one). Use a service account's token from the start: CI deploys as the token's user, and a
stamp by that user is never certified (Certification, below), so a person's token in CI means that person's own
stamps never certify. To replace the secret: create a service account in DataHub, give it a token, then
`gh secret set DATAHUB_GMS_TOKEN --repo <owner/name>`, which reads the token from stdin (never from argv).
It reads `publish.targets` in `ctx.yaml`; the bare string `datahub` means `push` with the defaults (OKF on):

```yaml
publish:
  targets:
  - datahub: {okf: true, deploy: dry_run}        # push, EXTERNAL documents, no parent (what ctx init writes)
  # - datahub: {deploy: merge}                  # each merge to main publishes (the default)
  # - datahub: {mode: push, import_mode: NATIVE, parent: urn:li:document:…}
  # - datahub: {okf: false}                     # a DataHub without okfProperties (before 1.10, Cloud 2.4.4)
  # - datahub: {write_back: {mode: pull_request, schedule: "0 * * * *"}}
  # - datahub: {drift_check: false}             # ctx upgrade leaves out the hourly drift check
  # - datahub: {evals: false}                   # do not publish the evals as hosted evals (on by default, §5.6)
```

**What a merge does** (`deploy`). Set up, write, look, publish: nothing goes to DataHub until a person has seen
what would and said go. `deploy` on the datahub target says what the deploy workflow does on a merge to `main`:

- `dry_run`: the merge runs `ctx deploy --dry-run` and publishes nothing. Its GitHub job summary
  (`GITHUB_STEP_SUMMARY`) lists each page that would publish with its owners, then each eval and what the deploy
  would do to it (from the deploy hook that publishes evals), then what needs a look: first, with DataHub read, the
  pages and evals that publish with no owners because no CODEOWNERS entry of theirs names a DataHub user or group
  (the entries to map under `owners.map`), then `TODO` owners, pages with none, owners that are neither a URN nor
  an email, held-back pages, references that link nothing, missing privileges. It ends by saying nothing was
  published and to set `deploy: merge` when the summary looks right. With DataHub credentials the dry run reads DataHub, so it fails as any dry run
  does when it cannot (a token DataHub refuses, DataHub unreachable, a setting no deploy hook handles). More
  superseded copies than `--max-retire` is a warning here, not a failure: nothing is unpublished until the first
  publish, which a hand run with `publish` checked and `max_retire` raised makes. Without them (the secrets not set yet) it lists the pages from the repo alone
  and passes. `ctx init` writes `dry_run`, with a comment naming `merge`.
  A publish writes the same job summary, headed `published`, listing the pages and evals it published and what
  needs a look.
- `merge`: the merge publishes. A target without `deploy` means `merge`.
- Any other value is DPL002 in `ctx check`, and `ctx deploy` stops with exit 2.

The setting is read by ctx, not by the workflow: the workflow passes `--on-merge`, which turns a deploy into a dry
run under `dry_run`. A deploy without `--on-merge` (a person running it, or the workflow run by hand with its
`publish` input checked) publishes whatever the setting says, with a one-line note under `dry_run`; the
workflow run by hand with `publish` unchecked is a dry run (`--dry-run`), whatever the setting says. In GitHub
Actions (`GITHUB_ACTIONS=true`) a dry run without credentials, either kind, lists the pages from the repo alone and
passes; elsewhere `--dry-run` without credentials exits 3. `--check` under `dry_run` compares nothing and exits 0
("deploy is dry_run: nothing is published, nothing to compare"); the hourly drift workflow sees that line and
neither opens nor closes its issue. `ctx doctor` and `ctx status` say when merges only dry-run, and say an invalid
value is invalid (DPL002); doctor still checks every privilege, since merges need them once the repo sets `merge`.

**`push`** runs DataHub's own GitHub documents source (`github-documents`, from `acryl-datahub`, extra
`datahub-context[deploy]`) through the ingestion pipeline, with one change: it reads the local clone at `--ref`
(`git ls-tree`, `git show`, `git rev-parse`) instead of the GitHub API. Everything else is the connector's:

- Document URNs, the folder hierarchy (a folder document per directory, under a repo root document), the
  `github_*` and `import_source_id` properties, the blob SHAs and the change detection are the connector's, so a
  repo can move between `ctx deploy` and the managed connector without duplicates.
- Pages removed from the repo are removed from DataHub by the connector's stateful cleanup (pipeline
  `ctx-deploy-<owner>-<repo>`).
- `import_mode` is the connector's `document_import_mode`; ctx defaults it to `EXTERNAL` (the connector's
  default is `NATIVE`), which marks the documents as owned by git (§6.3 says what that does and does not lock).
- **OKF** (on unless the target sets `okf: false`; `ctx init` writes the setting so it is visible). The server must
  have the `okfProperties` aspect (DataHub 1.10 or later, DataHub Cloud 2.4.4 or later). For a new `ctx.yaml`, `ctx
  init` asks the DataHub it finds (`DATAHUB_GMS_URL`, else the datahubenv file; a token is optional) through its
  entity registry, and writes `okf: false`, with a comment and a warning, only when the registry answers without the
  aspect; a server it cannot reach or read (the registry needs Manage System Operations), or none configured, gets
  `okf: true`; `ctx init` run again keeps the setting the `ctx.yaml` has. While the target has `okf: false`, `ctx
  doctor` and every `ctx deploy` warn that page tags, the page type and `okfProperties` do not reach DataHub and that
  sync-back cannot work, with how many pages have tags (owners, glossary terms and domains still publish). `ctx deploy` does not check the server: with OKF on, a server without the aspect rejects the writes,
  and the deploy fails and says to upgrade or set `okf: false`; with it off, every page publishes as a file the OKF import does not read as a concept (item 1 below). DataHub's
  GitHub sync-back needs it on. With it on, the context root is an OKF bundle (ctx names it to the connector, so a root `index.md` without
  `okf_version` still counts), and the connector's OKF import maps each page whose frontmatter has a `type`:
  `okfProperties` (`raw` is the frontmatter block, delimiters included, byte for byte; `type`, `declaredId` from
  `id`, `status`, `stale_after`, `verified`, `generated`, the bundle and the commit), the document subtype from
  `type`, and the page's `owners` (as technical owners), `tags` and `glossary_terms`, each attributed to the
  file. An entry that is a URN is taken as written; an email is a user; another owner is a user only if DataHub
  has one by that id; a term name is the glossary term DataHub has by that name. A bare id DataHub has no user
  for is not linked either (§7.8). What does not resolve stays in `raw` and is not linked. The text is the file after the frontmatter, so `raw` followed by the text is the file,
  and `content_hash` is the hash of that text: DataHub's GitHub sync-back writes a page back with its
  frontmatter only when `okfProperties.raw` is set.

ctx adds three things, all read from frontmatter at `--ref`:

1. **Properties.** Frontmatter becomes the document title (`title`, else `name`) and custom properties
   `fm.<key>` (scalars as strings, dates as ISO 8601, lists and maps as compact JSON), next to `okfProperties`.
   Every key is published, including a team's own; ctx gives none of them a meaning. A file the OKF import does not read as a
   concept (no `type`, or YAML it rejects: anchors, duplicate keys, over 64 KiB) has no `okfProperties`; ctx still
   publishes its body without the YAML block.
2. **Edges.** Each document gets:
   - related assets: `related_assets` and the dataset of each `table:` id in `covers` and `related` and of a
     table page itself (through `sync.table_dataset_urn`). DataHub lets a document name datasets, dashboards,
     charts, glossary terms, domains, data products and similar here; a DataHub that also accepts Metrics sets
     `related_asset_types: [metric, semanticModel]` on the datahub target, and the page then links the metrics it
     defines or references. Any other URN is listed as `unresolved` rather than sent, because one rejected link
     fails the whole write;
   - related documents: the pages named by `related`, `depends_on`, `decided_in`, `superseded_by`,
     `disambiguates` and `covers`, at their URNs (§6.2). A page never names itself here: DataHub relates no
     document to itself, so a page's link to its own id (a Table page whose `covers` names its own table, whose
     dataset it links already; a page in its own `related`) is left out, and the deploy and its dry run say so in
     one line naming the files (`links_skipped` in `--json`, each file's `<key>: <id>`; also in the job summary,
     and a GitHub Actions notice on a dry run). Only a Table page's own table is called implied; any other is "links to itself
     in <key>". `ctx check` has no finding for it;
   - for a page the OKF import does not map, glossary terms (`glossary_terms`, a name taken as the term's id)
     and owners (each `owners` entry that names a user or group DataHub has, read as §7.8 says, as a technical owner;
     added with a patch after the page, so an owner a person added in DataHub stays; on such a page, removing
     an entry from `owners:` does not remove the owner in DataHub). An entry that names no DataHub user or group
     (after `owners.map` and the `@` lookup, §7.8), or a placeholder such as `TODO(owner)`, is left out. A page the OKF import maps gets its owners, tags
     and terms from it alone, so they are attributed to the file and sync-back does not read them as edits made
     in DataHub.

   A reference that names nothing is listed as `unresolved` in the output and not linked. With no
   `sync.table_dataset_urn`, the table ids are reported together (`tables_not_linked`) as one missing setting.
   Each dataset URN the template makes is looked up in DataHub before publishing; the ones DataHub does not have
   (a wrong platform, env or case) are reported as `tables_not_in_datahub` and still written. Neither fails the
   deploy. An asset URN in `related_assets` or `applies_to` that DataHub cannot read (such as
   `urn:li:dataset:orders`, which is not `(platform,name,env)`) is parsed offline before anything runs and listed
   as `unresolved` with its file (`ctx check` reports it as REF004, outside `recommended-2026.11`). As a backstop,
   any related asset, related document, glossary term, owner or domain DataHub's SDK still refuses when the
   document is built, and a related document that turns out to be the document itself, is left out of that page,
   which publishes without it, and listed per file (`links_not_written`: path to `<kind> <urn>: <why>`; in the
   `--json` `warning`, the job summary of a dry run or a publish, and one GitHub Actions warning per file), not
   raised. A publish lists the unreadable asset URNs with these, in its summary and as warnings. `--check` reports
   none of them: it is about drift.
3. **Metrics.** Every Ossie metric (§4.5) publishes as a DataHub Metric,
   `urn:li:metric:(urn:li:dataPlatform:datahub,<domain>,<name>)` (`shared` in the conformed layer; a `,`, `(` or `)`
   in a name is percent-encoded, as DataHub's SDK writes it), with its
   name, description, expressions (Ossie's portable `sql` as ANSI SQL; a dialect DataHub does not know as OTHER),
   `ai_context` (synonyms, instructions, examples), upstream datasets, owners and terms. A semantic model publishes
   as a Semantic Model named for it, carrying the model file as its definition; its metrics' upstream datasets are
   the datasets each expression names, resolved through the dataset's DATAHUB extension, else
   `sync.table_dataset_urn`. A `source` is read as `<database>.<schema>.<table>`, each part bare (hyphens allowed,
   as in BigQuery project ids), `"quoted"` or `` `quoted` ``, quotes removed and `,` `(` `)` percent-encoded as in
   any URN part. A source ctx cannot read so, or with a `.` inside a quoted part, is listed as unresolved. An inline metric belongs to a Semantic Model per domain (`…,<domain>,<domain>_pages`) and
   takes the page's owners, terms and tables unless its DATAHUB extension says otherwise, and shows as the page's
   `title` (Ossie's `name` is an identifier). Each Metric and Semantic Model links to the git file that defines it
   ("Defined in git"), since a document cannot link to a Metric. The datahub target's `metric_platform` changes the platform.
   Metrics and models are written on every run, changed or not, so the stateful cleanup removes one only when its
   definition goes.

Edges are part of the document, so a page's edges change in DataHub when its file changes; a file that has not
changed since it was last published keeps the edges it was published with.

**Write-back** (`write_back`; off unless set). Edits made in DataHub come back to the repo: on a schedule, DataHub
runs its GitHub sync-back for the repo and opens a pull request with them (or commits them to the branch). ctx
validates the setting (DPL002) and leaves provisioning it to a deploy hook (§8.4) that declares it handles
`write_back`; a target that sets it with no such hook installed and available fails before anything is written
(exit 3). Removing the setting lets the hook remove what it provisioned on the next deploy.

```yaml
write_back:
  mode: pull_request         # or direct_commit (commits to the branch ctx deploys), or proposals (below)
  schedule: "0 * * * *"      # 5-field cron, UTC; hourly by default. `write_back: true` takes every default
  connection: urn:li:dataHubConnection:…   # optional: the GitHub App connection, if not the DataHub instance's default
  app: datahub-cloud-app     # the GitHub App that opens write-back's pull requests (its slug); DataHub Cloud's by default
```

It needs OKF on (no `okf: false`): sync-back writes a page back with its frontmatter only when the page has `okfProperties`.
Write-back never imports: `ctx deploy` stays the one writer of the repo's documents (requirement 1 below), and the
pull requests it opens go through `ctx check` and `ctx test` like any other change.

With `mode: proposals`, write-back brings back DataHub proposals instead of edits: each pending proposal on a page
(a text or title edit, tags, glossary terms, owners, the domain) becomes a commit on a pull request from a
`datahub/proposal/<id>` branch, one pull request per page and author. A proposal goes into one pull request once,
so a closed one is never reopened. An edit made directly in DataHub is not brought back: the next deploy replaces
it with the repo's version, as without `write_back`. That is why it is not the default while DataHub accepts direct
edits to the repo's pages; choose it where changes are proposed, not made, in DataHub. It needs a DataHub build
whose GitHub sync-back has proposals mode; on an older one, the write-back job's first run fails and the deploy
says so.

**Evals** (`evals`; on unless set to `false`). On DataHub Cloud, the evals publish as hosted evals after the
pages, through a deploy hook that handles `evals` (§5.6). Without one, the run says so in one line and exits as it
would have. When publishing the pages fails, no hook runs, and the run says the evals were not attempted.
`ctx init` leaves `evals` unset (on). An import sets
`evals: true` when the target does not set it (§7.3.3).

`AGENTS.md`, `CLAUDE.md`, `README.md`, `index.md` and `log.md` files and the `.github/`, `.ctx/` and `schemas/`
folders are not published.

`--dry-run` reads DataHub (identity lookups, change detection) and writes the metadata to a local file under
`~/.cache/ctx/deploy/`, changing nothing; deploy hooks run in report-only mode and say what they would change.
A run, dry or not, lists each page it publishes (held-back pages apart, listed with why), each folder document,
and each metric and semantic model, with its URN: up to 20 per group in the log, all of them in `--json`. Exit codes (§7.5): 0 published, 1 the pipeline reported failures
(with `--check`: DataHub differs from the repo), 2 usage (no `datahub` target, an unsupported mode), 3 environment (no
credentials, no `acryl-datahub`, no GitHub repo name; with `--check`, any check that could not finish). A deploy
that fails says why on a `✗` line; in GitHub Actions that reason is also an error annotation (`::error title=ctx
deploy::`), so the run's page shows it. JSON
(`ctx/v1`): `dry_run`, `deploy_mode` (`dry_run` or `merge`), `published` (whether this run wrote to DataHub:
false for a dry run or a run that failed before writing anything; true for a run that finished, or that wrote
pages before something after them failed, such as unpublishing a copy or a deploy hook, which leaves those pages
published),
`check` (true with `--check`), `repo`, `commit`, `report` (files and folders processed,
skipped, unchanged; `metrics`; `linked_pages`; records written; `edited_in_datahub_overwritten` (pages and, on a
publish or dry run, evals edited in DataHub that the repo's version replaces),
`edited_in_datahub_kept` and `added_in_datahub` counts; `held_back`, `certified`, `certification_outdated`,
`certification_skipped`, `certification_revoked`, `certification_revoke_failed`, `certification_cleared_held`),
`unresolved`, `edited_in_datahub` (`overwritten`, `kept`, `unknown`: repo paths; `evals_overwritten`: not with
`--check`, each eval edited in DataHub that the run puts the repo's version back over, path to fields, from the hook
that publishes evals, which says so in its line for the eval (`... edited in DataHub, replaced with the repo's`);
`details`: path to `fields` (`content`, `tags`, `owners`, `glossary_terms`), and for the text `by` and `at` of the
last edit in DataHub; `added_in_datahub`: path to key to URNs; with `--check`, `not_deployed`: repo paths;
`matches`: repo paths edited in DataHub whose file now holds the same title and text, which the next deploy
records), `documents` (not with `--check`: each document the run publishes or would publish, `path`, `urn` and
`kind`: `root` for the repo, `folder`, or `page`; `held: true` on a page held back, which the log lists with the held-back pages), `metrics` (`name`, `urn`, `semantic_model`) and
`semantic_models` (`name`, `urn`),
`lifecycle` (`held`: path to reason; `kept_certified`, `certified`,
`outdated`, `revoked`, `cleared`, `cleared_held` (ctx's certification cleared because the page is held back; not
in `revoked`): repo paths; `certification_skipped`: path to why, for every page whose latest
human stamp the run did not certify, `{}` when there is none (DataHub may still show a certification there: one
made in DataHub, or ctx's earlier grant from a stamp that still covers the text); `revoke_failed`: path to why,
for a certification `revoke` should have cleared and DataHub still shows),
`hooks` (one per deploy hook: `name`, `dist`, `ok`, `changed`, `actions`, `warnings`, `error`, `skipped`),
`evals_skipped` (why the evals were not published, when no hook handles them), `not_read` (the eval files ctx cannot read, each `{path, id, why}`, whose DataHub evals are left as they are, §5.2; null when none), `warning`, `out`. A deploy hook that fails makes the run fail (exit 1, or 3 for an environment problem such as a
missing privilege) after the pages are published; they stay published.

Requirements that hold for every mode:

1. **One writer per repo.** A repo publishes through `ctx deploy` or through a connector source on the server,
   not both: a connector run writes the same OKF metadata, but not `fm.*`, ctx's edges, the metrics or the
   lifecycle.
2. **Drift: git wins, and says so.** Each document records a hash of the title and text ctx published
   (`ctx_published_hash`); a document published before the hash existed is compared with its file at the recorded
   `github_commit_sha`. For every page, changed or not, a push compares DataHub with the repo:
   - the title and text with that hash: different means someone edited them in DataHub (§6.3);
   - with `okf: true`, for a page the OKF import maps, the tags, owners and glossary terms with the file's
     values, resolved as the import resolves them: a file value missing in DataHub, or a value still attributed to
     the file that the file no longer has, means someone changed them in DataHub.

   The push writes the repo's version (DataHub keeps the replaced one in the page's history) and lists each page,
   what changed and, for the text, who last edited it in DataHub (exit 0). `--keep PATH` (repeatable) or
   `--keep-edits` keeps the change for that run: the page is not written and is listed as a warning. A tag, owner
   or term DataHub holds with no attribution that the file does not have is listed as added in DataHub and not
   removed, since nothing records whether a person or automation added it; a value another source attributed is
   that source's. What to do differs: a tag or term goes in the file (or is removed in DataHub); an owner goes
   where the page's owners come from (§7.8), its frontmatter `owners` when it names any, else its CODEOWNERS line
   (with `owners.map` where the names differ), or is removed in DataHub. Each page's line, the drift issue (its intro and
   a note per page) and the warnings say which, never "add them to the file" for a page whose owners come from
   CODEOWNERS; `--json` has `edited_in_datahub.owners_from` (path to `source`: `frontmatter` or `CODEOWNERS`, its
   `entries`, and for CODEOWNERS the `file` GitHub reads), and each `diff` entry with owners added has the same as
   `owners_from`. DataHub already holding exactly the new page is not a change; nor is a page whose file now holds
the title and text DataHub was edited to, when the file changed since the last deploy (newlines and blank lines at
either end aside): someone copied the edit into the repo, and the next deploy rewrites the page to record it. `--check` lists such a page as "matches DataHub; the next
ctx deploy records it" and does not count it as a difference. When the recorded commit is not in
   the clone (a shallow checkout), the page is listed as unknown and published.

   Git is where changes are approved, with or without `write_back`: an edit made in DataHub reaches git only
   through a merged pull request. A push replaces an edit write-back has not proposed. With `write_back` in
   `pull_request` mode, an edit to a page an open write-back pull request changes is kept instead, listed as
   proposed with that pull request's link: it waits for that review. In `proposals` mode no edit is kept: its pull
   requests carry proposals, never an edit made directly in DataHub. A write-back pull request is one the GitHub
   App `write_back.app` opened (`datahub-cloud-app`, DataHub Cloud's, unless set; a self-hosted DataHub names its
   own) from a write-back branch of the repo itself (not a fork): the connector's shared `datahub-sync-back`
   branch, or a `datahub/proposal/<id>` branch, one per page and author (`proposals` mode). Opened by anyone else, a person or
   another app, it proposes nothing. Several can be open at once; the push keeps the pages each changes, and names each page's.
   Merged, a pull request publishes on the next push; closed, the next push replaces the edit. The page
   is not published while it waits, so a change the repo made to it meanwhile publishes after the review too.
   `--keep-edits` and `--keep PATH` keep an edit whatever write-back proposes. In CI, ctx's workflows ask GitHub
   (`gh api`) and save its answer for ctx (`CTX_WRITE_BACK_DIR`), so the job's token never reaches ctx or its
   plugins; elsewhere ctx asks the GitHub API with `GITHUB_TOKEN` or `GH_TOKEN`. When GitHub does not answer, or
   not in full, the push replaces every edit, as without `write_back`, and says it could not check. `--check` lists proposed
   edits apart and does not count them as drift.

   **`--check`** does the comparison and writes nothing: it reads DataHub as a push would, runs only the deploy
   hook that handles `evals`, as a dry run, when the target publishes them (§5.8), lists what a push would replace and what DataHub added, and exits 1 when DataHub differs from the repo (3 when
   the check could not finish). **`--diff`** (only with `--check`; alone it exits 2) adds what differs, page by
   page: the text as a unified diff from the repo (`-`) to DataHub (`+`), its hunk lines numbered as in the file
   (frontmatter included), the title when it differs, the tags,
   owners and terms only the repo or only DataHub has, and who last edited the text in DataHub; with `--json`,
   `edited_in_datahub.diff` carries the same. In GitHub Actions (`GITHUB_ACTIONS=true`) `--check` shows the diff
   without `--diff`, cut to fit an issue (each page's lines indented four spaces, and workflow commands stopped
   while it prints), writes it as markdown (one collapsible block per page, the text fenced as `diff`) to the job
   summary, and, when `CTX_DRIFT_ISSUE` names a file, writes there the drift issue's whole body. Both are cut under
   60,000 characters (an issue body holds 65,536): a page's text after 200 lines, values after 20 per field, and
   the pages that do not fit, each cut saying how much was left out and to run `ctx deploy --check --diff` locally.
   The `+` side is DataHub's, which the repo does not have, so what goes to GitHub follows `drift_diff` on the
   datahub target: `private_only` (the default) includes the text, title and values only when `CTX_REPO_PRIVATE`
   is `true` (the drift workflow sets it from the GitHub repo's visibility, so an enterprise-internal repo is not
   private, and gives its token only to that lookup; unset or anything else counts as public); `always` includes them in any repo; `never` in none. Left out, each page keeps which fields differ and
   who last edited it, and says to run `--diff` locally. Locally (not in GitHub Actions) `--diff` shows everything.
   Another value is DPL002.
   `ctx init` writes `.github/workflows/ctx-drift.yml`, which runs the check hourly and keeps one issue, "DataHub
   differs from the repo", open while it does (it does nothing until `DATAHUB_GMS_URL` is set, and skips an hour
   while `ctx-deploy.yml` is running); the issue's body is the file `CTX_DRIFT_ISSUE` names. The same workflow keeps a second issue, "ctx tooling is out of date", open
   while `ctx status`, run by the ctx CI installs (the newest of the release line the workflows name), lists tooling
   `ctx upgrade` would change, with what and how to upgrade; its body changes only when that list or the version
   does. It closes once the tooling is current; a status it cannot read, or an issue lookup that fails, leaves the
   issue as it is (the step never fails the workflow). `ctx upgrade` adds the workflow to a repo that has `ctx-deploy.yml`, and
   refreshes it, unless the datahub target sets `drift_check: false`. A retired or moved repo (§6.1) publishes
   nothing, so `--check` compares nothing and exits 0; it does not plan retiring superseded copies either. A page
   changed in the repo and not deployed yet is listed (`not_deployed`), not counted: it is not a change in DataHub.
   Tags, owners and terms count as changed in DataHub only on a page whose file did not change (a changed file is
   rewritten anyway, and the difference may be the repo's own); values added in DataHub are listed on every page.
   A key with an entry that does not resolve is not reported for values the file dropped, since the import removes
   nothing from it.

### 7.8 Owners

**One model**, which every ctx message, guide (`ctx explain owners`) and template follows: owners come from
CODEOWNERS, one line per folder; `owners.map` in ctx.yaml maps an entry whose DataHub user or group differs (a
GitHub handle is not a DataHub user id, and a team's group may have another name):

```yaml
owners:
  map:
    "@example-user": urn:li:corpuser:jane.doe@example.com    # a person's GitHub handle
    "@example-org/analytics": urn:li:corpGroup:analytics-team # a GitHub team
```

and a file's own `owners` is the exception, for that one page or eval. A page or eval that names no owner (no
`owners`, an empty one, or only placeholders) takes the owners the repo's CODEOWNERS gives its path (the file GitHub
reads: the first of `.github/CODEOWNERS`, `CODEOWNERS`, `docs/CODEOWNERS`; the last rule whose pattern matches, as
GitHub reads it). `owners` in the frontmatter wins: CODEOWNERS is then not read. `owners` is a list; a single string
is read as a one-entry list. A skill's owners are CODEOWNERS' for its path (§11.2), and a nested domain does not
inherit its parent's (§3).

Owners are read from the repo alone: a CODEOWNERS entry counts whether or not DataHub has it, and a placeholder
does not. A page or eval counts as having no owners only when neither its `owners` nor CODEOWNERS names one.

**Placeholders.** A placeholder names no one, in `owners` or CODEOWNERS: `TODO` in any case, not followed by a
letter, digit, `_` or `@`, nor by `.` and a letter or digit (`TODO`, `todo`, `TODO.`, `TODO!`, `TODO(owner)`, `TODO:
find one`, `TODO, find one`, `TODO-owner`, `TODO(jane@example.com)`; not `Todor`, `todo@example.com` or
`todo.bot`); a `@TODO/<team>` team (what `ctx init` writes without `--codeowners-team-prefix`); and
`@context-admins` (init's team for everything outside a domain). `ctx new` writes `TODO(owner)`. The deploy never
looks a placeholder up, and skips it without a warning: a placeholder is not handed to the OKF import either, so it
never shows as an unresolved value, and an `owners` that holds only placeholders is handed to it as empty, so
owners an earlier revision of the page linked are removed.

**Owners a file names.** Before anything is written, `ctx deploy` looks up in DataHub every user and group that
the pages, semantic models, DATAHUB metric extensions and evals name, each once however many files name it. An
entry is a `urn:li:corpuser:`/`urn:li:corpGroup:` URN, an email (a user), or a bare id: an id of letters, digits,
`.`, `_` and `-` that does not start with `.`, `_` or `-` (the user with that id). An email or a URN names its owner
exactly, so one DataHub has no user or group for yet is linked as written, as ingestion sources link theirs, and
shows once DataHub has the user or group (SSO, SCIM); the deploy lists it. A bare id is only a guess at a user: one
DataHub has no user for is not linked to the document, metric or semantic model, and the deploy lists it, one line
per owner naming its files (at most 20 lines; `--json` has every one, per file, as `owners_not_linked`: `path`,
`owner`, `why`), as it lists an entry that names no one (`Jane Doe`, or one that is no valid URN, such as
`a,b@example.com`: ctx checks that before asking, and never sends or links it). An owner DataHub could not look up
is listed and linked as written; on a page the OKF import does not map, a metric or a semantic model, a bare id is
the exception, linked only once DataHub says it has the user (on an OKF page the import looks a bare id up
itself). The entry stays in the file's frontmatter record (`okfProperties.raw`, and the `fm.owners` property). Once
DataHub has the user or group, the next deploy links it, the page's file unchanged or not; `--check` lists such a
page as differing (`owners`). A page kept with `--keep` or `--keep-edits` is not rewritten, so it is not linked
until a deploy without them. A dry run checks the same way and lists the same owners, and its job summary then
leaves out the guess at owners that are neither a URN nor an email. When DataHub answers none of the lookups (an
older DataHub, a token refused reading users), the deploy says so in one line and links the owners as written
(bare ids excepted, as above). A dry run without DataHub credentials reads no owners.

**`@` entries and CODEOWNERS.** Each CODEOWNERS entry, and each `@` entry a page's or eval's `owners` writes, is
looked up in DataHub before anything is written: `owners.map` in ctx.yaml maps an entry to a URN explicitly; else
`@org/team` is the DataHub group whose id or name (or display name) is `team`, `@user` the user whose id or username
is `user`, and an email the user with that id or email, ignoring case. An entry that resolves to no user or group,
or to several, is not linked and is listed with the other owners not linked, never an error. Each entry is looked up
once per deploy, for pages and evals alike. A lookup that fails (an error, not "no such group") never removes an
owner: on a page the OKF import maps, such an `@` entry is handed to the import as written, so it stays unresolved
and the import removes nothing from `owners`. When DataHub answers none of the lookups, the deploy says so in one
line and adds none of CODEOWNERS' owners that run. A page's own `@` entries resolve to owners the OKF import maps as
the page's `owners` (attributed to the file); the file and `okfProperties.raw` are unchanged.

**CODEOWNERS' owners in DataHub.** CODEOWNERS' owners are ctx's, not the file's: ctx adds them to the document
itself, unattributed and marked by its source (`SOURCE_CONTROL`, the URL of the repo's CODEOWNERS), as a patch
after the page (OKF page or not), and never removes one. An owner from CODEOWNERS that a person removes in DataHub
is added back on the next deploy. An owner carrying that source is never reported as added in DataHub, whatever
CODEOWNERS says of the page now; and when a CODEOWNERS lookup fails in a run, that run reports no owner drift for
the pages it affects. So removing an entry from CODEOWNERS does not remove that owner in DataHub, and the same owner
a person added in DataHub stays theirs. An already-published page that DataHub lacks CODEOWNERS' owners for (after a
CODEOWNERS change) is rewritten by the next deploy to add them; until then `--check` and the drift check list it as
not deployed, which never fails the check or opens an issue, and they never count CODEOWNERS' owners in DataHub as
added there.

**What the deploy shows.** The deploy's log lists each page with its owners as the deploy gives them (`owners:
<urn>, ...`; CODEOWNERS' marked `(CODEOWNERS)`; `none` when neither names one), and its job summary's Owners column
shows the same: the users and groups DataHub resolved the entries to, or, when DataHub was not read, the entries as
the file and CODEOWNERS write them (CODEOWNERS' marked so). The owners to check follow the pages list in a block of
their own, on the same stream (counting distinct entries, not files), and in the job summary under their own
heading after the evals. When pages or evals publish with no owners because none of the entries CODEOWNERS gives
them names a DataHub user or group (placeholders aside), one line leads the block, the job summary's "Needs a look"
and the GitHub Actions warnings, naming the entries to map under `owners.map`; `--json` has it as `no_owners`
(`pages`, `evals`, `entries`, `unresolved`: each entry with `why` and the files it `governs`, `errored`,
`looked_up`). `ctx doctor` looks up the same entries ahead of a deploy (§7.10).

**Evals.** The deploy adds an eval's owners as technical owners: each entry that is a user or group DataHub has.
Unlike a page's, an entry DataHub has no user or group for, one that is not a valid id, and one that names no one
(`Jane Doe`) is a warning, in the dry run too, and is left out; a placeholder is listed among the owners not
linked, as a placeholder. An owner the eval lacks in DataHub is added on the next deploy, even when nothing else
changed; an owner added in DataHub is kept. The privileges this needs are in §5.6. An eval with no owner never
blocks, and `ctx test`'s attention list says "no owner" only when neither its `owners` nor CODEOWNERS names one;
owners never make a `candidate` eval block: `tier` governs blocking (§8.2).

### 7.9 Lifecycle policy

Experimental: these settings may change.

Three vocabularies meet here. `status` (`draft`, `stable`, `deprecated`) and `verified` (who reviewed a page, and
when) are OKF. Certification is DataHub's, on DataHub Cloud. Which status a page with none has, which pages
publish, and whether a review in git certifies a page are the installer's decisions, so they are settings:

```yaml
lifecycle:
  default_status: stable          # a page with no `status`: draft | stable
  publish:
    min_status: draft             # publish draft pages too (draft), or only stable and deprecated ones (stable)
    require_verified: false       # publish only pages whose current content a person verified
  certification:
    requires:                     # certify a document when every condition holds; not set (the default): none
      - human_verified            # a person's verified stamp covers the current content
      - stable                    # the page's status (after default_status) is stable
    on_content_change: flag       # certified, then the page changed: keep | flag | revoke
domains:
  finance:
    lifecycle: {publish: {require_verified: true}}   # a domain overrides only the keys it sets
```

These are the defaults, except `requires`, which defaults to none: a repo that sets nothing publishes every page
and certifies none. `ctx init` writes `requires: [human_verified]`. A nested domain inherits from its parent; a
domain that sets `requires` replaces the whole list. An invalid value is LIF001, and so is a condition ctx does not
know (the error lists `human_verified` and `stable`) and a `requires` without `human_verified`: the certification's
note names the stamp's person, so ctx certifies only from a person's stamp.

**A stamp covers the current content** when it was merged with or after the page's last content change: the
newest commit that changed the page's title or text. A commit that only changes frontmatter (a new stamp, owners,
tags) is not a content change, so a stamp added after the text covers it, and a stamp added in the same commit as
the text does too: the reviewer approved both. Only a `human:` actor counts (OKF §5.2). `ctx deploy` reads this from
git history; when the clone does not reach the change (a shallow checkout), the stamp is not taken as covering it.
History follows a move: git's rename detection, else the page with the same `id` that the commit removed. A
commit that moves a page and changes its text is a content change, compared with the text at the old path.

**Publishing.** A page is held back when its status is `draft` and `min_status` is `stable`, or when
`require_verified` is set and no human stamp covers its current content. A held-back page is published as
UNPUBLISHED (a document's state, reversible), not skipped: skipping would let the connector's cleanup delete a
document published before. When the page qualifies again, the next deploy publishes it as PUBLISHED, even if its
file did not change. A page certified in DataHub (by a person, not by ctx) is never held back; the run lists it.
ctx does not certify a held-back page from its stamp: that would publish it.

**Starter pages.** For each domain, `ctx init` writes two pages that say what belongs there, not anything about the
domain: `domains/<d>/domain.md` (`type: Domain`, owners `TODO(owner)` unless `--from-datahub` read them, and a line
saying the page holds the domain's business context, scope and owners) and `domains/<d>/gotchas.md` (`type: Gotcha`,
and a line saying cross-table gotchas go there). Until someone writes one, `ctx deploy` holds it back whatever the
policy says, published as UNPUBLISHED as above, so a stub an earlier deploy published comes down. A page is still
the starter when its `type` is the starter's and its body is, line for line, the text a `ctx init` wrote (the
domain's name in it); blank lines and spacing within a line do not count, and any other body publishes it. The body
decides: owners or other frontmatter alone do not, since real owners on init's text still say nothing to a reader. A
starter page a person certified in DataHub publishes, as any held page does, and is not listed as held. The document
stays (UNPUBLISHED), so the pages under the domain still publish and link to it, and the domain itself comes
from `domain:` and the identity map, not from this page. The run gives the reason "still init's starter text: write
the page's text, or delete the file": on one line in the log and the dry run's job summary (which leaves these pages
out of what would publish), and per page in `--json` `lifecycle.held`. `ctx status` lists each as a todo (one with
the domain's missing owners for a domain.md). `ctx check` notes how many after its summary (`held_back` in
`--json`); they are not in its page count. Other files `ctx init` writes (READMEs, listings, `.gitkeep`) are not
published.

**Certification** (DataHub Cloud; on a server without it, ctx skips it and says so for each page with a stamp):

- **Who `human:<id>` is.** `<id>` is the person's DataHub user id: the `<id>` in `urn:li:corpuser:<id>` (on a
  DataHub instance with single sign-on this is often their email). ctx also accepts the user's URN
  (`human:urn:li:corpuser:<id>`) and, when it is not itself a user id, the user's email, if exactly one DataHub
  user has it. A GitHub login counts only when it is also the DataHub user id. Any other actor is not a DataHub user,
  and the page is not certified.
- With `requires: [human_verified]`, a page whose latest human stamp covers its current content (and, when
  `requires` lists `stable`, whose status is stable) is certified at the stamp's
  time, with source `INGESTION` (a source system that carries its own certification signal) and a note
  `ctx: verified by human:<id> on <date> in <path>`, `<date>` the stamp's own, in the time zone it was written in
  (`2026-11-22` for `at: 2026-11-22T20:30-08:00`). DataHub records a certification as made by whoever writes it,
  so the certifier is the deploying account and the note names the reviewer. The stamp's person cannot be the
  deploying account's own user: the token that certifies cannot vouch for itself, so a stamp by the deploy token's
  own user never certifies. Each such page's reason is `the stamp names the deploy token's own user (<urn>)`, and
  the run says once what to do (`certification_note` in the JSON lifecycle): when DataHub marks the token's user a
  service account (§7.10), a person stamps the page; otherwise, if CI deploys with a person's token, replace it with
  a service account's (with the `gh secret set` command). The account is asked only then. A newer stamp renews a
  certification. A certification without ctx's note was made in DataHub, and ctx never replaces it. A certification
  cleared in DataHub after the latest stamp stays cleared: only a newer stamp certifies the page
  again, and the run lists it until then. On DataHub Cloud with `write_back` (§7.7), sync-back writes a certification
  a person made in DataHub into the file as a `verified` stamp, so the repo records it and ctx leaves it alone.
- Review in git is what makes the stamp trustworthy: the stamp is in the pull request, and the reviewer approves
  it with the content. Branch protection and CODEOWNERS decide who may approve; ctx does not check approvals.
- When a certified page's content changes after it was certified (ctx's own: no stamp covers the new content, or
  the page no longer has a status `requires` names, such as a page moved back to draft; one made in DataHub: a
  content change committed after it), `on_content_change` decides: `keep` leaves it,
  `flag` lists it as a warning (exit 0, and a GitHub annotation in Actions), `revoke` clears it, which DataHub
  records as a change by the deploying account. This applies too when a newer stamp could not be granted (an
  unknown person, no privilege): ctx's earlier grant does not stay on text its reviewer never saw. A clear that
  could not be made (DataHub refused it, or the token's user is unknown) is listed under `revoke_failed`.
- ctx writes the `certification` aspect with source `INGESTION`. The deploying account needs DataHub's Certify
  privilege (`CERTIFY_ENTITY`) on the documents; Edit Entity is not enough. `ctx doctor` checks it when the policy would certify or clear.
- **Every stamped page that is not certified says why**, in the log, in `--json` (`lifecycle.certification_skipped`)
  and in the dry run alike: certification is off in the policy (`requires` not set); the page's status is not one
  `requires` names (`status is draft; certification requires stable`); the stamp does not cover the current text (the
  commit that changed it, and whether the title or the text changed); the git history does not reach the change;
  the actor is not a DataHub user (and the forms accepted); the token lacks Certify; the server has no
  certification; it was cleared in DataHub after the stamp; the page is held back; the stamp names the deploying
  account; the page's own write failed in this run; or DataHub refused the write (its error). In GitHub Actions
  the list is also an annotation.
- **Certifications are written after the pages**, one write each, and only for pages whose own writes succeeded.
  Page writes are synchronous, so a read right after the deploy (`--check`, a drift run, a person or an agent) sees
  what it published. A document new in this run is certified once DataHub shows it with its domain and owners (a
  bounded wait); one still not readable is skipped ("not yet readable"), and the next deploy checks it. A refused
  certification is a warning for its page (exit 0); if it was to replace ctx's earlier grant from a stamp that no
  longer covers the text, `on_content_change` applies to that grant. `--dry-run` writes none and lists the same
  decisions, with the aspects in `certifications.json` next to `mcps.json`.
- Whether ctx's own grant still holds is decided by the stamp it came from (the person and date in its note):
  it holds while that stamp covers the current text. A certification is ctx's only with source `INGESTION` and
  ctx's note; one made in DataHub (`MANUAL`) never is, whatever its note. A held-back page is not certified from
  its stamp, and a certification ctx granted it before is cleared (`cleared_held`; a refused clear is in
  `revoke_failed`, with the held reason).

**Metrics.** A metric (§4.5) is certified by the same policy and rules as a page, as its DataHub Metric (the
`certification` aspect on `urn:li:metric:…`; DataHub Cloud), and needs Certify on Metrics:

- **An inline metric is reviewed with its page.** Its page's stamp, policy and decision are the metric's: it is
  certified when the page is, with the page's note (`… in <page path>`), held, flagged, revoked or skipped with it.
- **A metric in a semantic model** carries its own stamp, `verified` in its DATAHUB extension (§4.5), checked as
  OSS004 (a malformed stamp is ignored; the rest of the extension still applies). It covers the metric's
  *definition*: everything Ossie says about it (name, expression, description, `ai_context`, …), its
  `display_name`, and the datasets its expression reads (each one's `source` and DataHub dataset), since pointing a
  metric at another table changes what it computes. The rest of the extension (owners, terms, upstream datasets, stamps) and
  the file's other metrics are not the definition, as a page's frontmatter is not its text. So the same rule holds:
  the stamp covers when it was merged with or after the newest commit that changed the definition, and a stamp
  that was already on the old definition is not a review of the new one. The policy is the model's domain's;
  `stable` in `requires` reads `default_status`, as Ossie has no status. The note is `… in <model path>`.
- A metric is never held back (the `publish` settings are for pages), and its reasons, grants, flags and revokes
  are listed under its id (`metric:<domain>.<name>`) wherever a page's are under its path. `ctx doctor` asks about
  Certify on every metric the repo publishes when the policy would certify. ctx asks DataHub about documents
  and metrics separately, so a DataHub whose GraphQL has no Metric type still certifies pages; each stamped
  metric then says it could not be read.

ctx does not check that the stamp's person may certify in DataHub (their own `CERTIFY_ENTITY`).

### 7.10 `ctx doctor`

Whether the DataHub token (`DATAHUB_GMS_URL`/`DATAHUB_GMS_TOKEN`, else `--datahubenv`) can do what `ctx deploy`
will do for the repo, asked of DataHub; nothing is written. Each check is `ok`, `missing` (with `fix`: the
privilege to grant, as DataHub's policy editor names it) or `unknown` (DataHub could not say: an older server, or a
failed read). Unknown is never reported as ok. A check with nothing yet to check against (an eval privilege before
the DataHub instance has any eval) is `pending`: shown as a note, neither missing nor unknown, so a fresh instance
passes.

ctx checks what publishing the pages needs: creating documents (the Manage Documents platform privilege, or Create
Entity on documents), editing (and so removing) the document of every page it would publish, and unpublishing the
copies listed under `supersedes`. A page not yet in DataHub is checked by the URN it will get. It also checks Edit
Entity on data jobs, for the deploy's checkpoint: each deploy ends by writing the stale-page removal checkpoint the
next deploy reads to find pages removed from the repo, a dataJob named for the deploy's pipeline
(`ctx-deploy-<owner>-<name>`). When a deploy's write is refused (403), its error names what DataHub refused: a
document (Manage Documents), the checkpoint (Edit Entity on data jobs; the pages were written before it), or another
entity by URN. A repo with skill bundles (§11) is also checked for Edit Entity, Edit Owners (or Manage Owners) and
Edit Domains (or Manage Domains) on agent skills. Missing is never blocking: the deploy publishes the pages and
lists each refused skill under `skills_not_written`. A DataHub without the agentSkill entity is `pending`. Each
installed, available deploy hook (§8.4) checks what it needs through `access(ctx)`; a hook that provisions a setting
the target turns on but has no `access` is listed as unknown. A target setting no hook handles is missing (§7.7).

**Service accounts.** Doctor names the token's user, and whether DataHub marks it a service account (the
`SERVICE_ACCOUNT` sub-type, on a DataHub with service accounts). ctx never guesses from a user's name. When the user
is not marked, or DataHub cannot say, doctor notes that if this token is also CI's `DATAHUB_GMS_TOKEN`, CI deploys as
that user and pages that user stamps as verified are not certified, and that if the user is a person's account, a
service account's token should replace it (the `gh secret set` command). In GitHub Actions the token is CI's, and
the note says so. A deploy does not ask. `ctx init --set-secrets` puts the same note in its `notes`, about the token
it just stored; when it could not read who the token is, a neutral line says to use a service account's token.

**Owners.** In a repo, doctor also looks up each CODEOWNERS entry that gives a page or eval its owners (the
evals only when a deploy hook publishes them), as the deploy does (§7.8, the same
lookups). An entry that names no DataHub user or group is a warning, never a failure (the deploy publishes without
that owner and says so): doctor lists it with the pages and evals that get no owner from it and why, the line the
deploy leads with when pages or evals publish with no owners, and `owners.map` lines to fill in (`"@org/team":
urn:li:corpGroup:<?>`, `"@user": urn:li:corpuser:<?>`). Init's placeholder entries are left to `ctx check`. A
lookup that fails is a warning too, never a failure: no deploy privilege depends on it, and the deploy publishes
without the owners it cannot look up. JSON: `owners` (as the deploy's `no_owners`), null when DataHub refused the
token or did not answer who it is (no lookup is asked then) or every lookup failed; `owners_warning`, the line when
lookups failed, else null.

`ctx init --set-secrets` runs it after storing the token. `ctx deploy` runs the same checks before it writes (not
with `--check`): a missing check marked `blocking` stops it (exit 3, nothing written; a dry run only reports it), and
any other missing check is a warning (`access` in the JSON). Page checks never stop a deploy: DataHub can be set up
not to apply its policies to ingestion, which is how pages are written, so a page check can say missing for a write
that would work. The checkpoint check is a page check. A check that fails to run is a warning and never stops a deploy.

Outside a context repo (no `ctx.yaml` in the directory or above it), doctor checks the token alone: that DataHub
accepts it, who it is (and whether it is marked a service account), and whether it can create documents; it says
to run it in the context repo for the rest. Its JSON has `scope: token` (in a repo, `scope: repo`), and `repo` and
`deploy_mode` null.

Exit codes: 0 every check ok, 2 no `datahub` target, 3 something missing, something it could not check (any
`unknown`, such as DataHub unreachable: the last line is a `?` verdict naming why, and `ok` is false), or no
credentials. JSON (`ctx/v1`):
`scope`, `repo`, `server`, `actor`, `personal_token` (true: not marked as a service account; null: DataHub did not say),
`account` (`service_account`, `not_marked`, or null), `deploy_mode` (as in `ctx status`), `checks` (each `name`, `status`, `detail`, `fix`, `blocking`, `source`:
`ctx` or the hook's name).

## 8. `ctx test`: static tests, then evals

`ctx test` runs two kinds of test. **Static tests** come first: everything `ctx check` checks (without fixing),
then the test-stage checks (§8.4). They are offline and deterministic. On an error `ctx test` stops with status
`static` (exit 1), says so in the PR comment, and runs no eval: a change that fails them is not worth asking an
agent about. `ctx test --static` runs only this part, offline, with no credentials. **Evals** follow.

ctx owns everything that must be the same whoever answers: which evals run, both sides, retries, the verdict, the
outputs and the exit code. An **eval harness**, a plugin (§8.4), asks the questions. ctx ships none; with none
installed, `ctx test` runs the checks (§8.4) and reports that the evals were not run.

### 8.1 What runs

1. **Snapshot.** The working tree, uncommitted and untracked files included, is committed to a temporary tree; the
   index and branch are untouched. CI passes `--base` and `--head` refs instead.
2. **Select.** Every page kind agents read is staged: Table, Guide, Policy, Decision, Runbook, Routing, Domain and
   Gotcha (domain and gotcha pages are published as documents too). An eval is affected when its `covers` names a
   changed page (by id), a table that a changed guide, decision, runbook, domain or gotcha page `covers`, what a
   changed policy `applies_to`, or the domain of a changed domain or gotcha page. An eval covers its domain, and a
   gotcha page is matched on its domain: for both, the declared `domain:`, else the domain whose folder holds it.
   Guidance about no table (messaging, a routing page) is tested by evals that name the page. A change to any
   file of a skill bundle selects the evals that cover the skill (`skill:<name>`, §11.4).
   When no eval covers the changed pages, the summary says how many pages it changes that no eval covers and
   their ids. `ctx test --dry-run` and `ctx status` select by the same rule.
   **Rank.** When more evals are affected than the cap (ctx.yaml `test.max_evals`, else 6; `--max-evals N`;
   `--all-evals` or, in CI, the `ctx:all-evals` label: no cap), the highest ranked run, in this order:
   (1) locked evals; (2) evals the change adds or edits, which have never run as they are; (3) an eval covering a
   changed page that no eval above it covers, so every changed page gets one eval before any gets a second;
   (4) the most overlapping ids (an eval in a changed gotcha's domain that also covers a table the gotcha names
   before one matched on the domain alone); (5) the riskiest on main: last result failed or errored, then results
   that flip, from the harness's recent results (`EvalHarness.recent_results`, §8.4; none: this step changes
   nothing); (6) by id. Steps 1–4 and 6 read only the repo, so the order is the same on every run; step 5 only
   reorders, never changes a verdict, and a harness that cannot say leaves it out. The dry run (offline, so
   without step 5) prints each eval's reasons, and a capped run's PR comment lists them and names the evals
   left out, with how to run them (`--all-evals`, the label) and where the cap is set. `ctx init --github` (with
   `--set-secrets` or `--protect`) and `ctx upgrade --github` create the `ctx:skip-evals` and `ctx:all-evals` labels
   a repo lacks, and leave a label the team already has as it is. Changed pages that no eval covers are
   reported as untested, with the `ctx new eval` that would cover them: the ids above that an
   eval's `covers` may name (any page id but a domain's, or a metric, segment or entity; not a URN).
   An eval the PR adds is selected the same way and runs from the PR's YAML on both sides, so a new eval goes in
   the same PR as the page change it tests and shows the change as *got better*. An eval that already exists runs
   at main's version even when the PR edits it.
   A page counts as changed only when an agent could notice: when its title, any frontmatter value or the words
   of its body differ. A `name:`/`title:` key rename, reordered or requoted YAML, or reflowed whitespace reads the
   same; such pages are reported as `unseen` and not staged, and an eval whose YAML parses the same is not changed.
   A change to `verified` alone counts: a stamp is a trust signal that retrieval ranks by.
   `--select FILE` (JSON, `{"evals": [ids]}`) adds evals to the selection, for a selector that knows more than
   `covers` (such as which pages each eval read on its last run). It only adds: an eval whose `covers` meets a
   changed page always runs.
3. **Prepare two sides.** *main* has the changed pages as they are at the merge base, *PR* as they are at the
   head. For each side the harness gets every changed page as that side has it (the body DataHub serves for it:
   a table page rendered, any other page as the file; none when the page does not exist on that side, or is
   a starter page still holding init's text, which `ctx deploy` holds back, §7.9), at the document
   URN it publishes to (§6.2), and the copies to hide: those listed under `supersedes` in that side's identity
   map. Everything else is the same on both sides, so the change is the only difference. Each side gets its own
   session and a private temporary directory, deleted afterwards; both sides run at once (`--sequential`: one
   after the other), and retries reuse what each side prepared.
4. **Answer and grade.** Each eval is asked on both sides. A try the harness graded keeps its grade; any other is
   graded by the judge (§8.4). A try with no grade **errored** (the harness, its session or the model gateway
   failed, or it timed out): it is no try at the question, so it is never counted as one, never says whether the
   agent read a changed page (its `read_page` is null), and keeps the harness's `error` as its cause.
5. **Retry flips.** An eval whose result differs between sides gets 2 more tries on each. A
   capped run says so at the top of its PR comment: how many of the affected evals ran, and that the rest did not.
6. **Decide** per eval, by majority over graded tries (pass ≥ 75%, fail ≤ 25%, else mixed): *got worse*, *got
   better*, *same*, *unclear*, *flaky*, *errored* (a side has no graded try and was asked: its tries errored),
   *didn't run* (a side was never asked). A *got worse* or *got better* whose every failed try on the
   losing side wrote the same query (normalized) as a passing try is a *grader split* instead: the grader changed
   its mind, not the answer, so it counts as *same* and never blocks. Likewise a *mixed* side whose every failed
   try wrote the same query as a passing try on that side counts as a pass before the decision.

### 8.2 Verdict

- **fail** (exit 1): a blocking eval got worse. An eval blocks unless it is a `candidate` or has no owner (its own
  `owners`, else CODEOWNERS' for its file, §7.8), so a `locked` eval whose own `owners` are placeholders blocks when
  CODEOWNERS gives its file a real owner. A placeholder never counts (§7.8). The PR comment says why
  a blocking eval that got worse, was unclear or didn't run blocks: its tier and owner, and where the owner came
  from (`blocks: locked; owner @org/team from CODEOWNERS`).
- **inconclusive** (exit 4): a blocking eval did not run, errored or was unclear; a candidate eval never decides.
  Also when the harness stopped before anything was compared, or when every eval errored: then the summary says it
  couldn't check, the heading names the cause in a few words (`⚠️ Inconclusive: LLM gateway unavailable (502)`;
  `verdict.errored.heading`) and the line under it quotes it in full.
- **Errored evals** are no evidence either way. A blocking one holds the run at inconclusive, as above; a
  candidate's is left out of the verdict, which the evals that ran decide. The summary says how many errored and
  why (the most frequent cause, then how many tries had another), never that the agent was not shown the changed
  page, and while any eval errored it never says safe to merge. A cause is shown and kept (the summary, its heading,
  `verdicts.json`, `results.jsonl`, `--json`, annotations) redacted: a URL as its scheme and host only; the value after a
  secret-looking name, also inside a longer one (`api_key`, `API key`, `token`, `secret`, `password`, `key=`, `auth=`,
  `FOO_API_KEY=`, `DATAHUB_GMS_TOKEN=`; after a space only a value of 8 or more characters with a digit), a `Bearer`
  credential, an `sk-` key, a JWT, a known credential prefix and a long string (32 characters or more) masked as
  `***`, unless it is a snake_case or kebab-case name, a UUID, or a word in one case or in camelCase; and no source
  location.
- **pass** (exit 0): nothing blocking got worse. Better results and non-blocking regressions are reported.
- **baseline** (exit 0, or 4 if nothing ran): the PR changes evals only. Each added or edited eval runs once on
  main, from the PR's YAML. A new eval failing on main is expected when evals come first; the following context
  PR shows it as *got better*. A baseline never blocks.
- **skipped** (exit 0): no eval harness is installed (§8.4). The checks ran; the summary says the evals were
  not run.
- **checks** (exit 1): the evals would pass, baseline or be skipped, but a check `ctx test` runs after the static
  tests (such as `deploy-plan`) found an error. Those checks do not stop the evals; they fail the run after them, and
  the summary's heading says so. `ctx test --static` lists their findings; `ctx check` does not run them.
- **not checked** (status `pass`, exit 0): the PR changes nothing an agent reads, or no eval covers the changed
  pages. No eval ran.

The verdict is kept in `verdicts.json` as `verdict.safe` (the verdict word, `Pass`, `Fail` or `Inconclusive`, and
the summary line) and `verdict.helps` (whether the change helps, and its line): `helps`, `tested`,
`fails with and without this change`, `no change in results (<k> of <n> questions fails on main too)` (`fail`
when k is more than 1; without the words outside the brackets when another eval's result differs between the sides),
`already correct on main`, `changes answers`, `read the change`, `eval disagrees with this change` or `benefit not
measured`. Unless the verdict is `fail`, an eval that got worse, or was unclear with no larger share of passing tries
with the PR than on main, takes `helps` instead: `<k> questions worse with this PR` (`, <u> unclear` when such evals
were unclear too), else `<u> questions unclear: fewer passing tries with this PR` (`no more` when some kept the same
share). When every eval that ran failed on both sides, whether or not it tests the change, `helps` says `fails with
and without this change` (unless an eval expects the old guidance) and the summary line says nothing got worse,
never safe to merge.

The summary's heading is `## ctx test report · ` and a phrase for the verdict: `✅ Safe to merge` (Pass with status
`success`, when the summary line says safe to merge), `⚠️ An eval expects the old guidance` (Pass, `helps` is `eval
disagrees with this change`), `⚠️ Probably safe` (Pass, a candidate eval got worse, didn't run or was unclear),
`⚠️ Nothing that ran got worse` (Pass, an eval errored and none that errored blocks), `⚠️ Nothing got worse` (Pass
otherwise), `❌ Got worse` (Fail) and `⚠️ Inconclusive` (Inconclusive; `⚠️ Inconclusive: <cause>` when every eval
errored). Unless the
verdict is `fail`, the evals that got worse or were unclear with no larger share of passing tries follow, so the
heading never reads as fine while the table shows an eval doing worse: `· <k> questions worse` (`, <u> unclear`),
else `· <u> questions unclear`. `✅ Safe to merge` is followed by how many questions fail on main and with the PR,
whether or not they test the change, when any do (`✅ Safe to merge · 3 questions fail on both sides`): nothing got
worse, but the heading doesn't read as all fine while the table marks them. The other summaries' headings use the same form: `❌ Static tests failed`, `❌ Checks
failed` (then what the evals found), `📋 Baseline`, `⏭️ Skipped`, `➖ Not checked`. The workflow template's own
summary for the `ctx:skip-evals` label keeps its wording (`ctx test: evals skipped`), so a repo's workflow still matches
the template. The summary is a one-table report (§8.3).

An eval *fails on both sides* when it ran, tests the change (its reference or the agent's queries use what the change adds or removes; reading the changed page alone does not count) and failed on main and
with the PR, by the same majority as each side's result. `fails with and without this change` means every eval that
tests the change fails on both sides; `<k> of <n> questions ...` means k of the n that test it do. Nothing got
worse, so the verdict stays `pass` (exit 0), but while any eval fails on both sides the summary never says safe to
merge. When the verdict is `pass` and no eval got worse, didn't run or was unclear, the summary line (`verdict.safe`; the comment counts them
and marks their rows) names those evals by question (the first three, then how many more) and says the change doesn't make them pass, so look at the eval or
the page; with `fail`, `inconclusive` or a candidate eval that got worse, didn't run or was unclear, that line says
so instead and `helps` counts them, or, when it says `helps` or `eval disagrees with this
change`, the attention list. An eval that got better (`helps`) or expects the old guidance (`eval disagrees with
this change`) takes `helps`, even when every eval that tests the change fails on both sides, and
the summary still names the failing ones. When the others that test the change passed on both sides with the same
result, the summary says they were already correct on main, so the run shows no benefit either; one that got worse
is called that. The summary's list of evals that need attention says how many fail on both sides, and what every
eval shares as one sentence (`**All 5** are candidate evals.`). The summary
describes a metadata eval (`eval_type: METADATA`, else `grading: answer` or `judge_only`) in terms of answers and
its reference answer, and the others in terms of queries and their reference query.

A check error (§8.4) makes any of these exit 1 when it would otherwise exit 0.

### 8.3 Outputs

To `--out` (default `~/.cache/ctx/runs/<repo>/<timestamp>/`), never into the repo, because answers can hold your data:

- `results.jsonl`: one line per finished try, written as it finishes: `side`, `round`, `run_id`, `eval`,
  `eval_urn`, `result` (`PASS`, `FAIL`, or anything else for no grade: the try errored), `error` (why, redacted as
  §8.2 says), `sql` (the
  harness's query, else the query the reply leads with, below), `answer` (the harness's reply as text), `failed`
  (the grader's notes), `read_page` (whether the agent read a changed page; null when the harness cannot see that
  or the try errored), `read_copies`, `revision`, `items` (each judge item's `{name, result, note}`, §5.5; empty
  when the grader gave none or the try errored).
- `verdicts.json` (the verdict, with `errored`: null, or the errored evals' count, `tries`, `causes` (each `cause`
  and `tries`), `heading` and whether `all` errored; and each eval, with its `errors`: errored tries per side and
  their `causes`), `summary.md` (the PR comment, anchored by `<!-- ctx-eval-gate -->`), `consistency.json` (each
  side's query-shape report, when the harness gives one), `runs/<run_id>.json` (the harness's record of each try),
  `gate.log` (progress and the harness's diagnostics).

A static failure writes its `summary.md` there too. In CI, the ctx-test workflow uploads the folder as the run's
`ctx-test-run` artifact, and the PR comment's "Run details" link points at the run's artifacts. The artifact holds
each try's SQL, the agent's answers and the grader's notes (the harness's records under `runs/` included); anyone
who can read the repository can download it, and on a public repository anyone signed in to GitHub can. GitHub keeps
it 14 days. A pull request from a fork runs without the repository's secrets, so its job skips and uploads nothing.

The summary (the PR comment) reads as a short report. Under the heading: one line saying what the PR changes,
counted by kind (`This PR changes 1 guide and 1 routing page, covering 3 tables.`), and how many of the evals it
affects were checked (`6 of the 20 evals this PR affects were checked (**capped**).`; an eval that errored or didn't
run was not checked, and the line says how many: `4 of the 6 ... were checked; 2 errored.`, or `None of the 6 ... could
be checked: 6 errored.`); then at most one line, only when
the table alone would mislead: every eval errored (that it couldn't check, and the cause in full), the verdict is
Fail (the summary line, then how many errored and why when some did) or Inconclusive (the summary line), some evals
errored (how many and why), a candidate eval decides nothing
(the summary line), an eval expects the old guidance, questions fail on both sides (how many, whether or not they
test the change: `2 of the 3 questions fail on main and with this PR, so they can't show whether this change works:
...`, with how many of them test it when only some do), or the benefit wasn't measured. That line names no question,
and its counts agree with the table's and the heading's: when the table holds more questions than the line is about,
it says of how many (`Of the 2 questions, 1 tests this change, ...`), when some got better while others fail on both
sides, it says both, and every row the table marks as failing on both sides is counted. Then one table, `Question | main | this PR | Result`: each
question cut to 70 characters, each side's passing tries (`Pass` or `Fail` for one try, else `1 of 3`; `Errored`,
`Didn't run`), and the result: `❌ Worse`, `❌ Errored: <cause in a few words>`, `⚠️ Didn't run`, `⚠️ Unclear`, `✅
Better`, `⚠️ Fails on both sides` (`, different query` when the agent's query changed with the PR), `⚠️ Eval expects
the old guidance`, `➖ Different query, still passes` (an answer eval: `answer`), with why an eval blocks (`(blocks:
locked; owner @org/team from CODEOWNERS)`) or that a candidate that got worse doesn't. Rows go worse, errored or
didn't run, unclear, better, then the same results worth a look: an eval that expects the old guidance, one that
fails on main and with the PR by the majority (whether or not it tests the change), and one whose query or answer
changed with the PR. The rest (the same result as main, a flaky first try, a grader split) fold into one last row,
`_<n> more, same as main_`; a row shown is never counted there. Collapsible blocks follow: `Details: the <n> questions
that moved`, one part per question in the table's order, then the questions with the same result as main; the evals
that need attention; the evals this PR changes; the DataHub copies this PR hides or shows; and how this check works
(the ids the evals were matched on, the cap in full, who asks and grades, the retries, the evals graded from the
repo's YAML, split into those `ctx deploy` published to DataHub, by their marker, and those not in DataHub yet, when
the harness's token can list DataHub's evals, and pages that couldn't be tested). Each question is in the table once and has one part in the details:
its whole question as a heading, both sides' results, what it says about the change (tested it, never shown the
changed page, ...) and whether it blocks; for an eval whose sides disagreed at some point, each try's grade, each
distinct failure once (at most two; this PR's first for an eval that got worse or is unclear, main's first
otherwise) and the first failed query, of that side, and the first passing one; each judge item; and each side's answer: the try that matches its majority (a
failed one when its grades are mixed; the first when none was graded), its query fenced as `sql` (an eval graded on
its answer: the answer's text), and the grader's reason in one line. The query is the try's `sql`: the harness's, or
else the query the answer leads with, the one a grader judges as its primary query. That is the first SQL block (a
fence starting with WITH or SELECT, untagged or tagged with anything but a non-SQL language such as `python` or
`text`, so `sql` and a dialect such as `snowflake` count) with substance: it reads a table (FROM or JOIN, not the
FROM inside EXTRACT, TRIM or SUBSTRING) and is more than a peek; with none, the first SQL block. A peek selects from
one table with no filter, join or grouping and caps the rows (`LIMIT n`, `TOP n`, `FETCH FIRST n ROWS ONLY`, `SAMPLE
(...)`). The same query is what ctx compares between tries (same query, graded differently). When the answer holds
more queries with substance (a cross-check, an optional variant), the comment says how many and that the first is
shown; the whole answer is in the run's results. A query the eval's explanation above already shows is not repeated. A harness that gave no text is said to
have given none. Long answers, queries and lists are cut, saying so and counting what was left out, and the
whole summary stays under GitHub's comment limit (65,536 characters), with a note pointing to the run details.
Answers cannot break out of their fences, text outside a fence is HTML-escaped, and `@mentions` and issue references
are neutralised, so the comment mentions nobody and links no issue (the drift issue's text likewise).
`verdicts.json` keeps the wording raw.
The answers are shown in every repo, whatever its visibility; `drift_diff` governs only the drift issue (§7.7).
The footer starts with `Static tests passed (N warnings)`, counting the warnings of ctx check's tests and of the
checks only `ctx test` runs (listed in a collapsible block above it), then the commit, the questions, the tries and
the run's artifact; a summary with no footer has that line under the heading.

In the summary's table a side whose tries errored reads `Errored`, and the eval's result names the cause in a few
words. An eval that was decided on its graded tries while others errored (a retry, say) says how many errored and why
in its part of the details. The footer counts errored tries apart from the tries (`3 questions · 6 errored
tries`).

`--report github` posts the summary as the PR comment (one comment, updated in place), adds it to the job summary
and annotates a failed or inconclusive run, naming the cause when evals errored (a warning when the run otherwise
passed); the job reports the `ctx-test` check by its exit code. `--report json`
writes the `--json` envelope to `ctx-test.json`.

### 8.4 Plugins

Plugin API 1, under `ctx/v1`. A plugin is a Python entry point in the environment ctx runs in. Its name is the
entry point's name; it names a class (ctx calls it with no arguments) or an instance, importing its interface from
`datahub_context.plugins`. `docs/plugins.md` is the guide to writing one.

| Entry point | Provides | ctx ships |
|---|---|---|
| `ctx.eval_harnesses` | How a question is asked: question in, a `Turn` out. Optionally, `recent_results`: each published eval's recent results on main, which ranking uses (§8.1 step 2). | none |
| `ctx.judges` | Grading for answers a harness did not grade. | `sql-match`: the answer's query (the one it leads with, §8.3) must be the reference's (normalized). |
| `ctx.checks` | Deterministic rules for `ctx check` and `ctx test`. | `deploy-plan` (in `ctx test`): DPL001 for each reference `ctx deploy` would leave unlinked. |
| `ctx.reporters` | Where results go. | `github`, `json` (§8.3). |
| `ctx.deploy_hooks` | Server-side setup that follows `ctx deploy` (§7.7), such as `write_back` and `evals`. | none |
| `ctx.importers` | Documents from another system, for `ctx import <name>`. | none (`guides`, `datahub` and `evals` are ctx's own commands) |
| `ctx.telemetry_sinks` | Where anonymous telemetry goes (§12): `send(events)`, and optionally `enabled()` (None, or why it sends nothing here). An installed sink replaces ctx's own. | `datahub`: the DataHub project's public endpoint. |

**Loading.** A plugin that fails to import, declares another plugin API (`api`), lacks its method, or shares a
name with another is left out and listed with the reason by `ctx plugins` (exit 1) and as a warning by the
command that would have used it. It never stops a command that does not need it.

**Credentials.** Every plugin gets the DataHub URL. A plugin gets the token only if it declares `needs_token`.

**Importer.** `ctx import <name>` runs the importer of that name (lower-case letters, digits, `-` and `_`; not
`guides`, `datahub` or `evals`). It declares its own options (`ImportOption`: a name, help, `multiple`, `flag`,
`required`, `envvar`), which cannot reuse the options every importer command has (`--repo`, `--root`,
`--datahubenv`, `--type`, `--force`, `--rename-on-conflict`, `--suffix`, `--report`, `--adopt`, `--base`, `--verbose`,
`--json`); an importer that
does is left out, as is one named for a command ctx has. Each option is the flag, else ctx.yaml
`import.<name>.<option>`. `available(ctx)` returns None or why it cannot run (exit 3). `items(ctx)` yields one
`SourceItem` per document: `id` (stable in the source; no `@` or whitespace), `path` (in the source), `body`
(Markdown, copied byte for byte; it may start with frontmatter when `frontmatter` is empty), and optionally
`title`, `frontmatter`, `type`, `version` and `url`. An exception from it is reported as the source being
unreadable (exit 3). ctx makes the pages by the rules of `ctx import guides` (§7.3.1): the item's `path` places it as a
file's path under `--path` does, ctx.yaml `import.<name>.domains` maps a source folder to a domain, `title` and
`type` stand in for frontmatter the item lacks, and `migrated_from` is `<name>:<id>`, then `@<version>` when the
item has one. An item that cannot be a page is skipped with why: no id or one with `@` or
whitespace, an id given twice, a path that is empty, hidden or has `..`, a README, agent instructions or a listing
name, frontmatter that is not a YAML mapping, an empty body. The importer never writes to its source, and no
imported page is marked verified. `--json` is `ctx import guides`'s, with `source` the importer's name and each
`imported` entry's `url` when the item had one, and without `staged` and `overlaps`. The pages go to the importer's snapshot
branch (§7.3.5).


**Eval harness.** `available(target)` returns None, or why it cannot run against this DataHub. `start(run)` opens
one side's `Session` (`run`: the target, the side, a private directory, a log file kept with the results, and the
evals the session may be asked). A session's `prepare(arm)` makes the side's pages what the agent reads and
returns the URN each page is served under there, and any page it could not put in front of the agent with why
(`untested`; the comment names them, and `verdicts.json` keeps them by reason); `ask(asks)` yields one `Turn` per `Ask` as each finishes;
`shapes(ids)` optionally returns a query-shape signature per try; `close()` ends it. A `Turn` carries the reply,
the SQL (else ctx takes the query the reply leads with, §8.3), the tool calls, the URNs the agent read or cited,
cost, an error, the harness's own grade, a record of the try, and `answered_as`: set only when the try was answered
as another agent than the eval's own (e.g. DataHub's base eval runner), to that agent's URN. An eval written for an
agent (`target_agent`) is sent with it (`agentUrn` in its definition). When a harness says a try was answered as
another agent, the PR comment says so for that eval (on its row, in its details and in the attention list, and once
up front when several evals are affected), even if the repo names no agent (the eval DataHub holds may), and
`--json` gives the eval's `target_agent` and `graded_with`. It never changes what blocks. The harness declares what it can see
(`observes`: `sql`, `documents`, `grade`, `tool_calls`, `cost`, `shapes`) and whether it grades (`grades`). What a
harness cannot see is unknown, never a pass: no cited URNs means `read_page` is null, and a try without a grade
counts as not run. It may supply the words the PR comment uses for who asked and who graded (`words`).

**Choosing a harness.** `--harness NAME` (or `CTX_HARNESS`); else the one installed. Several installed and none
chosen: exit 2. The one chosen is not installed, failed to load, or is unavailable: exit 3 with the reason. None
installed and none chosen: the evals are not run, and the run is `skipped` (§8.2).

**In CI.** `ctx-test.yml` installs ctx and each package in the repository variable `CTX_PLUGINS` (from
`CTX_INDEX_URL` when set) and passes the variable
`CTX_HARNESS`. `ctx init --set-secrets` sets these on DataHub Cloud: it reads the DataHub Cloud package index (the
DataHub token as the password), and when that lists a ctx plugin (a project other than `datahub-context` whose name
has a `ctx` or `context` part) it sets `CTX_INDEX_URL` to the index, `CTX_PLUGINS` to each such plugin, and
`CTX_HARNESS` to DataHub Cloud's harness. A repository
variable already set to another value is kept and reported. Anything else (no index, an index without
a plugin, an index it cannot read) sets none of them, and `ctx init` says why.

**Index credentials.** Every workflow's install step authenticates to `CTX_INDEX_URL` with the secrets
`CTX_INDEX_USERNAME`/`CTX_INDEX_PASSWORD` when `CTX_INDEX_PASSWORD` is set. Otherwise, when the index is on the same
host as `DATAHUB_GMS_URL` (the DataHub instance's own index), it sends `__token__` and `DATAHUB_GMS_TOKEN`; the DataHub token is
never sent to any other host. So a DataHub Cloud repo needs only the DataHub URL and token.

**Judge.** `available(target)` as above; `grade(case, turn, target)` returns a `Grade`: `PASS` or `FAIL`, anything
else for no grade, with the grader's note for each failed condition. A harness that grades its own answers needs
no judge. Otherwise ctx uses `--judge NAME` (or `CTX_JUDGE`), else the harness's `default_judge`, else the one
installed; several and none chosen is exit 2, none installed or unavailable is exit 3.

**Check.** `run(ctx)` returns findings (§7.4) or why it did not run. `stages` says where it runs: `check` (offline,
no token) and/or `test`. An error fails the command as a built-in rule does. A check that raises or did not run is
reported as not checked, never as passed. A plugin's rule ids should carry a prefix of its own.

**Reporter.** `report(result)` sends the result somewhere and says where. A reporter that is missing, unavailable
or fails is a warning: where results go never changes what the check decided.

**Deploy hook.** `run(ctx)` keeps what the datahub target asks the server to run in step with it, and returns a
`DeployHookResult`: `actions` (one line per change made, or on a dry run that would be made; none when everything
already matches), `warnings`, and `skipped` (why the hook did nothing on this DataHub, such as a feature the
server lacks; not a failure); a hook that handles `evals` also returns `edited_in_datahub`, `not_deployed`,
`no_baseline` and `edited_values`, which `ctx deploy --check` reports (§5.8). `ctx` is a `DeployContext`: the clone, `owner_repo`, `branch`, `commit`,
`path_prefix` (the context root inside the repo), `target` (the datahub target as written, `write_back`,
`import_mode`, `okf` and the rest; `write_back` is that setting with ctx's defaults filled in, or None;
`source_identity` is the connector settings that decide the documents' URNs and hierarchy, exactly as ctx deploy
sets them: `repository`, `branch`, `path_prefix`, `parent_document_urn`, `create_repo_root_document`,
`document_import_mode`), `dry_run`, `max_retire` (the most a hook may remove in one run, `--max-retire`),
`evals` (for a hook that handles `evals`: the repo's evals at the commit, each a `DeployEval` with `id`, `path`,
`definition` in DataHub's EvalDefinition shape, `tier`, `owners` as URNs, `datahub_urn`, `target_agent` and
`not_mapped`; None when the target sets `evals: false`), `evals_skipped` (evals ctx did not build, with why),
`evals_not_read` (the ids of eval files ctx cannot read, §5.2: the hook writes nothing to their DataHub evals and never retires them),
`documents` (every page at the commit as a `DeployedDocument`: `path` from the repo root, the `urn` it publishes
to, and `held`, why the lifecycle policy holds it back, or None when it is published),
the DataHub URL, and, for a hook that declares `needs_token`, the
token and a `graph` (acryl-datahub's `DataHubGraph`). `ctx deploy` runs every installed hook, by name, after the
pages are published (never when publishing failed), whether or not the target sets what the hook handles, so a
hook removes what it provisioned once its setting is gone. On `--dry-run` a hook reads what it needs and writes
nothing. `--check` runs only the hooks that handle `evals`, as a dry run, and only when the target publishes evals
(§5.8); one that fails there exits 3. A hook raises `DeployHookError` (with `environment` for a credentials or privilege problem: exit 3) or
any exception to fail the deploy with its message; the pages stay published. `handles` names the target settings
it provisions (`write_back`, `evals`). A target that sets `write_back` with no available hook that handles it
fails before anything is written (exit 3); `evals` is optional, and without a hook the evals are skipped with a
line in the output. A hook that fails to load or is unavailable is skipped and listed in the output. A hook may
also implement `access(ctx)`, which returns what `run` would need the token to be allowed to do, as `AccessCheck`s
(`name`, `status`, `detail`, `fix`, `blocking`), asked of DataHub without writing (`ctx` is a dry-run context); `ctx
doctor` and `ctx deploy` call it before anything is written (§7.10). `blocking` should be set only where `run` would
fail without it. A check that no deploy privilege depends on (the hook only warns without it) is `pending`, a note:
it never fails `ctx doctor` nor warns in the deploy.

A CI workflow may also save the pull requests merged into the deployed branch for the hooks, so the job's token
never reaches them (ctx's own workflow template does not): at most the 300 GitHub lists first, most recently updated
first, one JSON object a line (`number`, `merge_commit_sha`, `merged_at`, `body`), in the file `CTX_MERGED_PULLS`
names, or GitHub's error in `CTX_MERGED_PULLS_ERROR`. Without such a step, neither is set. A DataHub Cloud deploy
hook uses them to resolve the context feedback a merged fix names; ctx.yaml `resolve_feedback: false` on the
datahub target turns it off.

## 9. Compatibility and versioning

| Surface | Version | Changes |
|---|---|---|
| File format | `profile.version` (0.8) | A new profile version for any change that makes a valid repo invalid. `ctx upgrade` moves a repo written by an older profile, and `ctx check` reports PRF003 for it. |
| Open standards | `profile.okf/ossie/rdf/odcs` | Pinned per repo: OKF always, the others where the repo uses them (§2.1). |
| Eval files | `apiVersion: "<major>.<minor>"` in each file (§5.2) | A minor adds optional keys. A new major for any change that makes a valid eval invalid or changes what it means; `ctx upgrade` migrates. |
| CLI JSON | `schema: "ctx/v1"` | Additive within v1. |
| Exit codes, rule ids | with `ctx/v1` | Stable. |
| CI workflows, `AGENTS.md` | with the profile | Generated; `ctx upgrade` rewrites them. Do not hand-edit. |
| Python modules | none | Internal while the package is 0.x. Depend on the files and the CLI, not on imports, except `datahub_context.plugins`. |
| Plugin API (§8.4) | `api = 1`, with `ctx/v1` | Additive within 1: new optional fields, new methods with defaults, and new entry points. Besides what §8.4 and §5 describe: `DeployEval.domain` and `domain_urn` (an eval's domain and the DataHub Domain it links to), `Grade.error` (why a judge gave no grade, shown as the try's cause), and `datahub_context.plugins` re-exports `deploy_evals.canonical`, `digest`, `changes` and `marker`, so a deploy hook compares and builds eval markers as ctx does. A change that breaks a plugin is API 2, and ctx lists a plugin built for another API as failed to load. |
| `ctx deploy` (§7.7) | experimental | Flags and JSON may change. |
| PR marker `<!-- ctx-proposal {page, path, change_kind, target_rule} -->` | experimental | Identifies agent proposals so tools can find and update them. |
| Embedded mode | experimental | Supported and tested; layout may still change. |

Installing: `datahub-context>=0.1.0,<0.2`, Python 3.11+. Extras: `rdf` (parse Turtle), `evals` (read
reference SQL when importing evals). The evals also need an eval harness, installed next to ctx
(`uv tool install datahub-context --with <plugin>`), and whatever it needs.

**Which DataHub.** Every command that reaches DataHub finds it the way the datahub CLI does: `--datahubenv FILE`;
else a profile named by `--profile` or `DATAHUB_PROFILE` (`~/.datahub/profiles/<name>/.datahubenv`, which
`datahub init --profile <name>` writes); else `DATAHUB_GMS_URL` with `DATAHUB_GMS_TOKEN`; else the current profile
`datahub profile use` set; else `~/.datahubenv`. `DATAHUB_SKIP_CONFIG=true` keeps it to the environment. A token is
optional, as a DataHub with auth off needs none; `ctx init --set-secrets` still requires one, since CI does. When the
datahub CLI is installed, a `datahub init --oauth` session's token is refreshed before use. `ctx status` (`access`:
`datahub_url`, `credentials_from`, `datahub_profile`) and `ctx doctor` (`datahub`: `url`, `source`, `profile`,
`token` as a yes or no) say which DataHub they found and where from; neither shows the token. CI sets
`DATAHUB_GMS_URL` and `DATAHUB_GMS_TOKEN` from secrets.

## 10. Building on this

- **To read a repo:** parse frontmatter and follow §4. Use the identity map for URNs (§6). Treat `index.md` as
  generated.
- **To write a repo:** create files with `ctx new`, run `ctx check --fix && ctx check --json`, and open a pull
  request. A new page and its new eval go in one PR; an edit to an existing eval says why. Never write `index.md` or the workflows by hand.
- **To drive ctx from an agent:** call commands with `--json`, act on `next` in order, surface `todo` to a person
  or handle it, and treat exit 4 as "not known", never as pass.
- **To add a check:** write a check plugin (§8.4) whose rule ids carry a prefix of its own.

## 11. Skills

A team procedure an agent carries out ("build the weekly revenue report", "triage a late table") is
team knowledge about the data, and it belongs in the context repo, where it is reviewed through CODEOWNERS, graded
by evals and linked to the pages it uses. It is not a new page kind. It is an Agent Skills bundle
([agentskills.io](https://agentskills.io/specification)), the format Claude Code, Codex and other hosts read, kept
valid for all of them: ctx adds no keys to it, as it adds none to an Ossie model or an ODCS contract.

### 11.1 Guide, runbook or skill

| | Guide (and Table, Policy, Decision) | Runbook | Skill |
|---|---|---|---|
| Answers | What is true, and how to answer a kind of question | How a person operates or diagnoses a system | How an agent carries out a task from start to finish |
| Read by | An answering agent, through retrieval | A person, or an agent helping one | An agent that loads it when its `description` matches the task |
| Produces | A correct answer | A fixed system | An artifact: a report, a query run, a file, a pull request |

If an agent consults it to answer, it is a guide. If an agent does it, it is a skill. A runbook is for people. A
skill references facts and never copies them: it names the guide, metric or table that holds a fact
(`metric:revenue.arr`) and tells the agent to read it, so each fact keeps one home (§1, rule 2). General-purpose
skills (a PDF tool, ctx's own `ctx-author`) do not belong in a context repo: they come from their vendors.

### 11.2 The bundle

```
skills/<name>/                 a company-wide skill
<domain folder>/skills/<name>/ a domain's skill (domains/<d>/skills/<name>/ in the standard layout)
  SKILL.md                     Agent Skills format, as the specification writes it
  references/, scripts/, assets/   optional: what the specification allows
```

- A folder `skills/<name>/` holding a `SKILL.md`, at the context root or directly in a domain's folder (a
  declared domain's `path`, else `domains/<d>`, nested as `--domain` writes it: `domains/finance/ar` is the domain
  `finance.ar`), is a bundle. Anywhere else, inside a folder of pages (`guides/`, `tables/`, ...) included,
  `skills/` is an ordinary folder.
- Its id is `skill:<name>`, `<name>` being the folder's name, which the specification requires to equal
  SKILL.md's `name` (SKL002). Its domain comes from the folder; a root skill has none.
- Its owners are CODEOWNERS' for its path (§7.8); SKILL.md takes no `owners`.
- Files inside a bundle are not pages: no page rule (OKF, SCH, LAY) reads them, no listing lists them, and
  `ctx deploy` never publishes them as documents. The skill rules (§11.3) check them.
- A page names a skill under `related` or `depends_on`, and an eval under `covers` (§11.4), one direction only
  (§4.2). REF001 checks that each `skill:` id names a bundle in the repo.
- `index.md` (IDX001) lists each skill by its `name`, with its `description`, under `# Skill`, in the listing of
  the folder that holds its `skills/` (the root's listing for a root skill, the domain's for a domain's).
- `ctx new skill <name> [--domain <d>]` writes `skills/<name>/SKILL.md` (in the domain's folder with `--domain`):
  `name`, a `description` to write (`TODO(description): ...`, which passes SKL001), and a body that asks for the
  steps and for the pages and metrics the skill reads. `--covers` is refused: an eval names the skill.
- ctx's own agent files (`.claude/skills/ctx-*`, §2.3) are not team skills: ctx never reads `.claude/` as
  context.

### 11.3 Rules

No preset includes the SKL rules. Like an opt-in standard's rules (§4.6),
they run wherever the rules block starts from a preset, or there is none, and find nothing in a repo without
skills. `rules: {}` runs none; `ignore` drops one. SKILL.md takes no `ctx_ignore`, which would be a key the
specification rejects.

Each rule's row is in §7.6.

The checks are static and offline. They do not judge intent: whether a script is malicious is a judgment, not a
rule.

### 11.4 Evals

An eval names the skill it tests: `covers: [skill:<name>]` (`eval.schema.json`, `eval-v1.schema.json`). A change
to any file of the bundle, at the head or at the base (a change that deletes it), makes the evals that cover the
skill affected (§8.1), in `ctx test`, `ctx test --dry-run` and `ctx status` alike. A change to a bundle is a change
to context for CHG001. The harness is given no skill bundle: both sides answer with the same pages, so a skill's
eval reads the same on both sides. The PR comment says so whenever an eval covers a skill the change touches, and
names those skills; a skill-only change that no eval covers says an eval can't measure a skill yet.
`verdicts.json` and `ctx test --json` carry the same as `skill_evals` (`skills`, `evals`, `skill_only`).

### 11.5 `ctx deploy`

Each bundle publishes one DataHub `agentSkill`:

| `agentSkill` | From |
|---|---|
| URN | The identity map's `skills.<skill:name>.urn` (§6.1), when it is an `urn:li:agentSkill:` URN, else `urn:li:agentSkill:{repo_owner}.{repo_name}.{name}`, `name` being the folder's (the id's), so editing `name:` alone does not move it |
| `agentSkillInfo.name`, `description` | SKILL.md's frontmatter |
| `agentSkillInfo.instructions` | SKILL.md's body, without the frontmatter |
| `agentSkillInfo.sourceRepository` | `url`: `https://github.com/<owner>/<repo>`; `path`: the bundle's `SKILL.md` from the git root, as the model documents it; `repositoryUrn`: the identity map's `publish.repository_urn`, when the repository is cataloged in DataHub |
| `ownership` | CODEOWNERS for the bundle, looked up as a page's are (§7.8, `owners.map` included), added and never removed: an owner added in DataHub stays |
| `domains` | The bundle's domain, through the identity map (§6.1); not written when it is not linked, so a domain set earlier stays, as for a page |
| `status` | Not removed. A skill removed from the repo is soft-deleted by the deploy's stale removal, as a removed page is |

- A bundle whose SKILL.md has no readable `name` and `description` is not published; it is listed under
  `unresolved`. So is a second bundle with an id already published this run (SKL002). Such a bundle's URN is kept
  in the state, so the skill DataHub already has stays as it is: a broken SKILL.md never takes a skill down.
- The skills are written after the pages, one record at a time, as certifications are: a write DataHub refuses is
  a warning (`skills_not_written` in `--json`) and never fails the deploy. Their URNs join the run's stale-removal
  state.
- **A DataHub without `agentSkill`.** The entity came with DataHub's agent registry; older servers lack it. Before
  writing, the deploy reads one skill's info: a server without the entity refuses the URN (HTTP 400), and the
  deploy publishes every page and eval and no skill, and says so (`! N skill(s) not published: ...`,
  `skills_not_published` in `--json`). It still exits 0. When the server cannot be asked (unreachable, refused),
  no skill is written either, and the skills the server already has stay as they are: their URNs are kept in the
  state, so stale removal does not take them down.
- **The token.** The Editor role does not cover agent skills (the deploy's writes are refused, 403), and DataHub's
  policy screen has no agent skills resource type, so an admin grants them once with `datahub graphql`: a METADATA
  policy for the deploy token's user on resource type `agentSkill` with `EDIT_ENTITY`, `EDIT_ENTITY_OWNERS`,
  `EDIT_DOMAINS_PRIVILEGE` and `DELETE_ENTITY` (`ctx explain deploy` has the command). `ctx doctor` checks it for a
  repo with skills (§7.10).
- A dry run writes the records to `skills.json` beside `mcps.json`. `--check` neither reads nor compares skills.
- Script bytes are not published: git holds them; DataHub holds the description and the pointer.

`--json` gains `skills` (each published skill's `id`, `urn` and `path`), `skills_not_published` and
`skills_not_written`. `ctx check --json`'s `summary` gains `skills`. The summary line counts metrics, semantic models, skills and data contracts (§4.6) besides pages and evals, each
only when the repo has some; `--json`'s `summary` carries `contracts`.

## 12. Telemetry

ctx sends anonymous counts of how it is used and how it fails, so its maintainers see adoption and fix failures
without waiting for a report. `ctx explain telemetry` is the user's account of it; this section is the contract.

**On by default, in CI too.** Off when `CTX_TELEMETRY_ENABLED` or `DATAHUB_TELEMETRY_ENABLED` is `false`, `0`,
`no` or `off`, when `DO_NOT_TRACK` is set to anything but `0` or `false`, or when the datahub CLI's own switch
(`datahub telemetry disable`, `~/.datahub/telemetry-config.json`) is off. That file is not read in the workflows
`ctx init` writes, where the datahub package turns it off by itself; use the variables there. The first run on a machine (in CI, each
job) prints a one-line notice to stderr, never to stdout, so `--json` output is unchanged.

**Never changes a command.** Events are built and sent once, after the command, off the main thread; the command
waits at most 1.5 seconds for them, and what has not gone by then is dropped. A sink that fails, hangs or is missing
changes neither the output nor the exit code.

**Events.** Every command sends `ctx_command`; `ctx init`, `ctx test` and `ctx deploy` also send `ctx_repo_init`,
`ctx_eval_run` and `ctx_deploy` with the same properties, once the command reached its result (not for `--help` or a
usage error). `ctx_install` goes on the first run on a machine
outside CI. `ctx_error` goes when ctx itself failed (an unhandled exception), or a command recorded an error code.

| Property | On | Value |
|---|---|---|
| `command` | all | The top-level command (`test`, `deploy`, ...). Never its arguments. |
| `outcome`, `exit_code`, `duration_s` | command events | `ok`, `findings`, `usage`, `environment`, `inconclusive` (exit 0–4, §7.5), `crash`, `interrupted`. A failed check or eval is `findings`, not a failure. |
| `ctx_version`, `datahub_version`, `python`, `os`, `arch` | all | Versions; `datahub_version` is the installed `acryl-datahub`, when there is one. |
| `ci`, `ci_provider`, `trigger` | all | Whether it ran in CI, which (`github_actions`, `gitlab`, ..., `other`), and on GitHub Actions the event that started the run (`push`, `pull_request`, `schedule`). |
| `workflow` | all, in CI | Which workflow `ctx init` wrote this runs in: `check`, `test`, `deploy` or `drift` (from `CTX_WORKFLOW`, else the GitHub Actions workflow's name in a context repo); `other` for an unknown `CTX_WORKFLOW`. |
| `plugins_installed` | all | How many distributions besides ctx install ctx plugins. Never their names. |
| `repo_id`, `repo_id_source` | all, when known | ctx.yaml `telemetry.repo_id` of the repo the command works on (`--repo`, `ctx init <path>`, else the working directory and up) (`config`); else a hash of the repo's first commit (`first_commit`), the same in every clone, and none in a shallow clone. Never a hash of a name. |
| `machine_id` | all, outside CI | Random, in `~/.datahub/ctx-telemetry.json`. |
| `distinct_id` | all | `repo_id`, else `machine_id`. |
| `status`, `evals_affected`, `evals_ran`, `evals_errored`, `evals_not_read` | `ctx test` | §8.2's status and the counts. |
| `mode`, `on_merge`, `deploy_mode`, `documents`, `records_written`, `write_failures`, `hooks_failed` | `ctx deploy` | `check`, `dry_run` or `publish`, and the counts. |
| `error_code` | when recorded | A short code: `auth_401`, `auth_403` (`ctx deploy`), `evals_stopped` (`ctx test`: every eval errored). |
| `exception`, `frames`, `fingerprint` | `ctx_error`, on a crash | The exception's class when it is the standard library's or `datahub_context`, `datahub`, `click`, `requests`, `urllib3` or `yaml`'s, else `other`; its stack frames in `datahub_context` and `datahub` code only, as `module:function:line`, innermost last, at most 12; a 12-character hash of the class and the innermost five frames without lines, which groups one failure across runs. |

**Never sent:** names of repos, orgs, users or hosts; paths, URLs or server addresses; page text, eval questions,
answers or SQL; exception messages and local variables; arguments. ctx's own sink sends with IP geolocation off.

**Sinks.** Where events go is a plugin (§8.4, `ctx.telemetry_sinks`). ctx's own (`datahub`) sends to the DataHub
project's public endpoint, which the datahub CLI uses. When another sink is installed, it replaces ctx's own,
and an installed sink whose `enabled()` gives a reason sends nothing. The switches above apply to every sink. An
installed sink may add fields of its own; it says which in its package's documentation.
