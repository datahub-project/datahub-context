# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx import evals`: an eval covers the tables its reference SQL reads, parsed in the repo warehouse's dialect
(from `sync.table_dataset_urn`), whatever that warehouse quotes names with."""

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from datahub_context.cli import main
from datahub_context.importer import eval_tables, import_evals, sql_dialect

pytest.importorskip("sqlglot")


def urn_for(platform: str) -> str:
    return f"urn:li:dataset:(urn:li:dataPlatform:{platform},{{fqn}},PROD)"


@pytest.mark.parametrize(
    ("sql", "dialect", "tables"),
    [
        # BigQuery: the whole name in one pair of backticks, or only the project quoted; hyphens survive.
        (
            "SELECT a FROM `my-project.analytics.events`",
            "bigquery",
            ["table:my-project.analytics.events"],
        ),
        (
            "SELECT * FROM `my-project`.analytics.events",
            "bigquery",
            ["table:my-project.analytics.events"],
        ),
        (
            "SELECT 1 FROM `my-project.analytics`.events e JOIN `my-project.analytics.users` u ON e.id = u.id",
            "bigquery",
            ["table:my-project.analytics.events", "table:my-project.analytics.users"],
        ),
        # Without a dialect, backticked names still parse (the fallback).
        (
            "SELECT a FROM `my-project.analytics.events`",
            None,
            ["table:my-project.analytics.events"],
        ),
        (
            "SELECT * FROM `my-project`.analytics.events",
            None,
            ["table:my-project.analytics.events"],
        ),
        # A dialect that reads one backticked name as one part still gives three.
        (
            "SELECT a FROM `my-project.analytics.events`",
            "databricks",
            ["table:my-project.analytics.events"],
        ),
        # Snowflake and plain names, as before.
        (
            'SELECT * FROM "DB"."S"."ACCOUNTS" QUALIFY ROW_NUMBER() OVER (ORDER BY 1) = 1',
            "snowflake",
            ["table:db.s.accounts"],
        ),
        ("SELECT * FROM db.s.accounts", None, ["table:db.s.accounts"]),
        ("SELECT * FROM db.s.accounts", "bigquery", ["table:db.s.accounts"]),
        (
            "WITH a AS (SELECT * FROM db.s.accounts) SELECT * FROM a JOIN s.orders USING (id)",
            None,
            ["table:db.s.accounts"],
        ),
        ("not sql at all (", None, []),
        # Only a three-part name is a table ctx can match: a four-part one names a server or catalog too.
        ("SELECT * FROM a.b.c.d", "snowflake", []),
        ("SELECT * FROM a.b.c.d", None, []),
        ("SELECT * FROM `a.b.c.d`", "bigquery", []),
        ("SELECT * FROM `my-project.analytics`.events.extra", "bigquery", []),
        ("SELECT * FROM [srv].[db].[dbo].[t]", "tsql", []),
        ("SELECT * FROM [srv].[db].[dbo].[t]", None, []),
        ("SELECT * FROM [db].[dbo].[t]", "tsql", ["table:db.dbo.t"]),
        ("SELECT * FROM s.accounts", "snowflake", []),
    ],
)
def test_eval_tables(sql, dialect, tables):
    assert eval_tables(sql, dialect) == tables


def test_a_query_the_repo_dialect_parses_does_not_fall_back():
    # Snowflake reads "my.tbl" as one name, so the query names four parts: no table. Before, the BigQuery fallback
    # read it as `db.s.tbl`, a table it does not read.
    assert eval_tables('SELECT * FROM "DB"."S"."my.tbl"', "snowflake") == []
    assert eval_tables("SELECT 1 FROM s.accounts", "bigquery") == []


def test_falls_back_when_there_is_no_dialect_or_it_cannot_parse(monkeypatch):
    from datahub_context import importer

    tried = []
    real = importer._tables_in
    monkeypatch.setattr(
        importer,
        "_tables_in",
        lambda sql, d, keep_case=False: tried.append(d) or real(sql, d, keep_case),
    )
    assert eval_tables("SELECT 1 FROM s.accounts", "snowflake") == []
    assert tried == ["snowflake"]
    tried.clear()
    assert eval_tables("SELECT 1 FROM s.accounts", None) == []
    assert tried == ["", "bigquery", "snowflake"]


def test_falls_back_when_the_repo_dialect_cannot_parse_the_query():
    # A Snowflake repo with a BigQuery-quoted reference query: snowflake cannot parse it, the fallback can.
    assert eval_tables("SELECT 1 FROM `my-project.analytics.events`", "snowflake") == [
        "table:my-project.analytics.events"
    ]


@pytest.mark.parametrize(
    ("cfg", "dialect"),
    [
        ({"sync": {"table_dataset_urn": urn_for("bigquery")}}, "bigquery"),
        ({"sync": {"table_dataset_urn": urn_for("snowflake")}}, "snowflake"),
        ({"sync": {"table_dataset_urn": urn_for("mssql")}}, "tsql"),
        ({"sync": {"table_dataset_urn": urn_for("Databricks")}}, "databricks"),
        ({"sync": {"table_dataset_urn": urn_for("trino")}}, "trino"),
        ({"sync": {"table_dataset_urn": urn_for("some-lake")}}, None),
        ({"sync": {}}, None),
        ({}, None),
    ],
)
def test_sql_dialect_from_table_dataset_urn(cfg, dialect):
    assert sql_dialect(cfg) == dialect


def an_eval(sql: str) -> dict:
    return {
        "urn": "urn:li:eval:1",
        "name": "Daily events",
        "question": "How many events yesterday?",
        "evalType": "SQL",
        "referenceOutputs": [{"output": sql}],
    }


def test_import_evals_parses_in_the_given_dialect():
    res = import_evals(
        [an_eval("SELECT * FROM `my-project`.analytics.events")], [], dialect="bigquery"
    )
    assert yaml.safe_load(res.files["shared/evals/daily_events.yaml"])["covers"] == [
        "table:my-project.analytics.events"
    ]


@pytest.mark.parametrize(
    "ctx_yaml",
    [
        f"sync:\n  table_dataset_urn: '{urn_for('bigquery')}'\n",
        "domains: {}\n",  # no table_dataset_urn: the fallback still reads backticks
    ],
)
def test_cli_import_evals_uses_the_repo_dialect(make_repo, monkeypatch, ctx_yaml):
    repo: Path = make_repo({"ctx.yaml": ctx_yaml}, "ctx")

    class FakeDataHub:
        def evals(self):
            return [an_eval("SELECT COUNT(*) FROM `my-project.analytics.events`")]

    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: FakeDataHub())
    seen = []
    real = eval_tables
    monkeypatch.setattr(
        "datahub_context.importer.eval_tables",
        lambda sql, dialect=None, keep_case=False: (
            seen.append(dialect) or real(sql, dialect, keep_case)
        ),
    )
    r = CliRunner().invoke(main, ["import", "evals", "-C", str(repo)])
    assert r.exit_code == 0, r.output
    written = yaml.safe_load((repo / "shared/evals/daily_events.yaml").read_text())
    assert written["covers"] == ["table:my-project.analytics.events"]
    assert seen == (["bigquery"] if "bigquery" in ctx_yaml else [None])
