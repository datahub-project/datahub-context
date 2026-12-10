# What ctx is and how a change flows

The files a context repo holds, who owns what, and which command does which job.

A context repo is a git repository of plain files that an analytics agent answers from: pages (guides, gotchas,
routing, runbooks, table pages, domain pages, decisions), semantic models (Apache Ossie), ontologies (RDF Turtle),
evals (a question, how to grade an answer, the pages it tests) and the identity map (.ctx/datahub.yaml).

Git is the system of record for this content. DataHub serves it to agents and holds lineage, usage and evidence.
A change reaches main only through a pull request, and two checks guard each one: `ctx check` (static, offline)
and `ctx test` (static tests, then the evals this change affects: did any answer get worse).

What to run, by job:
- Write: `ctx new <kind> <name>`, then `ctx check` after every edit (`ctx check --fix` applies the safe fixes).
- Find out where things stand: `ctx status` (add --json). Its `next` lists commands to run, `todo` the work that
  is not a command.
- Understand a failure: `ctx explain <RULE>`.
- Bring in existing content: `ctx import`. A folder of markdown in git: `ctx import guides --from <checkout>
  --source-repo <owner/name> --path <folder>` (`--path` defaults to `guides`; `.` imports the whole checkout;
  `--type <Type>` sets the page type). Link to DataHub: `ctx reconcile`. See `ctx explain identity-map`. From a
  tenant other teams share, take only your own: `ctx import evals --match <name> --dry-run` (also --urn, --domain,
  --agent, --type), and `ctx import datahub --from-map` lists the documents and asks first (--match,
  --domain narrow it; --yes skips the question).
- Publish: `ctx deploy`, in CI on merge to main; a new repo's merges only dry-run until ctx.yaml sets
  `deploy: merge`. See `ctx explain deploy`.
- Decide which pages publish and get certified, and replace, move or retire content in DataHub:
  `ctx explain lifecycle`. A person verifies a page by adding a `human:` stamp to `verified` in the pull request;
  an agent never writes one.
- Move a repo to this version's conventions: `ctx upgrade` (review the diff).
Every command takes --json. See `ctx explain output`.
