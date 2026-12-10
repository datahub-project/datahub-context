# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What the user guides promise, as tests: each one is a claim a reader acts on, so a change that breaks it fails
here before the guide is wrong. The `ctx test --evals-from`, static-test and `--set-secrets` claims sit next to the
tests of the same code (test_plugins.py, test_init.py); this file holds the rest."""

import json
import re
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from conftest import git
from test_plugins import (  # noqa: F401 - installed is a fixture
    ACCOUNTS,
    EP,
    EVAL,
    EchoHarness,
    _repo,
    installed,
)

from datahub_context.answer.selection import Git, affected_evals
from datahub_context.cli import main

# The guide's first example, as written there, with the description the Guide schema requires.
EXAMPLE = """---
id: guide:monthly-active-users
type: Guide
title: Monthly active users (MAU)
description: How to count monthly active users, and which events count as activity.
domain: domain:engagement
owners: [analytics-lead@example.com]
tags: [engagement]
glossary_terms: [Active user]
covers: [table:analytics.core.user_events, table:analytics.core.users]
---

# Monthly active users (MAU)

Count distinct people with at least one qualifying event in a calendar month.

- Count only `view`, `search`, `share` and `purchase` events. A `login` alone is not activity.
- Join `analytics.core.users` on `user_id` and keep `is_internal = false`.
"""


def ctx(*args: str, env: dict | None = None):
    return CliRunner().invoke(main, list(args), env=env)


@pytest.fixture
def fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo as `ctx init` makes it, with the engagement domain."""
    for k in (
        "GIT_AUTHOR",
        "GIT_COMMITTER",
    ):  # ctx init commits; CI runners have no git identity
        monkeypatch.setenv(f"{k}_NAME", "t")
        monkeypatch.setenv(f"{k}_EMAIL", "t@example.com")
    repo = tmp_path / "ctx-repo"
    r = ctx(
        "init", str(repo), "--domain", "engagement", "--table-platform", "snowflake"
    )
    assert r.exit_code == 0, r.output
    return repo


def _write_page(repo: Path, text: str) -> Path:
    page = next(repo.rglob("monthly-active-users.md"), None)
    if page is None:
        r = ctx(
            "new",
            "guide",
            "monthly-active-users",
            "--domain",
            "engagement",
            "-C",
            str(repo),
        )
        assert r.exit_code == 0, r.output
        page = next(repo.rglob("monthly-active-users.md"))
    page.write_text(text)
    return page


def _rules(repo: Path) -> set[str]:
    ctx(
        "check", "-C", str(repo), "--fix"
    )  # the safe fixes the guide runs first (indexes)
    doc = json.loads(ctx("check", "-C", str(repo), "--json").stdout)
    return {f["rule"] for f in doc["findings"] if f["level"] == "error"}


def test_the_first_example_passes_ctx_check_in_a_new_repo(fresh: Path) -> None:
    _write_page(fresh, EXAMPLE)
    assert _rules(fresh) == set()
    # Without the description, the Guide schema rejects it.
    _write_page(
        fresh,
        EXAMPLE.replace("description: How to count", "x-was-description: How to count"),
    )
    assert "SCH001" in _rules(fresh)


@pytest.mark.parametrize(
    ("at", "ok"),
    [
        ("2026-11-13T12:00:00Z", True),
        ("2026-11-13T12:00:00+05:30", True),
        ("2026-11-13", False),
    ],
)
def test_verified_at_is_a_datetime_with_an_offset(
    fresh: Path, at: str, ok: bool
) -> None:
    stamp = f"verified: {{by: human:analytics-lead@example.com, at: {at}}}\n"
    _write_page(
        fresh, EXAMPLE.replace("tags: [engagement]\n", f"tags: [engagement]\n{stamp}")
    )
    assert ("OKF007" not in _rules(fresh)) is ok


