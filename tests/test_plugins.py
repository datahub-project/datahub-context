# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The plugin contract: loading (and refusing) plugins, choosing a harness and judge, and what `ctx test`,
`ctx check` and `ctx plugins` do with what is installed."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from conftest import git

from datahub_context import plugins as pl
from datahub_context.answer import command as cmd
from datahub_context.answer import runner
from datahub_context.answer.report import skill_note
from datahub_context.builtin.checks import DeployPlanCheck
from datahub_context.builtin.judges import SqlMatchJudge
from datahub_context.builtin.reporters import GitHubReporter, JsonReporter
from datahub_context.cli import main
from datahub_context.lint import Finding
from datahub_context.migrate import write_indexes

REAL = pl._entry_points


class EP:
    """An entry point whose target is given (or an exception to raise on load)."""

    def __init__(self, name: str, obj, dist: str = "example-plugin"):
        self.name, self._obj, self.value = name, obj, f"example_plugin:{name}"
        self.dist = SimpleNamespace(name=dist, version="1.0")

    def load(self):
        if isinstance(self._obj, Exception):
            raise self._obj
        return self._obj


@pytest.fixture
def installed(monkeypatch):
    """Plugins by group, on top of ctx's own judges, checks and reporters; no harness unless added."""
    extra: dict[str, list] = {g: [] for g in pl.GROUPS.values()}

    def eps(group: str):
        own = [] if group == "ctx.eval_harnesses" else REAL(group)
        return own + extra[group]

    monkeypatch.setattr(pl, "_entry_points", eps)
    return extra


# ---------------------------------------------------------------- a harness of our own
ACCOUNTS = (
    "---\nid: table:db.s.accounts\ntype: Table\ntitle: db.s.accounts\ndomain: domain:shared\n"
    "grain: one row per account\n---\n\nFilter `status = '{s}'`.\n"
)
EVAL = (
    "id: eval:active\nquestion: How many active accounts?\ncovers: [table:db.s.accounts]\ntier: locked\n"
    "owners: [human:ana]\ngrading: query\nsnapshot_date: 2026-01-01\n"
    "reference_query: select count(*) from db.s.accounts where status = 'active'\n"
)


class EchoSession(pl.Session):
    """Answers with the filter the accounts page states: the change decides the answer."""

    async def prepare(self, arm: pl.Arm) -> pl.Prepared:
        self.page = next((p for p in arm.pages if p.id == "table:db.s.accounts"), None)
        return await super().prepare(arm)

    async def answer(self, ask: pl.Ask) -> pl.Turn:
        status = (
            "live" if self.page and "'live'" in (self.page.body or "") else "active"
        )
        sql = f"select count(*) from db.s.accounts where status = '{status}'"
        return pl.Turn(
            ask.attempt_id,
            reply=f"```sql\n{sql}\n```",
            cited_urns=[self.page.urn] if self.page else [],
            record={"asked": ask.case.question},
        )


class EchoHarness(pl.EvalHarness):
    name = "echo"
    observes = frozenset({"sql", "documents"})

    async def start(self, run: pl.SessionContext) -> pl.Session:
        assert run.target.token is None  # it never asked for one
        return EchoSession()


def _repo(make_repo, status: str = "live") -> tuple[Path, str, str]:
    repo = make_repo(
        {
            # A repo ctx check passes: ctx test runs its static tests first.
            "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/active.yaml": EVAL,
        }
    )
    write_indexes(repo)
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "indexes")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s=status))
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "change")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def test_a_harness_that_does_not_grade_is_graded_by_a_judge(make_repo, tmp_path):
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    code = asyncio.run(
        runner.run(repo, plugins, runner.Options(base=base, head=head), out)
    )
    assert code == 1
    verdicts = json.loads((out / "verdicts.json").read_text())
    assert [e["outcome"] for e in verdicts["evals"]] == ["got worse"]
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert {r["read_page"] for r in rows} == {True}
    assert {(r["side"], r["result"]) for r in rows} == {
        ("main", "PASS"),
        ("pr", "FAIL"),
    }
    assert json.loads(next((out / "runs").iterdir()).read_text())["asked"]
    summary = (out / "summary.md").read_text()
    assert "through the `echo` harness" in summary
    assert "by the `sql-match` judge" in summary


class UntestedSession(EchoSession):
    """Cannot put the changed page in front of the agent, on either side."""

    async def prepare(self, arm: pl.Arm) -> pl.Prepared:
        got = await super().prepare(arm)
        return pl.Prepared(
            got.urns, untested={p.path: "the target hides it" for p in arm.pages}
        )


class UntestedHarness(EchoHarness):
    async def start(self, run: pl.SessionContext) -> pl.Session:
        return UntestedSession()


def test_pages_a_harness_could_not_stage_are_named_once_in_the_comment(
    make_repo, tmp_path
):
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(
        UntestedHarness(), pl.Target(), SqlMatchJudge(), pl.Target()
    )
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    verdicts = json.loads((out / "verdicts.json").read_text())
    assert verdicts["untested"] == {"the target hides it": ["tables/accounts.md"]}
    summary = (out / "summary.md").read_text()
    line = "1 page(s) couldn't be tested (the target hides it): `tables/accounts.md`."
    assert summary.count(line) == 1


