# Contributing to ctx

Thanks for helping. Bug reports, fixes, docs and new plugins are all welcome.

## Questions and bugs

- **Bugs and feature requests:** open a [GitHub issue](https://github.com/datahub-project/datahub-context/issues).
  Include `ctx --version`, the command you ran, and its output (`--json` output helps). Leave out tokens and
  anything private from your repo.
- **Questions and discussion:** the [DataHub Slack](https://datahub.com/slack).
- **Security issues:** don't open an issue. See [SECURITY.md](SECURITY.md).

## Set up

Python 3.11 or later, and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/datahub-project/datahub-context && cd datahub-context
uv run --all-extras pytest              # the tests, with every extra installed
uv run --all-extras ruff check src tests && uv run --all-extras ruff format --check src tests
uv run --all-extras --with mypy mypy src
```

Run the tests with every extra (`--all-extras`): many tests need `rdf`, `evals` or `deploy`, and fail without them.
CI runs the same commands, with coverage that must stay at 80% or above.

## Making a change

- **Behaviour is specified.** [SPEC.md](SPEC.md) describes how ctx behaves: what it reads in a repo, its JSON
  output, exit codes, rules and evals. A change to any of those updates SPEC.md in the same pull request.
- **Behaviour is locked.** `tests/test_behavior_lock.py` runs ctx on sample repos and compares the output with
  snapshots. If your change means to alter that output, update the snapshots and explain the diff in the pull
  request:

  ```bash
  CTX_LOCK_UPDATE=1 uv run --all-extras pytest tests/test_behavior_lock.py
  ```

- **Plugin or core?** Eval harnesses, judges, checks, reporters, deploy hooks and importers are plugins, installed
  next to ctx. A new integration usually belongs in a plugin package of its own, not in ctx. See
  [docs/plugins.md](docs/plugins.md). Evals run through plugins, some of which are commercial.
- **Messages people read.** ctx's output is read by people and by coding agents. Say what happened and what to run
  next, in plain words. `ctx explain` holds the longer reasons.
- **License headers.** New source files carry the same Apache 2.0 header as the existing ones.

## Pull requests

- Keep a pull request to one change, with tests.
- Say what changed and why in the description, and paste the behaviour-lock diff if there is one.
- CI must pass: tests, lint and types.

There is no contributor license agreement. By opening a pull request, you agree that your contribution is
licensed under the [Apache License 2.0](LICENSE), like the rest of the project.

## Code of conduct

This project follows the DataHub project's [Code of Conduct](CODE_OF_CONDUCT.md).