def test_import_datahub_reads_what_reconcile_listed_only_when_asked(
    fresh: Path,
) -> None:
    r = ctx(
        "import",
        "datahub",
        "-C",
        str(fresh),
        env={"DATAHUB_GMS_URL": "http://x", "DATAHUB_GMS_TOKEN": "t"},
    )
    assert r.exit_code == 2 and "give --urn or --from-map" in r.output


def test_an_imported_eval_grades_from_datahub_unless_evals_from_repo(make_repo) -> None:
    urn = "urn:li:eval:imported-1"
    repo, base, head = _repo(make_repo)
    imported = EVAL + f"provenance:\n  datahub: {urn}\n"
    (repo / "evals/active.yaml").write_text(imported)
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "imported")
    base = head = git(repo, "rev-parse", "HEAD").strip()
    tables = {"table:db.s.accounts"}

    by_default, _ = affected_evals(Git(repo), base, head, tables)
    assert (
        by_default[0]["urn"] == urn and by_default[0]["local"] is None
    )  # DataHub's definition grades it
    from_repo, _ = affected_evals(Git(repo), base, head, tables, evals_from="repo")
    assert (
        from_repo[0]["urn"] != urn
        and from_repo[0]["local"]["question"] == "How many active accounts?"
    )


def test_ctx_test_s_own_checks_fail_it_after_the_evals_run(
    make_repo,
    tmp_path,
    installed,  # noqa: F811 - the fixture, imported from test_plugins
) -> None:
    """The static tests stop ctx test before any eval (test_plugins.py); an error from a check only ctx test runs
    (DPL001 here, made an error) does not: the evals run, then ctx test fails. `ctx check` does not run those
    checks; `ctx test --static` does."""
    asked: list[bool] = []

    class Counting(EchoHarness):
        async def start(self, run):  # noqa: ANN001, ANN201 - the plugin API's
            asked.append(True)
            return await super().start(run)

    installed["ctx.eval_harnesses"].append(EP("echo", Counting))
    repo, base, _ = _repo(make_repo)
    # A change that leaves every answer as it was on main: only the check can fail ctx test.
    (repo / "tables/accounts.md").write_text(
        ACCOUNTS.format(s="active") + "\nOne row per account, ever.\n"
    )
    yaml = (repo / "ctx.yaml").read_text()
    (repo / "ctx.yaml").write_text(
        yaml
        + "publish:\n  targets:\n  - datahub: {okf: true}\nrules:\n  extends: recommended-2026.11\n  ignore: [LAY]\n  severity: {DPL001: error}\n"
    )
    (repo / ".ctx").mkdir(exist_ok=True)
    (repo / ".ctx/datahub.yaml").write_text(
        "version: 1\npublish:\n  repo: example-org/analytics\npages: {}\n"
    )
    git(repo, "add", "-A")
    git(
        repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qm",
        "DPL001 is an error",
    )
    head = git(repo, "rev-parse", "HEAD").strip()

    assert ctx("check", "-C", str(repo)).exit_code == 0  # ctx check does not run it
    static = ctx(
        "test", "-C", str(repo), "--static", "--base", base, "--head", head, "--json"
    )
    assert static.exit_code == 1 and "DPL001" in static.stdout, static.output
    run = ctx(
        "test",
        "-C",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--judge",
        "sql-match",
        "--json",
        "--out",
        str(tmp_path / "out"),
    )
    doc = json.loads(run.stdout)
    assert run.exit_code == 1 and doc["static"]["errors"] == 0, (
        run.output
    )  # not stopped by the static tests
    assert asked and [e["outcome"] for e in doc["evals"]] == [
        "same"
    ]  # the evals ran, and nothing got worse
    assert {f["rule"] for f in doc["findings"] if f["level"] == "error"} == {
        "DPL001"
    }  # the check failed it
    # The result says a check failed it, not "pass": the JSON, the PR comment and the CI annotation agree.
    assert doc["status"] == "checks" and not doc["ok"]
    assert doc["next"][0] == "ctx test --static"
    summary = (tmp_path / "out" / "summary.md").read_text()
    assert "## ctx test report · ❌ Checks failed · " in summary
    assert "**Checks: 2 error(s)**" in summary
    assert "- `DPL001` `ctx.yaml`: " in summary and "Safe to merge" not in summary


