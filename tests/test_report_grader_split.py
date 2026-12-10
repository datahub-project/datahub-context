# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An eval whose failed tries wrote the same query as a passing try is the grader's noise, not the PR's doing."""

from datahub_context.answer import report

SAME = "SELECT COUNT(DISTINCT user_id) FROM db.s.events"
OTHER = "SELECT COUNT(user_id) FROM db.s.events"
EV = {
    "id": "eval:mau-trend",
    "question": "MAU by month?",
    "meta": {"tier": "locked", "owners": ["a@example.com"]},
}


def _tries(main: list[tuple[str, str]], pr: list[tuple[str, str]]) -> list[dict]:
    return [
        {"side": side, "round": i + 1, "result": result, "sql": sql}
        for side, ts in (("main", main), ("pr", pr))
        for i, (result, sql) in enumerate(ts)
    ]


def test_same_query_graded_both_ways_is_a_grader_split_and_does_not_block():
    tries = _tries(
        main=[("PASS", SAME), ("PASS", SAME), ("FAIL", SAME), ("PASS", SAME)],
        pr=[("FAIL", SAME), ("PASS", SAME), ("FAIL", SAME), ("FAIL", SAME)],
    )
    row = report.classify(EV, tries, set(), set())
    assert row["outcome"] == "grader split"
    v = report.verdict([row])
    assert v["status"] != "failure" and v["safe"][0] != "Fail"
    text = report.comment([row], v, {})
    assert (
        "the same query got different grades: that is the grader, not this change"
        in text
    )
    assert "| _1 question, same as main_ | | | |" in text


def test_a_different_failing_query_still_got_worse():
    tries = _tries(
        main=[("PASS", SAME), ("PASS", SAME), ("PASS", SAME), ("PASS", SAME)],
        pr=[("FAIL", OTHER), ("FAIL", OTHER), ("FAIL", OTHER), ("PASS", SAME)],
    )
    assert report.classify(EV, tries, set(), set())["outcome"] == "got worse"


def test_a_mixed_side_that_wrote_one_query_passes():
    tries = _tries(
        main=[("FAIL", OTHER), ("FAIL", OTHER), ("FAIL", OTHER), ("FAIL", OTHER)],
        pr=[("PASS", SAME), ("FAIL", SAME), ("PASS", SAME), ("FAIL", SAME)],
    )
    row = report.classify(EV, tries, set(), set())
    assert row["outcome"] == "got better"
    assert report.verdict([row])["status"] != "failure"


def test_a_mixed_side_with_a_different_failing_query_stays_unclear():
    tries = _tries(
        main=[("FAIL", OTHER), ("FAIL", OTHER), ("FAIL", OTHER), ("FAIL", OTHER)],
        pr=[("PASS", SAME), ("FAIL", OTHER), ("PASS", SAME), ("FAIL", OTHER)],
    )
    assert report.classify(EV, tries, set(), set())["outcome"] == "unclear"


def test_a_capped_run_says_so_at_the_top_and_explains_below():
    tries = _tries(main=[("PASS", SAME)], pr=[("PASS", SAME)])
    row = report.classify(EV, tries, set(), set())
    v = report.verdict([row])
    body = report.comment([row], v, {"capped": {"ran": 6, "affected": 14, "max": 6}})
    head = body.split("| Question")[0]
    assert "6 of the 14 evals this PR affects were checked (**capped**)." in head
    how = body.split("How this check works")[1]
    assert "Capped run: 6 of the 14 evals" in how and "The other 8 did not run" in how
    assert "Capped run" not in report.comment(
        [row], v, {}
    ) and "**capped**" not in report.comment([row], v, {})


def test_the_comment_states_the_retries_this_run_used():
    row = report.classify(
        EV, _tries(main=[("PASS", SAME)], pr=[("PASS", SAME)]), set(), set()
    )
    v = report.verdict([row])
    assert "retried 2 more times" in report.comment([row], v, {"flip_attempts": 2})
    assert "retried 1 more time and" in report.comment([row], v, {"flip_attempts": 1})
    assert "neither is retried" in report.comment([row], v, {"flip_attempts": 0})