class _ArmsDisagree(EchoSession):
    """Each arm skips the page for its own reason; a duck-typed prepare result without `untested` also works."""

    def __init__(self, why: str | None):
        self.why = why

    async def prepare(self, arm: pl.Arm):
        got = await super().prepare(arm)
        if self.why is None:
            return type("Bare", (), {"urns": got.urns, "revision": got.revision})()
        return pl.Prepared(got.urns, untested={p.path: self.why for p in arm.pages})


def test_untested_reasons_from_both_arms_are_kept_and_a_bare_prepare_is_fine(
    make_repo, tmp_path
):
    repo, base, head = _repo(make_repo)
    reasons = iter(["main reason", "x" * 300])

    class H(EchoHarness):
        async def start(self, run: pl.SessionContext) -> pl.Session:
            return _ArmsDisagree(next(reasons, None))

    plugins = runner.Plugins(H(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    got = json.loads((out / "verdicts.json").read_text())["untested"]
    assert set(got) == {"main reason", "x" * 200}

    # A harness whose prepare returns an object without `untested` on one side is fine.
    reasons = iter([None, "pr reason"])
    out = tmp_path / "out2"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    got = json.loads((out / "verdicts.json").read_text())["untested"]
    assert got == {"pr reason": ["tables/accounts.md"]}


def test_the_comment_shows_each_sides_answer_and_results_keep_it(
    make_repo, tmp_path, monkeypatch
):
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert all(r["answer"].startswith("```sql") for r in rows)
    summary = (out / "summary.md").read_text()
    assert "#### ❌ Worse: How many active accounts?\n\nmain: " in summary
    assert (
        "```sql\nselect count(*) from db.s.accounts where status = 'live'\n```"
        in summary
    )
    # In GitHub Actions too, whatever the repo's visibility: answers are always shown.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CTX_REPO_PRIVATE", "false")
    out = tmp_path / "public"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    assert (
        "#### ❌ Worse: How many active accounts?\n\nmain: "
        in (out / "summary.md").read_text()
    )


def test_the_footnote_says_not_in_datahub_yet_only_for_evals_the_pr_adds_or_edits(
    make_repo, tmp_path
):
    """An eval with no DataHub provenance runs from its YAML, but ctx deploy may already have published it."""
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "unchanged"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert "Graded from the repo's YAML (" in summary and "`eval:active`." in summary
    assert "not in DataHub yet" not in summary
    # The PR edits the eval: that change is not in DataHub yet.
    (repo / "evals/active.yaml").write_text(
        EVAL.replace("tier: locked", "tier: candidate")
    )
    git(
        repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "edit eval"
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    out = tmp_path / "edited"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert "This PR adds or edits `eval:active`, not in DataHub yet." in summary
    # Selection grades an edited eval with main's version on both sides, not the PR's.
    assert (
        "- How many active accounts?: graded with main's version (" in summary
        and "so both sides use the same yardstick; this PR's edit applies after merge."
        in summary
    )
    assert "graded from this PR's YAML" not in summary


def test_an_eval_the_pr_adds_is_graded_from_the_pr_s_yaml(make_repo, tmp_path):
    repo, base, _ = _repo(make_repo)
    (repo / "evals/fresh.yaml").write_text(
        EVAL.replace("eval:active", "eval:fresh").replace(
            "How many active", "How many fresh"
        )
    )
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "add eval")
    head = git(repo, "rev-parse", "HEAD").strip()
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert "- How many fresh accounts?: graded from this PR's YAML (" in summary
    assert "it is not in DataHub yet." in summary
    assert "This PR adds or edits `eval:fresh`, not in DataHub yet." in summary
    assert "How many active accounts?**: graded" not in summary  # unchanged, not listed


def test_without_a_judge_an_ungraded_answer_did_not_run(make_repo, tmp_path):
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(EchoHarness(), pl.Target())
    out = tmp_path / "out"
    code = asyncio.run(
        runner.run(repo, plugins, runner.Options(base=base, head=head), out)
    )
    assert code == 4  # missing evidence, never a pass
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert {r["result"] for r in rows} == {None}
    assert all("no judge" in r["error"] for r in rows)


def test_ctx_test_runs_an_installed_harness_and_judge(make_repo, tmp_path, installed):
    installed["ctx.eval_harnesses"].append(EP("echo", EchoHarness))
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    run = CliRunner().invoke(
        main,
        ["test", "-C", str(repo), "--base", base, "--head", head, "--out", str(out)]
        + ["--judge", "sql-match", "--json", "--report", "json"],
    )
    doc = json.loads(run.stdout)
    assert run.exit_code == 1, run.output
    assert doc["status"] == "fail" and doc["harness"] == "echo"
    assert doc["judge"] == "sql-match"
    assert json.loads((out / "ctx-test.json").read_text())["status"] == "fail"
    assert "evals: the echo harness (example-plugin 1.0)" in run.stderr
    assert (
        "<sub>Static tests passed (0 warnings) · Commit `"
        in (out / "summary.md").read_text()
    )


def test_the_comment_counts_and_lists_the_warnings_of_the_checks_only_ctx_test_runs(
    make_repo, tmp_path, installed
):
    class Plan(pl.Check):
        name = "plan"
        stages = frozenset({"test"})

        def run(self, ctx: pl.CheckContext) -> pl.CheckResult:
            return pl.CheckResult(
                [
                    Finding(
                        "tables/accounts.md",
                        "warning",
                        f"domain:d{i} not linked @ana",
                        rule="EXA002",
                    )
                    for i in range(12)
                ]
            )

    installed["ctx.eval_harnesses"].append(EP("echo", EchoHarness))
    installed["ctx.checks"].append(EP("plan", Plan))
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    run = CliRunner().invoke(
        main,
        ["test", "-C", str(repo), "--base", base, "--head", head, "--out", str(out)]
        + ["--judge", "sql-match", "--json"],
    )
    assert run.exit_code == 1, (
        run.output
    )  # the eval got worse; warnings never fail the run
    assert json.loads(run.stdout)["static"]["warnings"] == 12
    summary = (out / "summary.md").read_text()
    assert "<sub>Static tests passed (12 warnings) · Commit `" in summary
    assert "<summary>Static test warnings (11)</summary>" in summary
    assert "- `EXA002` `tables/accounts.md`: domain:d0 not linked @\u200bana" in summary
    assert "domain:d9 not linked" in summary and "domain:d10 not linked" not in summary
    assert "- and 2 more: `ctx test --static` lists them all" in summary


def test_ctx_test_runs_the_static_tests_first_and_stops_on_an_error(
    make_repo, tmp_path, installed
):
    asked = []

    class Counting(EchoHarness):
        def session(self, *a, **k):
            asked.append(True)
            return super().session(*a, **k)

    installed["ctx.eval_harnesses"].append(EP("echo", Counting))
    repo, base, _ = _repo(make_repo)
    # A page ctx check rejects: no grain.
    (repo / "tables/accounts.md").write_text(
        ACCOUNTS.format(s="active").replace("grain: one row per account\n", "")
    )
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "broken")
    head = git(repo, "rev-parse", "HEAD").strip()
    run = CliRunner().invoke(
        main,
        [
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
        ],
    )
    doc = json.loads(run.stdout)
    assert (
        run.exit_code == 1
        and doc["status"] == "static"
        and doc["static"]["errors"] >= 1
    ), run.output
    assert any(f["rule"] == "SCH001" for f in doc["findings"]) and doc["next"] == [
        "ctx check"
    ]
    assert not asked  # no eval ran
    summary = (Path(doc["results"]) / "summary.md").read_text()
    assert summary.startswith("<!-- ctx-eval-gate -->")
    assert "## ctx test report · ❌ Static tests failed" in summary
    # --static: the static tests only, offline.
    static = CliRunner().invoke(
        main, ["test", "-C", str(repo), "--static", "--head", head, "--base", base]
    )
    assert (
        static.exit_code == 1
        and "static tests: " in static.stdout
        and "no eval" not in static.stdout
    )


def test_ctx_test_static_passes_a_valid_repo_offline(make_repo, tmp_path):
    repo, base, head = _repo(make_repo)
    run = CliRunner().invoke(
        main,
        ["test", "-C", str(repo), "--static", "--base", base, "--head", head, "--json"],
        env={"DATAHUB_GMS_URL": "", "DATAHUB_GMS_TOKEN": "", "HOME": str(tmp_path)},
    )
    doc = json.loads(run.stdout)
    assert (
        run.exit_code == 0 and doc["status"] == "pass" and doc["static"]["errors"] == 0
    ), run.output
    assert [c["name"] for c in doc["checks"]] == ["deploy-plan"]


def test_without_a_harness_ctx_test_says_so_and_runs_the_checks(
    make_repo, tmp_path, installed
):
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    run = CliRunner().invoke(
        main,
        ["test", "-C", str(repo), "--base", base, "--head", head, "--out", str(out)]
        + ["--json"],
        env={"DATAHUB_GMS_URL": "", "DATAHUB_GMS_TOKEN": "", "HOME": str(tmp_path)},
    )
    assert run.exit_code == 0, run.output
    doc = json.loads(run.stdout)
    assert doc["status"] == "skipped" and doc["harness"] is None
    assert doc["answer_check"] == cmd.NOT_INSTALLED
    assert [c["name"] for c in doc["checks"]] == ["deploy-plan"]
    assert (
        "you need a compatible ctx eval harness; DataHub Cloud provides one"
        in run.stderr
    )
    summary = (out / "summary.md").read_text()
    assert "## ctx test report · ⏭️ Skipped" in summary
    assert "The evals did not run: you need a compatible ctx eval harness" in summary
    text = CliRunner().invoke(
        main, ["test", "-C", str(repo), "--base", base, "--head", head]
    )
    assert text.exit_code == 0 and "evals not run" in text.stdout


def test_a_check_error_fails_ctx_test_and_ctx_check(make_repo, tmp_path, installed):
    class Strict(pl.Check):
        name = "strict"

        def run(self, ctx: pl.CheckContext) -> pl.CheckResult:
            return pl.CheckResult(
                [Finding("tables/accounts.md", "error", "no", rule="EXA001")]
            )

    installed["ctx.checks"].append(EP("strict", Strict))
    repo, base, head = _repo(make_repo)
    run = CliRunner().invoke(
        main, ["test", "-C", str(repo), "--base", base, "--head", head, "--json"]
    )
    assert run.exit_code == 1
    assert json.loads(run.stdout)["findings"][0]["rule"] == "EXA001"
    checked = CliRunner().invoke(main, ["check", "-C", str(repo), "--json"])
    assert checked.exit_code == 1
    assert "EXA001" in {f["rule"] for f in json.loads(checked.stdout)["findings"]}


def test_a_broken_plugin_is_reported_and_left_out(installed, tmp_path):
    class OldApi(pl.Judge):
        name = "old"
        api = 0

    class NoGrade:
        api = pl.API

    class NoApi:
        def grade(self):
            return None

    installed["ctx.judges"] += [
        EP("crash", ImportError("no module named example_dep")),
        EP("old", OldApi),
        EP("nograde", NoGrade),
        EP("noapi", NoApi),
        EP("sql-match", SqlMatchJudge, dist="another"),
    ]
    found = {f.name: f for f in pl.discover("judge")}
    assert "no module named example_dep" in found["crash"].error
    assert "plugin API 0" in found["old"].error
    assert "no grade() method" in found["nograde"].error
    assert "declares no plugin API" in found["noapi"].error
    assert "two plugins are named sql-match" in found["sql-match"].error
    run = CliRunner().invoke(
        main, ["plugins", "--json"], env={"HOME": str(tmp_path), "DATAHUB_GMS_URL": ""}
    )
    assert run.exit_code == 1
    judges = {j["name"]: j for j in json.loads(run.stdout)["plugins"]["judge"]}
    assert judges["crash"]["error"] and not judges["crash"]["available"]
    text = CliRunner().invoke(main, ["plugins"], env={"HOME": str(tmp_path)})
    assert "none: " + cmd.NOT_INSTALLED in text.stdout and "failed:" in text.stdout


def test_choosing_a_harness():
    class Needy(pl.EvalHarness):
        name = "needy"
        needs_token = True

        def available(self, target: pl.Target) -> str | None:
            return None if target.token else "needs a token"

    def loaded(name, obj=None, error=None):
        return pl.Loaded("harness", name, obj=obj, error=error)

    echo, needy = loaded("echo", EchoHarness()), loaded("needy", Needy())
    assert cmd.pick_harness([], None, None, None).found is None
    assert cmd.pick_harness([echo], None, None, None).obj.name == "echo"
    assert cmd.pick_harness([echo, needy], None, None, None).code == 2
    assert cmd.pick_harness([echo, needy], "needy", "u", "t").obj.name == "needy"
    got = cmd.pick_harness([echo, needy], "needy", "u", None)
    assert got.code == 3 and "needs a token" in got.error
    assert cmd.pick_harness([echo], "missing", None, None).code == 3
    assert cmd.pick_harness([loaded("bad", error="boom")], "bad", None, None).code == 3
    # A plugin sees the token only if it declares it needs one.
    assert pl.target_for(EchoHarness(), "u", "t").token is None
    assert pl.target_for(Needy(), "u", "t").token == "t"


def test_choosing_a_judge():
    class Grading(pl.EvalHarness):
        name = "grading"
        grades = True

    class Defaulting(pl.EvalHarness):
        name = "defaulting"
        default_judge = "sql-match"

    class Down(pl.Judge):
        name = "down"

        def available(self, target: pl.Target) -> str | None:
            return "the judge endpoint is off"

    sql = pl.Loaded("judge", "sql-match", obj=SqlMatchJudge())
    down = pl.Loaded("judge", "down", obj=Down())
    assert cmd.pick_judge([sql], None, Grading(), None, None).found is None
    assert (
        cmd.pick_judge([sql], None, EchoHarness(), None, None).obj.name == "sql-match"
    )
    assert cmd.pick_judge([sql, down], None, Defaulting(), None, None).found is sql
    assert cmd.pick_judge([sql, down], None, EchoHarness(), None, None).code == 2
    assert cmd.pick_judge([], None, EchoHarness(), None, None).code == 3
    assert cmd.pick_judge([sql], "nope", EchoHarness(), None, None).code == 3
    assert cmd.pick_judge([sql, down], "down", EchoHarness(), None, None).code == 3


def test_a_check_that_raises_is_not_checked(installed, tmp_path):
    class Raises(pl.Check):
        name = "raises"

        def run(self, ctx: pl.CheckContext) -> pl.CheckResult:
            raise ValueError("bad config")

    installed["ctx.checks"] += [EP("raises", Raises), EP("gone", ImportError("x"))]
    warned: list[str] = []
    runs = {c.name: c for c in cmd.run_checks("test", tmp_path, "", warn=warned.append)}
    assert runs["raises"].skipped == "failed: ValueError: bad config"
    assert runs["raises"].as_json()["status"] == "not checked"
    assert runs["gone"].skipped and any("gone" in w for w in warned)


def test_sql_match_judge():
    judge = SqlMatchJudge()
    case = pl.EvalCase("eval:a", "q?", "urn:li:eval:a", "SELECT x FROM db.s.t")

    def grade(turn):
        return asyncio.run(judge.grade(case, turn, pl.Target()))

    assert grade(pl.Turn("1", sql="select x\nfrom t")).result == "PASS"
    assert grade(pl.Turn("1", reply="```sql\nselect y from t\n```")).result == "FAIL"
    assert grade(pl.Turn("1", reply="no idea")).notes == ["the answer has no SQL"]
    empty = pl.EvalCase("eval:b", "q?", "urn:li:eval:b")
    assert asyncio.run(judge.grade(empty, pl.Turn("1"), pl.Target())).result is None


def test_sql_match_judge_compares_the_query_the_answer_leads_with():
    judge = SqlMatchJudge()
    case = pl.EvalCase("eval:a", "q?", "urn:li:eval:a", "SELECT x FROM db.s.t")

    def grade(reply):
        return asyncio.run(
            judge.grade(case, pl.Turn("1", reply=reply), pl.Target())
        ).result

    match, other = (
        "```sql\nselect x from db.s.t\n```",
        "```sql\nselect y, z from db.s.u\n```",
    )
    # The leading query matches; a longer cross-check after it is not compared.
    assert grade(f"{match}\nCross-check:\n{other}") == "PASS"
    # A cross-check that matches does not rescue a leading query that doesn't.
    assert grade(f"{other}\nOr:\n{match}") == "FAIL"
    # A peek before the query is not the query.
    assert grade(f"```sql\nSELECT * FROM db.s.t LIMIT 5\n```\n{match}") == "PASS"
    # A fence tagged with a dialect holds a query.
    assert grade("```snowflake\nselect x from db.s.t\n```") == "PASS"


def test_the_deploy_plan_check_lists_what_deploy_would_leave_unlinked(make_repo):
    repo = make_repo(
        {
            "ctx.yaml": "publish:\n  targets: [datahub]\n",
            ".ctx/datahub.yaml": "version: 1\npublish: {repo: example-org/analytics}\n",
            "guides/g.md": "---\nid: guide:g\ntype: Guide\ntitle: G\ncovers: [table:db.s.t]\n---\n\nSay x.\n",
        }
    )
    got = DeployPlanCheck().run(pl.CheckContext(repo, "", "test"))
    assert [(f.rule, f.path) for f in got.findings] == [("DPL001", "ctx.yaml")]
    assert "table:db.s.t" in got.findings[0].message
    assert "sync.table_dataset_urn" in got.findings[0].message
    linked = make_repo(
        {
            "ctx.yaml": "publish:\n  targets: [datahub]\nsync:\n"
            "  table_dataset_urn: 'urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)'\n",
            ".ctx/datahub.yaml": "version: 1\npublish: {repo: example-org/analytics}\n",
            "guides/g.md": "---\nid: guide:g\ntype: Guide\ntitle: G\ncovers: [table:db.s.t, table:db.s.u]\n---\n\nSay x.\n",
        },
        name="linked",
    )
    assert DeployPlanCheck().run(pl.CheckContext(linked, "", "test")).findings == []
    bare = make_repo({"ctx.yaml": "{}\n"}, name="bare")
    assert (
        "no datahub target"
        in DeployPlanCheck().run(pl.CheckContext(bare, "", "test")).skipped
    )


class Http:
    def __init__(self, comments):
        self.comments, self.calls = comments, []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw.get("json")))
        data = self.comments if method == "GET" else {}
        return SimpleNamespace(
            json=lambda: data, links={}, raise_for_status=lambda: None
        )


