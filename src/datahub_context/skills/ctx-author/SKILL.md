---
name: ctx-author
description: Write or change context in this ctx repo (a table page, guide, policy, decision, runbook or routing page, a metric, or a skill an agent carries out) together with the eval that tests it, in a pull request that passes ctx check and ctx test. Use when asked to add, document, fix or change what agents are told about the data or the business, or a procedure agents follow.
---

# Author context and its eval

A change to context comes with the eval that tests it: write the eval first, then the page, in one pull request.
The eval states what a good answer is before the page changes; ctx test grades the change with the default
branch's version of any eval that already existed, so the page cannot loosen the test that grades it.

## 1. Know where you are

The installed ctx explains itself: `ctx explain` lists the topics and rules, and `ctx explain <topic>` prints one
(`model` how a change flows, `layout`, `domains`, `policies`). Read it instead of guessing; you have no ctx source.


1. `ctx status --json`. Read `next` (commands, in order) and `todo` (work for you or a person). It names the
   domains, the pages and evals, and what your branch changes.
2. Find what exists before writing: search the repo for the table id (`table:<db.schema.table>`), the term,
   or the question. One fact has one home; edit the page that holds it rather than adding a second.

## 2. Pick the kind

| The context is | Kind | Command |
|---|---|---|
| What a table is and how to query it (grain, filters, joins) | table | `ctx new table <db.schema.table> --domain <d> --grain "one row per ..."` |
| How to answer a kind of question across tables | guide | `ctx new guide <slug> --domain <d> --covers table:<...>` |
| What is required or not allowed (access, use, retention, disclosure) | policy | `ctx new policy <slug> --domain <d> --covers <what it applies to>` |
| Why something is the way it is | decision | `ctx new decision <slug> --domain <d>` |
| How to operate or diagnose a process | runbook | `ctx new runbook <slug>` |
| Where an agent should look first | routing | `ctx new routing <slug>` |
| A metric: a measure computed one agreed way | metric | `ctx new metric <name> --domain <d> --title "<display name>"` |
| A procedure an agent carries out start to finish (build a report, triage a late table) | skill | `ctx new skill <name> --domain <d>` |

Leave out `--domain` for something no single domain owns (it goes to `shared/`). `ctx new` writes valid
frontmatter at the standard path; never hand-write frontmatter or invent a path. What a file is comes from its
`type`, and its domain from `domain:`; `ctx explain layout` and `ctx explain domains` say more.

### Guide, runbook or skill

If an agent consults it to answer a question, it is a guide (or a table page, policy or decision). If an agent
does it, start to finish, producing a report, a query run, a file or a pull request, it is a skill. A runbook is a
procedure for people. When unsure, ask what the agent does with it: reads it to answer, or follows it to act.

A skill is an Agent Skills bundle: `skills/<name>/SKILL.md`, in a domain's folder with `--domain`. Its frontmatter
is the Agent Skills specification's and nothing else: `name` (the folder's name) and `description` (what it does
and when to use it), and optionally `license`, `compatibility`, `allowed-tools` and `metadata`. Never add `id`,
`type`, `owners`, `covers` or any other ctx key to it (SKL001): hosts reject them. The body is the steps; longer
material goes in `references/`, linked by relative path (SKL003). No binaries (SKL004).

A skill references facts and never copies them. Where a step needs a definition, a filter or a query, name the
guide, metric or table that holds it (`metric:revenue.arr`, `guide:arr`, `table:db.s.accounts`) and tell the agent
to read it there. If the fact is not written down anywhere yet, write it in its page first (section 4), then
reference it. The eval for a skill covers it: `ctx new eval <slug> --domain <d> --covers skill:<name> --question
"<the task as a person would ask for it>" --grading answer`. `ctx explain skills` says more.

### Metrics