def test_the_existing_repo_ci_settings_are_the_ones_init_would_set() -> None:
    """The guide lists, for a repository ctx init did not create, the checks to require and the variables to set."""
    from datahub_context import integrations as gh

    assert (gh.CHECK_CHECK, gh.TEST_CHECK) == ("ctx-check", "ctx-test")
    assert gh.CLOUD_HARNESS == "curator" and gh.PLUGIN_FLOOR == ">=0.1.0.dev0"
    assert (
        gh.tenant_index_url("https://x.example.com/gms")
        == "https://x.example.com/integrations/curator/simple/"
    )
    r = ctx("init", ".", "--embedded", "--set-secrets", "--dry-run")
    assert r.exit_code == 2 and "need --github" in r.output


# ---------------------------------------------------------------- metrics: the guide's Ossie examples
# The guide's semantic model and inline metric, as written there.
OSSIE_MODEL = """version: "0.2.0.dev0"
name: engagement
datasets:
  - name: user_events
    source: analytics.core.user_events
metrics:
  - name: mau
    description: Distinct people with at least one qualifying event in a calendar month.
    expression:
      sql: COUNT(DISTINCT user_events.user_id)
    ai_context:
      synonyms: [MAU, monthly active users]
    custom_extensions:
      - vendor_name: DATAHUB
        data: |
          display_name: Monthly active users (MAU)
          owners: [analytics-lead@example.com]
"""
INLINE_METRIC = """defines: [metric:engagement.mau]
metric:
  name: mau
  expression:
    sql: COUNT(DISTINCT user_id)
"""


def _metrics(repo: Path) -> list[dict]:
    from datahub_context import deploy as dp
    from datahub_context.pages import Repo

    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "metric")
    at = Repo(repo, ref="HEAD")
    return dp.plan(at, "example-org/analytics", at.config(), {})["metrics"]


def test_the_guide_s_semantic_model_is_a_datahub_metric(fresh: Path) -> None:
    """The guide's model passes ctx check, and its metric publishes with the DATAHUB extension's name and owner,
    its description and synonyms, and lineage to the dataset's table."""
    # The layout topic: a repo turns Ossie on before its first metric.
    assert ctx("standards", "add", "ossie", "-C", str(fresh)).exit_code == 0
    r = ctx("new", "metric", "mau", "--domain", "engagement", "-C", str(fresh))
    assert r.exit_code == 0, r.output
    model = fresh / "domains/engagement/semantic/engagement.yaml"
    assert model.exists()  # where the guide says ctx new metric writes it
    model.write_text(OSSIE_MODEL)
    assert not [
        f
        for f in json.loads(ctx("check", "-C", str(fresh), "--json").stdout)["findings"]
        if f["path"].endswith("semantic/engagement.yaml")
    ]
    (m,) = _metrics(fresh)
    assert (m["id"], m["name"]) == ("mau", "Monthly active users (MAU)")
    assert m["description"].startswith("Distinct people")
    assert m["expressions"] == [["ANSI_SQL", "COUNT(DISTINCT user_events.user_id)"]]
    assert m["ai_context"] == {"synonyms": ["MAU", "monthly active users"]}
    assert m["owners"] == ["urn:li:corpuser:analytics-lead@example.com"]
    assert m["upstream_datasets"] == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,analytics.core.user_events,PROD)"
    ]
    assert (
        m["links"][0][1]
        == "Defined in git: domains/engagement/semantic/engagement.yaml"
    )


