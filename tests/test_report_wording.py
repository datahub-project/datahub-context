# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The comment says what the run showed: an eval failing on both sides tested nothing, and an eval graded on its
answer is described as answers, not queries."""

from datahub_context.answer import report
from datahub_context.answer.selection import graded_on_answer, local_definition

SQL = "SELECT COUNT(*) FROM db.s.accounts WHERE status = 'active'"
ADDED, REMOVED = report.diff_expressions("+Always filter `status = 'active'`.\n")
OWNED = {"tier": "locked", "owners": ["ana@example.com"]}


def _ev(i: str, **meta) -> dict:
    return {
        "id": f"eval:{i}",
        "question": f"{i}?",
        "reference": SQL,
        "meta": {**OWNED, **meta},
    }


def _tries(main: str, pr: str, sql: str = SQL) -> list[dict]:
    return [
        {"side": s, "round": 1, "result": r, "sql": sql, "read_page": None}
        for s, r in (("main", main), ("pr", pr))
    ]


def _moved(main: str, pr: str) -> list[dict]:
    """One try a side, the failing one writing a different query: the answer moved, not the grader."""
    other = SQL.replace("'active'", "'open'")
    return [
        {**t, "sql": other if t["result"] == "FAIL" else SQL} for t in _tries(main, pr)
    ]


def _heading(text: str) -> str:
    return text.splitlines()[1]


def _verdict(v: dict) -> str:
    """The verdict and what the run shows, as verdicts.json keeps them: the words the testing guide's table uses."""
    helps = v["helps"][0]
    return f"{v['safe'][0]} · {helps[0].lower() + helps[1:]}"


# ---------------------------------------------------------------- fails with and without the change
def test_an_eval_that_tests_the_change_and_fails_on_both_sides_is_not_called_tested_or_safe():
    row = report.classify(_ev("active"), _tries("FAIL", "FAIL"), ADDED, REMOVED)
    assert (row["outcome"], row["relevance"], row["both_fail"]) == (
        "same",
        "tests the change",
        True,
    )
    v = report.verdict([row])
    text = report.comment([row], v, {})
    assert _verdict(v) == "Pass · fails with and without this change"
    assert "Safe to merge" not in text and "**Tested.**" not in text
    assert "The question that tests this change fails on main and with this PR" in text
    # The attention list says so too.
    attention = text.split("attention (none block this PR)</summary>")[1].split(
        "</details>"
    )[0]
    assert "- active?: " in attention and report.BOTH_FAIL in attention
    # Nothing got worse, so the check does not fail: the wording changes, not the exit status.
    assert v["safe"][0] == "Pass" and v["status"] == "neutral"


def test_several_evals_failing_on_both_sides_say_all_of_them():
    rows = [
        report.classify(_ev(i), _tries("FAIL", "FAIL"), ADDED, REMOVED)
        for i in ("a", "b")
    ]
    text = report.comment(rows, report.verdict(rows), {})
    assert "All 2 questions that test this change fail on main and with this PR" in text
    assert "- **Both**: " in text and report.BOTH_FAIL in text


def test_when_some_tests_pass_the_attention_list_counts_those_failing_on_both_sides():
    rows = [
        report.classify(_ev("a"), _tries("PASS", "PASS"), ADDED, REMOVED),
        report.classify(_ev("b"), _tries("FAIL", "FAIL"), ADDED, REMOVED),
        report.classify(_ev("c"), _tries("PASS", "PASS"), ADDED, REMOVED),
    ]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert v["helps"][0] == "No change in results (1 of 3 questions fails on main too)"
    assert "Safe to merge" not in text
    # The other two passed on both sides: already correct on main, they can't show a benefit either.
    assert (
        "**Couldn't show a benefit.** The other 2 questions test this change and were already correct on main, so "
        "this run shows no benefit either." in v["helps"][1]
    )
    assert "can show whether it works" not in text
    assert (
        "- **1 of the 3 questions that test this change fails on main and with this PR**, and the other 2 were "
        "already correct on main, so this run shows no benefit." in text
    )


