# ctx deploy: what it publishes and what stops it

Publish the repo's pages to DataHub from CI, and what its guards and failures mean.

`ctx deploy` runs on merge to main, after `ctx check` and `ctx test`; `ctx init` writes the workflow
(.github/workflows/ctx-deploy.yml). Set up, write, look, publish: nothing goes to DataHub until a person has seen
it and said go. `deploy` on the datahub target in ctx.yaml says what a merge does:
- `deploy: dry_run` (what `ctx init` writes): each merge runs a dry run and publishes nothing. The run's GitHub
  job summary lists each page that would publish with its owners, and what needs a look (first, how many pages
  publish with no owners because their CODEOWNERS entries name no DataHub user or group; then TODO owners, owners
  DataHub may not know, held-back pages, references that link nothing, missing privileges). The dry run reads
  DataHub, so it can fail as any dry run can (a refused token, DataHub unreachable, too many copies to retire, a
  setting no deploy hook handles). Before the secrets are set it lists the pages from the repo alone and passes.
  The hourly drift check passes and leaves its issue alone: nothing is published, so there is nothing to compare.
- `deploy: merge`: each merge publishes. A repo whose target does not set `deploy` behaves this way, and
  `ctx upgrade` writes `deploy: merge` into it so the setting is visible.
- `release` (publish on a release) is not built yet: `ctx check` rejects it (DPL002).
The workflow passes `--on-merge`, which makes ctx follow the setting. Run the workflow by hand with `publish`
checked to publish once whatever the setting says; unchecked, a hand run is a dry run. A person running
`ctx deploy` without `--on-merge` publishes, with a note when the setting is dry_run.
It needs DATAHUB_GMS_URL and DATAHUB_GMS_TOKEN for a service account that can
create documents: the MANAGE_DOCUMENTS platform privilege (the default Editor role cannot create them). It
also needs Edit Entity on data jobs: each deploy ends by writing a checkpoint, a data job, that the next deploy
uses to find pages removed from the repo. `ctx doctor` checks both.
Use a service account's token from the start, not your own: CI deploys as the token's user, and a page stamped
as verified by the deploy token's own user is never certified (the token that certifies cannot vouch for itself),
so with your token in CI your own stamps never certify. `ctx init --github owner/name --set-secrets` stores the
token you run it with (DATAHUB_GMS_TOKEN, else ~/.datahubenv), so run it with the service account's token, or
replace the secret after: create a service account in DataHub, give it a token, then
`gh secret set DATAHUB_GMS_TOKEN --repo owner/name` (it reads the token from stdin: paste it at the prompt, or
pipe it in; never put it on the command line). Init says who CI will deploy as when DataHub does not mark the
token's user a service account (DataHub marks one with the SERVICE_ACCOUNT sub-type). An unmarked user is likely a
person, though a service account made before DataHub had the marker lacks it too; a DataHub without service
accounts has no marker, and init says it cannot tell. `ctx doctor` says the same of the token it runs with.
A deploy that skips a page stamped by its own token's user gives the page that reason, and says once for the run
what to do: when DataHub marks the token a service account, a person stamps the page; otherwise, if CI deploys
with a person's token, replace it with a service account's.
`ctx deploy --dry-run` reads DataHub, writes the metadata to a local file and changes nothing. It lists, as a
publishing run does, each page and folder document with its URN, and each metric and semantic model (20 per group;
`--json` has all, under `documents`, `metrics` and `semantic_models`).
A page's link to itself (a Table page whose `covers` names its own table, a page in its own `related`) is left
out, as DataHub relates no document to itself; the run names those files in one line (`links_skipped` in
`--json`). An asset URN DataHub cannot read (`urn:li:dataset:orders`) is listed as unresolved with its file
before anything runs (`ctx check` has it as REF004 once selected). Any related asset, related document, glossary
term, owner or domain DataHub still refuses is left out of its page, which still publishes, and listed with the
file and its kind (`links_not_written`).
`ctx doctor` checks, with the same token and nothing written, that it can do everything the deploy will do for
this repo: create documents, edit each page's document, unpublish the superseded copies, and what each deploy hook
needs (on DataHub Cloud, for the evals: Manage Evals, and Edit Owners on evals whenever the deploy would add
owners to an eval: the ones its file names, or, for an eval whose file names none, the ones CODEOWNERS gives it,
counting only owners DataHub has a user or group for; the check says which). It names what to grant, and exits 3 when something is missing.
It also looks up each CODEOWNERS entry that gives a page or eval its owners, as the deploy does: one that names no
DataHub user or group is a warning, with the `owners.map` lines to fill in (`ctx explain owners`). `ctx init --set-secrets` runs it, and every deploy runs its checks
before writing: a privilege a deploy hook would fail without stops the deploy (exit 3, nothing written), and a
missing page privilege is a warning, since a DataHub can be set up not to apply policies to ingestion.

