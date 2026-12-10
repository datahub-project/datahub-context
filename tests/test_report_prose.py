# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A prose change has no SQL to match, so an eval whose agent read the changed page still tests it."""

from datahub_context.answer import report

SQL = "SELECT COUNT(*) FROM db.s.accounts WHERE status = 'active'"
OTHER = "SELECT COUNT(*) FROM db.s.accounts"
EV = {
    "id": "eval:active-accounts",
    "question": "How many active accounts?",
    "meta": {"tier": "locked"},
}


def _tries(main: str, pr: str, read: bool) -> list[dict]:
    return [
        {"side": "main", "round": 1, "result": main, "sql": SQL, "read_page": True},
        {
            "side": "pr",
            "round": 1,
            "result": pr,
            "sql": SQL if pr == "PASS" else OTHER,
            "read_page": read,
        },
    ]


def test_a_prose_regression_the_agent_read_is_not_called_unrelated():
    row = report.classify(EV, _tries("PASS", "FAIL", read=True), set(), set())
    assert row["outcome"] == "got worse" and row["relevance"] == "read the changed page"
    text = report.comment([row], report.verdict([row]), {})
    assert "doesn't test this change" not in text and "Benefit not measured" not in text
    assert "Read the changed page" in text


def test_a_prose_change_already_correct_on_main_says_so():
    row = report.classify(EV, _tries("PASS", "PASS", read=True), set(), set())
    assert report.verdict([row])["helps"][0] == "Already correct on main"


def test_an_eval_that_never_read_the_page_still_does_not_test_it():
    row = report.classify(EV, _tries("PASS", "PASS", read=False), set(), set())
    assert row["relevance"] == "didn't read the page"


def test_a_different_failing_answer_is_not_called_unrelated_to_the_change():
    """A locked eval that passes on main with one query and fails on the PR with another got worse because its
    answer changed: the comment must not say the question didn't use what the PR changes."""
    tries = [
        {"side": s, "round": 1, "result": r, "sql": q, "shape": sh, "read_page": None}
        for s, r, q, sh in [("main", "PASS", SQL, "A")] * 3
        + [("pr", "FAIL", OTHER, "B")] * 3
    ]
    row = report.classify(
        {**EV, "meta": {"tier": "locked", "owners": ["ana@example.com"]}},
        tries,
        set(),
        set(),
    )
    assert (row["outcome"], row["relevance"]) == ("got worse", "answer changed")
    v = report.verdict([row])
    assert v["safe"][0] == "Fail" and v["helps"][0] == "Changes answers"
    text = report.comment([row], v, {})
    assert (
        "didn't use what this PR changes" not in text
        and "Benefit not measured" not in text
    )
    assert "doesn't pass" in v["helps"][1]


def test_questions_that_did_not_run_are_not_counted_as_checked():
    ran = report.classify(EV, _tries("PASS", "PASS", read=False), set(), set())
    idle = report.classify(
        {**EV, "id": "eval:idle", "question": "Idle?"}, [], set(), set()
    )
    assert idle["outcome"] == "didn't run"
    v = report.verdict([ran, idle])
    text = report.comment([ran, idle], v, {})
    assert "1 of the 2 evals this PR affects was checked; 1 didn't run." in text
    assert "| Idle? | Didn't run | Didn't run | ⚠️ Didn't run |" in text
    assert "The question that ran didn't use what this PR changes" in v["helps"][1]


def test_an_ungraded_new_answer_is_inconclusive_not_a_failing_answer():
    """The PR side wrote a new query but no try was graded: nothing says it fails."""
    tries = [
        {"side": s, "round": 1, "result": r, "sql": q, "shape": sh, "read_page": None}
        for s, r, q, sh in [("main", "PASS", SQL, "A")] * 3
        + [("pr", None, OTHER, "B")] * 3
    ]
    row = report.classify(
        {**EV, "meta": {"tier": "locked", "owners": ["ana@example.com"]}},
        tries,
        set(),
        set(),
    )
    assert (row["outcome"], row["relevance"]) == ("errored", "answer changed")
    v = report.verdict([row])
    text = report.comment([row], v, {})
    assert text.splitlines()[1].startswith("## ctx test report · ⚠️ Inconclusive")
    assert "doesn't pass" not in text


def test_only_a_value_graded_eval_is_flagged_for_no_snapshot_date():
    """The PR comment flags the same evals EVL002 does: a query eval is graded on its query, not on the data."""
    from datahub_context.lint import VALUE_GRADED

    drift = "no snapshot date, so answers can drift with the data"
    meta = {"tier": "locked", "owners": ["a@x"]}
    assert drift not in report.health({**meta, "grading": "query"}, [])
    assert drift not in report.health(meta, [])  # no grading: a query eval
    for grading in sorted(VALUE_GRADED):
        assert drift in report.health({**meta, "grading": grading}, [])
        anchored = {**meta, "grading": grading, "snapshot_date": "2026-01-01"}
        assert drift not in report.health(anchored, [])
        stable = {**meta, "grading": grading, "stable_source": "static table"}
        assert drift not in report.health(stable, [])
