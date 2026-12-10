# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The intermediate representation (`datahub_context.ir`): standards read their files into entities in DataHub's
model, and reading them needs no acryl-datahub. That `ctx deploy` writes the same entities as before is the
behavior lock's deploy-mcps.json."""

import dataclasses
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from datahub_context import deploy, ir, standard
from datahub_context.pages import Repo

MODEL = """\
version: "0.2.0.dev0"
name: pipeline
datasets:
  - name: accounts
    source: db.s.accounts
metrics:
  - name: open_deals
    expression: {sql: COUNT(accounts.deal_id)}
    custom_extensions:
      - vendor_name: DATAHUB
        data: |
          display_name: Open deals
          owners: [sales@example.com]
  - name: win_rate
    expression: {sql: AVG(accounts.won)}
"""

PAGE = """\
---
type: guide
id: guide:sales/win-rate
title: Win rate
metric:
  name: win_rate
  expression: {sql: AVG(accounts.won)}
---
Defined twice: the model's comes first.
"""

INLINE = """\
---
type: guide
id: guide:sales/arr
title: Annual recurring revenue
owners: [finance@example.com]
metric:
  name: arr
  expression: {sql: SUM(accounts.arr)}
---
What the business counts as recurring.
"""


def _resolve(repo: Repo, unresolved: list[str]) -> ir.Resolve:
    pages = []
    for path in repo.files():
        if path.endswith(".md"):
            fm, body = deploy.split_frontmatter(repo.read(path) or "")
            if fm:
                pages.append(
                    SimpleNamespace(
                        path=path,
                        fm=fm,
                        body=body,
                        id=str(fm.get("id") or ""),
                        domain=repo.layout().domain_at(path),
                    )
                )
    return ir.Resolve(
        platform="datahub",
        owner_repo="example-org/analytics",
        domains=repo.config().get("domains") or {},
        link=lambda p: [[f"https://example.com/{p}", p]],
        domain=lambda d: f"urn:li:domain:{d}" if d else None,
        table=lambda fqn: f"urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)",
        owners=lambda v: sorted(f"urn:li:corpuser:{o}" for o in (v or [])),
        terms=lambda v: [],
        page_tables=lambda fm: [],
        pages=lambda: pages,
        document=lambda page: f"urn:li:document:{page.path}",
        owners_written=lambda path, v: None,
        unresolved=unresolved.append,
    )


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "ctx.yaml").write_text(
        "domains:\n  sales: {name: Sales, path: domains/sales}\n"
    )
    (tmp_path / "domains/sales/semantic").mkdir(parents=True)
    (tmp_path / "domains/sales/semantic/pipeline.yaml").write_text(MODEL)
    (tmp_path / "domains/sales/guides").mkdir(parents=True)
    (tmp_path / "domains/sales/guides/win-rate.md").write_text(PAGE)
    (tmp_path / "domains/sales/guides/arr.md").write_text(INLINE)
    return Repo(tmp_path)


def test_ossie_reads_its_models_and_metrics_into_nodes(repo):
    unresolved: list[str] = []
    nodes = standard.nodes(repo, _resolve(repo, unresolved))
    got = {(n.kind, n.id): n for n in nodes if n.kind != "document"}
    assert sorted(got) == [
        ("metric", "metric:sales.arr"),
        ("metric", "metric:sales.open_deals"),
        ("metric", "metric:sales.win_rate"),
        ("semanticModel", "model:sales.pipeline"),
        ("semanticModel", "model:sales.sales_pages"),
    ]
    assert not unresolved

    model = got["semanticModel", "model:sales.pipeline"]
    assert (
        model.urn == "urn:li:semanticModel:(urn:li:dataPlatform:datahub,sales,pipeline)"
    )
    assert model.origin == ir.Origin(
        "ossie", "domains/sales/semantic/pipeline.yaml", "sales"
    )
    assert model.fields["domain"] == "urn:li:domain:sales"

    deals = got["metric", "metric:sales.open_deals"]
    assert deals.urn == "urn:li:metric:(urn:li:dataPlatform:datahub,sales,open_deals)"
    assert deals.fields["name"] == "Open deals"
    assert deals.fields["owners"] == ["urn:li:corpuser:sales@example.com"]
    assert deals.fields["semantic_model"] == model.urn
    assert deals.fields["upstream_datasets"] == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.accounts,PROD)"
    ]

    # A metric defined in a model and on a page is read where it is first found: the model.
    assert (
        got["metric", "metric:sales.win_rate"].origin.path
        == "domains/sales/semantic/pipeline.yaml"
    )

    # An inline metric belongs to its domain's model of page metrics, and its page is its origin.
    arr = got["metric", "metric:sales.arr"]
    assert arr.origin == ir.Origin("ossie", "domains/sales/guides/arr.md", "sales")
    assert (
        arr.fields["semantic_model"]
        == got["semanticModel", "model:sales.sales_pages"].urn
    )
    assert arr.fields["name"] == "Annual recurring revenue"
    assert arr.fields["owners"] == ["urn:li:corpuser:finance@example.com"]