def test_the_github_reporter_posts_one_comment_and_updates_it(tmp_path, monkeypatch):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    step = tmp_path / "step.md"
    monkeypatch.setenv("GITHUB_REPOSITORY", "example-org/analytics")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step))
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    rep = pl.TestReport(
        "fail", 1, tmp_path, "<!-- ctx-eval-gate -->\n## Answer check\n", {}
    )
    first = Http([{"id": 1, "body": "unrelated"}])
    assert "PR #7 comment" in GitHubReporter(first).report(rep)
    assert first.calls[-1][0] == "POST" and first.calls[-1][1].endswith(
        "/issues/7/comments"
    )
    again = Http([{"id": 5, "body": rep.summary}])
    assert "updated" in GitHubReporter(again).report(rep)
    assert again.calls[-1][:2] == (
        "PATCH",
        "https://api.github.com/repos/example-org/analytics/issues/comments/5",
    )
    assert step.read_text().count("## Answer check") == 2
    monkeypatch.delenv("GITHUB_TOKEN")
    assert GitHubReporter().available() == "no GITHUB_TOKEN or GH_TOKEN"
    monkeypatch.delenv("GITHUB_REPOSITORY")
    assert "not in GitHub Actions" in GitHubReporter().available()


def test_the_github_reporter_never_posts_more_than_a_comment_holds(
    tmp_path, monkeypatch
):
    from datahub_context.answer import report

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}))
    monkeypatch.setenv("GITHUB_REPOSITORY", "example-org/analytics")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "step.md"))
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    huge = "<!-- ctx-eval-gate -->\n## ctx test\n" + "- 😀 a long line\n" * 20_000
    http = Http([])
    GitHubReporter(http).report(pl.TestReport("fail", 1, tmp_path, huge, {}))
    body = http.calls[-1][2]["body"]
    assert report.size(body) < report.LIMIT and body.startswith(
        "<!-- ctx-eval-gate -->"
    )
    assert "cut to fit GitHub's size limit" in body
    assert report.size((tmp_path / "step.md").read_text()) < report.LIMIT