DataHub's policy screen has no Evals resource type, so Edit Owners on evals is granted with `datahub graphql`
(the DataHub CLI), once. First the deploy token's account, with that token:

```bash
DATAHUB_GMS_TOKEN=<deploy token> datahub graphql -q '{ me { corpUser { urn } } }'
```

Then an admin, with their own token, creates the policy for that URN. It prints the policy's URN, and Settings →
Permissions → Policies lists it:

```bash
datahub graphql \
  -q 'mutation($i: PolicyUpdateInput!) { createPolicy(input: $i) }' \
  -v '{"i": {
    "type": "METADATA", "state": "ACTIVE",
    "name": "ctx-ci: Edit Owners on evals",
    "description": "Lets ctx deploy add owners to the evals it publishes.",
    "privileges": ["EDIT_ENTITY_OWNERS"],
    "resources": {"filter": {"criteria": [
      {"field": "TYPE", "values": ["eval"], "condition": "EQUALS"}]}},
    "actors": {"users": ["<the urn above>"], "resourceOwners": false,
               "allUsers": false, "allGroups": false}}}'
```

To also put each eval in its domain's DataHub Domain (optional: without it the evals publish with no Domain and the
deploy warns), add `"EDIT_DOMAINS_PRIVILEGE"` to that policy's privileges.

A repo with skills (`skills/<name>/SKILL.md`, `ctx explain skills`) needs one more policy: the Editor role does not
cover agent skills, and the policy screen has no Agent Skills resource type either. Without it each skill is refused
and listed under `skills_not_written`; the pages still publish. `ctx doctor` checks it for a repo with skills. The
admin creates it the same way:

```bash
datahub graphql \
  -q 'mutation($i: PolicyUpdateInput!) { createPolicy(input: $i) }' \
  -v '{"i": {
    "type": "METADATA", "state": "ACTIVE",
    "name": "ctx-ci: publish agent skills",
    "description": "Lets ctx deploy publish, update and remove the skills of the repo.",
    "privileges": ["EDIT_ENTITY", "EDIT_ENTITY_OWNERS", "EDIT_DOMAINS_PRIVILEGE", "DELETE_ENTITY"],
    "resources": {"filter": {"criteria": [
      {"field": "TYPE", "values": ["agentSkill"], "condition": "EQUALS"}]}},
    "actors": {"users": ["<the urn above>"], "resourceOwners": false,
               "allUsers": false, "allGroups": false}}}'
```