def test_okf_reads_each_page_into_a_document_with_its_links_as_ctx_ids(repo, tmp_path):
    (tmp_path / "domains/sales/guides/pipeline.md").write_text(
        "---\ntype: guide\nid: guide:sales/pipeline\ntitle: Pipeline\n"
        "related: [guide:sales/arr, metric:sales.arr]\n"
        "related_assets: urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.accounts,PROD)\n"
        "covers: table:db.s.accounts\nglossary_terms: [Revenue]\ndefines: metric:sales.win_rate\n---\nBody.\n"
    )
    repo = Repo(tmp_path)
    docs = {
        n.origin.path: n
        for n in standard.implementation("okf").nodes(repo, _resolve(repo, []))
    }
    assert sorted(docs) == [
        "domains/sales/guides/arr.md",
        "domains/sales/guides/pipeline.md",
        "domains/sales/guides/win-rate.md",
    ]
    page = docs["domains/sales/guides/pipeline.md"]
    assert (page.kind, page.id, page.urn) == (
        "document",
        "guide:sales/pipeline",
        "urn:li:document:domains/sales/guides/pipeline.md",
    )
    assert page.origin == ir.Origin("okf", "domains/sales/guides/pipeline.md", "sales")
    # Assets outside the repo are resolved as the page is read (its tables by the target, here none).
    assert page.fields["related_assets"] == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.accounts,PROD)"
    ]
    # Pages and metrics stay ctx ids, `defines` last.
    assert page.fields["links"] == [
        ["related", "guide:sales/arr"],
        ["related", "metric:sales.arr"],
        ["covers", "table:db.s.accounts"],
        ["defines", "metric:sales.win_rate"],
    ]
    assert page.fields["terms"] == []  # the test target names no terms
    assert page.fields["domain"] == "urn:li:domain:sales"
    assert docs["domains/sales/guides/arr.md"].fields["owners"] == [
        "urn:li:corpuser:finance@example.com"
    ]


def test_a_table_page_relates_its_own_table_when_the_target_names_it(repo, tmp_path):
    (tmp_path / "domains/sales/tables").mkdir()
    (tmp_path / "domains/sales/tables/accounts.md").write_text(
        "---\ntype: table\nid: table:db.s.accounts\ntitle: Accounts\n---\nOne row per account.\n"
    )
    repo = Repo(tmp_path)
    at = _resolve(repo, [])
    path = "domains/sales/tables/accounts.md"

    def related(at: ir.Resolve) -> list[str]:
        nodes = standard.implementation("okf").nodes(repo, at)
        return next(n for n in nodes if n.origin.path == path).fields["related_assets"]

    assert related(at) == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.accounts,PROD)"
    ]
    # A table the target cannot name is left out (the target reports it), never an empty URN.
    assert related(dataclasses.replace(at, table=lambda fqn: None)) == []


def test_a_repo_without_an_ontology_has_no_rdf_nodes(repo):
    assert standard.implementation("rdf").nodes(repo, _resolve(repo, [])) == []


def test_reading_nodes_needs_no_acryl_datahub(repo):
    code = textwrap.dedent(
        """
        import sys
        sys.modules["datahub"] = None  # any import of acryl-datahub fails
        from datahub_context import deploy
        from datahub_context.pages import Repo
        print(" ".join(deploy.metric_urns(Repo(sys.argv[1]), {})))
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", code, str(repo.path)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert out == [
        f"urn:li:metric:(urn:li:dataPlatform:datahub,sales,{m})"
        for m in ("arr", "open_deals", "win_rate")
    ]


def test_the_datahub_target_names_what_it_cannot_write(repo, monkeypatch):
    with pytest.raises(ValueError, match="cannot write a dataContract"):
        deploy._entity("dataContract", {})
    odd = ir.Node(
        "dataContract",
        "urn:li:dataContract:x",
        "contract:x",
        {},
        ir.Origin("odcs", "c.yaml", None),
    )
    monkeypatch.setattr(standard, "nodes", lambda repo, at: [odd])
    with pytest.raises(
        ValueError, match=r"cannot write a dataContract \(odcs: c.yaml\)"
    ):
        deploy.plan(repo, "example-org/analytics", repo.config(), {})
