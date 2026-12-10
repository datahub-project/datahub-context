# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Moving a repo from the old job names (ctx-test ran ctx check, eval-gate ran the evals) to ctx-check and ctx-test,
without a moment where branch protection waits for a check that never reports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from datahub_context import integrations as gh
from datahub_context.migrate import _tooling

OLD_CHECK = "name: ctx check\non:\n  pull_request:\njobs:\n  ctx-test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: ctx check\n"
OLD_GATE = "name: ctx answer check\non:\n  pull_request:\njobs:\n  eval-gate:\n    runs-on: ubuntu-latest\n    steps:\n      - run: ctx test\n"


def _old_repo(tmp_path: Path) -> Path:
    wf = tmp_path / ".github/workflows"
    wf.mkdir(parents=True)
    (wf / "ctx-test.yml").write_text(OLD_CHECK)
    (wf / "eval-gate.yml").write_text(OLD_GATE)
    return tmp_path


def _jobs(repo: Path, name: str) -> dict:
    return yaml.safe_load((repo / ".github/workflows" / name).read_text())["jobs"]


def test_upgrade_renames_the_jobs_and_keeps_eval_gate_until_protection_moves(tmp_path):
    repo = _old_repo(tmp_path)
    changed = _tooling(repo, "")
    assert ".github/workflows/eval-gate.yml (removed)" in changed
    assert not (repo / ".github/workflows/eval-gate.yml").exists()
    assert list(_jobs(repo, "ctx-check.yml")) == ["ctx-check"]
    jobs = _jobs(repo, "ctx-test.yml")
    # Old protection requires eval-gate and ctx-test: the evals job is now ctx-test, and eval-gate mirrors it.
    assert list(jobs) == ["ctx-test", "eval-gate"]
    assert (
        jobs["eval-gate"]["needs"] == "ctx-test"
        and jobs["eval-gate"]["if"] == "always()"
    )
    # A second upgrade keeps the job: nothing says protection has moved yet.
    assert _tooling(repo, "") == []
    assert "eval-gate" in _jobs(repo, "ctx-test.yml")


def test_once_protection_moved_upgrade_removes_eval_gate(tmp_path):
    repo = _old_repo(tmp_path)
    _tooling(repo, "")
    changed = _tooling(repo, "", drop_gate_alias=True)
    assert ".github/workflows/ctx-test.yml" in changed
    assert list(_jobs(repo, "ctx-test.yml")) == ["ctx-test"]
    # And it does not come back.
    _tooling(repo, "")
    assert list(_jobs(repo, "ctx-test.yml")) == ["ctx-test"]


class FakeGitHub:
    """gh api and gh label, over one repo: branch protection, files on the default branch, labels."""

    def __init__(
        self,
        contexts,
        merged=True,
        labels=("ctx:skip-answer-check",),
        protection_error=None,
        create_error=None,
    ):
        self.contexts, self.merged, self.labels = contexts, merged, set(labels)
        self.protection_error = protection_error
        self.set_to = None
        self.renamed = None
        self.create_error = create_error
        self.created: list[str] = []

    def api(self, path, *args, input_text=None):
        if path == "repos/example-org/context":
            return {"default_branch": "main"}
        if path.endswith("/protection/required_status_checks"):
            if "PATCH" in args:
                self.set_to = json.loads(input_text)["contexts"]
                return {}
            if self.protection_error:
                raise RuntimeError(f"`gh api …` failed: HTTP {self.protection_error}")
            if self.contexts is None:
                raise RuntimeError("`gh api …` failed: HTTP 404: Branch not protected")
            return {"contexts": self.contexts}
        if "/contents/.github/workflows/ctx-check.yml" in path:
            if not self.merged:
                raise RuntimeError("`gh api …` failed: HTTP 404")
            return {"name": "ctx-check.yml"}
        raise AssertionError(path)

    def run(self, cmd, cwd=None, input_text=None):
        if cmd[:3] == ["gh", "label", "list"]:
            return json.dumps([{"name": n} for n in sorted(self.labels)])
        if cmd[:3] == ["gh", "label", "edit"]:
            self.renamed = (cmd[3], cmd[5])
            self.labels = (self.labels - {cmd[3]}) | {cmd[5]}
            return ""
        if cmd[:3] == ["gh", "label", "create"]:
            if self.create_error:
                raise RuntimeError(f"`gh label create …` failed: {self.create_error}")
            self.created.append(cmd[3])
            self.labels.add(cmd[3])
            return ""
        raise AssertionError(cmd)


@pytest.fixture
def github(monkeypatch):
    def make(**kw):
        fake = FakeGitHub(**kw)
        monkeypatch.setattr(gh, "_gh_api", fake.api)
        monkeypatch.setattr(gh, "_run", fake.run)
        return fake

    return make


def test_protection_moves_once_the_new_workflows_are_on_main(github):
    fake = github(contexts=["eval-gate", "ctx-test"])
    out = gh.migrate_github("example-org/context", dry_run=False)
    # Renamed, not added to: eval-gate ran the evals (now ctx-test), the old ctx-test ran ctx check (now ctx-check).
    assert fake.set_to == ["ctx-test", "ctx-check"] and out["gate_retired"]
    assert fake.renamed == ("ctx:skip-answer-check", "ctx:skip-evals")
    assert not out["notes"]


