# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An eval written for an agent, graded with DataHub's base eval runner, says so on its own row."""

from datahub_context.answer import report
from datahub_context.answer.selection import case_meta, local_definition

AGENT = "urn:li:aiAgent:4c919199-6866-4365-a410-1d6c9e212a88"
RUNNER = "urn:li:aiAgent:context-docs-eval-runner"
SQL = "SELECT COUNT(*) FROM db.s.accounts"


def _ev(slug: str, agent: str | None) -> dict:
    meta = {"tier": "candidate", "target_agent": agent}
    return {
        "id": f"eval:{slug}",
        "question": f"How many {slug}?",
        "reference": SQL,
        "meta": meta,
    }


def _tries(answered_as: str | None) -> list[dict]:
    return [
        {
            "side": side,
            "round": 1,
            "result": "PASS",
            "sql": SQL,
            "answer": f"```sql\n{SQL}\n```",
            "read_page": None,
            "answered_as": answered_as,
        }
        for side in ("main", "pr")
    ]


def _rows(*evs: tuple[str, str | None, str | None]) -> list[dict]:
    return [
        report.classify(_ev(slug, agent), _tries(answered), set(), set())
        for slug, agent, answered in evs
    ]


def test_the_definition_ctx_test_sends_names_the_agent():
    e = {"id": "eval:a", "question": "q", "target_agent": AGENT}
    assert local_definition(e, "shared/evals/a.yaml")["agentUrn"] == AGENT
    assert "agentUrn" not in local_definition(
        {"id": "eval:b", "question": "q"}, "x.yaml"
    )
    assert case_meta(e)["target_agent"] == AGENT


def _worse(answered_as: str | None) -> list[dict]:
    """Passes three times on main and fails three times on this PR: plainly worse, so its row is shown."""
    one = _tries(answered_as)[0]
    wrong = "SELECT COUNT(*) FROM db.s.accounts WHERE active"
    return [
        {
            **one,
            "side": side,
            "round": k + 1,
            "result": res,
            "sql": sql,
            "answer": f"```sql\n{sql}\n```",
        }
        for side, res, sql in (("main", "PASS", SQL), ("pr", "FAIL", wrong))
        for k in range(3)
    ]


def test_an_agent_eval_graded_with_the_base_runner_says_so_on_its_row():
    r = report.classify(_ev("accounts", AGENT), _worse(RUNNER), set(), set())
    assert (r["target_agent"], r["graded_with"]) == (AGENT, RUNNER)
    assert "graded with another agent than its own" in r["flags"]
    assert r["blocks"] is False  # a candidate: the note changes nothing about blocking
    text = report.comment([r], report.verdict([r]), {})
    row = next(
        line
        for line in text.splitlines()
        if line.startswith("| ") and "How many accounts" in line
    )
    assert "(graded with another agent than its own)" in row
    assert f"not its agent `{AGENT}`" in text  # the eval's details name the agent
    assert "of these evals belong to an agent" not in text  # one eval: no summary line


def test_a_folded_same_result_eval_still_says_so_in_its_details_and_attention_line():
    (r,) = _rows(("accounts", AGENT, RUNNER))
    text = report.comment([r], report.verdict([r]), {})
    assert f"not its agent `{AGENT}`" in text
    assert "graded with another agent than its own" in text


def test_evals_without_an_agent_or_answered_by_it_say_nothing():
    rows = _rows(("plain", None, None), ("unknown", AGENT, None), ("own", AGENT, AGENT))
    assert [r["graded_with"] for r in rows] == [None, None, None]
    text = report.comment(rows, report.verdict(rows), {})
    assert "another agent" not in text


def test_a_harness_that_says_another_agent_answered_is_believed_even_without_target_agent():
    """The eval DataHub holds may name an agent the repo's YAML does not: the harness's word is enough."""
    (r,) = _rows(("published", None, RUNNER))
    assert (r["target_agent"], r["graded_with"]) == (None, RUNNER)
    assert (
        "graded with the base eval runner, not the agent it is written for"
        in report.agent_caveat(r)
    )


def test_a_malformed_target_agent_is_no_agent():
    assert (
        case_meta(
            {"id": "eval:x", "question": "q", "target_agent": ["urn:li:aiAgent:a"]}
        )["target_agent"]
        is None
    )
    (r,) = [
        report.classify(
            {**_ev("odd", None), "meta": {"tier": "candidate", "target_agent": 7}},
            _tries(RUNNER),
            set(),
            set(),
        )
    ]
    assert r["target_agent"] is None and r["graded_with"] == RUNNER


def test_several_agent_evals_get_one_summary_line_too():
    rows = _rows(("a", AGENT, RUNNER), ("b", AGENT, RUNNER), ("c", None, None))
    text = report.comment(rows, report.verdict(rows), {})
    assert (
        "2 of these evals belong to an agent and were graded with another agent" in text
    )
    assert text.count(f"not its agent `{AGENT}`") == 2  # each eval's own note
