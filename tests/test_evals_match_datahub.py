# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""SPEC §5 and §7.3.3, past what test_eval_file_import pins: ctx's marker never published twice, `.sql` ownership read
once per folder, condition types ctx does not know, criteria with both kinds of reference, and what the import and
the deploy say when they cannot do their part."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from conftest import git
from test_eval_file_import import (  # noqa: F401 - ctx_repo is a fixture
    DAU,
    _invoke,
    ctx_repo,
)

from datahub_context import deploy_evals as de
from datahub_context import deploy_hooks as dh
from datahub_context import pages
from datahub_context import plugins as pl
from datahub_context.lint import entangled
from datahub_context.pages import Repo

OLD_MARKER = (
    "ctx: published from example-org/analytics as eval:daily_active_users (tier candidate; "
    "shared/evals/daily_active_users.yaml). Change it in git: an edit made here is replaced on the next ctx deploy."
)


def test_import_drops_ctx_s_marker_from_the_description(ctx_repo: Path, monkeypatch):  # noqa: F811
    """The deploy writes its own marker (§5.6): an imported description that kept DataHub's would be published with
    two, and rewritten on every deploy."""
    held = {**DAU, "description": f"{DAU['description']}\n\n{OLD_MARKER}"}
    r = _invoke(monkeypatch, ctx_repo, [held])
    assert r.exit_code == 0, r.output
    doc = yaml.safe_load(
        (ctx_repo / "shared/evals/daily_active_users.yaml").read_text()
    )
    assert doc["provenance"]["description"] == DAU["description"]


def test_a_description_another_import_kept_the_marker_in_is_published_without_it():
    """An eval imported by an earlier build carries DataHub's marker in `provenance.description`."""
    e = de.build(
        {
            "id": "eval:q",
            "question": "Q?",
            "grading": "judge_only",
            "provenance": {"description": f"Counts rows.\n\n{OLD_MARKER}"},
        },
        "shared/evals/q.yaml",
        "",
        None,
    )
    assert e.definition["description"] == "Counts rows."


def test_a_condition_type_ctx_does_not_know_is_a_difference():
    """A condition added in DataHub that ctx cannot hold must not compare equal to the repo's eval."""
    regex = {"type": "REGEX", "regex": {"pattern": "select"}}
    without = {**DAU, "conditions": DAU["conditions"]}
    with_it = {**DAU, "conditions": [regex, *DAU["conditions"]]}
    assert de.canonical(with_it)["conditions"][-1] == regex
    assert de.digest(with_it) != de.digest(without)


def test_a_criteria_entry_with_both_references_keeps_both():
    must = "urn:li:dataset:(urn:li:dataPlatform:bigquery,p.a.events,PROD)"
    must_not = "urn:li:dataset:(urn:li:dataPlatform:bigquery,p.a.events_raw,PROD)"
    e = de.build(
        {
            "id": "eval:q",
            "question": "Q?",
            "grading": "judge_only",
            "criteria": [{"references": must, "must_not_reference": must_not}],
        },
        "shared/evals/q.yaml",
        "",
        None,
    )
    assert e.definition["conditions"][-1]["assetReference"] == {
        "mustReference": [must],
        "mustNotReference": [must_not],
    }
    assert not e.not_mapped


def test_a_dry_run_that_would_stop_does_not_turn_evals_on(ctx_repo: Path, monkeypatch):  # noqa: F811
    """A run that would stop on a clash writes nothing, ctx.yaml included, so it does not say it would."""
    (ctx_repo / "shared/evals").mkdir(parents=True, exist_ok=True)
    # A stray second query file the new eval's own `.2.sql` would overwrite.
    (ctx_repo / "shared/evals/daily_active_users.2.sql").write_text("SELECT 1\n")
    before = (ctx_repo / "ctx.yaml").read_text()
    r = _invoke(monkeypatch, ctx_repo, [DAU], "--dry-run")
    assert r.exit_code == 0, r.output
    assert "would stop" in r.output
    assert "evals on" not in r.output
    assert (ctx_repo / "ctx.yaml").read_text() == before


def test_the_evals_note_names_a_hook_that_failed_to_load():
    broken = pl.Loaded(
        "deploy_hook",
        "hosted-evals",
        dist="cloud-plugin",
        version="0.1",
        error="ImportError: no x",
    )
    note = dh.evals_note({"okf": True}, [broken])
    assert note and "failed to load" in note and "ImportError: no x" in note
    assert dh.evals_note({"okf": True}, []) == de.NO_HOOK


def test_chg001_folds_a_sql_file_into_the_eval_that_names_it():
    """The CHG001 hint reports a `.sql` file with the eval whose `reference_query` names it, as `ctx test` does."""
    changed = [
        "shared/evals/dau.yaml",
        "shared/evals/second_query.sql",
        "tables/events.md",
    ]

    def kind(p: str) -> str:
        return "context" if p.endswith(".md") else "eval"

    owned = entangled(changed, kind, owner=lambda p: "shared/evals/dau.yaml")
    assert [e for e, _ in owned] == ["shared/evals/dau.yaml"]
    alone = entangled(changed, kind, owner=lambda p: None)
    assert [e for e, _ in alone] == [
        "shared/evals/dau.yaml",
        "shared/evals/second_query.sql",
    ]


def test_moving_many_evals_reads_each_eval_a_bounded_number_of_times(
    make_repo, monkeypatch
):
    """`.sql` ownership is read once per folder and side, not once per `.sql` file: moving N evals parses O(N)
    YAML and runs O(N) git commands, not O(N²)."""
    n = 30
    files: dict[str, str] = {"ctx.yaml": "layout: standard\n"}
    for i in range(n):
        files[f"shared/evals/e{i}.yaml"] = (
            f"id: eval:e{i}\ntier: candidate\ngrading: query\nquestion: Q{i}?\n"
            f"reference_query: [e{i}.sql, e{i}.2.sql]\ncovers: [table:db.s.t{i}]\n"
        )
        files[f"shared/evals/e{i}.sql"] = f"SELECT {i} FROM db.s.t{i}\n"
        files[f"shared/evals/e{i}.2.sql"] = f"SELECT {i} + 0 FROM db.s.t{i}\n"
    root = make_repo(files)
    base = git(root, "rev-parse", "HEAD").strip()
    (root / "domains/analytics/evals").mkdir(parents=True)
    git(root, "mv", "shared/evals", "domains/analytics/evals/moved")
    changed = git(root, "diff", "--name-only", "--no-renames", base).split()
    assert len(changed) == 6 * n  # 3n deleted, 3n added

    parses, git_calls = [0], [0]
    real_load, real_git = pages.yaml.safe_load, Repo.git

    def load(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        parses[0] += 1
        return real_load(*a, **k)

    def run_git(self: Repo, *a: str) -> str:
        git_calls[0] += 1
        return real_git(self, *a)

    monkeypatch.setattr(pages.yaml, "safe_load", load)
    monkeypatch.setattr(Repo, "git", run_git)
    repo = Repo(root)
    kind, scope, owner = (
        repo.change_kind(base),
        repo.change_scope(base),
        repo.sql_owners(base),
    )
    sql = [c for c in changed if c.endswith(".sql")]
    assert all(kind(c) == "eval" for c in sql)
    assert all(owner(c) for c in sql)
    for c in changed:
        scope(c)
    # Reading the folder once per `.sql` file would be ≥ 6n² (5400) parses; each eval is read a few times here.
    assert parses[0] <= 20 * n, parses[0]
    assert git_calls[0] <= 8 * n, git_calls[0]