What it does, in order:
1. Publishes each page as a DataHub document: frontmatter becomes the title and `fm.<key>` properties, the
   body is published without the YAML block, and links to tables, pages, glossary terms and owners become edges.
   Each owner is looked up first. An email or URN DataHub has no user or group for yet is linked as written, as
   ingestion sources link theirs, and shows once DataHub has it; it is listed so a typo gets noticed. A bare id
   DataHub has no user for is not linked and is listed (`owner <entry> (<files>) is not a user or group in
   DataHub, so it is not linked`); it stays in the page's frontmatter, and the next deploy after DataHub has it
   links it (not on a page kept with --keep).
   `TODO(owner)` is skipped quietly. Owners come from CODEOWNERS (`ctx explain owners` has the model): a page
   with no owners (none, or only `TODO(owner)`) takes the owners CODEOWNERS gives its path, as GitHub reads it
   (the last matching rule); an eval too. Each GitHub entry, there or
   in `owners`, is looked up in DataHub: `@org/team` is the group whose id or name is `team`, `@user` the user
   whose id or username is `user`, an email that user. `owners.map` in ctx.yaml maps an entry to a URN when the
   name does not settle it (`"@example-org/analysts": urn:li:corpGroup:analysts`). An entry that names no one is
   listed with the other owners not linked, never an error; the list starts with one line counting the pages and
   evals that publish with no owners for that reason, and the entries to map. The log lists each page with its owners
   (`owners: <urn> (CODEOWNERS)` when they come from there), then the owners not linked in a block of their own.
   `ctx test` and `ctx status` read owners the same way, from the repo: a CODEOWNERS entry counts as an owner,
   so a `locked` eval CODEOWNERS gives an owner blocks (a `candidate` never does). Owners are only added. CODEOWNERS' owners are added
   by ctx, unattributed, and never removed: taking an entry out of CODEOWNERS does not remove that owner in
   DataHub (remove it there by hand), and one a person removes in DataHub is added back on the next deploy.
   On a page the OKF import does not map, removing an entry from `owners:` does not remove the owner in DataHub
   either.
   Metrics and semantic models publish too. README.md, AGENTS.md, CLAUDE.md, index.md, log.md and the .github/,
   .ctx/ and schemas/ folders are not published.
   A page the ctx.yaml `lifecycle` policy holds back (a draft when only stable pages publish, or an unverified
   page when verification is required) is published as UNPUBLISHED, and published again once it qualifies.
   So is a starter page `ctx init` wrote for each domain (domains/<d>/domain.md and domains/<d>/gotchas.md) while
   its body is still init's text, whatever the policy says: "still init's starter text: write the page's text, or
   delete the file". The body decides: writing it publishes the page; owners or other frontmatter alone do not. A
   starter page a person certified in DataHub publishes, as any held page does. Pages under the domain publish and
   link to it as usual. The log and the dry run's job summary list these pages on one line; `--json` has each under
   `lifecycle.held` with that reason.
2. Removes documents for pages that left the repo. Only documents this deploy published are touched.
3. Unpublishes the copies listed under `supersedes` in the identity map (reversible; only those still published).
4. On DataHub Cloud, when ctx.yaml `lifecycle.certification.requires` is set, certifies each page that meets it:
   its latest human `verified` stamp covers its current content, and its status is stable if requires says so.
   The note names the stamp's `human:<DataHub user id>`; the token needs Certify on documents. Lists each stamped
   page it did not certify, with why; when a certified page's text changed since (or it left a status requires
   names), flags it, keeps it, or clears it, as `lifecycle` says.
   `ctx explain lifecycle` has the settings.
5. On DataHub Cloud, with its plugin for ctx installed, publishes the repo's evals as DataHub's hosted evals.
   DataHub then runs them on its own schedule and keeps their history. An eval imported from DataHub is updated
   in place; an eval removed from the repo, or set to `tier: retired`, is retired (soft-deleted, history kept),
   but only one this repo published. An unchanged eval is not written. `evals: false` on the datahub target
   turns this off. Without the plugin, or on DataHub without hosted evals, the run says the evals were not
   published, in one line; it is not an error. Pull requests still run the evals from their YAML (ctx test).
   `ctx upgrade` turns this off (`evals: false`, with a comment) in a repo whose evals were imported from
   DataHub, so the repo does not take them over and replace fixes made in DataHub; set `evals: true` to publish
   them. If a deploy creates the same eval twice (DataHub lists evals a few seconds late), the next deploy
   retires the newer copy and keeps the original with its history.
6. On DataHub Cloud, with its plugin for ctx installed, resolves the context feedback a deployed fix names. A pull
   request that fixes feedback carries one line per item, `Resolves-Feedback: urn:li:contextFeedback:<id>`, in a
   commit message. A merge, a rebase and GitHub's default squash message keep it; a squash whose message is the
   pull request's title alone drops it. A line only in the pull request's description is not read, unless the
   repo's own workflow saves the merged pull requests for the deploy (`CTX_MERGED_PULLS`). Once every page the
   fix changed is live, the item is resolved, with a note naming the commit and the pages; while one is held back as a draft, it stays open, marked merged, and the deploy that publishes
   the draft resolves it. It reads the last 90 days of the branch, so a failed deploy loses nothing. An item
   closed or reopened since the fix is left alone. Without the Manage Context Feedback privilege the token
   changes only the feedback assigned to it and warns about the rest; the deploy still passes, and ctx doctor
   shows it as a note. `resolve_feedback: false` on the datahub target turns it off.
