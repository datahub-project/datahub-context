# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The PR comment as a one-table report: one heading with the verdict, a line of context, one table worst first
with the same-as-main rows folded, then collapsible details. Each question is in the table once and in the
details at most once."""

import os
import re
from pathlib import Path

from datahub_context.answer import report

GOLDEN = Path(__file__).parent / "fixtures" / "golden"
CANDIDATE = {
    "tier": "candidate",
    "owners": ["ana@example.com"],
    "snapshot_date": "2026-01-01",
}
NEW_SQL = "SELECT SUM(calls) FROM db.s.usage_monthly WHERE segment = 'paid'"
OLD_SQL = "SELECT SUM(calls) FROM db.s.billing JOIN db.s.accounts ON namespace"
ADDED, REMOVED = report.diff_expressions(
    "+Read `segment = 'paid'` from usage_monthly.\n"
)


def _ev(
    slug: str, question: str, reference: str = "SELECT 1 FROM db.s.accounts"
) -> dict:
    return {
        "id": f"eval:{slug}",
        "question": question,
        "reference": reference,
        "meta": {
            **CANDIDATE,
            "guidelines": "Count paying accounts only; the reference query is the yardstick.",
        },
    }


def _try(side: str, result: str, sql: str, rnd: int = 1, **kw) -> dict:
    return {
        "side": side,
        "round": rnd,
        "result": result,
        "sql": sql,
        "answer": f"```sql\n{sql}\n```",
        "read_page": kw.pop("read_page", None),
        **kw,
    }


def _sides(main: list[str], pr: list[str], sql: str, **kw) -> list[dict]:
    return [
        _try(side, res, sql, k + 1, **kw)
        for side, results in (("main", main), ("pr", pr))
        for k, res in enumerate(results)
    ]


def scenario() -> tuple[list[dict], dict, dict]:
    """6 questions, capped at 6 of the 20 evals the change affects: 1 unclear, 1 better, 4 the same as main."""
    same_sql = "SELECT COUNT(DISTINCT account_id) FROM db.s.accounts WHERE is_paying"
    evs = [
        (_ev("snapshot", "What was the active asset count for one account on 2026-01-15, and which table holds it?"),
         _sides(["PASS"], ["PASS"], "SELECT assets FROM db.s.accounts WHERE day = '2026-01-15'", read_page=False)),
        (_ev("api-calls", "How many billable API calls did paying accounts make last month? Give the total "
             "and the top 5 accounts.", NEW_SQL),
         [_try("main", "FAIL", OLD_SQL, k, failed=["Joins on namespace alone, which double counts."])
          for k in (1, 2, 3)]
         + [_try("pr", "PASS", NEW_SQL, k, read_page=True) for k in (1, 2, 3)]),
        (_ev("arr", "What is one account's current annual recurring revenue?"),
         _sides(["PASS"], ["PASS"], "SELECT arr FROM db.s.accounts WHERE account_id = 7", read_page=False)),
        (_ev("per-account", "How many onboarded accounts are there, and how many context queries per onboarded "
             "account did they run last week?"),
         [_try("main", "PASS", same_sql, 1, read_page=False)]
         + [_try("main", "FAIL", "SELECT COUNT(*) FROM db.s.accounts", k, read_page=False,
                 failed=["Counts every account, not onboarded ones."]) for k in (2, 3)]
         + [_try("pr", "FAIL", "SELECT COUNT(*) FROM db.s.accounts", k, read_page=False,
                 failed=["Counts every account, not onboarded ones."]) for k in (1, 2, 3)]),
        (_ev("by-cloud", "Break down the account base by deployment environment (three clouds, on-prem, other)."),
         _sides(["PASS"], ["PASS"], "SELECT cloud, COUNT(*) FROM db.s.accounts GROUP BY 1", read_page=False)),
        (_ev("active", "How many active accounts are there?"),
         _sides(["PASS"], ["PASS"], same_sql, read_page=False)),
    ]  # fmt: skip
    rows = [report.classify(e, tries, ADDED, REMOVED) for e, tries in evs]
    ctx = {
        "tables": [
            "guide:usage-billing",
            "routing:billable-calls",
            "table:db.s.accounts",
            "table:db.s.billing",
            "table:db.s.usage_monthly",
        ],
        "page_kinds": ["guide", "routing"],
        "sha": "e40dc5e0000000000000000000000000000000000",
        "merge_base": "39b70ce0000000000000000000000000000000000",
        "suppressed": 12,
        "seconds": 360,
        "run_url": "https://github.com/example-org/analytics/actions/runs/1",
        "capped": {"ran": 6, "affected": 20, "max": 6},
        "flip_attempts": 2,
    }
    return rows, report.verdict(rows), ctx


def _table(text: str) -> list[str]:
    """The rows of the report's table, the first one in the comment."""
    rows = text.split("| Question | main | this PR | Result |\n|---|---|---|---|\n", 1)[
        1
    ]
    return rows.split("\n\n", 1)[0].splitlines()