def test_an_eval_that_did_not_run_does_not_count_as_testing_the_change():
    """A candidate eval that tests the change but gave no result can't show it works, nor make the run tested."""
    failing = report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED)
    idle = report.classify(
        {**_ev("b"), "meta": {"tier": "candidate"}}, [], ADDED, REMOVED
    )
    assert (idle["outcome"], idle["relevance"]) == ("didn't run", "tests the change")
    v = report.verdict([failing, idle])
    text = report.comment([failing, idle], v, {})
    assert v["helps"][0] == "Fails with and without this change"
    assert "Safe to merge" not in text and "**Tested.**" not in text
    assert "can show whether it works" not in text


def test_reading_the_changed_page_does_not_count_as_testing_it():
    failing = report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED)
    read = report.classify(
        {**_ev("b"), "reference": "SELECT 1"},
        [{**t, "sql": "SELECT 1", "read_page": True} for t in _tries("PASS", "PASS")],
        ADDED,
        REMOVED,
    )
    assert read["relevance"] == "read the changed page"
    v = report.verdict([failing, read])
    text = report.comment([failing, read], v, {})
    assert _verdict(v) == "Pass · fails with and without this change"
    assert "Safe to merge" not in text and "**Tested.**" not in text
    assert "of the 2 questions" not in text


def test_failing_on_both_sides_is_by_majority_like_the_outcome():
    def tries(main: int, pr: int) -> list[dict]:
        return [
            {
                "side": s,
                "round": i + 1,
                "result": "PASS" if i < n else "FAIL",
                "sql": SQL,
            }
            for s, n in (("main", main), ("pr", pr))
            for i in range(4)
        ]

    # 1 of 4 is a majority fail, as the main and PR cells call it.
    assert report.classify(_ev("a"), tries(1, 0), ADDED, REMOVED)["both_fail"]
    assert not report.classify(_ev("a"), tries(2, 0), ADDED, REMOVED)["both_fail"]


def test_an_eval_that_does_not_test_the_change_failing_on_both_sides_is_not_flagged():
    row = report.classify(_ev("x"), _tries("FAIL", "FAIL", "SELECT 1"), set(), set())
    assert not row["both_fail"] and report.BOTH_FAIL not in row["flags"]


# ---------------------------------------------------------------- answers, not queries
def _changed(ev: dict) -> dict:
    """Passes on both sides with a different answer each time."""
    tries = [
        {"side": s, "round": 1, "result": "PASS", "sql": "", "shape": sh, "read_page": None}
        for s, sh in [("main", "A"), ("pr", "B")]
    ]  # fmt: skip
    return report.classify(ev, tries, set(), set())


def test_an_answer_eval_is_described_as_answers():
    row = _changed(_ev("owner", grading="answer"))
    assert row["relevance"] == "answer changed"
    text = report.comment([row], report.verdict([row]), {})
    assert "main: Pass · this PR: Pass · Different answer with this PR." in text
    assert "2 different answers passed" in text
    assert "got a different answer that still passes" in text
    assert "against its reference answer in words, not a query" in text
    assert "query" not in text.replace("Queries", "").split("How this check works")[0]


def test_a_judge_only_eval_is_an_answer_eval_too():
    row = _changed(_ev("owner", grading="judge_only"))
    assert "Different answer with this PR" in report.comment(
        [row], report.verdict([row]), {}
    )


def test_a_query_eval_keeps_the_query_wording():
    row = _changed(_ev("count", grading="query"))
    text = report.comment([row], report.verdict([row]), {})
    assert "main: Pass · this PR: Pass · Different query with this PR." in text
    assert "2 different queries passed" in text
    assert "got a different query that still passes" in text
    assert "reference answer" not in text


