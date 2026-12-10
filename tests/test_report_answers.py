# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The comment shows each eval's answers on both sides, with the grader's reason: one collapsible block per eval,
worst first, cut to fit a GitHub comment, and safe whatever the answer holds."""

import html
import os
import re
from pathlib import Path

import pytest

from datahub_context.answer import report

SQL = "SELECT COUNT(*) FROM db.s.accounts WHERE status = 'active'"
LIVE = "SELECT COUNT(*) FROM db.s.accounts WHERE status = 'live'"
ADDED, REMOVED = report.diff_expressions("+Always filter `status = 'active'`.\n")
OWNED = {"tier": "locked", "owners": ["ana@example.com"]}
SHOWN: dict = {}


def _ev(i: str, **meta) -> dict:
    return {
        "id": f"eval:{i}",
        "question": f"{i}?",
        "reference": SQL,
        "meta": {**OWNED, **meta},
    }


def _try(
    side: str, result: str | None, sql: str = SQL, answer: str | None = None, **kw
) -> dict:
    return {
        "side": side,
        "round": kw.pop("round", 1),
        "result": result,
        "sql": sql,
        "answer": f"```sql\n{sql}\n```" if answer is None else answer,
        "read_page": None,
        **kw,
    }


def linkable(text: str) -> list[str]:
    """The @mentions and #123 references GitHub would link in `text`: outside fences and code spans, once
    entities are decoded (GitHub links `&#64;octocat` too)."""
    prose = re.sub(r"^(`{3,})[^\n]*\n.*?^\1$", "", text, flags=re.S | re.M)
    prose = re.sub(r"(`+).+?\1", "", prose)
    return re.findall(r"@[\w-]+|#\d+", html.unescape(prose))


def _blocks(text: str) -> dict[str, str]:
    """Each question's block in the details, by its question: from its heading to the next one, or to the end of
    the collapsible it is in."""
    return {
        m.group(1): m.group(0)
        for m in re.finditer(
            r"^#### [^:\n]+: (.*?)\n.*?(?=^#### |^\*\d+ more question|^</details>\n\n(?:<details>\n|<sub>))",
            text,
            re.S | re.M,
        )
    }


# ---------------------------------------------------------------- what a block shows
def test_a_query_eval_shows_both_sides_queries_and_the_graders_reason():
    tries = [
        _try("main", "FAIL", LIVE, failed=["Wrong status."]),
        _try("pr", "FAIL", SQL, failed=["The filter differs from the reference."]),
    ]
    row = report.classify(_ev("live"), tries, ADDED, REMOVED)
    text = report.comment([row], report.verdict([row]), SHOWN)
    block = _blocks(text)["live?"]
    assert "\n\nmain: Fail · this PR: Fail · " in block
    assert f"**main**, a failed try:\n\n```sql\n{LIVE}\n```" in block
    assert f"**this PR**, a failed try:\n\n```sql\n{SQL}\n```" in block
    assert "Grader: Fail. “Wrong status.”" in block
    assert "Grader: Fail. “The filter differs from the reference.”" in block
    # Main's answer comes before this PR's.
    assert block.index("**main**") < block.index("**this PR**")


def test_a_query_the_explanation_already_shows_is_not_repeated():
    tries = [
        _try("main", "PASS", LIVE),
        _try("pr", "FAIL", SQL, failed=["The filter differs from the reference."]),
    ]
    row = report.classify(_ev("live"), tries, ADDED, REMOVED)
    text = report.comment([row], report.verdict([row]), SHOWN)
    assert "#### ❌ Worse: live?" in text
    block = _blocks(text)["live?"]
    answers = block.split("**main**", 1)[1]
    assert (
        answers.count("*The query is shown above, under the eval's explanation.*") == 2
    )
    assert "```sql" not in answers
    assert "Grader: Pass." in block
    assert "Grader: Fail. “The filter differs from the reference.”" in block


def test_an_answer_eval_shows_the_answer_text():
    meta = {"grading": "answer"}
    tries = [
        _try("main", "PASS", "", answer="There are 42 active accounts."),
        _try("pr", "FAIL", "", answer="About 40.", failed=["Expected an exact count."]),
    ]
    row = report.classify(_ev("count", **meta), tries, ADDED, REMOVED)
    block = _blocks(report.comment([row], report.verdict([row]), SHOWN))["count?"]
    assert "```text\nThere are 42 active accounts.\n```" in block
    assert "```text\nAbout 40.\n```" in block
    assert "```sql" not in block


def test_a_judge_only_eval_shows_the_answer_text():
    tries = [
        _try("main", "PASS", "", answer="Ana owns it."),
        _try("pr", "PASS", "", answer="Ana owns it, with Bo."),
    ]
    row = report.classify(_ev("owner", grading="judge_only"), tries, ADDED, REMOVED)
    block = _blocks(report.comment([row], report.verdict([row]), SHOWN))["owner?"]
    assert "```text\nAna owns it.\n```" in block
    assert "```text\nAna owns it, with Bo.\n```" in block
    assert block.count("Grader: Pass.") == 2


def test_a_query_eval_without_sql_shows_the_text_and_no_text_is_said():
    tries = [
        _try(
            "main", "FAIL", "", answer="I can't find that table.", failed=["No query."]
        ),
        _try("pr", "FAIL", "", answer=""),
    ]
    row = report.classify(_ev("gone"), tries, ADDED, REMOVED)
    block = _blocks(report.comment([row], report.verdict([row]), SHOWN))["gone?"]
    assert (
        "No SQL in this answer. Its text:\n\n```text\nI can't find that table.\n```"
        in block
    )
    assert "*The harness gave no answer text for this try.*" in block
    assert "Grader: Fail. The grader gave no reason." in block


# An answer that leads with its query, then offers a longer cross-check on a rollup table.
PRIMARY = (
    "SELECT COUNT(DISTINCT e.user_id) AS dau\n"
    "FROM analytics.core.user_events e\n"
    "WHERE e.event_type IN ('view', 'search')"
)
CROSS_CHECK = (
    "-- cross-check against the rollup\n"
    "SELECT d.dau, d.activity_date, d.loaded_at, d.source_system\n"
    "FROM analytics.core.daily_active_users d\n"
    "WHERE d.activity_date = DATE_SUB(CURRENT_DATE(), INTERVAL 1 DAY)\n"
    "ORDER BY d.loaded_at DESC"
)
TWO_QUERIES = (
    "*The answer has 2 queries; the first, the one it leads with, is shown. "
    "Read the whole answer in the run's results.*"
)


def _two_queries(primary: str = PRIMARY, check: str = CROSS_CHECK) -> str:
    return (
        f"The query:\n\n```sql\n{primary}\n```\n\n"
        f"**Cross-check** against the rollup:\n\n```sql\n{check}\n```\n"
    )


def test_the_answers_query_is_the_one_it_leads_with_not_the_longest():
    answer = _two_queries()
    assert len(CROSS_CHECK) > len(PRIMARY)
    assert report.sql_blocks(answer) == [PRIMARY, CROSS_CHECK]
    assert report.answer_sql(answer) == PRIMARY
    assert report.answer_sql("No query here.") == ""


@pytest.mark.parametrize(
    "lead",
    [
        "SELECT 1",
        "SELECT current_date",
        "SELECT * FROM analytics.core.user_events LIMIT 5",
        "-- a look first\nselect *\nfrom analytics.core.user_events e\nlimit 10;",
    ],
)
def test_a_check_or_a_peek_before_the_query_is_not_the_query(lead):
    answer = f"First:\n\n```sql\n{lead}\n```\n\n" + _two_queries()
    assert report.answer_sql(answer) == PRIMARY
    t = _try("pr", "PASS", report.answer_sql(answer), answer=answer)
    # The note counts the queries with substance, so "the first" is the one shown.
    assert report.more_queries(t) == TWO_QUERIES.strip("*")
    # Two tries sharing the peek but not the query are different queries.
    other = f"First:\n\n```sql\n{lead}\n```\n\n" + _two_queries(
        primary="SELECT COUNT(*) FROM analytics.core.users"
    )
    failed = _try("pr", "FAIL", report.answer_sql(other), answer=other)
    assert report.why_failed(failed, [t]) == "different query from the passing tries"


def test_an_answer_with_only_a_peek_shows_the_peek_without_a_note():
    answer = "```sql\nSELECT 1\n```\n\n```sql\nSELECT * FROM db.s.accounts LIMIT 5\n```"
    assert report.answer_sql(answer) == "SELECT 1"
    assert report.more_queries(_try("pr", "PASS", "SELECT 1", answer=answer)) == ""


def test_a_fence_holds_a_query_unless_its_tag_is_a_non_sql_language():
    answer = (
        "```python\nwith open('rows.csv') as f:\n    pass\n```\n"
        "```text\nselect the month column from the report\n```\n"
        f"```snowflake\n{PRIMARY}\n```\n```\n{CROSS_CHECK}\n```\n"
    )
    assert report.sql_blocks(answer) == [PRIMARY, CROSS_CHECK]
    assert report.answer_sql(answer) == PRIMARY
    for tag in ("SQL", "bigquery", "postgresql", "tsql"):
        assert report.answer_sql(f"```{tag}\n{PRIMARY}\n```") == PRIMARY


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, amount FROM db.s.orders o LIMIT 10",
        "SELECT TOP 10 * FROM db.s.orders",
        "SELECT * FROM db.s.orders FETCH FIRST 5 ROWS ONLY",
        "SELECT * FROM db.s.orders SAMPLE (10 ROWS)",
        'SELECT * FROM "Sales DB"."s"."order lines" LIMIT 5',
        "SELECT * FROM `example-project.s.orders` LIMIT 5",
        "SELECT EXTRACT(month FROM CURRENT_DATE)",
        "SELECT TRIM(BOTH ' ' FROM 'x'), SUBSTRING('abc' FROM 2)",
    ],
)
def test_a_peek_or_a_from_inside_a_function_reads_no_table(sql):
    assert not report.substantive(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT month, SUM(x) FROM db.s.t GROUP BY 1 LIMIT 5",
        "SELECT * FROM db.s.t WHERE a = 1 LIMIT 5",
        "SELECT a FROM db.s.t o JOIN db.s.u u ON o.id = u.id LIMIT 5",
        "SELECT EXTRACT(month FROM o.ts) AS m, COUNT(*) FROM db.s.orders o GROUP BY 1",
        "SELECT * FROM db.s.a UNION ALL SELECT * FROM db.s.b LIMIT 5",
    ],
)
def test_a_query_that_filters_groups_or_joins_is_not_a_peek(sql):
    assert report.substantive(sql)


def test_an_answer_with_two_queries_shows_the_first_and_says_there_are_two():
    answer = _two_queries()
    tries = [
        _try("main", "PASS", report.answer_sql(answer), answer=answer),
        _try("pr", "PASS", report.answer_sql(answer), answer=answer),
    ]
    row = report.classify(_ev("dau"), tries, ADDED, REMOVED)
    block = _blocks(report.comment([row], report.verdict([row]), SHOWN))["dau?"]
    assert f"**this PR**, a passing try:\n\n```sql\n{PRIMARY}\n```" in block
    assert "daily_active_users" not in block
    assert block.count(TWO_QUERIES) == 2
    # One query: no note.
    row = report.classify(
        _ev("one"), [_try("main", "PASS"), _try("pr", "PASS")], ADDED, REMOVED
    )
    assert "queries; the first" not in report.comment(
        [row], report.verdict([row]), SHOWN
    )


def test_the_explanations_query_says_when_the_answer_has_more():
    answer = _two_queries()
    tries = [
        _try("main", "PASS", LIVE),
        _try("pr", "FAIL", PRIMARY, answer=answer, failed=["Reads no filter."]),
    ]
    row = report.classify(_ev("dau"), tries, ADDED, REMOVED)
    text = report.comment([row], report.verdict([row]), SHOWN)
    explained = _blocks(text)["dau?"].split("**main**")[0]
    assert f"```sql\n{PRIMARY}\n```" in explained
    assert TWO_QUERIES in explained


def test_a_harness_query_that_is_not_the_first_block_gets_no_note():
    # The harness named the query it graded; a count of the answer's blocks would not describe it.
    t = _try("pr", "PASS", CROSS_CHECK, answer=_two_queries())
    assert report.more_queries(t) == ""


def test_tries_are_compared_on_the_query_they_lead_with():
    a = _two_queries()
    b = _two_queries(check="SELECT dau FROM analytics.core.daily_active_users")
    passing = [_try("pr", "PASS", report.answer_sql(a), answer=a)]
    # Same primary query, different cross-checks: the same query, graded differently.
    other_check = _try("main", "FAIL", report.answer_sql(b), answer=b)
    assert report.why_failed(other_check, passing) == report.SAME_QUERY
    flags = report.health(OWNED, [*passing, other_check])
    assert "grader gave the same query different grades" in flags
    # Same cross-check, different primary query: a different query.
    c = _two_queries(primary="SELECT COUNT(*) FROM analytics.core.user_events")
    other_primary = _try("main", "FAIL", report.answer_sql(c), answer=c)
    assert (
        report.why_failed(other_primary, passing)
        == "different query from the passing tries"
    )


def test_the_representative_try_matches_the_sides_result():
    # main passes 3 of 4: a passing query stands for it. This PR fails every try: a failed one does.
    tries = [
        _try("main", "PASS", LIVE),
        _try("main", "FAIL", "select 1", round=2, failed=["Off."]),
        _try("main", "PASS", LIVE, round=2),
        _try("main", "PASS", LIVE, round=2),
        _try("pr", "FAIL", SQL, failed=["Wrong."]),
        _try("pr", "FAIL", SQL, round=2, failed=["Wrong."]),
    ]
    assert report.representative(tries, "main")["sql"] == LIVE
    assert report.representative(tries, "pr")["result"] == "FAIL"
    # A mixed side is shown by a failed try: that is the one to read.
    mixed = [_try("pr", "PASS"), _try("pr", "FAIL", "select 2", round=2)]
    assert report.representative(mixed, "pr")["sql"] == "select 2"
    # Even when the failed tries wrote a passing query (settled as a pass): the failed try keeps the grader's note.
    split = [
        _try("pr", "FAIL", SQL, failed=["Off."]),
        _try("pr", "PASS", SQL, round=2),
        _try("pr", "PASS", SQL, round=2),
    ]
    assert report.representative(split, "pr")["failed"] == ["Off."]
    # No graded try: the first, with its error.
    errored = [_try("pr", None, "", answer="", error="the tenant timed out")]
    assert report.representative(errored, "pr")["error"] == "the tenant timed out"


def test_every_eval_that_ran_gets_a_block_worst_first():
    same = report.classify(
        _ev("same"), [_try("main", "PASS"), _try("pr", "PASS")], ADDED, REMOVED
    )
    worse = report.classify(
        _ev("worse"), [_try("main", "PASS", LIVE), _try("pr", "FAIL")], ADDED, REMOVED
    )
    idle = report.classify(
        _ev("idle"),
        [_try("main", None, error="x"), _try("pr", None, error="x")],
        ADDED,
        REMOVED,
    )
    rows = [same, worse, idle]
    text = report.comment(rows, report.verdict(rows), SHOWN)
    blocks = _blocks(text)
    # The table's order; the eval with no graded try says why, and has no answers to show.
    assert list(blocks) == ["worse?", "idle?", "same?"]
    assert (
        "**main**" not in blocks["idle?"] and "No graded answer: “x”" in blocks["idle?"]
    )


# ---------------------------------------------------------------- cut to fit
def test_a_long_answer_is_cut_per_side_with_a_note():
    long = "\n".join(f"line {i}" for i in range(100))
    tries = [_try("main", "PASS", long), _try("pr", "PASS", "x" * 9_000)]
    row = report.classify(_ev("long"), tries, ADDED, REMOVED)
    block = _blocks(report.comment([row], report.verdict([row]), SHOWN))["long?"]
    assert "line 39\n```" in block and "line 40" not in block
    assert "*Shortened: 100 lines, " in block
    assert (
        "x" * report.ANSWER_CHARS in block
        and "x" * (report.ANSWER_CHARS + 1) not in block
    )
    assert (
        "*Shortened: 1 line, 9,000 characters in all; the run's results hold the rest.*"
        in block
    )


def test_the_comment_stays_within_githubs_limit_and_drops_the_least_telling_answers_first():
    big = "\n".join("select " + "c" * 90 for _ in range(40))
    rows = [
        report.classify(
            _ev(f"same{i}"),
            [_try("main", "PASS", big), _try("pr", "PASS", big)],
            ADDED,
            REMOVED,
        )
        for i in range(20)
    ]
    worse = report.classify(
        _ev("worse"),
        [_try("main", "PASS", big), _try("pr", "FAIL", big)],
        ADDED,
        REMOVED,
    )
    rows.append(worse)
    text = report.comment(rows, report.verdict(rows), SHOWN)
    assert len(text) <= report.BUDGET < 65_536
    blocks = _blocks(text)
    assert "worse?" in blocks and list(blocks)[0] == "worse?"
    # Past the room, a block keeps its heading and points to the run; past that, the rest are counted.
    short = [q for q, b in blocks.items() if "are left out to keep this comment" in b]
    assert short and "worse?" not in short
    left = 21 - len(blocks)
    assert left > 0
    assert (
        f"*{left} more questions are left out here to keep this comment within GitHub's size limit"
        in text
    )
    # The table folds the ones with the same result.
    assert "| _21 questions, same as main_ | | | |" in text


# ---------------------------------------------------------------- nothing in an answer breaks the comment
def test_no_answer_can_close_its_fence_inject_html_or_mention_anyone():
    nasty = "```\n</details>\n<img src=x onerror=alert(1)>\n@octocat look\n````\nend"
    tries = [
        _try("main", "PASS", "", answer=nasty),
        _try(
            "pr", "FAIL", "", answer=nasty, failed=["@octocat said <b>no</b> and `x`"]
        ),
    ]
    ev = _ev("nasty", grading="answer")
    ev["question"] = "<script>alert(1)</script> @octocat?"
    row = report.classify(ev, tries, ADDED, REMOVED)
    text = report.comment([row], report.verdict([row]), SHOWN)
    summary = next(x for x in text.splitlines() if x.startswith("#### "))
    assert (
        "<script>" not in summary
        and "&lt;script&gt;" in summary
        and "@octocat" not in summary
    )
    # The fence is longer than any run of backticks in the answer, so nothing inside closes it.
    assert "`````text\n" + nasty + "\n`````" in text
    assert "Grader: Fail. “@\u200boctocat said &lt;b&gt;no&lt;/b&gt; and x”" in text
    # Nothing outside a fence or code span mentions anyone or links an issue.
    assert linkable(text) == []


def test_questions_are_escaped_everywhere_and_link_nothing():
    ev = _ev("q")
    ev["question"] = "Is #12 | <b>@octocat</b>'s?"
    tries = [_try("main", "PASS", LIVE), _try("pr", "FAIL", failed=["see #7 by @ana"])]
    row = report.classify(ev, tries, ADDED, REMOVED)
    text = report.comment([row], report.verdict([row]), SHOWN)
    assert "<b>@" not in text and "Is #12" not in text
    assert (
        "| Is #\u200b12 &#124; &lt;b&gt;@\u200boctocat&lt;/b&gt;'s? | Pass | Fail |"
        in text
    )
    assert "#### ❌ Worse: Is #\u200b12" in text
    assert linkable(text) == []


# ---------------------------------------------------------------- what is posted always fits
def test_the_explanations_queries_are_clipped_and_fenced_safely():
    huge = "select ```\n" + "\n".join(f"  , c{i}" for i in range(2_000))
    tries = [_try("main", "PASS", LIVE), _try("pr", "FAIL", huge)]
    row = report.classify(_ev("big"), tries, ADDED, REMOVED)
    text = report.comment([row], report.verdict([row]), SHOWN)
    explained = _blocks(text)["big?"].split("**main**")[0]
    assert "````sql\nselect ```\n" in explained and "c38\n````" in explained
    assert ", c39\n" not in explained and "*Shortened: 2001 lines" in explained
    assert report.size(text) <= report.BUDGET


def test_fit_cuts_at_a_line_closes_what_is_open_and_says_so(monkeypatch):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "example-org/analytics")
    monkeypatch.setenv("GITHUB_RUN_ID", "7")
    body = "## head\n<details>\n<summary>x</summary>\n\n```sql\n" + "é\n" * 80_000
    out = report.fit(body)
    assert report.size(out) < report.LIMIT
    assert out.endswith(
        "```\n\n</details>\n\n*This comment was cut to fit GitHub's size limit; the rest is in "
        "[the run details](https://github.com/example-org/analytics/actions/runs/7#artifacts) "
        "(this run's artifact).*\n"
    )
    assert report.fit("short\n") == "short\n"
    # Counted the costlier way: a non-BMP character is two UTF-16 units and four UTF-8 bytes.
    assert report.size("😀") == 4 and report.size("é") == 2


# ---------------------------------------------------------------- what may stay linked
@pytest.mark.parametrize(
    "text, want",
    [
        ("mail ana@example.com", "mail ana@example.com"),
        ("ask @octocat", "ask @\u200boctocat"),
        ("see #12, (#3)", "see #\u200b12, (#\u200b3)"),
        ("abc#5 and C#", "abc#5 and C#"),
        ("example-org/analytics#7", "example-org/analytics#\u200b7"),
        ("GH-12 and gh-3, not XGH-4", "GH-\u200b12 and gh-\u200b3, not XGH-4"),
        ("https://x.io/p#sec by @bo", "https://x.io/p#sec by @\u200bbo"),
    ],
)
def test_unlink_breaks_mentions_and_issue_links_only(text, want):
    from datahub_context.drift_diff import unlink

    assert unlink(text) == want


def test_the_verdicts_json_keeps_the_question_raw_and_the_comment_escapes_it():
    ev = _ev("q")
    ev["question"] = "Is <b>@octocat</b> #4 right?"
    old = _ev("old")
    old["question"] = ev["question"]
    old["reference"] = SQL
    removed = report.diff_expressions("-Always filter `status = 'active'`.\n")
    row = report.classify(old, [_try("main", "PASS"), _try("pr", "PASS")], *removed)
    v = report.verdict([row])
    assert "“Is <b>@octocat</b> #4 right?”" in v["helps"][1]
    text = report.comment([row], v, SHOWN)
    assert (
        "#### ⚠️ Eval expects the old guidance: Is &lt;b&gt;@\u200boctocat&lt;/b&gt; #\u200b4 right?"
        in text
    )
    assert linkable(text) == []


def test_fit_does_not_count_details_shown_in_code():
    body = "## head\n" + "- `<details>` is markup\n" * 20_000
    out = report.fit(body)
    assert "</details>" not in out


# ---------------------------------------------------------------- each judge item (SPEC §5.5)
GOLDEN = Path(__file__).parent / "fixtures" / "golden"


def _item(name: str, result: str, note: str = "") -> dict:
    return {"name": name, "result": result, "note": note}


def test_a_block_lists_each_judge_item_on_both_sides():
    """§5.5: "the summary's block for each eval lists each item's pass or fail on main and with the PR". A side
    with fewer items, or none (its try errored), shows a dash; a name is code, so it is no markup or mention."""
    tries = [
        _try(
            "main",
            "PASS",
            items=[_item("counts_users", "PASS"), _item("@team|one_day", "PASS")],
        ),
        _try(
            "pr",
            "FAIL",
            LIVE,
            failed=["Filters on live."],
            items=[
                _item("counts_users", "PASS"),
                _item("@team|one_day", "FAIL", "Filters on live."),
                _item("item 3", "FAIL"),
            ],
        ),
    ]
    row = report.classify(_ev("items"), tries, ADDED, REMOVED)
    assert [i["result"] for i in row["items"]["pr"]] == ["PASS", "FAIL", "FAIL"]
    block = _blocks(report.comment([row], report.verdict([row]), SHOWN))["items?"]
    if os.environ.get("CTX_UPDATE_GOLDEN"):
        (GOLDEN / "judge_items_block.md").write_text(block)
    assert block == (GOLDEN / "judge_items_block.md").read_text()
    assert not linkable(block)


@pytest.mark.parametrize(
    "items",
    [[], [_item("item 1", "FAIL", "wrong")]],
    ids=["no_items", "one_unnamed_item"],
)
def test_an_eval_with_no_items_or_one_unnamed_item_shows_no_item_table(items):
    tries = [
        _try("main", "PASS", items=items[:1] and [_item("item 1", "PASS")]),
        _try("pr", "FAIL", LIVE, items=items),
    ]
    row = report.classify(_ev("one"), tries, ADDED, REMOVED)
    assert "Judge item" not in report.comment([row], report.verdict([row]), SHOWN)