def test_many_long_check_errors_are_capped_in_the_comment(
    make_repo, tmp_path, installed
):
    class Loud(pl.Check):
        name = "loud"
        stages = frozenset({"test"})

        def run(self, ctx: pl.CheckContext) -> pl.CheckResult:
            return pl.CheckResult(
                [
                    Finding("tables/accounts.md", "error", "x" * 5_000, rule="EXA`3")
                    for _ in range(500)
                ]
            )

    installed["ctx.checks"].append(EP("loud", Loud))  # no harness: the checks decide
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    run = CliRunner().invoke(
        main,
        ["test", "-C", str(repo), "--base", base, "--head", head, "--out", str(out)]
        + ["--json"],
    )
    assert json.loads(run.stdout)["status"] == "checks"
    summary = (out / "summary.md").read_text()
    assert len(summary) < 30_000
    assert summary.count("- ``EXA`3`` `tables/accounts.md`: " + "x" * 299 + "…") == 30
    assert "- and 470 more: `ctx test --static` lists them all" in summary


def test_a_reporter_never_changes_the_outcome(tmp_path, installed):
    class Boom(pl.Reporter):
        name = "boom"

        def report(self, rep: pl.TestReport) -> str:
            raise OSError("disk full")

    installed["ctx.reporters"].append(EP("boom", Boom))
    rep = pl.TestReport("pass", 0, tmp_path, "", {"status": "pass"})
    said: list[str] = []
    done = cmd.report(("boom", "missing", "json"), rep, said.append)
    assert [d["ok"] for d in done] == [False, False, True]
    assert JsonReporter().report(rep).endswith("ctx-test.json")


