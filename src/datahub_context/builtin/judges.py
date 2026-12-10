# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Judges ctx ships. `sql-match` is deterministic: the answer's query must be the reference query, up to case,
comments, whitespace and table qualifiers. It is strict (a different but equivalent query fails), so it suits
evals graded on their query whose reference is the one right way to write it. With several accepted queries
(SPEC §5.1), the answer passes when it matches any of them. With several SQL blocks, the answer's
query is the one it leads with (`answer_sql`): the first that reads a table and is more than a peek; a later
cross-check or variant is not compared. A reference should hold one query: with several, the same rule picks it."""

from __future__ import annotations

from datahub_context.answer.report import answer_sql, normalize
from datahub_context.plugins import EvalCase, Grade, Judge, Target, Turn


class SqlMatchJudge(Judge):
    name = "sql-match"

    async def grade(self, case: EvalCase, turn: Turn, target: Target) -> Grade:
        refs = [
            normalize(answer_sql(r) or r) for r in case.references or (case.reference,)
        ]
        refs = [r for r in refs if r]
        got = turn.sql if turn.sql is not None else answer_sql(turn.reply)
        if not refs:
            return Grade(None, ["the eval has no reference query"], self.name)
        if not got:
            return Grade("FAIL", ["the answer has no SQL"], self.name)
        if normalize(got) in refs:
            return Grade("PASS", [], self.name)
        return Grade("FAIL", ["the query differs from the reference query"], self.name)