def test_the_capped_scenario_renders_as_a_compact_report():
    rows, v, ctx = scenario()
    assert [r["outcome"] for r in rows] == [
        "same",
        "got better",
        "same",
        "unclear",
        "same",
        "same",
    ]
    assert v["safe"][0] == "Pass" and v["status"] == "neutral"
    text = report.comment(rows, v, ctx)
    if os.environ.get("CTX_UPDATE_GOLDEN"):
        (GOLDEN / "capped_report.md").write_text(text)
    assert text == (GOLDEN / "capped_report.md").read_text()
    lines = text.splitlines()
    assert lines[0] == report.MARKER
    assert lines[1] == "## ctx test report · ⚠️ Probably safe · 1 question unclear"
    assert lines[3] == (
        "This PR changes 1 guide and 1 routing page, covering 3 tables. "
        "6 of the 20 evals this PR affects were checked (**capped**). To check all 20, run `ctx test --all-evals` "
        "(`ctx upgrade` adds the `ctx:all-evals` label to this repo's workflow); `test.max_evals` in ctx.yaml sets the cap."
    )
    # No id is listed above the table; they are in how this check works.
    top = text.split("| Question")[0]
    assert "guide:" not in top and "table:" not in top and "[!WARNING]" not in top
    assert "(at most 6)" in text.split("How this check works")[1]
    assert lines[-1].startswith("<sub>Commit `e40dc5e` · 6 questions · ")


def test_rows_go_worse_errored_unclear_better_and_the_same_fold():
    rows, v, ctx = scenario()
    table = _table(report.comment(rows, v, ctx))
    assert [x.split(" | ")[-1].removesuffix(" |") for x in table[:2]] == [
        "⚠️ Unclear",
        "✅ Better",
    ]
    assert table[-1] == "| _4 more, same as main_ | | | |"
    worse = {**rows[0], "outcome": "got worse", "blocks": False}
    errored = {
        **rows[2],
        "outcome": "errored",
        "errors": {"main": 1, "pr": 1, "causes": []},
    }
    order = [
        r["outcome"]
        for r in report.ordered([rows[0], rows[1], rows[3], worse, errored])
    ]
    assert order == ["got worse", "errored", "unclear", "got better", "same"]


def test_each_question_is_in_the_table_once_and_in_the_details_at_most_once():
    rows, v, ctx = scenario()
    text = report.comment(rows, v, ctx)
    for r in rows:
        whole = report.question(r)
        assert text.count(whole) <= 1, r["question"]
    # The ones that moved are in the table, cut; the same ones only in their fold.
    assert sum(x.startswith("#### ") for x in text.splitlines()) == len(rows)
    assert "<summary><b>Details: the 2 questions that moved</b></summary>" in text
    assert "<summary>The 4 questions with the same result as main</summary>" in text


def test_a_long_question_is_cut_in_the_table_and_whole_in_the_details():
    rows, v, ctx = scenario()
    text = report.comment(rows, v, ctx)
    better = next(x for x in _table(text) if "✅ Better" in x)
    cell = better.split(" | ")[0].removeprefix("| ")
    assert cell.endswith("…") and len(cell) <= report.QUESTION_CHARS
    assert (
        "#### ✅ Better: How many billable API calls did paying accounts make last month? Give the total"
        in text
    )


def test_table_cells_escape_pipes_markup_and_mentions():
    rows, v, ctx = scenario()
    rows[1] = {**rows[1], "question": "Is <b>a|b</b> @octocat #12 _right_?"}
    text = report.comment(rows, report.verdict(rows), ctx)
    row = next(x for x in _table(text) if "✅ Better" in x)
    assert row.startswith("| Is &lt;b&gt;a&#124;b&lt;/b&gt; @​octocat #​12 _right_? |")
    assert row.count(" | ") == 3