class NeedyHarness(EchoHarness):
    name = "needy"
    needs_token = True

    def available(self, target: pl.Target) -> str | None:
        return None if target.token else "needs DataHub credentials"

    async def start(self, run: pl.SessionContext) -> pl.Session:
        return EchoSession()


def test_a_harness_that_needs_credentials_without_them_exits_3(
    make_repo, tmp_path, installed
):
    installed["ctx.eval_harnesses"].append(EP("needy", NeedyHarness))
    repo, _, _ = _repo(make_repo)
    env = {"DATAHUB_GMS_URL": "", "DATAHUB_GMS_TOKEN": "", "HOME": str(tmp_path)}
    run = CliRunner().invoke(main, ["test", "-C", str(repo), "--json"], env=env)
    assert run.exit_code == 3
    doc = json.loads(run.stdout)
    assert doc["next"] == ["datahub init"]
    assert "needs DataHub credentials" in doc["error"]


def test_an_answer_check_that_never_ran_is_inconclusive_not_worse(
    make_repo, tmp_path, monkeypatch, installed
):
    installed["ctx.eval_harnesses"].append(EP("needy", NeedyHarness))
    repo, base, head = _repo(make_repo)
    out = tmp_path / "run"

    async def crashed(repo_path, plugins, opts, out_dir, echo=None):
        (out_dir / "gate.log").write_text(
            "Traceback (most recent call last):\n"
            "Error: LLM gateway returned 404: The LLM gateway is not enabled on this deployment\n"
            "mcp.shared.exceptions.MCPError: Connection closed\n"
        )
        raise RuntimeError("Connection closed")

    # The harness stopped before comparing anything: no verdicts.json.
    monkeypatch.setattr(runner, "run", crashed)
    env = {"DATAHUB_GMS_URL": "http://localhost:8080", "DATAHUB_GMS_TOKEN": "t"}
    args = ["test", "-C", str(repo), "--base", base, "--head", head, "--out", str(out)]
    run = CliRunner().invoke(main, [*args, "--judge", "sql-match", "--json"], env=env)
    assert run.exit_code == 4
    doc = json.loads(run.stdout)
    assert doc["status"] == "inconclusive" and not doc["ok"]
    assert doc["harness"] == "needy"
    assert "LLM gateway returned 404" in run.stderr
    assert "RuntimeError: Connection closed" in (out / "gate.log").read_text()