Pages are written before anything is unpublished, and evals after the pages.

Git wins. On every run, for every page, deploy compares DataHub with the repo: the title and text, and (with
`okf: true`) the tags, owners and glossary terms. A page changed in DataHub gets the repo's version back, even if
its file did not change, and the run lists it with what changed and who last edited the text in DataHub. DataHub
keeps the replaced version in the page's history, so nothing is lost. To keep a change for one run, pass
`--keep PATH` (repeatable) or `--keep-edits`; then copy it into the repo. Tags, owners and terms added in DataHub
that the repo does not have are listed, not removed. Tags and terms: add them to the file, or remove them in
DataHub. Owners: add the person or group where the page's owners come from (its CODEOWNERS line, with `owners.map`
where a GitHub handle or team differs from its DataHub user or group; its frontmatter `owners` only when the page
names its own), or remove them in DataHub; the run says which applies to each page.

`ctx deploy --check` does the same comparison and writes nothing; it exits 1 when DataHub differs from the repo.
`--check --diff` also shows what differs, page by page: the text as a unified diff (`-` the repo, `+` DataHub), the
title, and the owners, tags and glossary terms only one side has (`--diff` without `--check` exits 2).
`.github/workflows/ctx-drift.yml` runs the check hourly and keeps one issue open while DataHub differs; the issue
shows the same diff, one collapsible block per page, cut to fit an issue. (It keeps a second issue, "ctx tooling is
out of date", open while a newer ctx of the repo's release line would change its workflows, agent files or profile
pins: `uv tool upgrade datahub-context`, then `ctx upgrade`, and merge.) Line numbers are the file's. To keep a
DataHub edit, copy its `+` lines into the file and commit; once the file holds DataHub's text, `--check` says the
page "matches DataHub; the next ctx deploy records it" and no longer counts it. DataHub's text and values reach the issue only in a private GitHub repo: in a public one the
issue lists the pages, which fields differ and who edited. `drift_diff: always` on the datahub target shows them
anyway; `drift_diff: never` never does.

Warnings that do not fail the run (exit 0): changes kept with `--keep`, values added in DataHub, pages a person
verified that were not certified (each with why, including a certification DataHub refused), certified pages whose
text changed since they were certified (verify them again, or certify them again in DataHub), and certifications
`revoke` could not clear. In
GitHub Actions each is also an annotation. Held-back pages and certifications are listed too; `--json` has them
under `lifecycle`.

What stops it (nothing is written; exit 1 unless noted). The `✗` line saying why is, in GitHub Actions, also an
error annotation, so the run's page shows the reason:
- A `supersedes` entry that is not a document URN, or is a page this repo publishes to.
- More unpublishes than `--max-retire` (default 25): review with --dry-run, then raise it. The workflow's manual
  run has a max_retire input. The same cap applies to retiring evals; above it no eval is written (exit 1,
  after the pages).
- 401 or 403 from DataHub (exit 3): the token, or a missing privilege; the message names what DataHub refused
  (a document: MANAGE_DOCUMENTS; the deploy's checkpoint: Edit Entity on data jobs).
- A privilege a deploy hook needs, missing (exit 3): ctx doctor says what to grant. For the evals, Edit Owners on
  evals stops every deploy that would add owners to an eval (`evals` unset, the default, or `true`); the other eval
  privileges stop it only when ctx.yaml sets `evals: true`, and are a warning otherwise. With `evals: false` no
  eval privilege is checked.
- A run that finds no pages fails with "No metadata was produced": DataHub refuses to remove documents then,
  on purpose, because an empty checkout is more likely a mistake. To retire a repo deliberately, see
  `ctx explain lifecycle`.
A repo publishes through `ctx deploy` or a connector source on the server, never both.
