# Evals: the eval file's format

The eval file's format: the apiVersion/kind header, each key, `extra`, and the schema.

## One file per eval

An eval is a YAML file, `<slug>.yaml`, in `domains/<domain>/evals/` or `shared/evals/`, beside the `.sql` files
it names. `ctx new eval` writes one; `ctx import evals` brings them in from DataHub or from a team's own files
(`--from`). ctx reads a YAML file as an eval when its `kind` is `Eval` (in any case), or when it has no `kind`
and its `id` starts with `eval:`.

```yaml
apiVersion: "1.0"
kind: Eval
id: eval:daily-active-users
tier: candidate
owners: ["@example-org/analytics"]
question: How many distinct users had an event on 2026-06-01?
covers: [table:db.s.events]
grading: query
reference_query: daily-active-users.sql
snapshot_date: 2026-06-01
judge:
  guidelines:
    - {name: counts_users, rubric: Counts distinct users, not events.}
extra:
  team_notes: anything ctx does not read
```

## The header

- `apiVersion` is the format's version, `"<major>.<minor>"`, quoted: unquoted, YAML reads `1.10` as `1.1`. A minor
  only adds optional keys; a major changes when a valid file would be invalid, or mean something else.
- `kind` is `Eval`. ctx reads it in any case and writes `Eval`.
- The two come together (one without the other is SCH001), as the file's first two lines. `apiVersion`, `kind` and
  `id` mean the same in every version.
- A file with no header is read as 1.0, and keeps working: EVL007 (a warning) says to add it, and
  `ctx check --fix` (where the repo runs EVL007) or `ctx upgrade` writes it as a text edit, so comments, key order
  and `extra` stay byte for byte. Adding it changes nothing `ctx test` grades or `ctx deploy` publishes. In a file
  with no header, a schema failure the older checks did not report is an EVL007 warning naming the key, not an
  error: the header would make it SCH001, so fix it before adding the header.
- A newer minor than this ctx reads (`"1.1"` when it reads 1.0) is read best effort: EVL006 warns, and keys 1.0
  does not have are not checked. A newer major (`"2.0"`), a version that does not parse, or a `namespace/version`
  is not read at all: EVL006 is an error, `ctx test` lists the eval as not run (never a pass or a fail), and
  `ctx deploy` writes nothing to its DataHub eval and never retires it. Upgrade ctx to read it.

## The keys (1.0)

- `id`: `eval:<slug>`, unique in the repo (SCH002). The slug should be lowercase letters, digits, `-` and `_`. It is
  the eval's identity: changing it publishes a new DataHub eval and retires the old one. Moving the file keeps it.
- `tier`: `locked` (blocks a pull request when it has an owner), `candidate` (informs) or `retired` (not published;
  retires the DataHub eval). Required.
- `question`: as a person would ask it; the only thing the answering agent sees. Required.
- `grading`: `query`, `number`, `both`, `answer` or `judge_only`. Required.
- `eval_type`: `SQL` or `METADATA`, in any case; absent, it follows `grading` (SQL for query and both).
- `title`, `description`: published as the DataHub eval's name and description.
- `covers`: the ids the eval tests (`table:`, `guide:`, `metric:`, ...): a change to one runs it in `ctx test`.
- `reference_query`: accepted queries, one or a list; each inline SQL or the name of a `.sql` file beside the eval.
- `reference_answer`: accepted answers in words, one or a list.
- `judge`: `none` (no judge item), or `guidelines`: one rubric or a list, each a string or `{name, rubric}`. Absent:
  ctx's standard rubric.
- `criteria`: assets the answer must, or must not, reference: `{uses: ...}` or `{references: ...}`, and
  `{must_not_reference: ...}`, each a DataHub URN or a `table:` id.
- `owners`: who approves changes to this eval; absent, CODEOWNERS'.
- `snapshot_date` (YYYY-MM-DD) or `stable_source` (`table:`): the anchor a value-graded eval needs (EVL002).
- `gate`: `shared` or `domain`. `domain`: the domain it belongs to.
- `target_agent`: the DataHub agent URN it runs on, fixed when DataHub creates it.
- `suggested_domain`: written by `ctx import evals`; remove it once the eval is placed.
- `provenance`: where it came from. `datahub`: the DataHub eval it is published as (updated in place); `origin`,
  `name`, `description`, `source`.
- `ctx_ignore`: rules `ctx check` does not report for this file.

## extra

`extra` holds anything: a team's own fields, graders ctx does not run, a number of runs. ctx keeps it byte for
byte, never publishes it and never reads or checks it. Any other key the version does not have, at the top or
inside `judge`, `criteria`, `provenance` or `suggested_domain`, is EVL005: ctx would ignore it, so a misspelled
`refrence_query` would be an eval with no accepted query. It is an error in a file with the header, a warning in
one without. Keys starting with `x-` are unknown keys like any other.

## The schema

`eval-v1.schema.json` (JSON Schema 2020-12) lists every key of 1.x. ctx checks each eval against its own copy:
`ctx check` reports a key the version does not have as EVL005 and any other failure as SCH001, with the version
first (`eval 1.0: judge/guidelines/0: ...`). `ctx init` copies it into the repo's `schemas/`, and `ctx upgrade`
refreshes it, for editors and other tools. `ctx explain evals --json` carries it as `schema`, so a tool with only
the installed ctx can check a file against it.
