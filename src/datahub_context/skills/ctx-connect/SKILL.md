---
name: ctx-connect
description: Connect this ctx repo to a DataHub tenant - link its domains to DataHub Domains, find DataHub copies of its pages, plan the cutover, and publish with ctx deploy. Use when asked to connect, reconcile, publish, deploy or sync the repo with DataHub, or when ctx status lists a domain or copy to review.
---

# Connect the repo to DataHub

Git is the system of record; DataHub serves the pages to agents. This skill links the two once, then keeps
them in step. Every step that changes DataHub is a person's decision: you prepare it, they approve it.

## 1. Credentials

`ctx status --json` first. ctx reads `DATAHUB_GMS_URL` and `DATAHUB_GMS_TOKEN` (else `~/.datahubenv`, written by
`datahub init`). Never print a token, write it to a file in the repo, or paste it into a command line a person
will copy; ask the person to set it in their environment. Reconcile needs read access; deploy needs a service
account that can create and edit documents.

## 2. Reconcile (read-only on DataHub)

1. `ctx reconcile` prints a report: which DataHub documents are copies of the repo's pages, which only DataHub
   holds, and which repo domains link to which DataHub Domains.
2. Domains: each domain in `ctx.yaml` links to the DataHub Domain with the same name; a nested domain
   (`finance.revenue`) links among its parent's children. For a domain with no match:
   - ctx never creates, renames or moves DataHub Domains. Tell the person which domain is missing; a DataHub admin
     creates it, then rerun `ctx reconcile`.
   - If the DataHub Domain exists under another name, the owner can pin it: under `domains:` in
     `.ctx/datahub.yaml`, set `<domain>: {urn: urn:li:domain:..., match: manual}`. Ask for the URN; do not guess.
3. `ctx reconcile --write` writes `.ctx/datahub.yaml` (the identity map). Commit it on a branch and open a pull
   request; the owners review it.
4. Copies: in the map, `supersedes` lists DataHub documents the page replaces (hidden by ctx test,
   unpublished at cutover); `review` lists possible copies. For each `review` entry, the page owner moves it to
   `supersedes` or to `keep`. Show them the two texts side by side; do not decide for them.

## 3. Cutover

`ctx cutover plan --out <file>` lists the admin steps that make git the source of truth in DataHub: disabling
older sources (`--old-repo` for a repo whose GitHub source should stop), keeping existing URNs, unpublishing
superseded copies. Hand the plan to a DataHub admin; ctx does not run it.

## 4. Publish

1. `ctx deploy --dry-run --json` reads DataHub and writes what it would publish to a local file, changing
   nothing. Check `unresolved`: references that name nothing, and domains with no DataHub Domain (fix those in
   section 2).
2. In CI, `.github/workflows/ctx-deploy.yml` runs on every merge to main, with the repository secrets
   `DATAHUB_GMS_URL` and `DATAHUB_GMS_TOKEN`. What it does is ctx.yaml `deploy` on the datahub target: under
   `dry_run` (what `ctx init` writes) a merge publishes nothing and its job summary lists what would; under
   `merge` (or no `deploy`) a merge publishes. `ctx status` says which. Setting `deploy: merge` is the person's
   decision, made once they have read a dry run: never set it yourself. A person sets the secrets; a repo
   publishes through `ctx deploy` or a DataHub connector source, never both. `DATAHUB_GMS_TOKEN` should be a
   service account's token: CI deploys as the token's user, and a page that user stamps as verified is never
   certified. When `ctx init` or `ctx doctor` notes that CI deploys as a person, tell the person; they replace it
   with `gh secret set DATAHUB_GMS_TOKEN --repo <owner/name>` (it reads the token from stdin).
3. Schedule `ctx reconcile --check` (it exits 1 when DataHub holds a copy the map does not account for) and bring
   new copies to the owners as in section 2.

## Rules

- Never write to DataHub outside `ctx deploy` in CI, and never run it locally without `--dry-run` unless the
  person asks.
- Edits made in DataHub do not come back to git by themselves; change governed pages in git.
- The installed ctx explains each step: `ctx explain identity-map` (the map and `ctx reconcile`), `ctx explain deploy`
  (what `ctx deploy` publishes and what stops it), `ctx explain lifecycle` (the ctx.yaml `lifecycle` policy: which
  pages publish and get certified; and replacing, moving, retiring: `supersedes`, `moved_to`, `ctx cutover plan`),
  `ctx explain domains` (how domains link). `ctx explain <RULE>` explains a finding.
- The `lifecycle` policy is the installer's decision. Ask the person before you set or change it; never loosen it
  to make a page publish.