def test_a_run_where_everything_is_the_same_folds_into_one_line():
    rows, _, ctx = scenario()
    same = [r for r in rows if r["outcome"] == "same"]
    text = report.comment(same, report.verdict(same), {**ctx, "capped": None})
    assert text.splitlines()[1] == "## ctx test report · ✅ Safe to merge"
    assert _table(text) == ["| _4 questions, same as main_ | | | |"]
    assert "All 4 evals this PR affects were checked." in text


def test_the_verdict_word_maps_to_one_phrase():
    rows, _, _ = scenario()
    better = [rows[1]]
    assert report.headline(better, report.verdict(better)) == "✅ Safe to merge"
    worse = [{**rows[0], "outcome": "got worse", "blocks": True}]
    assert report.headline(worse, report.verdict(worse)) == "❌ Got worse"
    unclear = [{**rows[3], "blocks": True}]
    assert report.headline(unclear, report.verdict(unclear)).startswith(
        "⚠️ Inconclusive"
    )


def test_the_static_tests_lead_the_footer_and_warnings_fold_above_it():
    rows, v, ctx = scenario()
    text = report.with_static(
        report.comment(rows, v, ctx),
        "Static tests passed (1 warning)",
        [],
        ["- `a.md`: a warning"],
    )
    lines = text.splitlines()
    foot = next(x for x in lines if x.startswith("<sub>"))
    assert foot.startswith("<sub>Static tests passed (1 warning) · Commit `e40dc5e`")
    assert "<summary>Static test warnings (1)</summary>" in text
    assert text.index("Static test warnings") < text.index(foot)
    plain = report.with_static(
        "<!-- m -->\n## ctx test report · ➖ Not checked\n\nNo page.\n",
        "Static tests passed (0 warnings)",
        [],
        [],
    )
    assert plain.splitlines()[2:4] == ["", "Static tests passed (0 warnings)."]


def test_the_checks_heading_keeps_what_the_evals_found():
    assert report.checks_failed_heading("## ctx test report · ✅ Safe to merge") == (
        "## ctx test report · ❌ Checks failed · the evals found nothing worse"
    )
    assert report.checks_failed_heading(
        "## ctx test report · ⚠️ Probably safe · 1 question unclear"
    ) == (
        "## ctx test report · ❌ Checks failed · evals: ⚠️ Probably safe · 1 question unclear"
    )


def test_details_left_out_for_room_keep_the_question_and_point_to_the_run():
    rows, v, ctx = scenario()
    big = (
        "SELECT "
        + ",\n".join(f"c{i}" for i in range(39))
        + "\nFROM db.s.accounts -- "
        + "x" * 3_000
    )
    for r in rows:
        for t in r["tries"]:
            t["sql"], t["answer"] = big, f"```sql\n{big}\n```"
    rows = rows * 4
    text = report.comment(rows, report.verdict(rows), ctx)
    assert report.size(text) < report.BUDGET + 5_000
    assert "are left out to keep this comment within GitHub's size limit" in text
    assert re.search(r"^#### ", text, re.M)


def test_an_eval_expecting_the_old_guidance_never_reads_safe_to_merge():
    """Status neutral, helps "Eval disagrees with this change": the heading warns, as the old heading did."""
    ev = {
        **_ev("old", "How many paying accounts?"),
        "reference": "SELECT SUM(calls) FROM db.s.billing WHERE x",
    }
    removed = report.diff_expressions("-Read `segment = 'paid'` from usage_monthly.\n")
    ev["reference"] = NEW_SQL
    row = report.classify(ev, _sides(["PASS"], ["PASS"], NEW_SQL), *removed)
    assert row["relevance"] == "expects the old guidance"
    v = report.verdict([row])
    assert (
        v["status"] == "neutral" and v["helps"][0] == "Eval disagrees with this change"
    )
    text = report.comment([row], v, {})
    assert (
        text.splitlines()[1]
        == "## ctx test report · ⚠️ An eval expects the old guidance"
    )
    assert "✅" not in text.splitlines()[1]
    # ✅ only for a success.
    for r in scenario()[0]:
        one = [r]
        w = report.verdict(one)
        assert report.headline(one, w).startswith("✅") == (w["status"] == "success")