def test_a_mixed_set_names_both_kinds_of_reference():
    rows = [
        _changed(_ev("count", grading="query")),
        _changed(_ev("owner", grading="answer")),
    ]
    text = report.comment(rows, report.verdict(rows), {})
    assert "#### ➖ Different query, still passes: count?" in text
    assert "#### ➖ Different answer, still passes: owner?" in text
    assert "Different query with this PR" in text
    assert "Different answer with this PR" in text
    assert "2 different queries passed" in text and "2 different answers passed" in text
    assert "got a different query or answer that still passes" in text
    assert (
        "- 1 eval is graded against a reference query, 1 eval against a reference answer in words."
        in text
    )


def test_an_answer_eval_that_expects_the_old_guidance_names_its_reference_answer():
    ev = {**_ev("owner", grading="answer"), "reference": "Use `status = 'active'`."}
    row = report.classify(ev, _tries("PASS", "PASS"), set(), ADDED)
    assert row["relevance"] == "expects the old guidance"
    text = report.comment([row], report.verdict([row]), {})
    assert "that eval needs the same fix to its reference answer" in text
    assert "Its reference answer uses" in text and "reference query" not in text


def test_eval_type_then_grading_decides_not_where_the_reference_sits():
    """An earlier 0.1 query eval keeps its SQL under reference_answer; it is still a query eval."""
    assert not graded_on_answer({"grading": "query", "reference_answer": SQL})
    assert graded_on_answer({"grading": "answer"})
    assert graded_on_answer({"grading": "both", "eval_type": "METADATA"})
    assert not graded_on_answer({"grading": "answer", "eval_type": "SQL"})
    assert not any(
        graded_on_answer({"grading": g}) for g in ("query", "number", "both")
    )
    assert not graded_on_answer({})


def test_eval_type_is_read_in_any_case():
    """`eval_type: metadata` is a metadata eval, and its definition carries the canonical upper-case form."""
    assert graded_on_answer({"grading": "both", "eval_type": "metadata"})
    assert graded_on_answer({"grading": "query", "eval_type": " Metadata "})
    assert not graded_on_answer({"grading": "answer", "eval_type": "sql"})
    assert (
        local_definition({"id": "eval:x", "eval_type": "metadata"}, "x.yaml")[
            "evalType"
        ]
        == "METADATA"
    )
    assert (
        local_definition({"id": "eval:x", "grading": "query"}, "x.yaml")["evalType"]
        == "SQL"
    )


def test_queries_are_graded_not_run_only_when_a_query_eval_ran():
    words = {
        "words": {
            "grades": "The grader compares each answer with the eval's reference.",
            "queries": "Q-only.",
        }
    }
    answer = _changed(_ev("owner", grading="answer"))
    query = _changed(_ev("count", grading="query"))
    assert "Q-only." not in report.comment([answer], report.verdict([answer]), words)
    for rows in ([query], [query, answer]):
        assert "reference. Q-only." in report.comment(rows, report.verdict(rows), words)


def test_a_test_of_the_change_that_did_not_run_is_not_called_missing():
    idle = report.classify(
        {**_ev("b"), "meta": {"tier": "candidate"}},
        [
            {"side": s, "round": 1, "result": None, "error": "harness timed out"}
            for s in ("main", "pr")
        ],
        ADDED,
        REMOVED,
    )
    other = report.classify(_ev("x"), _tries("PASS", "PASS", "SELECT 1"), set(), set())
    assert (idle["outcome"], idle["relevance"]) == ("errored", "tests the change")
    v = report.verdict([idle, other])
    text = report.comment([idle, other], v, {})
    assert v["helps"][0] == "Benefit not measured"
    # The comment's line under the heading says what errored; verdicts.json keeps why the benefit is unknown.
    assert "**1 of 2 questions errored**, so it is left out of this verdict." in text
    assert (
        "1 question tests this change but errored, so this run can't show whether it helps"
        in v["helps"][1]
    )
    assert "The first error: “harness timed out”" in v["helps"][1]
    assert "add an eval in this PR" not in text
    without = report.classify(
        {**_ev("b"), "meta": {"tier": "candidate"}}, [], ADDED, REMOVED
    )
    assert "The run details say why." in report.verdict([without, other])["helps"][1]


