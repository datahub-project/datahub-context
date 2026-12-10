# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A table named in a guide, an imported eval and a table page is one table: guide text finds BigQuery names, guides
are looked up on the repo warehouse's platform, and table ids match whatever their case."""

import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from datahub_context import importer
from datahub_context.answer import selection as gate
from datahub_context.cli import main
from datahub_context.importer import (
    DEFAULT_TABLE_PLATFORMS,
    table_mentions,
    table_platforms,
    tenant_exists,
)
from datahub_context.pages import Repo, id_key
from datahub_context.status import affected_evals, untested_pages


def urn_for(platform: str) -> str:
    return f"urn:li:dataset:(urn:li:dataPlatform:{platform},{{fqn}},PROD)"


# --- guide text -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "tables"),
    [
        (
            "Use `my-project.analytics.events` for clicks.",
            {"my-project.analytics.events"},
        ),
        ("Use `My-Project.Analytics.Events`.", {"my-project.analytics.events"}),
        ("Read `db.s.accounts` first.", {"db.s.accounts"}),
        (
            "# my-project.analytics.events\n\nOne row per event.\n",
            {"my-project.analytics.events"},
        ),
        (
            "```sql\nSELECT * FROM `my-project`.analytics.events\n```\n",
            {"my-project.analytics.events"},
        ),
        (
            "```sql\nSELECT * FROM `my-project.analytics.events` e JOIN db.s.accounts a USING (id)\n```\n",
            {"my-project.analytics.events", "db.s.accounts"},
        ),
        ("Use DB.S.ACCOUNTS.", {"db.s.accounts"}),  # as before
    ],
)
def test_table_mentions_finds_bigquery_names(text, tables):
    assert table_mentions(text) == tables


@pytest.mark.parametrize(
    "text",
    [
        # Prose and paths: not in backticks, not upper case.
        "See my-project.analytics.events in the docs.",
        "Edit `ctx.yaml` and `docs/setup.guide.md`.",
        "Edit `setup.config.yaml`.",
        "Open `report.final.json` or `run.2026.log`.",
        "Served from `cdn.example.com`.",
        "# Setup\n\nSee https://docs.example.com/a.b.c for more.\n",
        "# See https://docs.example.com/guide\n",
        "# Mail ops@team.example.com\n",
        "# notes/setup.guide.md\n",
        "```sql\n-- see https://docs.example.com/x\nSELECT 1\n```\n",
        "`my-project.analytics.events.extra`",  # four parts
        "`--flag.a.b`",
    ],
)
def test_table_mentions_skips_files_urls_and_prose(text):
    assert table_mentions(text) == set()


def test_guide_and_eval_import_give_the_same_id():
    pytest.importorskip("sqlglot")
    sql = "SELECT COUNT(*) FROM `my-project.analytics.events`"
    [cover] = importer.eval_tables(sql, "bigquery")
    assert {f"table:{m}" for m in table_mentions(f"```sql\n{sql}\n```\n")} == {cover}
    assert {
        f"table:{m}" for m in table_mentions("Use `my-project.analytics.events`.")
    } == {cover}


# --- the platform guides are looked up on -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cfg", "platforms"),
    [
        ({"sync": {"table_dataset_urn": urn_for("bigquery")}}, ("bigquery", "dbt")),
        ({"sync": {"table_dataset_urn": urn_for("redshift")}}, ("redshift", "dbt")),
        # A dbt warehouse is still looked up on Snowflake too, as before.
        ({"sync": {"table_dataset_urn": urn_for("dbt")}}, ("snowflake", "dbt")),
        # ctx.yaml not shaped as ctx writes it: the defaults, not a crash.
        ({"sync": "bigquery"}, DEFAULT_TABLE_PLATFORMS),
        ({"sync": ["a"]}, DEFAULT_TABLE_PLATFORMS),
        (None, DEFAULT_TABLE_PLATFORMS),
        ({"sync": {"table_dataset_urn": urn_for("snowflake")}}, ("snowflake", "dbt")),
        ({"sync": {}}, ("snowflake", "dbt")),
        ({}, DEFAULT_TABLE_PLATFORMS),
    ],
)
def test_table_platforms_follow_the_repo_warehouse(cfg, platforms):
    assert table_platforms(cfg) == platforms