def test_errored_evals_are_not_counted_as_checked():
    rows, _, ctx = scenario()
    down = {"main": 1, "pr": 1, "causes": [{"cause": "gateway down", "tries": 2}]}
    err = [
        {**r, "outcome": "errored", "errors": down, "main": (0, 0), "pr": (0, 0)}
        for r in rows
    ]
    ctx = {**ctx, "capped": None}
    assert (
        "4 of the 6 evals this PR affects were checked; 2 errored."
        in report.context_line([*rows[:4], *err[4:]], ctx)
    )
    assert report.context_line(err, ctx).endswith(
        "None of the 6 evals this PR affects could be checked: 6 errored."
    )
    assert report.context_line(err[:1], ctx).endswith(
        "The one eval this PR affects couldn't be checked: it errored."
    )
    capped = report.context_line(
        [*rows[:4], *err[4:]], {**ctx, "capped": {"ran": 6, "affected": 20, "max": 6}}
    )
    assert capped.endswith(
        "4 of the 20 evals this PR affects were checked (**capped**); 2 errored. To check all 20, run "
        "`ctx test --all-evals` (`ctx upgrade` adds the `ctx:all-evals` label to this repo's workflow); "
        "`test.max_evals` in ctx.yaml sets the cap."
    )


def test_a_fail_still_says_what_errored():
    rows, _, _ = scenario()
    worse = {**rows[0], "outcome": "got worse", "blocks": True}
    down = {"main": 1, "pr": 1, "causes": [{"cause": "gateway down", "tries": 2}]}
    err = {**rows[2], "outcome": "errored", "blocks": False, "errors": down, "main": (0, 0), "pr": (0, 0),
           "tries": [{**t, "result": None, "error": "gateway down"} for t in rows[2]["tries"]]}  # fmt: skip
    text = report.comment([worse, err], report.verdict([worse, err]), {})
    lede_line = text.splitlines()[5]
    assert lede_line.startswith("1 of 2 questions got worse with this PR.")
    assert "**1 of 2 questions errored**" in lede_line and "“gateway down”" in lede_line


def test_each_failure_is_explained_once_the_side_that_moved_first():
    rows, v, ctx = scenario()
    block = report.block(rows[3])  # unclear: main 1 of 3, this PR 0 of 3
    bullets = [x for x in block.splitlines() if x.startswith("- Failed try")]
    assert (
        bullets[0] == "- Failed try (this PR): different query from the passing tries."
    )
    assert len(bullets) == len(set(bullets)) == 2
    assert "<summary>Failed query (this PR)</summary>" in block


def test_a_cut_question_drops_its_trailing_punctuation_before_the_ellipsis():
    q = {
        "question": "How many billable API calls did paying accounts make last month? Give the total."
    }
    assert (
        report._short(q)
        == "How many billable API calls did paying accounts make last month…"
    )


def test_the_owner_in_why_an_eval_blocks_mentions_nobody():
    rows, _, _ = scenario()
    row = {
        **rows[0],
        "outcome": "got worse",
        "blocks": True,
        "blocks_why": "locked; owner @org/team from CODEOWNERS",
    }
    block = report.block(row)
    assert "blocks: locked; owner @​org/team from CODEOWNERS" in block


def test_the_static_tests_go_in_the_last_footer():
    rows, v, ctx = scenario()
    text = report.comment(rows, v, ctx)
    quoted = text.replace(
        "#### ✅ Better",
        "<sub>Commit `fake` · quoted in an answer</sub>\n\n#### ✅ Better",
        1,
    )
    out = report.with_static(quoted, "Static tests passed (0 warnings)", [], [])
    assert "<sub>Commit `fake` · quoted in an answer</sub>" in out
    assert (
        out.rstrip("\n")
        .splitlines()[-1]
        .startswith("<sub>Static tests passed (0 warnings) · Commit `e40dc5e`")
    )


def _as(r: dict, outcome: str, relevance: str, main: tuple, pr: tuple, **kw) -> dict:
    return {
        **r,
        "outcome": outcome,
        "relevance": relevance,
        "main": main,
        "pr": pr,
        "both_fail": kw.pop("both_fail", False),
        "ceiling": kw.pop("ceiling", False),
        "blocks": False,
        **kw,
    }