# ---------------------------------------------------------------- some evals fail with and without the change
def test_a_query_eval_failing_on_both_sides_beside_an_answer_eval_passing_on_both_is_not_safe_to_merge():
    """The reported case: two evals test the change; the query eval fails on main and with the PR, the answer eval
    passes on both. Nothing got worse, but the change doesn't make the failing one pass."""
    rows = [
        report.classify(
            _ev("count", grading="query"), _tries("FAIL", "FAIL"), ADDED, REMOVED
        ),
        report.classify(
            _ev("owner", grading="answer"), _tries("PASS", "PASS"), ADDED, REMOVED
        ),
    ]
    assert [(r["relevance"], r["both_fail"]) for r in rows] == [
        ("tests the change", True),
        ("tests the change", False),
    ]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert (
        _verdict(v)
        == "Pass · no change in results (1 of 2 questions fails on main too)"
    )
    assert "Safe to merge" not in text and "**Tested.**" not in text
    assert (
        "**Nothing got worse, but “count?” fails on main and with this PR.** This change doesn't make it pass; "
        "look at the eval or the page." == v["safe"][1]
    )
    assert (
        "1 of the 2 questions that test this change fails on main and with this PR; this change doesn't make it "
        "pass, so look at the eval or the page." in text
    )
    assert v["safe"][0] == "Pass" and v["status"] == "neutral"
    # The one failing on both sides stays in the table; the one already correct folds.
    assert "| count? | Fail | Fail | ⚠️ Fails on both sides |" in text
    assert (
        "#### ➖ Same: owner?\n\nmain: Pass · this PR: Pass · Tests this change (already correct on main)."
        in text
    )


def test_two_of_three_failing_on_both_sides_name_both():
    rows = [
        report.classify(_ev(i), _tries(m, m), ADDED, REMOVED)
        for i, m in (("a", "FAIL"), ("b", "PASS"), ("c", "FAIL"))
    ]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert (
        _verdict(v) == "Pass · no change in results (2 of 3 questions fail on main too)"
    )
    assert (
        "**Nothing got worse, but “a?” and “c?” fail on main and with this PR.** This change doesn't make them "
        "pass; look at the evals or the page." == v["safe"][1]
    )
    assert (
        "2 of the 3 questions that test this change fail on main and with this PR"
        in text
    )
    assert "Safe to merge" not in text


def test_one_better_and_one_failing_on_both_sides_helps_but_is_not_safe_to_merge():
    rows = [
        report.classify(_ev("a"), _moved("FAIL", "PASS"), ADDED, REMOVED),
        report.classify(_ev("b"), _tries("FAIL", "FAIL"), ADDED, REMOVED),
    ]
    assert rows[0]["outcome"] == "got better"
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert _verdict(v) == "Pass · helps"
    assert "Safe to merge" not in text
    assert (
        "**Nothing got worse, but “b?” fails on main and with this PR.**"
        in v["safe"][1]
    )
    assert "**Helps.** 1 question got better with this PR." == v["helps"][1]
    assert (
        "| a? | Fail | Pass | ✅ Better |" in text
        and "| b? | Fail | Fail | ⚠️ Fails on both sides |" in text
    )
    assert v["status"] == "neutral"


def test_one_worse_still_fails_beside_one_failing_on_both_sides():
    rows = [
        report.classify(_ev("a"), _moved("PASS", "FAIL"), ADDED, REMOVED),
        report.classify(_ev("b"), _tries("FAIL", "FAIL"), ADDED, REMOVED),
    ]
    assert rows[0]["outcome"] == "got worse" and rows[0]["blocks"]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert v["safe"][0] == "Fail" and v["status"] == "failure"
    assert _verdict(v) == "Fail · 1 of 2 questions fails on main too"
    assert "**Not safe yet.** 1 of 2 questions got worse with this PR." == v["safe"][1]
    assert text.splitlines()[5] == "1 of 2 questions got worse with this PR."
    assert "Safe to merge" not in text