def _guide_blocks() -> list[str]:
    import re

    text = (Path(__file__).parents[1] / "docs" / "plugins.md").read_text()
    return re.findall(r"```python\n(.*?)```", text, re.S)


def test_the_guide_s_example_harness_runs(make_repo, tmp_path):
    ns: dict = {}
    exec(_guide_blocks()[0], ns)  # the guide's own code, as written

    def ask_my_agent(question: str, pages: dict[str, str]) -> str:
        status = "live" if any("'live'" in b for b in pages.values()) else "active"
        return (
            f"```sql\nselect count(*) from db.s.accounts where status = '{status}'\n```"
        )

    ns["ask_my_agent"] = ask_my_agent
    harness = ns["MyHarness"]()
    found = [pl.Loaded("judge", "sql-match", obj=SqlMatchJudge())]
    judge = cmd.pick_judge(found, None, harness, None, None).obj
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    plugins = runner.Plugins(harness, pl.Target(), judge, pl.Target())
    code = asyncio.run(
        runner.run(repo, plugins, runner.Options(base=base, head=head), out)
    )
    assert code == 1  # the change made the eval worse
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert {r["read_page"] for r in rows} == {None}  # it cannot see what was read


def test_the_guide_s_judge_check_and_reporter_work(make_repo, tmp_path, capsys):
    ns: dict = {}
    exec(_guide_blocks()[1], ns)
    case = pl.EvalCase("eval:a", "q?", "urn:li:eval:a", reference="42")
    exact = ns["ExactAnswer"]()
    assert (
        asyncio.run(exact.grade(case, pl.Turn("1", reply="42"), None)).result == "PASS"
    )
    repo = make_repo({"a.md": "---\ntype: Guide\n---\nTODO\n"})
    got = ns["NoTodo"]().run(pl.CheckContext(repo, "", "check"))
    assert [(f.path, f.rule) for f in got.findings] == [("a.md", "EXA001")]
    rep = pl.TestReport("pass", 0, tmp_path, "## Answer check", {})
    assert ns["Stdout"]().report(rep) == "standard output"
    assert "## Answer check" in capsys.readouterr().out