def test_the_line_under_the_heading_counts_what_the_table_shows():
    """A rehearsal: the table had 2 Better, 2 failing on both sides and 2 the same, and the line under the
    heading said all of the questions that test the change fail on both sides."""
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "got better", "answer changed", (0, 3), (3, 3)),
        _as(rows[1], "got better", "answer changed", (0, 3), (3, 3)),
        _as(rows[2], "same", "tests the change", (0, 1), (0, 1), both_fail=True),
        _as(rows[3], "same", "tests the change", (0, 1), (0, 1), both_fail=True),
        _as(rows[4], "same", "answer changed", (0, 1), (0, 1)),
        _as(rows[5], "same", "read the changed page", (1, 1), (1, 1), ceiling=True),
    ]
    line = report.lede(shown, report.verdict(shown))
    # The fifth row fails on both sides too (its query changed): the table marks it, so the line counts it.
    assert line.startswith(
        "2 questions got better with this PR; 3 fail on main and with this PR (2 of them test this change)"
    )
    assert "All 2" not in line


def test_the_line_under_the_heading_counts_every_question_the_table_folds():
    """A rehearsal: “1 question tests this change, …” above a table that said “2 questions, same as main”."""
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "same", "tests the change", (1, 1), (1, 1), ceiling=True),
        _as(rows[1], "same", "answer changed", (1, 1), (1, 1), ceiling=True),
    ]
    text = report.comment(shown, report.verdict(shown), {})
    # The second got a different query that still passes: the table shows it, and folds only the first.
    assert "| ➖ Different query, still passes |" in text
    assert "_1 more, same as main_" in text
    assert (
        "Of the 2 questions, 1 tests this change, and the agent already answered it correctly on main."
        in text
    )
    alone = report.lede(shown[:1], report.verdict(shown[:1]))
    assert (
        alone
        == "1 question tests this change, and the agent already answered it correctly on main."
    )


def test_all_that_test_the_change_failing_both_sides_counts_the_others():
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "same", "tests the change", (0, 1), (0, 1), both_fail=True),
        _as(rows[1], "same", "read the changed page", (1, 1), (1, 1), ceiling=True),
    ]
    line = report.lede(shown, report.verdict(shown))
    assert line.startswith(
        "Of the 2 questions, the one that tests this change fails on main and with this PR"
    )
    only = report.lede(shown[:1], report.verdict(shown[:1]))
    assert only.startswith(
        "The question that tests this change fails on main and with this PR"
    )


def _results(text: str) -> list[str]:
    """The table's Result column, top to bottom; the fold line as its question cell."""
    return [
        cells[3] or cells[0]
        for cells in (
            [c.strip() for c in line.strip().strip("|").split("|")]
            for line in _table(text)
        )
    ]


def _plain(**kw) -> dict:
    return {"unshown_test": False, "flags": [], **kw}


def test_a_rehearsal_with_three_failing_on_both_sides_and_one_better():
    """A rehearsal: 3 of 5 questions failed on main and with the PR, none of them testing the change by its SQL;
    the table showed 1 Better and “4 more, same as main”, so the three were only in a collapsed section."""
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "got better", "answer changed", (0, 3), (3, 3), **_plain()),
        _as(rows[1], "same", "answer changed", (0, 1), (0, 1), **_plain()),
        _as(rows[2], "same", "doesn't test the change", (0, 1), (0, 1), **_plain()),
        _as(
            rows[3],
            "same",
            "read the changed page",
            (1, 1),
            (1, 1),
            ceiling=True,
            **_plain(),
        ),
        _as(rows[4], "same", "read the changed page", (0, 1), (0, 1), **_plain()),
    ]
    v = report.verdict(shown)
    text = report.comment(shown, v, {})
    assert (
        report.headline(shown, v) == "✅ Safe to merge · 3 questions fail on both sides"
    )
    assert (
        "1 question got better with this PR; 3 fail on main and with this PR, so they can't show whether it "
        "works: check that the tables are in DataHub and that each eval's reference is right."
        in text
    )
    assert _results(text) == [
        "✅ Better",
        "⚠️ Fails on both sides, different query",
        "⚠️ Fails on both sides",
        "⚠️ Fails on both sides",
        "_1 more, same as main_",
    ]