def test_a_repo_that_required_only_eval_gate_requires_only_ctx_test(github):
    fake = github(contexts=["eval-gate"])
    gh.migrate_github("example-org/context", dry_run=False)
    assert fake.set_to == ["ctx-test"]


def test_protection_waits_until_the_upgrade_pr_merged(github):
    fake = github(contexts=["eval-gate", "ctx-test"], merged=False)
    out = gh.migrate_github("example-org/context", dry_run=False)
    assert fake.set_to is None and not out["gate_retired"]
    assert "merge the ctx upgrade PR first" in out["notes"][0]


def test_without_admin_it_says_what_to_change(github):
    fake = github(contexts=["eval-gate"], protection_error=403)
    out = gh.migrate_github("example-org/context", dry_run=False)
    assert fake.set_to is None and not out["gate_retired"]
    assert "rename the required check eval-gate to ctx-test" in out["notes"][0]


def test_nothing_requires_eval_gate_so_it_can_go(github):
    fake = github(contexts=None, labels=("ctx:skip-evals", "ctx:all-evals"))
    out = gh.migrate_github("example-org/context", dry_run=False)
    assert out["gate_retired"] and fake.set_to is None and fake.renamed is None
    assert out["actions"] == [] and out["notes"] == []


def test_dry_run_changes_nothing_on_github(github):
    fake = github(contexts=["eval-gate", "ctx-test"])
    out = gh.migrate_github("example-org/context", dry_run=True)
    assert fake.set_to is None and fake.renamed is None and fake.created == []
    # Protection moved, the skip label renamed, ctx:all-evals created: all three only said.
    assert out["gate_retired"] and len(out["actions"]) == 3


def test_ctx_upgrade_github_moves_protection_then_drops_eval_gate(
    tmp_path, monkeypatch
):
    from click.testing import CliRunner

    from datahub_context import cli

    for k, v in {
        "GIT_AUTHOR_NAME": "t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }.items():
        monkeypatch.setenv(k, v)
    repo = tmp_path / "r"
    assert (
        CliRunner()
        .invoke(cli.main, ["init", str(repo), "--domain", "growth"])
        .exit_code
        == 0
    )
    wf = repo / ".github/workflows"
    (wf / "ctx-check.yml").unlink()
    (wf / "ctx-test.yml").write_text(OLD_CHECK)
    (wf / "eval-gate.yml").write_text(OLD_GATE)
    # The upgrade PR: new names, eval-gate kept.
    assert CliRunner().invoke(cli.main, ["upgrade", "-C", str(repo)]).exit_code == 0
    assert list(_jobs(repo, "ctx-test.yml")) == ["ctx-test", "eval-gate"]
    # After it merged: --github moves protection, and the job goes.
    calls = []
    monkeypatch.setattr(cli, "_github_repo", lambda _repo: "example-org/context")
    monkeypatch.setattr(
        gh,
        "migrate_github",
        lambda slug, dry_run: (
            calls.append((slug, dry_run))
            or {
                "repo": slug,
                "branch": "main",
                "notes": [],
                "gate_retired": True,
                "actions": [
                    "branch protection on main: requires ctx-test, ctx-check (was eval-gate, ctx-test)"
                ],
            }
        ),
    )
    r = CliRunner().invoke(cli.main, ["upgrade", "-C", str(repo), "--github"])
    assert r.exit_code == 0, r.output
    assert calls == [("example-org/context", False)]
    assert "github: branch protection on main: requires ctx-test, ctx-check" in r.output
    assert list(_jobs(repo, "ctx-test.yml")) == ["ctx-test"]


def test_upgrade_creates_the_labels_the_workflow_reads_and_keeps_the_teams_own(github):
    fake = github(contexts=["ctx-test", "ctx-check"])
    out = gh.migrate_github("example-org/context", dry_run=False)
    # ctx:skip-answer-check is renamed, not duplicated; only ctx:all-evals is new.
    assert fake.created == ["ctx:all-evals"]
    assert any("label ctx:all-evals created" in a for a in out["actions"])
    fake = github(contexts=["ctx-test"], labels=("ctx:skip-evals", "ctx:all-evals"))
    gh.migrate_github("example-org/context", dry_run=False)
    assert fake.created == []


def test_a_label_github_refuses_is_a_note_not_a_failure(github):
    fake = github(contexts=["ctx-test"], labels=(), create_error="HTTP 403")
    out = gh.migrate_github("example-org/context", dry_run=False)
    assert (
        fake.created == []
        and "could not create the ctx:all-evals label" in out["notes"][-1]
    )


def test_a_dry_run_creates_no_label(github):
    fake = github(contexts=["ctx-test"], labels=())
    out = gh.migrate_github("example-org/context", dry_run=True)
    assert fake.created == [] and sum("created" in a for a in out["actions"]) == 2
