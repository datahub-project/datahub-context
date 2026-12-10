---
name: ctx-import
description: Bring context a team already has (a YAML semantic layer, markdown docs, a wiki export, DataHub documents) into this ctx repo as OKF pages, word for word, and leave the source untouched. Use when asked to import, migrate, adopt or convert existing context into ctx.
---

# Import existing context into a ctx repo

You are moving context a team already maintains into this repo, so it can be checked, tested and served the ctx
way. The team trusts what they wrote. Your job is to move it, not to rewrite it: every sentence lands in a page
as it was, and nothing in the source changes.

## Ground rules

- **The source is read-only.** Never edit, move or delete a file in it. Retiring the old format is the team's
  call, after both have run side by side.
- **Words move verbatim.** Don't summarize, reword, merge or "improve" what they wrote. If the source has an
  obvious mechanical glitch (a line repeated, a broken link), list it in the report and fix it only if the user
  says so.
- **Never invent.** A field the source doesn't give stays as `ctx new` writes it (for example
  `grain: "TODO: one row per ..."`) and goes on the report's list for a human.
- **Pages come from `ctx new`.** Never hand-write frontmatter or paths; `ctx new <kind> ...` makes both valid.
- **No review moves with the words.** Do not copy a `verified` stamp from the source, and never write a `human:`
  stamp: on DataHub Cloud a human stamp can certify the page. List the pages that were verified in the source, and
  by whom, in the report, so those people can verify them again here.
- **Scripts live outside the repo.** Any converter you write goes in a scratch directory, not in this repo.

`ctx explain model` and `ctx explain layout` say what each kind of page is and where it goes; read them before
choosing kinds. `ctx explain` lists every topic.

## 1. Look before you move anything

1. `ctx status --json`: confirm you are in a ctx repo and note its domains.
2. Inventory the source the user named: the formats, how many units of each kind (tables, metrics, guides,
   entities, question-and-SQL pairs), and how they are grouped (a file per domain, a folder per team).
3. Find the **source of truth**. Context is often written in one place and rendered into another (YAML in git
   published as markdown documents, a wiki exported to files). Import from the source, never from a rendering.
4. Note duplicates: the same table or term described in more than one place. Usually one copy is marked
   canonical; ask if not.

## 2. Use the built-in importers first

- A folder of markdown in git: `ctx import guides --from <checkout> --source-repo <owner/name> --path <dir>`.
  `--path` is the folder inside the checkout (default `guides`; `.` for the whole repo); pass it explicitly.
  Each file's type is `--type <Type>` if given, else its own `type:`, else a folder named for a type
  (`runbooks/`, `tables/`, `decisions/`, `policies/`, `routing/`, `guides/`), else Guide. Import a folder of one kind with `--type`
  (`--path ops/runbooks --type Runbook`) rather than letting it default. Run it with `--json` and put its
  `skipped` (files left out, with why), `defaulted` (pages typed Guide only by default: check each) and `todo`
  (fields left as TODO) on the report. Re-running is safe: a file already imported is skipped (`--force`
  re-imports it over its page, wherever it is). Exit 1 means it found no `.md` page under `--path`, or a file's
  page is taken (`skipped` reason `conflict`: a page it did not write, or another file landing on the same
  page); exit 2, that the folder is not there. A taken page is the user's to settle: merge the two by hand, or,
  if they ask, rerun with `--rename-on-conflict` to import the file beside it and merge from there. Put
  `uncovered` (tables the text names that DataHub has no dataset for, left out of `covers`) and `overlaps`
  (pages of one kind covering the same tables: possible duplicates, `ctx explain OVL001`) on the report.
- Documents that live only in DataHub: `ctx import datahub --urn <urn>` (any document, by its URN; one with no
  subtype comes in as a Guide; exit 1 names each it could not adopt), or `--from-map` for the list `ctx reconcile`
  wrote. Each adopted page is recorded in `.ctx/datahub.yaml`, so deploy publishes it onto that document instead
  of beside it: commit that file with the page. That list holds every DataHub-only document on the tenant, other teams' included: run it with `--dry-run`
  first, narrow it with `--match <text or glob>` (title or file) and `--domain <DataHub domain>`, show the user the
  list, then rerun with `--yes`. Without `--yes` and a terminal it lists them and exits 2.
- Evals the DataHub tenant already has: `ctx import evals`. On a tenant other teams share, take only this team's:
  `--match <text or glob>` (eval name), `--urn <urn>`, `--domain`, `--agent`, `--type sql|metadata`
  (`--agent` and `--type` once, the others repeatable). `--dry-run` lists them (name, file, covers count, suggested domain)
  without writing.