def test_an_eval_that_did_not_run_beside_some_failing_on_both_sides():
    """A blocking eval that didn't run makes the run inconclusive, and the heading still counts the eval failing on
    both sides."""
    rows = [
        report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED),
        report.classify(_ev("b"), _tries("PASS", "PASS"), ADDED, REMOVED),
        report.classify(_ev("idle"), [], ADDED, REMOVED),
    ]
    assert rows[2]["outcome"] == "didn't run" and rows[2]["blocks"]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert v["safe"][0] == "Inconclusive"
    assert _verdict(v) == "Inconclusive · 1 of 2 questions fails on main too"
    assert "Safe to merge" not in text
    # A candidate that didn't run doesn't decide: the both-sides failure is what the summary says.
    rows[2] = report.classify(
        {**_ev("idle"), "meta": {"tier": "candidate"}}, [], ADDED, REMOVED
    )
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert v["safe"][0] == "Pass" and "Safe to merge" not in text
    assert "1 of 2 questions fails on main too" in _verdict(v)


def test_the_reported_case_says_the_other_eval_was_already_correct_on_main():
    rows = [
        report.classify(
            _ev("count", grading="query"), _tries("FAIL", "FAIL"), ADDED, REMOVED
        ),
        report.classify(
            _ev("owner", grading="answer"), _tries("PASS", "PASS"), ADDED, REMOVED
        ),
    ]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert (
        "**Couldn't show a benefit.** The other question tests this change and was already correct on main, so this "
        "run shows no benefit either." == v["helps"][1]
    )
    assert "can show whether it works" not in text


def test_several_better_and_nothing_else_is_safe_without_saying_the_same_result():
    rows = [
        report.classify(_ev(i), _moved("FAIL", "PASS"), ADDED, REMOVED) for i in "abc"
    ]
    assert all(r["outcome"] == "got better" for r in rows)
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert "**Safe to merge.** No question got worse with this PR." == v["safe"][1]
    assert "the same result" not in text
    assert "**Helps.** 3 questions got better with this PR." == v["helps"][1]
    assert (
        text.count("✅ Better") == 3 + 3
    )  # the table's rows and the details' headings
    assert v["status"] == "success"


def test_better_beside_the_same_result_counts_the_same_ones():
    rows = [
        report.classify(_ev("a"), _moved("FAIL", "PASS"), ADDED, REMOVED),
        report.classify(_ev("b"), _tries("PASS", "PASS"), ADDED, REMOVED),
    ]
    text = report.comment(rows, report.verdict(rows), {})
    assert (
        "**Safe to merge.** No question got worse with this PR; 1 got the same result as on main."
        == report.verdict(rows)["safe"][1]
    )
    assert "| _1 more, same as main_ | | | |" in text


def test_all_failing_on_both_sides_beside_a_better_eval_names_them():
    """Every eval testing the change fails on both sides, and one that read the page got better: the heading says
    helps, and the safe line names the failing ones instead of saying that is all the run shows."""
    read_better = report.classify(
        {**_ev("read"), "reference": "SELECT 1"},
        [
            {
                **t,
                "sql": "SELECT 1" if t["result"] == "PASS" else "SELECT 2",
                "read_page": True,
            }
            for t in _tries("FAIL", "PASS")
        ],
        ADDED,
        REMOVED,
    )
    assert (read_better["outcome"], read_better["relevance"]) == (
        "got better",
        "read the changed page",
    )
    rows = [
        report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED),
        read_better,
    ]
    text = report.comment(rows, report.verdict(rows), {})
    assert _verdict(report.verdict(rows)) == "Pass · helps"
    assert (
        "**Nothing got worse, but “a?” fails on main and with this PR.**"
        in report.verdict(rows)["safe"][1]
    )
    assert "that is all this run shows" not in text and "Safe to merge" not in text


