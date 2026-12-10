# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Every command's --json output meets the ctx/v1 base envelope (templates/schemas/ctx-envelope.schema.json)."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from jsonschema import Draft202012Validator

from datahub_context import output
from datahub_context.cli import main

BASE = Draft202012Validator(output.envelope_schema())


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    mp = pytest.MonkeyPatch()
    for k in (
        "GIT_AUTHOR",
        "GIT_COMMITTER",
    ):  # ctx init commits; CI runners have no git identity
        mp.setenv(f"{k}_NAME", "t")
        mp.setenv(f"{k}_EMAIL", "t@example.com")
    path = tmp_path_factory.mktemp("envelope") / "repo"
    r = CliRunner().invoke(main, ["init", str(path), "--domain", "finance"])
    mp.undo()
    assert r.exit_code == 0, r.output
    return path


# Each command that takes --json, run offline. Without DataHub credentials, doctor and deploy take their
# environment-error path, which must be an envelope too.
COMMANDS = {
    "init": lambda repo: [
        "init",
        str(repo.parent / "another"),
        "--domain",
        "finance",
        "--json",
    ],
    "check": lambda repo: ["check", "-C", str(repo), "--json"],
    "test": lambda repo: ["test", "-C", str(repo), "--static", "--json"],
    "status": lambda repo: ["status", "-C", str(repo), "--json"],
    "explain": lambda repo: ["explain", "--json"],
    "explain RULE": lambda repo: ["explain", "NEW001", "--json"],
    "plugins": lambda repo: ["plugins", "--json"],
    "standards list": lambda repo: ["standards", "list", "-C", str(repo), "--json"],
    "standards add": lambda repo: [
        "standards",
        "add",
        "rdf",
        "-C",
        str(repo),
        "--dry-run",
        "--json",
    ],
    "standards remove": lambda repo: [
        "standards",
        "remove",
        "odcs",
        "-C",
        str(repo),
        "--json",
    ],
    "doctor": lambda repo: ["doctor", "-C", str(repo), "--json"],
    "new": lambda repo: [
        "new",
        "guide",
        "churn",
        "--domain",
        "finance",
        "-C",
        str(repo),
        "--json",
    ],
    "upgrade": lambda repo: ["upgrade", "-C", str(repo), "--dry-run", "--json"],
    "deploy": lambda repo: ["deploy", "-C", str(repo), "--dry-run", "--json"],
    # A --path that is not there: the usage-error envelope, offline (tests/test_import_guides.py has the rest).
    "import guides": lambda repo: [
        "import",
        "guides",
        "-C",
        str(repo),
        "--from",
        str(repo),
        "--source-repo",
        "example-org/analytics",
        "--path",
        "no-such-folder",
        "--json",
    ],
    # From a folder of eval files (the repo itself holds none: every YAML file is listed as skipped), offline.
    "import evals": lambda repo: [
        "import",
        "evals",
        "-C",
        str(repo),
        "--from",
        str(repo),
        "--dry-run",
        "--json",
    ],
}
# The command an entry runs, when the key says more than the command's name.
COMMAND_OF = {"explain RULE": "explain"}
XFAIL = {
    "deploy": "outside GitHub Actions, deploy's early failures (no credentials) print text and no envelope, and its "
    "error envelopes have no `next`: a follow-up gives every deploy exit an envelope",
}


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(n, marks=pytest.mark.xfail(reason=XFAIL[n], strict=True))
        if n in XFAIL
        else n
        for n in COMMANDS
    ],
)
def test_every_json_output_is_a_ctx_v1_envelope(name, repo, monkeypatch, tmp_path):
    # GITHUB_ACTIONS changes how deploy reports an early failure: the same run locally and in CI.
    for k in ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN", "GITHUB_ACTIONS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in ("GIT_AUTHOR", "GIT_COMMITTER"):
        monkeypatch.setenv(f"{k}_NAME", "t")
        monkeypatch.setenv(f"{k}_EMAIL", "t@example.com")
    r = CliRunner().invoke(main, COMMANDS[name](repo))
    doc = json.loads(r.stdout)
    BASE.validate(doc)
    assert doc["command"] == COMMAND_OF.get(name, name)


def test_the_list_covers_every_command_with_json():
    import click

    def walk(cmd: click.Command, prefix: str = ""):
        if isinstance(cmd, click.Group):
            for sub in cmd.commands.values():
                yield from walk(sub, f"{prefix}{sub.name} ")
        elif any("--json" in p.opts for p in cmd.params):
            yield prefix.strip()

    assert set(walk(main)) == {COMMAND_OF.get(n, n) for n in COMMANDS}