def test_the_guide_s_inline_metric_takes_the_page_s_owners_and_tables(
    fresh: Path,
) -> None:
    # The layout topic: a repo turns Ossie on before its first metric.
    assert ctx("standards", "add", "ossie", "-C", str(fresh)).exit_code == 0
    r = ctx(
        "new", "metric", "mau", "--domain", "engagement", "--inline",
        "--covers", "table:analytics.core.user_events", "-C", str(fresh),
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    page = next(fresh.rglob("guides/mau.md"))
    text = (
        page.read_text()
        .replace("TODO(expression)", "COUNT(DISTINCT user_id)")
        .replace("type: Guide\n", "type: Guide\nowners: [analytics-lead@example.com]\n")
        .replace("<!-- What the metric measures", "Distinct people. <!--")
    )
    page.write_text(text)
    fm, want = yaml.safe_load(text.split("---\n")[1]), yaml.safe_load(INLINE_METRIC)
    assert {k: fm[k] for k in want} == want
    assert not [
        f
        for f in json.loads(ctx("check", "-C", str(fresh), "--json").stdout)["findings"]
        if f["level"] == "error" or "expression" in f["message"]
    ]
    (m,) = _metrics(fresh)
    assert m["semantic_model"].endswith(",engagement,engagement_pages)")
    assert m["owners"] == ["urn:li:corpuser:analytics-lead@example.com"]
    assert m["upstream_datasets"] == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,analytics.core.user_events,PROD)"
    ]
    assert m["description"].startswith("# Mau\n\nDistinct people.")


# ---------------------------------------------------------------- evals: what ctx new eval writes, and the verdict
def test_new_eval_writes_reference_query_and_says_what_candidate_means(
    fresh: Path,
) -> None:
    """The testing guide: a query eval's reference is `reference_query`; `ctx new eval` starts it as a candidate
    with a placeholder owner, and its comments say how to make it block."""
    args = [
        "new",
        "eval",
        "mau",
        "--domain",
        "engagement",
        "--covers",
        "table:analytics.core.user_events",
    ]
    r = ctx(
        *args,
        "--question",
        "How many monthly active users last month?",
        "-C",
        str(fresh),
    )
    assert r.exit_code == 0, r.output
    text = next(fresh.rglob("evals/mau.yaml")).read_text()
    doc = yaml.safe_load(text)
    assert (
        doc["grading"] == "query"
        and "reference_query" in doc
        and "reference_answer" not in doc
    )
    assert doc["tier"] == "candidate" and doc["owners"] == ["TODO(owner)"]
    assert "never blocks a merge" in text and "set tier: locked" in text
    found = json.loads(ctx("check", "-C", str(fresh), "--json").stdout)["findings"]
    assert any(
        f["rule"] == "NEW001" and "reference_query" in f["message"] for f in found
    )