def test_all_failing_on_both_sides_beside_an_eval_expecting_the_old_guidance_names_them():
    ev = {**_ev("old"), "reference": "SELECT 1 FROM t WHERE status = 'active'"}
    stale = report.classify(ev, _tries("PASS", "PASS", "SELECT 1"), set(), ADDED)
    assert stale["relevance"] == "expects the old guidance"
    rows = [
        report.classify(
            _ev("a"),
            _tries("FAIL", "FAIL", "SELECT COUNT(*) FROM db.s.accounts WHERE x = 1"),
            ADDED,
            REMOVED,
        ),
        stale,
    ]
    assert rows[0]["both_fail"]
    text = report.comment(rows, report.verdict(rows), {})
    assert _verdict(report.verdict(rows)) == "Pass · eval disagrees with this change"
    assert (
        "**Nothing got worse, but “a?” fails on main and with this PR.**"
        in report.verdict(rows)["safe"][1]
    )
    assert "that is all this run shows" not in text and "Safe to merge" not in text


def test_an_unclear_eval_testing_the_change_beside_one_failing_on_both_sides():
    """The unclear one is the only one that can still show whether the change works; it makes the run inconclusive."""
    unclear = report.classify(
        _ev("u"),
        [{"side": s, "round": i, "result": r, "sql": SQL if r == "PASS" else "SELECT 2"}
         for s in ("main", "pr") for i, r in enumerate(("PASS", "FAIL"), 1)],
        ADDED,
        REMOVED,
    )  # fmt: skip
    assert (
        unclear["outcome"] == "unclear" and unclear["relevance"] == "tests the change"
    )
    rows = [report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED), unclear]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert (
        _verdict(v)
        == "Inconclusive · 1 question unclear: no more passing tries with this PR"
    )
    assert "1 of 2 questions gave mixed results; re-run" in text
    assert (
        "**Partly tested.** Only the other question that tests this change can show whether it works"
        in v["helps"][1]
    )
    assert "Safe to merge" not in text


def test_a_blocking_eval_that_did_not_run_is_not_said_to_give_mixed_results():
    rows = [
        report.classify(_ev("a"), _tries("PASS", "PASS"), ADDED, REMOVED),
        report.classify(_ev("idle"), [], ADDED, REMOVED),
    ]
    text = report.comment(rows, report.verdict(rows), {})
    assert "1 of 2 questions didn't run; re-run" in text
    assert "mixed results" not in text
    draft = report.classify(
        {**_ev("idle"), "meta": {"tier": "candidate"}}, [], ADDED, REMOVED
    )
    text = report.comment([rows[0], draft], report.verdict([rows[0], draft]), {})
    assert (
        "No eval got worse; 1 candidate eval didn't run, and candidate evals don't block."
        in text
    )


def test_many_evals_failing_on_both_sides_name_three_then_count_the_rest():
    rows = [
        report.classify(_ev(i), _tries("FAIL", "FAIL"), ADDED, REMOVED) for i in "abcde"
    ]
    rows.append(report.classify(_ev("ok"), _tries("PASS", "PASS"), ADDED, REMOVED))
    text = report.comment(rows, report.verdict(rows), {})
    assert (
        _verdict(report.verdict(rows))
        == "Pass · no change in results (5 of 6 questions fail on main too)"
    )
    assert (
        "**Nothing got worse, but “a?”, “b?”, “c?” and 2 more fail on main and with this PR.**"
        in report.verdict(rows)["safe"][1]
    )
    assert (
        "5 of the 6 questions that test this change fail on main and with this PR"
        in text
    )
    assert "“d?”" not in text.split("\n")[3]


