# datahub-context (`ctx`)

**`ctx` is an open source CLI from DataHub that makes it easy to manage context the same way you manage code, on top
of open standards.**

An analytics agent is only as good as what it knows about your data: which table to use, which filter everyone
forgets, what "active" means here. That knowledge usually lives in wikis, Slack threads and people's heads,
unreviewed and untested. With `ctx` it lives in git, as plain files in open formats: guides, table notes, gotchas,
decisions, runbooks and metric definitions, plus **evals**, questions with a known answer that show whether the
context works.

Every edit is checked. Every pull request runs the evals it affects, on `main` and on the branch, so you see whether
an answer got better or worse before you merge. On merge, the pages are published to [DataHub](https://datahub.com),
where agents and people find them.

**What you need:** ctx works offline in any git repo. Publishing needs a DataHub, open source or DataHub Cloud.
Running evals needs an eval harness, a plugin that puts each question to your agent: DataHub Cloud provides one, or
[write your own](https://github.com/datahub-project/datahub-context/blob/main/docs/plugins.md). [Details below](#what-needs-datahub).

```console
$ ctx new guide churn-by-segment --domain revenue --covers table:db.s.accounts
created domains/revenue/guides/churn-by-segment.md
$ $EDITOR domains/revenue/guides/churn-by-segment.md
$ ctx check           # offline, under a second
✓ 1 page, 0 evals: 0 errors, 0 warnings
$ ctx test            # did this change make any answer worse?
$ ctx deploy          # publish to DataHub (CI does this on merge)
```

## Install

Python 3.11 or later.

```bash
uv tool install datahub-context      # or: pipx install datahub-context, pip install datahub-context
ctx --version
```

Extras: `datahub-context[deploy]` to publish to DataHub (the CI workflows install it), `[rdf]` to check ontologies,
`[evals]` to import evals.

## Try it (five minutes, no DataHub needed)

```bash
ctx init acme-context --domain revenue      # a new repo, committed; or `ctx init . --embedded` in a data repo
cd acme-context
ctx new guide churn-by-segment --domain revenue --covers table:db.s.accounts
```

`ctx new` wrote a page with frontmatter and placeholder sections. A page is markdown with YAML frontmatter. Replace
the placeholders with what an agent should know:

```markdown
---
id: guide:churn-by-segment
type: Guide
title: Churn by segment
description: How to answer questions about churn by segment.
domain: domain:revenue
covers:
- table:db.s.accounts
---

# Churn by segment

Churn is counted per account, monthly. Use `db.s.accounts.churned_at`; ignore test accounts (`is_test = true`).
```

Check it, then add an eval that proves the guide works:

```bash
ctx check                                   # after every edit
ctx new eval monthly-churn --domain revenue --covers guide:churn-by-segment \
  --question "What was churn last month?"
```

Open `domains/revenue/evals/monthly-churn.yaml` and replace the placeholder `reference_query` with the SQL that
answers the question. Then:

```bash
ctx test --dry-run                          # which evals this change would run, and why
ctx test                                    # the static tests, then the evals
ctx status                                  # where things stand, and what to run next
```

Without an eval harness, `ctx test` runs its static tests and says so:
`evals: not run: you need a compatible ctx eval harness; DataHub Cloud provides one`.

`ctx init` also wrote `AGENTS.md`, `CLAUDE.md` and Claude Code skills for writing and importing context, so a coding
agent working in the repo follows the same steps.

## What's in a context repo

```text
acme-context/
├── ctx.yaml                  # the repo's settings: domains, standards, rules, where it publishes
├── CODEOWNERS                # who reviews each domain
├── AGENTS.md, CLAUDE.md      # how to work in the repo, for coding agents
├── index.md                  # listings, kept up to date by `ctx check --fix`
├── domains/
│   └── revenue/
│       ├── domain.md         # what the domain covers
│       ├── gotchas.md
│       ├── guides/           # how to answer a kind of question
│       ├── tables/           # what a table means and how to use it
│       ├── decisions/
│       └── evals/            # questions with a known answer
├── shared/                   # glossary, routing, cross-domain guides and evals
├── runbooks/
├── schemas/                  # JSON schemas for the frontmatter, for editors
├── .claude/skills/           # ctx-author, ctx-connect, ctx-import
└── .github/workflows/        # ctx-check, ctx-test, ctx-deploy, ctx-drift
```

Besides guides and table pages, a repo holds decisions, runbooks, routing and policy pages, metrics and semantic
models, and agent skills. `ctx new --help` lists every kind.

## From git to DataHub

The workflows `ctx init` writes run these steps for you:

| When | Workflow | What happens |
|---|---|---|
| Every pull request | `ctx-check`, `ctx-test` | Checks, then the evals the change affects, run on `main` and on the branch. The PR gets a comment with each answer on both sides. A worse answer on a `locked` eval fails the check; a new eval starts as `candidate`, which reports but never blocks. |
| Every merge to `main` | `ctx-deploy` | Publishes the pages to DataHub. A new repo starts in dry-run mode: each run lists what it would publish, and nothing is published until you set `deploy: merge` in `ctx.yaml`. |
| Hourly | `ctx-drift` | Opens an issue when DataHub differs from the repo, and when a newer ctx would update the repo's tooling. |

To connect a repo to DataHub, point ctx at it the way the `datahub` CLI does (`datahub init`, a profile, or
`DATAHUB_GMS_URL` and `DATAHUB_GMS_TOKEN`), then:

```bash
ctx doctor                                  # can this token publish the repo? Writes nothing.
ctx deploy --dry-run                        # what would be published
ctx init . --github acme/context --set-secrets --protect   # repo secrets, and the checks required on main
```

Each page becomes a DataHub document, published with DataHub's own GitHub documents source. It carries its owners
(from `CODEOWNERS`), tags, glossary terms and domain, and links to the tables it covers once `ctx.yaml` names their
platform. Already have pages in DataHub, or a folder of markdown? `ctx import` brings them in, and `ctx reconcile`
finds DataHub documents that duplicate your pages.

## What needs DataHub

| | Needs |
|---|---|
| `init`, `new`, `check`, `test --static`, `status`, `explain`, `standards`, `upgrade` | Nothing: they run offline |
| `deploy`, `doctor`, `reconcile`, `import datahub`, `init --from-datahub`, the drift check | Any DataHub. Publishing a page's OKF frontmatter needs DataHub 1.10 or later; on an earlier version, set `okf: false` and pages publish without it. |
| The evals in `ctx test` | An eval harness, installed next to ctx. DataHub Cloud provides one, which asks your DataHub's analytics agent; [docs/plugins.md](https://github.com/datahub-project/datahub-context/blob/main/docs/plugins.md) shows how to write one. |
| Evals that `ctx deploy` publishes for DataHub to run on a schedule; `ctx import evals` from DataHub | DataHub Cloud |

## Open standards

The files follow open standards, so any tool can read them. ctx is a tool that works with these standards, not a
standard of its own: it checks each file against its standard, and adds only what it needs to use them together in
one repo, such as where files go, ids and owners.

| Standard | For | Where |
|---|---|---|
| [OKF](https://github.com/open-knowledge-format/open-knowledge-format) (Open Knowledge Format) 0.2 | Every page: markdown with YAML frontmatter | Everywhere |
| [Apache Ossie](https://ossie.apache.org/) 0.3.0.dev0 (incubating) | Metrics and semantic models | `semantic/` |
| RDF 1.1 (Turtle) | Ontologies: shared classes and relations | `ontology/` |
| [ODCS](https://bitol-io.github.io/open-data-contract-standard/) v3 (Open Data Contract Standard) | Data contracts | `contracts/` |
| [Agent Skills](https://agentskills.io/specification) | Procedures an agent carries out, as `SKILL.md` bundles | `skills/` |

Every repo uses OKF, and any repo can hold skills. Turn on the others when you need them, for example `ctx standards
add ossie`, which adds its folders at the root and in each domain; `ctx standards list` shows what each is for.
`ctx.yaml` pins each version.

## Commands

| Command | What it does |
|---|---|
| `ctx init` | Create a context repo, or `context/` inside a data repo (`--embedded`) |
| `ctx new <kind> <name>` | Start a page, eval, metric, semantic model or skill, with valid frontmatter in the right place |
| `ctx check` | Static checks: the standards, references, ids, owners. `--fix` applies the safe fixes |
| `ctx test` | Static tests, then the evals your change affects: did any answer get worse? |
| `ctx status` | Where things stand, and what to run next |
| `ctx explain [RULE\|TOPIC]` | How ctx works, and why a rule exists and how to fix it |
| `ctx standards` | List, add or remove the standards the repo uses |
| `ctx import` | Bring in markdown guides, DataHub documents or evals you already have |
| `ctx reconcile` | Find DataHub documents that duplicate your pages |
| `ctx cutover plan` | The admin steps that make git the source of truth in DataHub |
| `ctx doctor` | Check that a DataHub token can do what `ctx deploy` needs |
| `ctx deploy` | Publish the repo to DataHub |
| `ctx upgrade` | Update the repo's settings, workflows and agent files to what this version of ctx expects |
| `ctx plugins` | The installed plugins: eval harnesses, judges, checks, reporters, deploy hooks, importers |

Every command has `--help`. Which rules run is the repo's choice, set in `ctx.yaml` the way a linter's config is;
`ctx explain rules` lists them.

## For agents and tools

Most commands take `--json` and print one `ctx/v1` object with `ok`, the results, `next` (the commands to run
next, in order) and `todo` (work that is not a command, such as a file to edit). A finding carries a rule id, a
path, a line and a fix; `ctx explain RULE --json` gives the reason and an example.

Exit codes: `0` ok; `1` findings, a regression or a conflict; `2` usage; `3` environment (credentials, a harness
that cannot run); `4` inconclusive: a blocking eval gave no result or mixed results, or the evals could not run.
Never read `4` as a pass.

[SPEC.md](https://github.com/datahub-project/datahub-context/blob/main/SPEC.md) describes how ctx behaves, for tools built on it: what it reads in a repo, the JSON output, the
exit codes, the rules and the evals. [docs/plugins.md](https://github.com/datahub-project/datahub-context/blob/main/docs/plugins.md) shows how to write an eval harness, judge, check or reporter.

## Telemetry

ctx sends anonymous usage and failure counts so its maintainers can fix what breaks. It is on by default, in CI too.
It never sends names, paths, URLs, page text, questions, answers or SQL; it does send a hashed repo id and a random
machine id. Turn it off with `CTX_TELEMETRY_ENABLED=false`, `DATAHUB_TELEMETRY_ENABLED=false` or `DO_NOT_TRACK=1`.
`ctx explain telemetry` lists exactly what is sent.

## Development

See [CONTRIBUTING.md](https://github.com/datahub-project/datahub-context/blob/main/CONTRIBUTING.md): the tests need every extra (`uv run --all-extras pytest`).

Apache 2.0. See [LICENSE](https://github.com/datahub-project/datahub-context/blob/main/LICENSE) and [NOTICE](https://github.com/datahub-project/datahub-context/blob/main/NOTICE).
