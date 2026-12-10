# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The PR verdict: a draft eval informs and never decides, whether it got worse or gave mixed results."""

from datahub_context.answer import report


def _row(outcome: str, blocks: bool) -> dict:
    return {
        "outcome": outcome,
        "blocks": blocks,
        "relevance": "doesn't test this change",
        "pr": (None,),
        "ceiling": False,
        "unshown_test": False,
    }


def test_a_draft_with_mixed_results_does_not_need_a_look():
    v = report.verdict([_row("same", True), _row("unclear", False)])
    assert v["status"] == "neutral" and "Needs a look" not in str(v)


def test_a_blocking_eval_with_mixed_results_needs_a_look():
    v = report.verdict([_row("same", True), _row("unclear", True)])
    assert "Needs a look" in str(v)
