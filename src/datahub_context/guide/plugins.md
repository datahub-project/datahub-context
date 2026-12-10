# Plugins: who answers, who grades, extra checks, where results go, importers

What ctx test needs installed, and what it does without it.

`ctx test` decides which evals run, asks each on main and on your change, retries the ones that differ, and
decides the verdict and the PR comment. How a question is asked is a plugin, installed next to ctx:
- eval harness (entry point ctx.eval_harnesses): asks a question, returns the answer, the SQL, the documents
  the agent read. An answer it cannot see is unknown, never a pass.
- judge (ctx.judges): grades answers a harness does not grade itself. ctx ships `sql-match` (the answer's
  query must be the reference query; give the reference one query, since with several only the first that reads a
  table is compared).
- check (ctx.checks): extra deterministic rules for `ctx check` and `ctx test`. ctx ships `deploy-plan`
  (DPL001, in ctx test: references `ctx deploy` would leave unlinked).
- reporter (ctx.reporters): where results go. ctx ships `github` (PR comment, job summary) and `json`.
- deploy hook (ctx.deploy_hooks): server-side work that follows `ctx deploy`. DataHub Cloud's plugin has three:
  `write-back` (ctx.yaml `write_back`), `hosted-evals` (publishes the repo's evals; `evals`, on by default) and
  `resolve-feedback` (resolves the context feedback a deployed fix names; on by default, `resolve_feedback: false`
  turns it off; `ctx explain deploy`).
- importer (ctx.importers): adds `ctx import <name>` for another system's documents. The importer only reads its
  source; ctx places each page, gives it an id, records `migrated_from: <name>:<id>@<version>` and handles
  conflicts, as `ctx import guides` does. Its options are flags, else ctx.yaml `import.<name>`;
  `import.<name>.domains` maps a source folder to a domain. Nothing imported is marked verified. It commits
  the source to the branch `ctx-import/<name>`, and git merges that into yours (`ctx explain import`).

`ctx plugins` lists what is installed and whether each can run here; a plugin that failed to load says why.
With no harness installed, `ctx test` runs the checks, says the evals were not run, and exits 0 (1 if a
check found an error). DataHub Cloud provides a harness (`curator`) that asks your tenant's analytics agent.
Choose one with --harness (or CTX_HARNESS) when several are installed; naming one that cannot run exits 3.
In CI, the ctx-test workflow installs the packages in the repository variable CTX_PLUGINS (from CTX_INDEX_URL)
and passes CTX_HARNESS. On DataHub Cloud, `ctx init --github owner/name --set-secrets` sets all three from the
tenant's package index, with CTX_HARNESS=curator so a missing plugin fails the check instead of skipping it.
A harness gets your DataHub token only if it declares that it needs one.

Reading the PR comment: it is a short report. The heading is the verdict as a phrase: "✅ Safe to merge" or
"⚠️ Probably safe", "⚠️ Nothing got worse" or "⚠️ An eval expects the old guidance" (Pass), "❌ Got worse" (Fail), "⚠️ Inconclusive" (Inconclusive, with
the cause when every eval errored). Then one line on what the PR changes and how many of the evals it affects were
checked (and whether the run was capped), at most one more line when the table alone would mislead, and one table:
each question on main and with your change, worst first (worse, errored, unclear, better, then the same results
worth a look: failing on both sides, or a different query with your change), with the questions whose result is the
same as main folded into one line. Under it, collapsible details: each question that moved with both
sides' answers, the same ones, the evals that need attention, and how the check works (the ids it matched on, the
cap). The footer has the static tests, the commit and a link to the run's artifact.
An eval that tests the change and fails both on main and with your change shows nothing about it: the verdict
stays Pass, since nothing got worse, but the comment never says "Safe to merge" while one does; the table marks it
"⚠️ Fails on both sides" and the line under the heading says how many. Any other question that fails on both
sides is marked and counted the same way, and when the verdict is still "✅ Safe to merge" the heading says how many
("✅ Safe to merge · 3 questions fail on both sides"). Your change doesn't make them pass: look at
the eval (its reference, its tables in DataHub) or the page. Unless the verdict is Fail, an eval that got worse,
or passed fewer tries with your change, is counted in the heading ("⚠️ Probably safe · 1 question unclear").
A PR that changes a skill: the harness doesn't load skills yet, so both sides answer from the pages alone and a
skill's eval says nothing about the skill's steps. A line names the skills its evals cover and says so. When the PR
changes only skills, it replaces the advice to add an eval (no eval can measure a skill yet); any other line under
the heading stays, and then the skill line goes under the table, as it does when the PR changes pages too. Review the skill by reading it.