def test_tenant_exists_asks_on_the_given_platforms():
    asked = []

    class FakeDataHub:
        def existing_tables(self, fqns, platforms=("snowflake", "dbt"), template=None):
            asked.append(tuple(platforms))
            return set(fqns)

    assert tenant_exists(FakeDataHub())({"db.s.accounts"}) == {"db.s.accounts"}
    tenant_exists(FakeDataHub(), ("bigquery", "dbt"))({"my-project.analytics.events"})
    assert asked == [("snowflake", "dbt"), ("bigquery", "dbt")]


def test_existing_tables_builds_urns_on_each_platform():
    from datahub_context.datahub import DataHub

    dh = DataHub.__new__(DataHub)
    sent = []

    def graphql(query, variables):
        sent.extend(variables["u"])
        return {
            "entities": [
                {"urn": u, "exists": True} for u in variables["u"] if "bigquery" in u
            ]
        }

    dh.graphql = graphql  # type: ignore[method-assign]
    found = dh.existing_tables({"my-project.analytics.events"}, ("bigquery", "dbt"))
    assert found == {"my-project.analytics.events"}
    assert sent == [
        "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-project.analytics.events,PROD)",
        "urn:li:dataset:(urn:li:dataPlatform:dbt,my-project.analytics.events,PROD)",
    ]


@pytest.mark.parametrize(
    ("ctx_yaml", "platforms"),
    [
        (
            f"domains: {{}}\nsync:\n  table_dataset_urn: '{urn_for('bigquery')}'\n",
            ("bigquery", "dbt"),
        ),
        ("domains: {}\n", ("snowflake", "dbt")),
    ],
)
def test_cli_import_guides_looks_tables_up_on_the_repo_platform(
    make_repo, monkeypatch, ctx_yaml, platforms
):
    repo = make_repo({"ctx.yaml": ctx_yaml}, "ctx")
    src = make_repo(
        {
            "guides/events.md": "# Events\n\nCount clicks in `my-project.analytics.events`.\n"
        },
        "src",
    )
    asked = []
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())

    def fake(dh, platforms=DEFAULT_TABLE_PLATFORMS, template=None):
        asked.append(tuple(platforms))
        return lambda names: set(names)

    monkeypatch.setattr(importer, "tenant_exists", fake)
    r = CliRunner().invoke(
        main,
        ["import", "guides", "-C", str(repo), "--from", str(src)]
        + ["--source-repo", "example-org/analytics", "--path", "guides"],
    )
    assert r.exit_code == 0, r.output
    assert asked == [platforms]
    page = (repo / "shared/guides/events.md").read_text()
    assert yaml.safe_load(page.split("---\n")[1])["covers"] == [
        "table:my-project.analytics.events"
    ]


def test_cli_import_datahub_looks_tables_up_on_the_repo_platform(
    make_repo, monkeypatch
):
    from datahub_context.datahub import Document

    repo = make_repo(
        {
            "ctx.yaml": f"domains: {{}}\nsync:\n  table_dataset_urn: '{urn_for('bigquery')}'\n"
        },
        "ctx",
    )
    doc = Document(
        urn="urn:li:document:d1",
        title="Event counts",
        text="Count clicks in `my-project.analytics.events`.",
        subtype="Decision",
        platform="urn:li:dataPlatform:datahub",
        state=None,
        backlink=None,
    )

    class FakeDataHub:
        ui = "https://datahub.example.com"

        def documents(self):
            return [doc]

        def document(self, urn):
            return doc if urn == doc.urn else None

    asked = []

    def fake(dh, platforms=DEFAULT_TABLE_PLATFORMS, template=None):
        asked.append(tuple(platforms))
        return lambda names: set(names)

    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: FakeDataHub())
    monkeypatch.setattr(importer, "tenant_exists", fake)
    r = CliRunner().invoke(
        main, ["import", "datahub", "-C", str(repo), "--urn", "urn:li:document:d1"]
    )
    assert r.exit_code == 0, r.output
    assert asked == [("bigquery", "dbt")]


# --- table ids match in any case --------------------------------------------------------------------------------


def test_id_key_folds_only_table_ids():
    assert id_key("table:DB.S.Accounts") == "table:db.s.accounts"
    assert id_key("TABLE:DB.S.ACCOUNTS") == "table:db.s.accounts"
    assert id_key("guide:Orders") == "guide:Orders"
    assert id_key("metric:sales.MAU") == "metric:sales.MAU"


def page(fm: dict, body: str = "Body.\n") -> str:
    return "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body


TABLE_PAGE = page(
    {
        "id": "table:DB.S.Accounts",
        "type": "Table",
        "title": "Accounts",
        "domain": "domain:sales",
        "grain": "one row per account",
    }
)
EVAL = {
    "id": "eval:accounts",
    "question": "How many accounts?",
    "covers": ["table:db.s.accounts"],
}