def test_a_candidate_that_got_worse_is_not_called_already_correct_on_main():
    """It passed on main (ceiling) but failed with the PR: that is a regression, not a question already answered."""
    worse = report.classify(
        {**_ev("w"), "meta": {"tier": "candidate"}},
        _moved("PASS", "FAIL"),
        ADDED,
        REMOVED,
    )
    assert worse["outcome"] == "got worse" and worse["ceiling"] and not worse["blocks"]
    rows = [report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED), worse]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert _verdict(v) == "Pass · 1 question worse with this PR"
    assert "1 candidate eval got worse; candidate evals don't block." in text
    assert (
        "**Partly tested.** Of the others, 1 got worse with this PR; see below."
        == v["helps"][1]
    )
    assert (
        "- **1 of the 2 questions that test this change fails on main and with this PR**, and of the others, 1 got "
        "worse with this PR." in text
    )
    assert "already correct on main" not in text.split("<details>")[0]
    assert "Safe to merge" not in text


def test_the_comment_names_what_it_checked_by_id_and_points_at_the_run_artifact():
    row = report.classify(_ev("a"), _tries("PASS", "PASS"), ADDED, REMOVED)
    run = "https://github.com/example-org/analytics/actions/runs/7"
    text = report.comment(
        [row],
        report.verdict([row]),
        {"tables": ["guide:net-revenue", "table:db.s.orders"], "run_url": run},
    )
    assert (
        "(`guide:net-revenue`, `table:db.s.orders`)"
        in text.split("How this check works")[1]
    )
    assert "`orders`" not in text
    assert f"[Run details]({run}#artifacts) (this run's artifact)" in text


# ---------------------------------------------------------------- the heading names what the table shows
def _rate(name: str, main: tuple[int, int], pr: tuple[int, int], **meta) -> dict:
    """An eval whose sides passed `p` of `n` tries, each failure writing a different query from the passes."""
    other = SQL.replace("'active'", "'open'")
    tries = [
        {
            "side": s,
            "round": i + 1,
            "result": r,
            "sql": SQL if r == "PASS" else other,
            "read_page": None,
        }
        for s, (p, n) in (("main", main), ("pr", pr))
        for i, r in enumerate(["PASS"] * p + ["FAIL"] * (n - p))
    ]
    return report.classify(
        {**_ev(name), "reference": "SELECT 1", "meta": {**OWNED, **meta}},
        tries,
        ADDED,
        REMOVED,
    )


def test_an_unclear_eval_with_fewer_passing_tries_is_named_in_the_heading():
    """The reported case: Mixed (2 of 3) on main, Mixed (1 of 3) with this PR. The heading said "changes answers"."""
    row = _rate("channels", (2, 3), (1, 3), tier="candidate")
    assert row["outcome"] == "unclear" and not row["blocks"]
    v = report.verdict([row])
    text = report.comment([row], v, {})
    assert _verdict(v) == "Pass · 1 question unclear: fewer passing tries with this PR"
    # The comment's heading names it too: it never reads as fine while the table shows an eval doing worse.
    assert _heading(text) == "## ctx test report · ⚠️ Probably safe · 1 question unclear"
    assert (v["safe"][0], v["status"]) == (
        "Pass",
        "neutral",
    )  # the verdict and exit code are unchanged


def test_an_unclear_eval_with_more_passing_tries_keeps_the_heading():
    row = _rate("channels", (1, 3), (3, 3), tier="candidate")
    v = report.verdict([row])
    assert "unclear" not in v["helps"][0] and v["safe"][0] == "Pass"


def test_a_blocking_unclear_eval_is_named_after_inconclusive():
    row = _rate("channels", (3, 4), (2, 4))
    v = report.verdict([row])
    assert _verdict(v) == (
        "Inconclusive · 1 question unclear: fewer passing tries with this PR"
    )