def test_new_eval_with_grading_answer_writes_reference_answer(fresh: Path) -> None:
    """The testing guide's metadata example: `--grading answer` writes `reference_answer`, unwritten until filled."""
    r = ctx(
        "new", "eval", "events-owner", "--domain", "engagement", "--grading", "answer",
        "--covers", "table:analytics.core.user_events",
        "--question", "Who owns the user events table?", "-C", str(fresh),
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    path = next(fresh.rglob("evals/events-owner.yaml"))
    doc = yaml.safe_load(path.read_text())
    assert (
        doc["grading"] == "answer"
        and "reference_answer" in doc
        and "reference_query" not in doc
    )
    found = json.loads(ctx("check", "-C", str(fresh), "--json").stdout)["findings"]
    assert any(
        f["rule"] == "NEW001" and f["path"].endswith("events-owner.yaml") for f in found
    )
    path.write_text(path.read_text().replace("TODO(answer)", "The analytics team."))
    found = json.loads(ctx("check", "-C", str(fresh), "--json").stdout)["findings"]
    assert not [f for f in found if f["path"].endswith("events-owner.yaml")]


def test_new_eval_accepts_grading_in_any_case_and_writes_it_in_lower_case(
    fresh: Path,
) -> None:
    r = ctx(
        "new", "eval", "events-owner", "--domain", "engagement", "--grading", "Answer",
        "--question", "Who owns the user events table?", "-C", str(fresh),
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    doc = yaml.safe_load(next(fresh.rglob("evals/events-owner.yaml")).read_text())
    assert doc["grading"] == "answer" and "reference_answer" in doc


# The testing guide's two eval examples, as written there.
QUERY_EVAL = """id: eval:mau-last-month
question: How many monthly active users did we have last month?
covers:
  - guide:monthly-active-users
owners:
  - analytics-lead@example.com
tier: locked
grading: query
reference_query: >-
  SELECT COUNT(DISTINCT e.user_id) FROM analytics.core.user_events e
  JOIN analytics.core.users u ON u.user_id = e.user_id
  WHERE u.is_internal = false AND ...
"""
METADATA_EVAL = """id: eval:user-events-owner
question: Who owns the user events table?
covers:
  - table:analytics.core.user_events
owners:
  - analytics-lead@example.com
tier: locked
grading: answer
reference_answer: The analytics team (analytics-team@example.com).
snapshot_date: 2026-11-01
"""


def test_the_guide_s_two_eval_examples_pass_ctx_check(fresh: Path) -> None:
    page = _write_page(fresh, EXAMPLE)
    evals = page.parent.parent / "evals"
    evals.mkdir(exist_ok=True)
    (evals / "mau-last-month.yaml").write_text(QUERY_EVAL)
    (evals / "user-events-owner.yaml").write_text(METADATA_EVAL)
    assert _rules(fresh) == set()
    # Without its snapshot_date, the locked metadata eval is an error: its answer can drift with the data.
    (evals / "user-events-owner.yaml").write_text(
        METADATA_EVAL.replace("snapshot_date: 2026-11-01\n", "")
    )
    assert "EVL002" in _rules(fresh)


def test_an_older_query_eval_with_reference_answer_still_grades(make_repo) -> None:
    """Earlier 0.1 builds of `ctx new eval` wrote the SQL as reference_answer: it is still the reference."""
    repo, base, head = _repo(make_repo)
    old = EVAL.replace("reference_query:", "reference_answer:")
    (repo / "evals/active.yaml").write_text(old)
    git(
        repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qam",
        "older eval",
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    evals, _ = affected_evals(Git(repo), head, head, {"table:db.s.accounts"})
    assert "status = 'active'" in evals[0]["reference"]


def test_a_new_eval_in_the_same_pr_as_the_page_runs_from_its_yaml(make_repo) -> None:
    """Both guides: a new eval goes in the same pull request as the page change, and ctx test runs it."""
    repo, base, _ = _repo(make_repo)
    (repo / "evals/inactive.yaml").write_text(
        EVAL.replace("eval:active", "eval:inactive").replace(
            "How many active", "How many inactive"
        )
    )
    git(repo, "add", "-A")
    git(
        repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qm",
        "page and new eval",
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    evals, cannot_run = affected_evals(Git(repo), base, head, {"table:db.s.accounts"})
    new = next(e for e in evals if e["id"] == "eval:inactive")
    assert new["local"] is not None and new["changed_in_pr"] and cannot_run == []


def _row(
    outcome: str, relevance: str = "doesn't test the change", blocks: bool = True
) -> dict:
    return {
        "id": "eval:x", "question": "q?", "outcome": outcome, "relevance": relevance, "followed": None,
        "ceiling": False, "unshown_test": False, "main": (1, 1), "pr": (1, 1), "notes": [], "flags": [],
        "blocks": blocks, "changed_in_pr": False, "ref_old": [], "pr_new": [], "tries": [],
    }  # fmt: skip


# The phrases the comment's heading uses for each verdict; the testing guide lists each one.
GUIDE_PHRASES = {
    "Pass": [
        "✅ Safe to merge",
        "⚠️ Probably safe",
        "⚠️ Nothing got worse",
        "⚠️ An eval expects the old guidance",
    ],
    "Fail": ["❌ Got worse"],
    "Inconclusive": ["⚠️ Inconclusive"],
}


def _guide() -> str:
    import datahub_context

    return (Path(datahub_context.__file__).parent / "guide" / "plugins.md").read_text()


@pytest.mark.parametrize(
    ("outcome", "blocks", "label"),
    [
        ("same", True, "Pass"),
        ("got worse", True, "Fail"),
        ("got worse", False, "Pass"),
        ("unclear", True, "Inconclusive"),
        ("unclear", False, "Pass"),
    ],
)
def test_the_comment_heading_starts_with_a_verdict_from_the_guide(
    outcome: str, blocks: bool, label: str
) -> None:
    """The testing guide names the verdict each heading's phrase stands for, and verdicts.json keeps the verdict word
    and whether the change helps."""
    from datahub_context.answer import report

    rows = [_row(outcome, blocks=blocks)]
    v = report.verdict(rows)
    assert v["safe"][0] == label
    heading = report.comment(rows, v, {}).splitlines()[1]
    phrase = heading.removeprefix("## ctx test report · ")
    assert (
        phrase.split(" · ")[0]
        in {
            "Pass": {
                "✅ Safe to merge",
                "⚠️ Probably safe",
                "⚠️ Nothing got worse",
                "⚠️ Nothing that ran got worse",
                "⚠️ An eval expects the old guidance",
            },
            "Fail": {"❌ Got worse"},
            "Inconclusive": {"⚠️ Inconclusive"},
        }[label]
    )
    helps = v["helps"][0][0].lower() + v["helps"][0][1:]
    assert helps in {
        "helps", "tested", "fails with and without this change", "already correct on main", "changes answers", "read the change",
        "eval disagrees with this change", "benefit not measured",
    } or re.fullmatch(
        r"\d+ questions? (worse with this PR(, \d+ unclear)?|unclear: (fewer|no more) passing tries with this PR)", helps
    )  # fmt: skip
    for word, phrases in GUIDE_PHRASES.items():
        assert all(p in _guide() for p in phrases), word


def test_benefit_not_measured_never_says_no_question_tests_it_while_one_ran() -> None:
    from datahub_context.answer import report

    rows = [_row("same")]
    text = report.comment(rows, report.verdict(rows), {})
    assert (
        "The one eval this PR affects was checked." in text
        and "No eval question tests this change" not in text
    )
    assert "The question that ran didn't use what this PR changes" in text


def test_new001_names_the_key_an_older_query_eval_keeps_its_sql_in() -> None:
    from datahub_context.lint import _unwritten
    from datahub_context.pages import Page

    fm = {
        "id": "eval:e",
        "grading": "query",
        "tier": "candidate",
        "reference_answer": "-- todo\n",
    }
    found = _unwritten(
        Page(path="shared/evals/e.yaml", kind="eval", fm=fm, body="", text="")
    )
    assert found is not None and found.message.startswith("reference_answer ")
    found = _unwritten(
        Page(
            path="shared/evals/e.yaml",
            kind="eval",
            fm={**fm, "reference_query": "--"},
            body="",
            text="",
        )
    )
    assert found is not None and found.message.startswith("reference_query ")


def test_new_eval_with_an_owner_does_not_ask_to_replace_todo_owner() -> None:
    from datahub_context import new as nw

    _, text = nw.build("eval", "e", None, [], question="q?", owner="ana@example.com")
    assert "TODO(owner)" not in text and "set tier: locked" in text
    _, text = nw.build("eval", "e", None, [], question="q?")
    assert "leave TODO(owner) as it is" in text and "replace TODO(owner)" not in text