def sh(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def mixed_case_change(make_repo) -> Path:
    """A table page written `table:DB.S.Accounts` (as `ctx new table` keeps it), an imported eval covering
    `table:db.s.accounts`, and a change to the table page."""
    repo = make_repo(
        {
            "ctx.yaml": "domains:\n  sales: {}\n",
            "domains/sales/tables/DB.S.Accounts.md": TABLE_PAGE,
            "shared/evals/accounts.yaml": yaml.safe_dump(EVAL),
        }
    )
    (repo / "domains/sales/tables/DB.S.Accounts.md").write_text(
        TABLE_PAGE + "Closed accounts stay.\n"
    )
    sh(repo, "commit", "-qam", "change")
    return repo


def test_ctx_test_selects_an_imported_eval_for_a_mixed_case_table_page(
    mixed_case_change, monkeypatch
):
    monkeypatch.chdir(mixed_case_change)
    g = gate.Git(mixed_case_change)
    touched = gate.touched_pages(g, "HEAD~1", "HEAD")
    tables = {t for info in touched.values() for t in info["tables"]}
    assert tables == {"table:DB.S.Accounts"}
    evals, _ = gate.affected_evals(g, "HEAD~1", "HEAD", tables)
    assert [(e["id"], e["overlap"]) for e in evals] == [("eval:accounts", 1)]


def test_ctx_status_uses_the_same_case_insensitive_rule(mixed_case_change):
    pages = Repo(mixed_case_change).pages()
    changed = ["domains/sales/tables/DB.S.Accounts.md"]
    assert affected_evals(pages, changed) == ["eval:accounts"]
    assert untested_pages(pages, changed) == []


def test_a_proposal_pr_names_the_evals_of_a_mixed_case_table(mixed_case_change):
    from datahub_context.proposals.prs import evals_covering

    assert evals_covering(Repo(mixed_case_change), {"table:DB.S.ACCOUNTS"}) == [
        "eval:accounts"
    ]


def test_ctx_new_table_keeps_the_case_people_wrote():
    from datahub_context import new

    path, text = new.build("table", "DB.S.Accounts", "sales", [])
    assert path == "domains/sales/tables/DB.S.Accounts.md"
    assert "id: table:DB.S.Accounts" in text


def test_a_suggested_domain_matches_tables_in_any_case():
    pytest.importorskip("sqlglot")

    class Guide:
        domain = "sales"
        covers = ["table:DB.S.Accounts"]
        fm = {"title": "Accounts"}

    res = importer.import_evals(
        [
            {
                "urn": "urn:li:eval:1",
                "name": "Accounts",
                "question": "How many?",
                "evalType": "SQL",
                "referenceOutputs": [{"output": "SELECT COUNT(*) FROM db.s.accounts"}],
            }
        ],
        [Guide()],
        dialect="snowflake",
    )
    doc = yaml.safe_load(res.files["shared/evals/accounts.yaml"])
    assert doc["suggested_domain"]["domain"] == "domain:sales"


def test_a_canonical_table_page_is_covered_by_an_eval_in_any_case():
    from datahub_context.lint import _relation_findings
    from datahub_context.pages import parse

    table = parse(
        "domains/sales/tables/DB.S.Accounts.md",
        page(
            {
                "id": "table:DB.S.Accounts",
                "type": "Table",
                "title": "Accounts",
                "stage": "canonical",
            }
        ),
    )
    ev = parse("shared/evals/accounts.yaml", yaml.safe_dump(EVAL))
    assert table and ev
    assert not [f for f in _relation_findings([table, ev]) if f.rule == "STG002"]
    assert [f.rule for f in _relation_findings([table]) if f.rule == "STG002"] == [
        "STG002"
    ]


# --- review follow-ups ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "tables"),
    [
        # Names the upper- and lower-case forms always found keep matching, whatever they end in.
        ("Use PROD.AUDIT.LOG for audits.", {"prod.audit.log"}),
        ("Read RAW.GITHUB.ORG.", {"raw.github.org"}),
        ("Read RAW.EVENTS.JSON.", {"raw.events.json"}),
        ("```sql\nSELECT * FROM raw.app.log\n```\n", {"raw.app.log"}),
        ("```sql\nSELECT * FROM raw.github.org\n```\n", {"raw.github.org"}),
        ("Use `PROD.AUDIT.LOG`.", {"prod.audit.log"}),
        # SQL comments right after a name, and a `table:` id as the first heading.
        ("```sql\nSELECT * FROM db.s.orders--comment\n```\n", {"db.s.orders"}),
        ("```sql\nSELECT * FROM db.s.orders/*x*/\n```\n", {"db.s.orders"}),
        ("# table:db.s.accounts\n\nOne row per account.\n", {"db.s.accounts"}),
    ],
)
def test_names_found_before_are_still_found(text, tables):
    assert table_mentions(text) == tables


