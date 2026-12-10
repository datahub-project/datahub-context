---
type: Readme
title: Example context context
---

# Example context context

Curated context for analytics agents, versioned and reviewed here, served by DataHub.

## Domains

- [`engagement`](domains/engagement/domain.md): Engagement
- [`sales`](domains/sales/domain.md): Sales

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

Set two repository secrets so the evals can run: `DATAHUB_GMS_URL` (`https://datahub.example.com/gms`) and
`DATAHUB_GMS_TOKEN`. Without them it skips with a notice. An eval harness asks the questions: set the repository
variable `CTX_PLUGINS` to the package that provides one, and `CTX_HARNESS` to its name so a missing harness fails
the check instead of skipping it (`ctx explain plugins`). On DataHub Cloud, `ctx init --set-secrets` sets them.
