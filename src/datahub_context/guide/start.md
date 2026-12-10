# Starting a context repo

Create a repo, connect it to DataHub, and see what to do next.

A context repo is a git repo of pages (Markdown with YAML frontmatter), evals (YAML) and ctx.yaml.
1. Credentials: set DATAHUB_GMS_URL and DATAHUB_GMS_TOKEN (or run `datahub init`). These are yours, for local
   work. CI needs a service account's token (`ctx explain deploy`): CI deploys as the token's user, and a page
   that user stamps as verified is never certified.
2. `ctx init <dir> --from-datahub` creates the repo with a folder per top-level DataHub domain, linked
   to it. In an existing data repo, `ctx init . --embedded` puts it under context/. Each domain gets two
   starter pages, domain.md (owners, scope) and gotchas.md; `ctx deploy` publishes neither until someone
   writes it (or deletes it).
3. `ctx status --json` says what to do next; the ctx-author, ctx-connect and ctx-import skills in
   .claude/skills/ cover writing pages, connecting to DataHub and bringing in existing context.
