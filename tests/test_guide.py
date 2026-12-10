# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The guide `ctx explain` serves must name only commands and rules that exist, and cover every command."""

import re

from click.testing import CliRunner

from datahub_context.cli import main
from datahub_context.rules import RULES
from datahub_context.topics import ORDER, SUMMARIES, TOPICS

ALL = "\n".join(text for _, text in TOPICS.values())


def test_every_topic_has_a_title_and_a_one_line_summary():
    assert set(TOPICS) == set(ORDER) == set(SUMMARIES)
    for name in ORDER:
        assert TOPICS[name][0] and SUMMARIES[name] and "\n" not in SUMMARIES[name]


def test_the_guide_names_only_commands_that_exist():
    cmds = set(main.commands)
    named = set(re.findall(r"`ctx ([a-z][a-z-]*)", ALL))
    assert named <= cmds, f"not commands: {named - cmds}"


def test_every_command_is_in_the_guide():
    hidden = {n for n, c in main.commands.items() if c.hidden}
    missing = {c for c in main.commands if c not in hidden and f"ctx {c}" not in ALL}
    assert not missing, f"commands the guide never mentions: {missing}"


def test_the_guide_names_only_rules_that_exist():
    named = set(re.findall(r"\b[A-Z]{3}\d{3}\b", ALL))
    assert named <= set(RULES), f"not rules: {named - set(RULES)}"


def test_explain_with_no_argument_is_the_index():
    out = CliRunner().invoke(main, ["explain"]).output
    assert "ctx explain <topic>" in out
    for name, summary in SUMMARIES.items():
        assert name in out and summary in out
    assert "IDX001" in out


def test_explain_all_prints_every_topic_and_a_topic_prints_its_text():
    out = CliRunner().invoke(main, ["explain", "--all"]).output
    assert all(title in out for title, _ in TOPICS.values())
    one = CliRunner().invoke(main, ["explain", "lifecycle"]).output
    assert "moved_to" in one and "retired: true" in one