def test_a_rehearsal_whose_line_named_a_changed_answer_the_table_folded():
    """A rehearsal: “Of the 3 questions, 1 got a different answer with this PR that doesn't pass” above a table
    that was only “3 questions, same as main”; 2 of the 3 failed on both sides."""
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "same", "answer changed", (0, 1), (0, 1), **_plain()),
        _as(rows[1], "same", "didn't read the page", (1, 1), (1, 1), **_plain()),
        _as(rows[2], "same", "didn't read the page", (0, 1), (0, 1), **_plain()),
    ]
    v = report.verdict(shown)
    text = report.comment(shown, v, {})
    assert (
        report.headline(shown, v) == "✅ Safe to merge · 2 questions fail on both sides"
    )
    assert report.lede(shown, v).startswith(
        "Of the 3 questions, 1 got a different query with this PR that doesn't pass; see below. "
        "2 of the 3 questions fail on main and with this PR, so they can't show whether this change works"
    )
    assert _results(text) == [
        "⚠️ Fails on both sides, different query",
        "⚠️ Fails on both sides",
        "_1 more, same as main_",
    ]
    assert "#### ⚠️ Fails on both sides, different query:" in text


def test_a_rehearsal_whose_different_queries_the_table_folded():
    """A rehearsal: “Of the 3 questions, 1 got a different query that still passes” above “3 questions, same as
    main”, though one more got a different query and failed on both sides."""
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "same", "answer changed", (0, 1), (0, 1), **_plain()),
        _as(rows[1], "same", "answer changed", (1, 1), (1, 1), **_plain()),
        _as(
            rows[2],
            "same",
            "read the changed page",
            (1, 1),
            (1, 1),
            ceiling=True,
            **_plain(),
        ),
    ]
    v = report.verdict(shown)
    text = report.comment(shown, v, {})
    assert (
        report.headline(shown, v) == "✅ Safe to merge · 1 question fails on both sides"
    )
    assert report.lede(shown, v) == (
        "Of the 3 questions, 1 got a different query that still passes. 1 of the 3 questions fails on main and "
        "with this PR, so it can't show whether this change works: check that the tables are in DataHub and "
        "that the eval's reference is right."
    )
    assert _results(text) == [
        "⚠️ Fails on both sides, different query",
        "➖ Different query, still passes",
        "_1 more, same as main_",
    ]


def test_an_unclear_question_beside_a_changed_answer_shows_both():
    """A rehearsal: ⚠️ Unclear, and “1 more, same as main” for a question whose query changed and still passed."""
    rows, _, _ = scenario()
    shown = [
        _as(rows[0], "unclear", "tests the change", (1, 3), (2, 3), **_plain()),
        _as(rows[1], "same", "answer changed", (1, 1), (1, 1), **_plain()),
    ]
    v = report.verdict(shown)
    text = report.comment(shown, v, {})
    assert report.headline(shown, v).startswith("⚠️ Probably safe")
    assert _results(text) == ["⚠️ Unclear", "➖ Different query, still passes"]
    assert "same as main_" not in text


def test_failing_on_both_sides_never_counts_as_same_as_main():
    """Whatever an eval says about the change, one that fails on main and with this PR is a row of its own, and
    the line under the heading counts it."""
    rows, _, _ = scenario()
    for relevance in (
        "didn't read the page",
        "tests the change",
        "answer changed",
        "read the changed page",
        "doesn't test the change",
    ):
        shown = [
            _as(
                rows[0],
                "same",
                relevance,
                (0, 1),
                (0, 1),
                both_fail=relevance == "tests the change",
                **_plain(),
            ),
            _as(
                rows[1],
                "same",
                "read the changed page",
                (1, 1),
                (1, 1),
                ceiling=True,
                **_plain(),
            ),
        ]
        v = report.verdict(shown)
        text = report.comment(shown, v, {})
        results = _results(text)
        assert results[0].startswith("⚠️ Fails on both sides"), relevance
        assert results[1:] == ["_1 more, same as main_"], relevance
        line = report.lede(shown, v)
        assert "fails on main and with this PR" in line, (relevance, line)


def test_a_capped_run_suggests_the_label_only_when_the_workflow_reads_it():
    with_label = report.capped_hint({"all_evals_label": True}, 20)
    assert (
        with_label
        == "To check all 20, add the `ctx:all-evals` label to this PR; `test.max_evals` in ctx.yaml sets the cap."
    )
    old_workflow = report.capped_hint({"cap_from": "flag"}, 20)
    assert (
        "ctx test --all-evals" in old_workflow and "`ctx upgrade` adds" in old_workflow
    )
    assert old_workflow.endswith("the workflow's `--max-evals` sets the cap.")
