# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What ctx deploy makes of Ossie names and dataset sources: a name with a URN's reserved characters, sources that
are not a plain db.schema.table, and a model in a newer Ossie than this ctx."""

import subprocess
from pathlib import Path

import pytest
import yaml

from datahub_context import deploy as dp
from datahub_context import ir, standard
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.pages import Repo

SNOWFLAKE = "urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)"
BIGQUERY = "urn:li:dataset:(urn:li:dataPlatform:bigquery,{fqn},PROD)"


def _model(
    source: str,
    metric: str = "revenue",
    name: str = "sales_model",
    version: str = "0.3.0.dev0",
) -> str:
    return f"""\
version: "{version}"
name: "{name}"
datasets:
  - name: orders
    source: '{source}'
    fields:
      - {{name: amount, expression: {{dialects: [{{dialect: ANSI_SQL, expression: amount}}]}}}}
metrics:
  - name: "{metric}"
    expression: {{dialects: [{{dialect: ANSI_SQL, expression: SUM(orders.amount)}}]}}
"""


def _repo(
    tmp_path: Path, model: str, template: str | None = SNOWFLAKE, rules: str = ""
) -> Repo:
    root = tmp_path / "r"
    (root / "domains/sales/semantic").mkdir(parents=True)
    (root / "domains/sales/semantic/sales.yaml").write_text(model)
    sync = f"sync:\n  table_dataset_urn: {template}\n" if template else ""
    (root / "ctx.yaml").write_text(
        "profile: {name: context-as-code, version: '0.8', okf: '0.2', ossie: 0.3.0.dev0}\n"
        "domains:\n  sales: {name: Sales, path: domains/sales}\n" + sync + rules
    )
    for args in (
        ("init", "-q", "-b", "main"),
        ("add", "-A"),
        ("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    return Repo(root, ref="HEAD")


def _plan(repo: Repo) -> dict:
    return dp.plan(repo, "example-org/analytics", repo.config(), {})


def test_the_fixture_model_is_valid_ossie():
    assert not list(
        ossie.validator("0.3.0.dev0").iter_errors(yaml.safe_load(_model("db.s.orders")))
    )


def test_a_name_with_a_urns_reserved_characters_is_encoded_in_the_urn(tmp_path):
    g = _plan(
        _repo(
            tmp_path,
            _model("db.s.orders", metric="Revenue (net), adjusted", name="sales (eu)"),
        )
    )
    metric = g["metrics"][0]
    model_urn = (
        "urn:li:semanticModel:(urn:li:dataPlatform:datahub,sales,sales %28eu%29)"
    )
    urn = "urn:li:metric:(urn:li:dataPlatform:datahub,sales,Revenue %28net%29%2C adjusted)"
    # ctx's own references (the metric's model, its certification) name the URNs DataHub's SDK writes.
    assert metric["semantic_model"] == model_urn
    assert metric["certification"]["urn"] == urn
    assert ir.metric_urn("datahub", "sales", metric["id"]) == urn
    # The name people read is unchanged.
    assert metric["name"] == "Revenue (net), adjusted"
    sdk = pytest.importorskip("datahub.sdk.metric")
    from datahub.sdk.semantic_model import SemanticModel

    assert (
        str(
            SemanticModel(
                platform="datahub", path="sales", id="sales (eu)", name="x"
            ).urn
        )
        == model_urn
    )
    written = sdk.Metric(
        platform="datahub",
        path="sales",
        id=metric["id"],
        semantic_model=model_urn,
        name="x",
    )
    assert str(written.urn) == urn


def test_a_plain_name_keeps_its_urn(tmp_path):
    g = _plan(_repo(tmp_path, _model("db.s.orders")))
    assert (
        g["metrics"][0]["certification"]["urn"]
        == "urn:li:metric:(urn:li:dataPlatform:datahub,sales,revenue)"
    )


@pytest.mark.parametrize(
    "source, template, upstream",
    [
        # A BigQuery project id has hyphens, and BigQuery keeps a table name's case.
        (
            "my-proj.Sales.Orders",
            BIGQUERY,
            "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-proj.Sales.Orders,PROD)",
        ),
        # Quotes are removed; case is kept as written. Matching the casing DataHub stores is the table
        # resolver's job, not a guess here.
        (
            '"ANALYTICS"."PUBLIC"."Orders"',
            SNOWFLAKE,
            "urn:li:dataset:(urn:li:dataPlatform:snowflake,ANALYTICS.PUBLIC.Orders,PROD)",
        ),
        (
            "`my-proj`.`sales`.`orders`",
            BIGQUERY,
            "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-proj.sales.orders,PROD)",
        ),
        # A URN's reserved characters in a quoted part are encoded, as in any URN part.
        (
            '"db"."s"."orders(v2)"',
            SNOWFLAKE,
            "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.orders%28v2%29,PROD)",
        ),
    ],
)
def test_a_source_names_its_table(tmp_path, source, template, upstream):
    g = _plan(_repo(tmp_path, _model(source), template))
    assert g["metrics"][0]["upstream_datasets"] == [upstream]


@pytest.mark.parametrize("source", ["s.orders", '"my.db"."s"."orders"'])
def test_a_source_ctx_cannot_resolve_is_reported_not_dropped(tmp_path, source):
    g = _plan(_repo(tmp_path, _model(source)))
    assert g["metrics"][0]["upstream_datasets"] == []
    assert any(
        source in u and "domains/sales/semantic/sales.yaml" in u
        for u in g["unresolved"]
    )


def _findings(repo: Repo) -> list:
    return [f for f in standard.findings(repo) if f.rule and f.rule.startswith("OSS")]


OSS007_ON = "rules: {extends: recommended-2026.11, select: [OSS007]}\n"


def test_a_model_in_a_newer_ossie_is_not_checked_and_says_so(tmp_path):
    found = _findings(
        _repo(tmp_path, _model("db.s.orders", version="0.4.0"), rules=OSS007_ON)
    )
    assert [(f.rule, f.level) for f in found] == [("OSS007", "warning")]
    assert "0.4.0" in found[0].message and "0.3.0.dev0" in found[0].message


def test_without_oss007_a_newer_model_is_still_checked(tmp_path):
    # The frozen preset does not run OSS007, so the model must not pass unchecked and unreported.
    found = _findings(_repo(tmp_path, _model("db.s.orders", version="0.4.0")))
    assert found and all(f.rule == "OSS002" and f.level == "error" for f in found)


def test_a_model_in_a_newer_ossie_is_not_deployed(tmp_path):
    g = _plan(_repo(tmp_path, _model("db.s.orders", version="0.4.0")))
    assert g["metrics"] == []
    assert any("0.4.0" in u and "not deployed" in u for u in g["unresolved"])


def test_a_model_in_an_older_or_unknown_ossie_is_still_an_error(tmp_path):
    for version in ("0.1.0", "latest"):
        found = _findings(
            _repo(tmp_path / version, _model("db.s.orders", version=version))
        )
        assert found and all(f.rule == "OSS002" and f.level == "error" for f in found)