SKILL = (
    "---\nname: weekly-report\ndescription: Build the weekly accounts report. Use when asked for it.\n---\n\n"
    "1. Count active accounts as `table:db.s.accounts` says.\n"
)
SKILL_EVAL = (
    "id: eval:weekly\nquestion: How many active accounts this week?\ncovers: [skill:weekly-report]\n"
    "tier: locked\nowners: [human:ana]\ngrading: query\nsnapshot_date: 2026-01-01\n"
    "reference_query: select count(*) from db.s.accounts where status = 'active'\n"
)


def test_the_comment_says_a_changed_skill_was_not_loaded_by_the_harness(
    make_repo, tmp_path
):
    repo = make_repo(
        {
            "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/active.yaml": EVAL,
            "evals/weekly.yaml": SKILL_EVAL,
            "skills/weekly-report/SKILL.md": SKILL,
        }
    )
    write_indexes(repo)
    commit = ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q"]
    git(repo, "add", "-A")
    git(repo, *commit, "-m", "indexes")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "skills/weekly-report/SKILL.md").write_text(SKILL + "2. Mail it.\n")
    git(repo, *commit, "-am", "skill")
    head = git(repo, "rev-parse", "HEAD").strip()
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert (
        "1 question covers a skill this PR changes (`skill:weekly-report`)" in summary
    )
    assert "nothing about the skill's steps" in summary
    # Only skills changed: the skill line is the lede, and no advice to add an eval that couldn't measure it.
    assert summary.count("a skill this PR changes") == 1
    assert "add an eval in this PR" not in summary
    assert "the changed pages cover and the skills this PR changes" in summary
    verdicts = json.loads((out / "verdicts.json").read_text())
    assert verdicts["skill_evals"] == {
        "skills": ["skill:weekly-report"],
        "evals": ["eval:weekly"],
        "skill_only": True,
    }

    # A page change with no skill in it: no such line.
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s="live"))
    git(repo, *commit, "-am", "page")
    out2 = tmp_path / "out2"
    asyncio.run(
        runner.run(
            repo,
            plugins,
            runner.Options(base=head, head=git(repo, "rev-parse", "HEAD").strip()),
            out2,
        )
    )
    assert "a skill this PR changes" not in (out2 / "summary.md").read_text()
    assert "skill_evals" not in json.loads((out2 / "verdicts.json").read_text())


def test_the_skill_line_names_only_covered_skills_and_counts_only_their_evals(
    make_repo, tmp_path
):
    other = SKILL.replace("weekly-report", "monthly-report").replace(
        "weekly", "monthly"
    )
    repo = make_repo(
        {
            "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/active.yaml": EVAL,
            "evals/weekly.yaml": SKILL_EVAL,
            "skills/weekly-report/SKILL.md": SKILL,
            "skills/monthly-report/SKILL.md": other,
        }
    )
    write_indexes(repo)
    commit = ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q"]
    git(repo, "add", "-A")
    git(repo, *commit, "-m", "indexes")
    base = git(repo, "rev-parse", "HEAD").strip()
    # Both skills and a page change; only weekly-report has an eval, and the page's eval covers no skill.
    (repo / "skills/weekly-report/SKILL.md").write_text(SKILL + "2. Mail it.\n")
    (repo / "skills/monthly-report/SKILL.md").write_text(other + "2. File it.\n")
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s="live"))
    git(repo, *commit, "-am", "skills and page")
    head = git(repo, "rev-parse", "HEAD").strip()
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert (
        "1 question covers a skill this PR changes (`skill:weekly-report`)." in summary
    )
    line = next(x for x in summary.splitlines() if "a skill this PR changes" in x)
    assert "monthly-report" not in line
    assert json.loads((out / "verdicts.json").read_text())["skill_evals"] == {
        "skills": ["skill:weekly-report"],
        "evals": ["eval:weekly"],
        "skill_only": False,
    }