@pytest.mark.parametrize(
    "text",
    [
        "```sql\nSELECT * FROM my-host.example.com\n```\n",  # hyphenated: the ending filter applies
        "# docs-site.example.org\n",
    ],
)
def test_the_ending_filter_still_drops_new_forms(text):
    assert table_mentions(text) == set()


def test_table_mentions_keep_case_when_asked():
    text = "Use `my-project.Analytics.Events`; also `my-project.analytics.events`."
    assert table_mentions(text, keep_case=True) == {"my-project.Analytics.Events"}
    assert table_mentions(text) == {"my-project.analytics.events"}


@pytest.mark.parametrize(
    ("cfg", "keep"),
    [
        ({"sync": {"table_dataset_urn": urn_for("bigquery")}}, True),
        ({"sync": {"table_dataset_urn": urn_for("redshift")}}, False),
        ({"sync": {"table_dataset_urn": urn_for("postgres")}}, False),
        ({"sync": {"table_dataset_urn": urn_for("databricks")}}, False),
        ({"sync": {"table_dataset_urn": urn_for("BigQuery")}}, True),
        ({"sync": {"table_dataset_urn": urn_for("snowflake")}}, False),
        ({"sync": {"table_dataset_urn": urn_for("dbt")}}, False),
        ({}, False),
        ({"sync": "x"}, False),
    ],
)
def test_only_bigquery_keeps_table_case(cfg, keep):
    from datahub_context.importer import keeps_table_case

    assert keeps_table_case(cfg) is keep


def test_eval_tables_keep_case_when_asked():
    pytest.importorskip("sqlglot")
    sql = "SELECT * FROM `my-project.Analytics.Events` JOIN `my-project.analytics.events` USING (id)"
    assert importer.eval_tables(sql, "bigquery", keep_case=True) == [
        "table:my-project.Analytics.Events"
    ]
    assert importer.eval_tables(sql, "bigquery") == [
        "table:my-project.analytics.events"
    ]


def test_import_evals_keeps_case_and_does_not_repeat_a_must_reference():
    pytest.importorskip("sqlglot")
    res = importer.import_evals(
        [
            {
                "urn": "urn:li:eval:1",
                "name": "Events",
                "question": "How many?",
                "evalType": "SQL",
                "referenceOutputs": [
                    {"output": "SELECT COUNT(*) FROM `my-project.Analytics.Events`"}
                ],
                "conditions": [
                    {
                        "type": "ASSET_REFERENCE",
                        "assetReference": {
                            "mustReference": [
                                "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-project.analytics.events,PROD)",
                                "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-project.Analytics.Users,PROD)",
                            ]
                        },
                    }
                ],
            }
        ],
        [],
        dialect="bigquery",
        keep_case=True,
    )
    doc = yaml.safe_load(res.files["shared/evals/events.yaml"])
    assert doc["covers"] == [
        "table:my-project.Analytics.Events",
        "table:my-project.Analytics.Users",
    ]


def fake_graphql(sent: list, existing: set):
    def graphql(query, variables):
        sent.extend(variables["u"])
        return {
            "entities": [{"urn": u, "exists": u in existing} for u in variables["u"]]
        }

    return graphql


def test_existing_tables_tries_the_name_as_written_then_lower_case():
    from datahub_context.datahub import DataHub

    dh = DataHub.__new__(DataHub)
    sent: list = []
    lower = "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.accounts,PROD)"
    dh.graphql = fake_graphql(sent, {lower})  # type: ignore[method-assign]
    # Returned as DataHub spells it: the lower-case spelling is the one that exists.
    assert dh.existing_tables({"DB.S.Accounts"}, ("snowflake",)) == {"db.s.accounts"}
    assert sent == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,DB.S.Accounts,PROD)",
        lower,
    ]