- Evals the team keeps in its own files (one per question, each holding a DataHub eval definition somewhere in
  it): `ctx import evals --from <folder> --map <map.yaml>`. Write the map from one file: `question`, `definition`,
  `judges`, `judge_names`, `name`, each a path such as `datahub` or `graders[type=llm].rubric`; without `--map`
  each file must be a DataHub definition at its top level. What the map does not consume lands in `extra`. Run with
  `--dry-run` first. A file that differs from DataHub's copy is not written (exit 1) until `--prefer datahub|file`.
- Evals the team keeps in its own format with no DataHub definition in them (a question and the SQL that answers
  it, from their own harness or a test suite): no importer reads these. Convert each by hand in step 4 with
  `ctx new eval <slug> --domain <d> --covers table:... --question "..."`, then put the SQL in its reference file.
  Keep the team's grading notes as the eval's judge guidelines, and say in the report where each eval came from.

Convert by hand (step 4) only what these don't cover.

## 3. Propose the mapping, and wait

Show the user a mapping table before writing anything: each kind of source unit, the ctx page it becomes, which
fields it fills, and the counts. Use this as the default:

| In the source | In ctx |
|---|---|
| A group of tables (a domain file, a team folder) | a domain: `domains/<slug>/` |
| What a table is and how to use it | a table page: `ctx new table <db.schema.table> --domain <d>` |
| Its grain ("one row per ...") | `grain` |
| Filters every query must apply (deleted rows, latest version, test data) | `hygiene_filter` |
| Filters a question must choose (a date range, a region) | `required_filters` |
| Foreign keys, join columns | `join_keys` (`references: table:...`) |
| Layer or tier (raw, staging, canonical, mart) | `tier` |
| How fresh it is (sync interval, schedule) | `freshness` |
| Description and per-column notes | the page body, as written |
| A table that replaces this one | `superseded_by: table:...` |
| How to compute something, a how-to | a guide: `ctx new guide <slug> --domain <d> --covers table:...` |
| "We decided X because Y" | a decision: `ctx new decision <slug> --domain <d>` |
| A warning about several tables at once | the domain's `gotchas.md`; one table's warning stays on its page |
| Metric definitions | Apache Ossie semantic models in `domains/<d>/semantic/` (the repo must use Ossie: `ctx standards list`; ask before `ctx standards add ossie`) |
| Shared entities (customer, user, project) | `shared/`: a guide per entity, or glossary terms |
| A question with the SQL that answers it | an eval: `ctx new eval <slug> --domain <d> --covers table:... --question "..."` |
| The same unit in two groups | one page, in its canonical domain; the other domain links to it |

Watch the one naming trap: many teams call always-applied filters "required filters". In ctx those are
`hygiene_filter`; `required_filters` means choices a question has to make.

Wait for the user's OK, or their changes, before step 4.

## 4. Convert

- **Structured source, more than about ten units:** write a short script in a scratch directory that reads the
  source and, for each unit, runs `ctx new` and then fills the fields and body from the source. Run it on two or
  three units, show the user the pages, then run the rest.
- **Prose source, or a handful of units:** `ctx new` each page and copy the text in.
- Table ids are `table:<database>.<schema>.<table>` as the warehouse names them, case kept. When DataHub is
  reachable, `ctx check` reports ids that name no real table.
- Pass what `ctx new` takes up front: `--grain` for a table, `--question` for an eval, `--covers` for anything
  about a table.
- Keep provenance: where each page came from (file and key) goes in the report.

## 5. Check until clean

Run `ctx check --json`. Apply `ctx check --fix` for findings whose `fix.safe` is true. For any other rule,
`ctx explain <RULE>` says why it exists; fix the page, or add the finding to the report when only a human can
(an owner, a grain). Repeat until there are no errors. Do not move pages yourself (`ctx check --fix --move`):
list the LAY001 pages in the report; moving one is its owner's decision.

## 6. Report, and hand over

Write a short report for the pull request description:

- Counts: pages created, by kind and domain.
- What was left out, and why.
- The judgment calls you made: domain placement, canonical copies, what became a guide rather than a table note.
- What a human must fill in: the fields `ctx import` lists under "To fill in" (TODO descriptions, grains,
  covers, a policy's owners) and unknown tables. Imported guides carry no `owners`: say whose domain each is in.
- Pages that were verified in the source, and by whom: they come in unverified until a person verifies them here.
- Mechanical problems found in the source (repeated lines, contradictions between copies).

Then commit on a branch and open a pull request. Suggest the next steps: run both side by side for a while,
`ctx deploy --dry-run` to see what DataHub would get, and `ctx test` once evals are in. Leave retiring the old
format to the team.