def test_skill_note_wording():
    assert (
        skill_note(None) == ""
        and skill_note({"skills": ["skill:a"], "evals": []}) == ""
    )
    two = skill_note({"skills": ["skill:a", "skill:b"], "evals": ["eval:x", "eval:y"]})
    assert two.startswith(
        "⚠️ 2 questions cover a skill this PR changes (`skill:a`, `skill:b`)."
    )
    assert "their results say nothing" in two


def _skill_repo(make_repo, eval_yaml: str | None = SKILL_EVAL) -> tuple[Path, str, str]:
    files = {
        "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
        "tables/accounts.md": ACCOUNTS.format(s="active"),
        "evals/active.yaml": EVAL,
        "skills/weekly-report/SKILL.md": SKILL,
    }
    if eval_yaml:
        files["evals/weekly.yaml"] = eval_yaml
    repo = make_repo(files)
    write_indexes(repo)
    commit = ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q"]
    git(repo, "add", "-A")
    git(repo, *commit, "-m", "indexes")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "skills/weekly-report/SKILL.md").write_text(SKILL + "2. Mail it.\n")
    git(repo, *commit, "-am", "skill")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def test_a_skill_only_pr_keeps_the_lede_when_its_eval_fails_on_both_sides(
    make_repo, tmp_path
):
    # The reference expects 'gone': both sides answer 'active', so the eval fails with and without the change.
    repo, base, head = _skill_repo(
        make_repo, SKILL_EVAL.replace("status = 'active'", "status = 'gone'")
    )
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert "fails on main and with this PR" in summary
    assert summary.count("a skill this PR changes") == 1


def test_a_skill_only_pr_no_eval_covers_does_not_advise_adding_one(make_repo, tmp_path):
    repo, base, head = _skill_repo(make_repo, eval_yaml=None)
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert "An eval can't measure a skill yet" in summary
    assert "Add one in this PR" not in summary


def _lines(summary: str) -> tuple[int, int]:
    """Where the skill line sits relative to the table: (skill line index, table header index)."""
    ls = summary.splitlines()
    return (
        next(i for i, x in enumerate(ls) if "a skill this PR changes" in x),
        next(i for i, x in enumerate(ls) if x.startswith("| Question |")),
    )


def test_the_skill_line_is_the_lede_on_a_skill_only_pr(make_repo, tmp_path):
    repo, base, head = _skill_repo(make_repo)
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    note, table = _lines((out / "summary.md").read_text())
    assert note < table


def test_the_skill_line_goes_under_the_table_when_the_lede_reports_something_else(
    make_repo, tmp_path
):
    # The eval fails on both sides: that lede stays, and the skill line moves under the table.
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    repo, base, head = _skill_repo(
        make_repo, SKILL_EVAL.replace("status = 'active'", "status = 'gone'")
    )
    out = tmp_path / "out2"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    note, table = _lines((out / "summary.md").read_text())
    assert note > table


def test_a_capped_skill_only_pr_still_does_not_advise_adding_an_eval(
    make_repo, tmp_path
):
    # The skill's eval ranks below the selected locked eval, and the cap leaves it out.
    repo, base, head = _skill_repo(
        make_repo, SKILL_EVAL.replace("tier: locked", "tier: draft")
    )
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"evals": ["eval:active"]}))
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(
        runner.run(
            repo,
            plugins,
            runner.Options(base=base, head=head, max_evals=1, select=sel),
            out,
        )
    )
    summary = (out / "summary.md").read_text()
    assert "add an eval in this PR" not in summary
    assert (
        "This PR changes only skills, and an eval can't measure a skill yet" in summary
    )


def test_a_skill_only_pr_claims_no_changed_page(make_repo, tmp_path):
    # The skill's text changes an expression the eval's reference uses; there is still no changed page.
    files = {
        "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
        "tables/accounts.md": ACCOUNTS.format(s="active"),
        "evals/active.yaml": EVAL,
        "evals/weekly.yaml": SKILL_EVAL,
        "skills/weekly-report/SKILL.md": SKILL + "Filter with `status = 'active'`.\n",
    }
    repo = make_repo(files)
    write_indexes(repo)
    commit = ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q"]
    git(repo, "add", "-A")
    git(repo, *commit, "-m", "indexes")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "skills/weekly-report/SKILL.md").write_text(
        SKILL + "Filter with `status = 'gone'`.\n"
    )
    git(repo, *commit, "-am", "skill")
    head = git(repo, "rev-parse", "HEAD").strip()
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    summary = (out / "summary.md").read_text()
    assert "never shown the changed page" not in summary
    assert "expects the old guidance" not in summary


def test_ctx_test_json_carries_skill_evals(make_repo, tmp_path, installed):
    installed["ctx.eval_harnesses"].append(EP("echo", EchoHarness))
    repo, base, head = _skill_repo(make_repo)
    run = CliRunner().invoke(
        main,
        ["test", "-C", str(repo), "--base", base, "--head", head]
        + ["--out", str(tmp_path / "out"), "--judge", "sql-match", "--json"],
    )
    assert json.loads(run.stdout)["skill_evals"] == {
        "skills": ["skill:weekly-report"],
        "evals": ["eval:weekly"],
        "skill_only": True,
    }, run.output