def test_existing_tables_takes_instance_and_env_from_the_template():
    from datahub_context.datahub import DataHub

    template = "urn:li:dataset:(urn:li:dataPlatform:bigquery,eu.{fqn},DEV)"
    dh = DataHub.__new__(DataHub)
    sent: list = []
    hit = "urn:li:dataset:(urn:li:dataPlatform:bigquery,eu.my-project.Analytics.Events,DEV)"
    dh.graphql = fake_graphql(sent, {hit})  # type: ignore[method-assign]
    found = dh.existing_tables(
        {"my-project.Analytics.Events"}, ("bigquery", "dbt"), template
    )
    assert found == {"my-project.Analytics.Events"}
    assert sent == [
        hit,
        "urn:li:dataset:(urn:li:dataPlatform:dbt,my-project.Analytics.Events,DEV)",
        "urn:li:dataset:(urn:li:dataPlatform:bigquery,eu.my-project.analytics.events,DEV)",
        "urn:li:dataset:(urn:li:dataPlatform:dbt,my-project.analytics.events,DEV)",
    ]


def test_lookup_and_deploy_build_the_same_dataset_urn(make_repo):
    from datahub_context import deploy as dp
    from datahub_context.datahub import dataset_urn, table_dataset_urns

    template = "urn:li:dataset:(urn:li:dataPlatform:bigquery,eu.{fqn},DEV)"
    fqn = "my-project.Analytics.Events"
    assert dp.dataset_urn is dataset_urn
    assert table_dataset_urns(fqn, ("bigquery",), template) == [
        dataset_urn(template, fqn)
    ]


BIGQUERY_DEV = "urn:li:dataset:(urn:li:dataPlatform:bigquery,eu.{fqn},DEV)"


def test_cli_import_guides_keeps_case_and_passes_the_template(make_repo, monkeypatch):
    repo = make_repo(
        {"ctx.yaml": f"domains: {{}}\nsync:\n  table_dataset_urn: '{BIGQUERY_DEV}'\n"},
        "ctx",
    )
    src = make_repo(
        {"guides/events.md": "# Events\n\nCount `my-project.Analytics.Events`.\n"},
        "src",
    )
    asked = []
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())

    def fake(dh, platforms=DEFAULT_TABLE_PLATFORMS, template=None):
        asked.append((tuple(platforms), template))
        return lambda names: set(names)

    monkeypatch.setattr(importer, "tenant_exists", fake)
    r = CliRunner().invoke(
        main,
        ["import", "guides", "-C", str(repo), "--from", str(src)]
        + ["--source-repo", "example-org/analytics", "--path", "guides"],
    )
    assert r.exit_code == 0, r.output
    assert asked == [(("bigquery", "dbt"), BIGQUERY_DEV)]
    page = (repo / "shared/guides/events.md").read_text()
    assert yaml.safe_load(page.split("---\n")[1])["covers"] == [
        "table:my-project.Analytics.Events"
    ]


@pytest.mark.parametrize("ctx_yaml", ["domains: [\n", "sync: bigquery\n"])
def test_cli_import_guides_reads_a_ctx_yaml_it_cannot_use_as_the_defaults(
    make_repo, monkeypatch, ctx_yaml
):
    repo = make_repo({"ctx.yaml": ctx_yaml}, "ctx")
    src = make_repo({"guides/a.md": "# A\n\nUse DB.S.ACCOUNTS.\n"}, "src")
    asked = []
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())

    def fake(dh, platforms=DEFAULT_TABLE_PLATFORMS, template=None):
        asked.append((tuple(platforms), template))
        return lambda names: set(names)

    monkeypatch.setattr(importer, "tenant_exists", fake)
    r = CliRunner().invoke(
        main,
        ["import", "guides", "-C", str(repo), "--from", str(src)]
        + ["--source-repo", "example-org/analytics", "--path", "guides"],
    )
    assert r.exit_code == 0, r.output
    assert asked == [(DEFAULT_TABLE_PLATFORMS, None)]


# --- second review ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "sql", "covers"),
    [
        ("redshift", "SELECT * FROM DB.S.ACCOUNTS", ["table:db.s.accounts"]),
        ("postgres", "SELECT * FROM Db.Public.Accounts", ["table:db.public.accounts"]),
        ("databricks", "SELECT * FROM Main.Sales.Orders", ["table:main.sales.orders"]),
        ("snowflake", "SELECT * FROM DB.S.ACCOUNTS", ["table:db.s.accounts"]),
        (
            "bigquery",
            "SELECT * FROM `my-proj.Analytics.Events`",
            ["table:my-proj.Analytics.Events"],
        ),
    ],
)
def test_cli_import_evals_lower_cases_on_sql_warehouses(
    make_repo, monkeypatch, platform, sql, covers
):
    pytest.importorskip("sqlglot")
    repo = make_repo(
        {"ctx.yaml": f"sync:\n  table_dataset_urn: '{urn_for(platform)}'\n"}, "ctx"
    )

    class FakeDataHub:
        def evals(self):
            return [
                {
                    "urn": "urn:li:eval:1",
                    "name": "Count",
                    "question": "How many?",
                    "evalType": "SQL",
                    "referenceOutputs": [{"output": sql}],
                }
            ]

    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: FakeDataHub())
    r = CliRunner().invoke(main, ["import", "evals", "-C", str(repo)])
    assert r.exit_code == 0, r.output
    doc = yaml.safe_load((repo / "shared/evals/count.yaml").read_text())
    assert doc["covers"] == covers


