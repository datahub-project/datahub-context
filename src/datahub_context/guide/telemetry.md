# Telemetry

What ctx sends about its own runs, why, and how to turn it off.

ctx sends anonymous counts of how it is used and how it fails, so its maintainers see what breaks and fix it
without waiting for someone to report it. It is on by default, in CI too, and prints a one-line notice the first
time it runs on a machine (in CI, each job).

Turn it off with any of:
- `CTX_TELEMETRY_ENABLED=false`
- `DATAHUB_TELEMETRY_ENABLED=false`, or `datahub telemetry disable` (the datahub CLI's own switch)
- `DO_NOT_TRACK=1`

In the workflows `ctx init` writes (ctx check, test, deploy and drift; each sets `CTX_WORKFLOW`), only the variables
above turn it off. The datahub CLI's config file is not read there: in CI the datahub package writes "off" to it by
itself, which is its own default for CI, not a choice someone made. In any other CI, that file is read as usual.

What is sent, one event per command, plus `ctx_install` (first run on a machine, outside CI), `ctx_repo_init`,
`ctx_eval_run`, `ctx_deploy` and `ctx_error`:
- the command, its outcome (ok, findings, usage, environment, inconclusive, crash, interrupted), exit code and
  duration
- versions: ctx, the datahub package, Python, the OS and CPU; whether it ran in CI and which CI; what started a
  GitHub Actions run (push, pull_request, schedule), and which ctx workflow it was (check, test, deploy, drift)
- counts: evals affected, run and errored; documents and records written by a deploy
- how many plugin packages are installed, never their names
- for a failure: a short error code, the exception class ("other" when it may be your code's), and ctx's own stack
  frames (module, function, line); frames from your code and other libraries are dropped
- a repo id: `telemetry.repo_id` in ctx.yaml (written by `ctx init` and `ctx upgrade`), else a hash of the repo's first
  commit (none in a shallow clone), which only someone with the repo can match; and a random machine id (`~/.datahub/ctx-telemetry.json`,
  not sent from CI)

Never sent: repo, org, user or host names; paths, URLs or server addresses; page text, eval questions, answers or
SQL; error messages. Events are sent without IP geolocation. Sending never fails a command, and a command waits at
most 1.5 seconds for it; a sink that has to ask something first (DataHub Cloud's asks your tenant) asks while the
command runs.

Where events go is a plugin, `ctx.telemetry_sinks` (ctx explain plugins). ctx's own sends to the DataHub project's
public endpoint, the one the datahub CLI uses; an installed sink replaces it and may add fields of its own (DataHub
Cloud's sends only when your tenant's analytics setting allows it, and adds the tenant).
