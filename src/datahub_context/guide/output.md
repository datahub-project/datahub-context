# JSON output and exit codes

How to read what a command prints when you run it with --json.

Every command takes --json and prints one object: {"schema": "ctx/v1", "command", "ok", ..., "next", "todo"}.
- `next`: commands only, in the order to run them. Run them as given.
- `todo`: work that is not a command. kind is edit, review, read, split or create; path may be null.
- A finding: {rule, level (error or warning), path, line, message, fix {cmd, safe} or null, docs}. When fix.safe
  is true, `ctx check --fix` applies it without review. `docs` is the `ctx explain <RULE>` to run.
- `ctx test` adds status: pass, fail, inconclusive, baseline or skipped (no harness installed), harness and
  checks. `ctx deploy` adds dry_run, deploy_mode (ctx.yaml `deploy`: dry_run or merge), published (whether
  this run wrote to DataHub), repo, commit, report,
  edited_in_datahub (details: per path, fields, by, at, and repo_changed when the file also changed in the repo;
  with `--check --diff`, or `--check` in GitHub Actions, also diff: per path, fields, added, owners_from (where the
  page's owners come from, when owners were added), by, at, kept, repo_changed, title {repo, datahub} and text, a unified diff from the repo to DataHub, when they differ, and
  values: per key, only_in_repo and only_in_datahub; in GitHub Actions where drift_diff withholds DataHub's text,
  withheld: true instead of title, text and values) and lifecycle (held, certified, outdated, revoked, cleared, cleared_held, kept_certified:
  repo paths; certification_skipped and revoke_failed: path to why); report counts certified,
  certification_skipped, certification_outdated, certification_revoked, certification_revoke_failed and
  certification_cleared_held. `ctx doctor` and `ctx status` add deploy_mode (null in status without a
  datahub target). `ctx init`
  adds, in every outcome (null or [] when they do not apply): dry_run, path, files, steps (what it will do,
  push included), github (the repo URL), push ({created, push: pushed, already_pushed or not_pushed, detail,
  remote_main: GitHub has a main branch}), secrets_set, evals (the evals' variables set, or that would be),
  doctor ({ok, lines, error}; ok is true when every check passed, false when one is missing, null when DataHub
  could not answer one or the check broke), protection ({applied, applied_parts, branch, required_checks,
  code_owner_review, existing_rule, http_status, plan_limit, reason, manual}; applied is true when every part
  is in place, applied_parts lists the parts in place even when a later one failed; GitHub refusing is a
  warning, not a failure), warnings and notes (including each ctx file left out because git shows it was
  deleted or moved, with how to restore it). A dry run's `next` is the same init without --dry-run.
  `ctx import guides` adds source, path, imported ({path, source, type, type_from: --type, frontmatter, folder
  or default}), skipped ({path, reason}: every file left out) and defaulted (pages typed Guide only by
  default); each field left as a TODO placeholder is a todo item. A file whose page is taken (by a page the
  import did not write, or by another file) is skipped with reason "conflict: ..." and the run is ok false,
  exit 1, with the rest still written; with --rename-on-conflict it is imported beside that page instead and
  listed in renamed ({path, source, beside}). uncovered ({path, source, tables}) lists, per page, the tables its
  text names that DataHub has no dataset for; overlaps ({path, other, kind, tables}) the pages of one kind that
  now cover the same tables (OVL001). Every import guides envelope, an error's too, carries source and path.
  `ctx doctor` adds scope: repo, or token outside a context repo (repo and deploy_mode null).
- `error`: only when ok is false; the failure, in one line. `next` is then [].
- A todo item may carry `lines`: the text to add to its file, one line each.
- The JSON Schema for all of this is `schemas/ctx-envelope.schema.json` in the package
  (datahub_context/templates): the root is the base envelope every command meets, `$defs/init` is init's
  closed envelope.
New fields may appear; existing ones keep their meaning.

Exit codes: 0 ok. 1 findings, a regression, or a conflict (a file exists; a copy is unaccounted for).
2 usage error (under --json, a usage error ctx itself finds is an envelope with ok false; one click finds
while parsing the arguments, such as an unknown option, prints click's usage message and no envelope). 3 environment (no credentials, no identity map, not a context repo). 4 inconclusive: the evals
could not compare anything. Never read 4 as a pass or as a regression.