def test_cli_import_guides_lower_cases_on_redshift(make_repo, monkeypatch):
    repo = make_repo(
        {
            "ctx.yaml": f"domains: {{}}\nsync:\n  table_dataset_urn: '{urn_for('redshift')}'\n"
        },
        "ctx",
    )
    src = make_repo({"guides/a.md": "# A\n\nUse DB.S.ACCOUNTS.\n"}, "src")
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda names: set(names),
    )
    r = CliRunner().invoke(
        main,
        ["import", "guides", "-C", str(repo), "--from", str(src)]
        + ["--source-repo", "example-org/analytics", "--path", "guides"],
    )
    assert r.exit_code == 0, r.output
    page = (repo / "shared/guides/a.md").read_text()
    assert yaml.safe_load(page.split("---\n")[1])["covers"] == ["table:db.s.accounts"]


def test_existing_tables_returns_the_spelling_datahub_has():
    from datahub_context.datahub import DataHub

    dh = DataHub.__new__(DataHub)
    sent: list = []
    have = "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-proj.analytics.events,PROD)"
    dh.graphql = fake_graphql(sent, {have})  # type: ignore[method-assign]
    assert dh.existing_tables({"My-Proj.analytics.events"}, ("bigquery",)) == {
        "my-proj.analytics.events"
    }
    # Both spellings exist: the one written wins.
    sent.clear()
    written = (
        "urn:li:dataset:(urn:li:dataPlatform:bigquery,My-Proj.analytics.events,PROD)"
    )
    dh.graphql = fake_graphql(sent, {have, written})  # type: ignore[method-assign]
    assert dh.existing_tables({"My-Proj.analytics.events"}, ("bigquery",)) == {
        "My-Proj.analytics.events"
    }


def test_covers_use_the_spelling_datahub_has():
    covers = importer.covers_of(
        ["Use `My-Proj.analytics.events`."],
        lambda names: {"my-proj.analytics.events"},
        keep_case=True,
    )
    assert covers == [{"table:my-proj.analytics.events"}]


@pytest.mark.parametrize(
    ("urn", "table"),
    [
        (
            "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-proj.Analytics.Events,PROD)",
            "table:my-proj.Analytics.Events",
        ),
        (
            "urn:li:dataset:(urn:li:dataPlatform:snowflake,DB.S.Accounts,PROD)",
            "table:db.s.accounts",
        ),
        (
            "urn:li:dataset:(urn:li:dataPlatform:dbt,DB.S.Accounts,PROD)",
            "table:db.s.accounts",
        ),
        ("urn:li:dashboard:(looker,x)", None),
    ],
)
def test_table_of_keeps_the_urn_spelling_only_where_datahub_keeps_case(urn, table):
    from datahub_context.datahub import table_of

    assert table_of(urn) == table


def test_an_eval_asset_reference_keeps_the_bigquery_spelling():
    bq = "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-proj.Analytics.Events,PROD)"
    sf = "urn:li:dataset:(urn:li:dataPlatform:snowflake,DB.S.Accounts,PROD)"
    res = importer.import_evals(
        [
            {
                "urn": "urn:li:eval:1",
                "name": "Refs",
                "question": "Which?",
                "evalType": "METADATA",
                "conditions": [
                    {
                        "type": "ASSET_REFERENCE",
                        "assetReference": {"mustReference": [bq, sf]},
                    }
                ],
            }
        ],
        [],
    )
    text = res.files["shared/evals/refs.yaml"]
    doc = yaml.safe_load(text)
    assert doc["covers"] == ["table:my-proj.Analytics.Events", "table:db.s.accounts"]
    assert "table:my-proj.Analytics.Events" in text and "table:db.s.accounts" in text
    assert "my-proj.analytics.events" not in text
