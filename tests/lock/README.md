# The behavior lock

Context repos install the newest ctx build within minutes of a merge. A change that is meant to keep behavior
(a refactor) has to prove it does. Two tools do that.

## Snapshot tests: `tests/test_behavior_lock.py`

Each folder in `tests/fixtures/lock/repos/` is a context repo:

- `standard`: a current repo that passes `ctx check`: every page kind, Ossie models and an inline metric with the
  DATAHUB extension, an RDF ontology, evals, `verified` stamps, owners and references.
- `broken`: the same repo with the open-standard rules broken: OKF frontmatter and fields, the Ossie schema, an
  inline metric, the DATAHUB extension, a metric with two homes, Turtle that does not parse, a dangling
  reference, a page outside its folder, a standard ctx does not know, missing listings.
- `legacy`: a repo from profile 0.6 (`profile.osi`, a domain's `index.md`, `name:`, ADR `status`), for
  `ctx upgrade`.

`collect.py` runs ctx on each and the test compares the result with `tests/fixtures/lock/snapshots/<repo>/`:

| File | What it holds |
|---|---|
| `check.json`, `check-all.json` | `ctx check --json`, with the repo's rules and with every rule |
| `fix.txt` | what `ctx check --fix` writes |
| `upgrade.txt` | what `ctx upgrade` writes |
| `new.txt` | what `ctx new` writes, for every kind |
| `explain.txt` | `ctx explain <ID>` for every rule |
| `deploy-plan.json`, `deploy-mcps.json` | what `ctx deploy` would publish, offline: every URN and aspect |

Tooling ctx copies into every repo (skills, workflows, AGENTS.md, CLAUDE.md) is left out of file listings: it
changes with every release. Dates written today read `<TODAY>`; stamps taken at run time read `<NOW>`.

A change that means to alter behavior updates the snapshots, and its pull request shows the diff:

```
CTX_LOCK_UPDATE=1 pytest tests/test_behavior_lock.py
```

## Two builds on a real repo: `diff_builds.sh`

```
tests/lock/diff_builds.sh <context repo: path or git URL> [old ref, default origin/main]
```

It installs this repository at the old ref and this working tree side by side, clones the repo into a temporary
folder, runs `collect.py` with each build and diffs the results. Exit 0 means no difference. Run it before
merging a refactor, on the repos that run ctx. The output holds the repo's content: it is written under
`$TMPDIR`, never in a repo, and should be deleted after.