A metric is Apache Ossie, defined once (DEF002); never write one as YAML in a page body, where it is only text.
A repo uses Ossie only when ctx.yaml's `profile` names `ossie` (`ctx standards list`). If it does not, `ctx new
metric` says so: turning it on (`ctx standards add ossie`) is the team's call, so ask before you run it.

- `ctx new metric <name> --domain <d>` adds it to the domain's semantic model (`domains/<d>/semantic/`), and writes
  the model when the domain has none. `--model <m>` picks the model when there are several.
- `ctx new metric <name> --domain <d> --inline --covers table:<...>` writes a guide that defines the metric in its
  frontmatter instead. Use it when the metric needs prose (rules, cautions) more than a model; the page's owners,
  glossary terms and covered tables become the metric's.
- `ctx new semantic-model <name> --domain <d> --metric <first> --covers table:<...>` starts another model, one
  dataset per table.

Then replace the placeholders: `sql: TODO(expression)` with the measure (an aggregate such as
`COUNT(DISTINCT accounts.account_id)`, fields named `<dataset>.<field>`; a whole worked query belongs in
`ai_context.examples`), `TODO(database.schema.table)` with the table a dataset reads, and leave `TODO(owner)` for a
person. `ctx check` reports each placeholder as NEW001, and `ctx deploy` publishes the metric to DataHub only once
its expression is written.

## 3. The eval: what a good answer is

Write the eval before the page, so it states the answer before the page tries to produce it.

1. `git switch -c context/<slug>` from the default branch.
2. If an eval already covers the question, use it. Otherwise
   `ctx new eval <slug> --domain <d> --covers <ids> --question "<the question as a person would ask it>"`.
   `--covers` names what the eval tests: the tables (`table:...`), or a guide or policy about no table
   (`guide:<slug>`, `policy:<slug>`).
   For a question about the data rather than in it (who owns a table, which table holds a fact, what a term
   means), add `--grading answer`: it writes `reference_answer` instead of `reference_query`.
3. Write the reference: for a query eval, `reference_query`, the SQL a correct response matches (run it yourself
   if you can); for an answer eval, `reference_answer`, the answer in words, and check `snapshot_date`.
4. Keep `tier: candidate` (it informs PRs) and leave `TODO(owner)` in `owners` as written: the eval takes its
   folder's owners from CODEOWNERS. Its owner makes it `locked` (it blocks PRs) once they trust it; an eval blocks
   only when it is `locked` and has a real owner (its own, or CODEOWNERS').

Do not change an existing eval's question or answer to fit the page you are writing. ctx test grades your change
with the default branch's version anyway; if the eval itself is wrong, fix it in its own pull request and say why.

## 4. The page

1. Create or edit the page (section 2). Write guidance that will hold a year from now:
   - a **rule** is an optional condition and one command ("For revenue, use ORDERS; never sum line items.");
   - a **caution** is a command and the wrong result it prevents;
   - a **policy** line says "must" or "must not", and why when that is not obvious.
   Dated facts and "currently" belong in a decision record or the PR, not the page (WRD001 and WRD002 check it
   where the repo selects them).
2. `ctx check --json` until it has no errors; `ctx check --fix` applies findings whose `fix.safe` is true. For a
   rule you do not understand, `ctx explain <RULE>`.
3. `ctx test --json` (needs DataHub credentials). It grades the default branch and your branch with the same
   evals. Exit 0: nothing got worse. Exit 1: an eval got worse; read the answers in the results directory it
   names, fix the page, and run it again. Exit 4: not known (the tenant or model did not answer); never report it
   as a pass.
4. Commit and open one pull request with the eval and the page. Say what the eval checks, and paste the ctx test
   summary into the description.

## Rules

- Never edit `index.md`, `log.md`, `AGENTS.md` or the workflows; ctx writes them.
- Owners are people or teams who approve changes, and they come from `CODEOWNERS`, one line per folder
  (`owners.map` in ctx.yaml maps a GitHub handle or team whose DataHub user or group differs). Leave a page's or
  eval's `TODO(owner)` as it is: it keeps its folder's owners. Write `owners` in frontmatter only for a file whose
  owners differ from its folder's, and never copy the folder's owners into it. `ctx explain owners`.
- Silence a rule on one page only with `ctx_ignore: [RULE]` in its frontmatter, and say why in the PR.
- A change that fixes context feedback (an item in DataHub's Context Feedback log) names it in a commit message,
  one line per item: `Resolves-Feedback: urn:li:contextFeedback:<id>`. Put it in the commit, not only the pull
  request's description: the deploy reads commit messages, and resolves the item once the fix is live.
- Which rules run is the repo's choice (`ctx.yaml` `rules:`). Never change that block to make a check pass; fix
  the page, or ask the repo's owners.
- Never write or update a `human:` stamp in `verified`. A human stamp is a person's review, and on DataHub Cloud
  it can certify the page (ctx.yaml `lifecycle`). When you change a page's text, leave its stamps alone: they stop covering the new text,
  which is right, because nobody has reviewed it yet. When the page is ready, ask its owner to verify it: they
  add `verified: {by: "human:<their DataHub user id>", at: <now>}` in the pull request (their DataHub email works
  too), and the reviewer approves it with the text. A text change after that stamp ends what it covers;
  `ctx explain lifecycle` says more.
- `status: draft` keeps a page out of DataHub's published pages where the repo publishes only stable ones
  (ctx.yaml `lifecycle.publish.min_status`). Use it for a page that is not ready; changing it is the owner's call.