def test_a_candidate_that_got_worse_is_named_in_the_heading_beside_an_unclear_one():
    rows = [
        report.classify(
            {**_ev("w"), "meta": {"tier": "candidate"}},
            _moved("PASS", "FAIL"),
            ADDED,
            REMOVED,
        ),
        _rate("u", (2, 3), (2, 3), tier="candidate"),
    ]
    v = report.verdict(rows)
    assert _verdict(v) == "Pass · 1 question worse with this PR, 1 unclear"
    assert v["safe"][0] == "Pass"


def test_every_eval_failing_on_both_sides_is_never_safe_to_merge_even_when_none_tests_the_change():
    """The reported case: three Fail | Fail rows the agent never used the change for, under "Pass · Safe to merge"."""
    rows = [_rate(i, (0, 1), (0, 1)) for i in "abc"]
    assert {r["relevance"] for r in rows} == {"doesn't test the change"}
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert _verdict(v) == "Pass · fails with and without this change"
    assert "Safe to merge" not in text
    assert (
        "**Nothing got worse,** but all 3 questions fail on main and with this PR"
        in text
    )
    # The body says what the heading says: nothing here is called tested or unmeasured.
    assert (
        "**Can't tell if it helps.** No question passes on either side" in v["helps"][1]
    )
    assert "**Tested.**" not in text and "Benefit not measured" not in text
    assert (v["safe"][0], v["status"]) == ("Pass", "success")


def test_some_failing_on_both_sides_beside_a_changed_result_say_only_that_they_fail_on_main_too():
    rows = [
        report.classify(_ev("a"), _tries("FAIL", "FAIL"), ADDED, REMOVED),
        report.classify(_ev("b"), _tries("PASS", "PASS"), ADDED, REMOVED),
        _rate("c", (1, 3), (3, 3), tier="candidate"),
    ]
    v = report.verdict(rows)
    assert _verdict(v) == "Pass · 1 of 3 questions fails on main too"


# ---------------------------------------------------------------- evals graded from the YAML, published or not


def test_evals_graded_from_the_yaml_say_whether_ctx_deploy_published_them(monkeypatch):
    """A rehearsal: after ctx deploy published the evals, the comment still said only "Graded from the repo's
    YAML", as for evals DataHub doesn't have. Their marker in DataHub says which this repo published."""
    from datahub_context.answer import runner
    from datahub_context.deploy_evals import MARKER
    from datahub_context.plugins import Target

    def described(eval_id: str, repo: str = "example-org/analytics") -> dict:
        mark = MARKER.format(
            repo=repo, id=eval_id, tier="candidate", path="x.yaml", digest="0" * 64
        )
        return {"description": f"Counts accounts.\n\n{mark}"}

    class Tenant:
        def __init__(self, url, token, timeout=90, tries=4):
            assert tries == 1

        def evals(self):
            return [
                described("eval:active"),
                described("eval:mine", "example-org/other"),
                {"description": None},
            ]

    monkeypatch.setattr(runner, "DataHub", Tenant)
    target = Target("https://t.example.com/gms", "t")
    got = runner.published_ids(target, "example-org/analytics")
    assert got == {"eval:active"}
    assert (
        runner.published_ids(Target(), "example-org/analytics") is None
    )  # no token: not asked

    notes = runner.repo_eval_notes(
        ["eval:active", "eval:new"], ["eval:new"], got, "same answerer"
    )
    assert notes == [
        "Graded from the repo's YAML (same answerer), the version ctx deploy published to DataHub: `eval:active`.",
        "Graded from the repo's YAML (same answerer); not in DataHub yet: `eval:new`.",
    ]
    edited = runner.repo_eval_notes(
        ["eval:active"], ["eval:active"], got, "same answerer"
    )
    assert (
        "This PR edits `eval:active`: DataHub keeps the published version until it merges."
        in edited[0]
    )
    # DataHub not asked: as before.
    assert runner.repo_eval_notes(["eval:a"], [], None, "same answerer") == [
        "Graded from the repo's YAML (same answerer): `eval:a`."
    ]
