# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import re
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from datahub_context import migrate, scaffold, standard, standards
from datahub_context.cli import main
from datahub_context.pages import Repo

GUIDE = "---\nid: guide:g\ntype: Guide\ntitle: G\ndescription: d\n---\n\nUse the orders table.\n"
MODEL = {
    "version": standards.OSSIE_VERSION,
    "name": "Orders",
    # A model's metric reads the fields its datasets declare (Ossie name resolution; OSS006).
    "datasets": [
        {
            "name": "orders",
            "source": "db.s.orders",
            "fields": [{"name": "amount", "expression": {"sql": "amount"}}],
        }
    ],
    "metrics": [
        {
            "name": "revenue",
            "expression": {
                "dialects": [
                    {"dialect": "ANSI_SQL", "expression": "SUM(orders.amount)"}
                ]
            },
        }
    ],
}


def write(root: Path, files: dict[str, str]) -> Repo:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return Repo(root)


def messages(found) -> list[tuple[str, str, str]]:
    return [(f.path, f.level, f.message) for f in found]


def test_every_concept_needs_a_type(tmp_path):
    repo = write(
        tmp_path,
        {
            "shared/guides/g.md": GUIDE,
            "README.md": "# Readme\n",
            "shared/notes.md": "---\ntitle: no type\n---\n\nx\n",
            "shared/broken.md": "---\ntype: Guide\n",
            ".github/PULL_REQUEST_TEMPLATE.md": "# not in the bundle\n",
        },
    )
    found = messages(standards.okf_findings(repo))
    assert [(p, lvl) for p, lvl, _ in found] == [
        ("README.md", "error"),
        ("shared/broken.md", "error"),
        ("shared/notes.md", "error"),
    ]
    assert "OKF §4.1" in found[0][2]


def test_index_and_log_are_reserved(tmp_path):
    repo = write(
        tmp_path,
        {
            "index.md": '---\nokf_version: "0.2"\n---\n\n# Readme\n',
            "domains/sales/index.md": "---\nid: domain:sales\ntype: Domain\n---\n\n# Sales\n",
            "domains/sales/log.md": "# Log\n",
        },
    )
    found = messages(standards.okf_findings(repo))
    assert [(p, lvl) for p, lvl, _ in found] == [("domains/sales/index.md", "error")]
    assert "ctx migrate okf" in found[0][2]


def test_trust_and_lifecycle_take_okf_shapes(tmp_path):
    fm = {
        "type": "Guide",
        "status": "accepted",
        "stale_after": "90d",
        "verified": [{"by": "human:ana", "at": "2026-10-01T00:00:00Z"}, {"by": "ana"}],
        "generated": {"by": "Claude", "at": "2026-10-01T00:00:00Z"},
    }
    repo = write(
        tmp_path, {"shared/guides/g.md": "---\n" + yaml.safe_dump(fm) + "---\n"}
    )
    found = messages(standards.okf_findings(repo))
    assert [lvl for _, lvl, _ in found] == ["error", "error", "error", "warning"]
    assert [m.split(":")[0] for _, _, m in found] == [
        "status",
        "stale_after",
        "verified",
        "actor 'Claude' does not follow OKF's convention",
    ]
    ok = {
        "type": "Guide",
        "status": "stable",
        "verified": {"by": "process:nightly", "at": "2026-10-01T00:00:00+00:00"},
    }
    repo = write(
        tmp_path, {"shared/guides/g.md": "---\n" + yaml.safe_dump(ok) + "---\n"}
    )
    assert standards.okf_findings(repo) == []


def test_semantic_models_are_apache_ossie(tmp_path):
    bad = {k: v for k, v in MODEL.items() if k != "datasets"}
    repo = write(
        tmp_path,
        {
            "semantic/orders.yaml": yaml.safe_dump(MODEL),
            "domains/sales/semantic/bad.yaml": yaml.safe_dump(bad),
            "domains/sales/semantic/broken.json": "{",
            "semantic/README.md": "---\ntype: Readme\n---\n",
        },
    )
    found = messages(standards.ossie_findings(repo))
    assert [(p, lvl) for p, lvl, _ in found] == [
        ("domains/sales/semantic/bad.yaml", "error"),
        ("domains/sales/semantic/broken.json", "error"),
    ]
    assert "'datasets' is a required property" in found[0][2]


INLINE = """---
id: guide:revenue
type: Guide
title: Revenue
description: How to count revenue.
defines: [metric:sales.revenue]
metric:
{block}
---

Revenue.
"""


def rules(found) -> list[tuple[str, str]]:
    return [(f.path, f.rule) for f in found]


def test_an_inline_metric_is_one_ossie_metric(tmp_path):
    ok = "  name: revenue\n  expression: {sql: SUM(orders.amount)}\n  ai_context: {synonyms: [sales]}"
    repo = write(
        tmp_path,
        {
            "domains/sales/guides/revenue.md": INLINE.format(block=ok),
            # A DataHub-shaped block: not an Ossie Metric.
            "domains/sales/guides/shaped.md": INLINE.format(
                block="  sql: SELECT SUM(amount) FROM orders\n  dialect: snowflake"
            )
            .replace("guide:revenue", "guide:shaped")
            .replace("sales.revenue", "sales.shaped"),
            # Valid Ossie, but named for a metric the page does not define.
            "domains/sales/guides/misnamed.md": INLINE.format(
                block="  name: margin\n  expression: {sql: SUM(orders.margin)}"
            )
            .replace("guide:revenue", "guide:misnamed")
            .replace("sales.revenue", "sales.other"),
        },
    )
    found = standards.metric_findings(repo)
    assert sorted(set(rules(found))) == [
        ("domains/sales/guides/misnamed.md", "OSS003"),
        ("domains/sales/guides/shaped.md", "OSS003"),
    ]
    assert any("'name' is a required property" in f.message for f in found)


def test_datahub_extension_parses_and_a_metric_has_one_home(tmp_path):
    model = {
        **MODEL,
        "datasets": [
            {
                **MODEL["datasets"][0],
                "custom_extensions": [
                    {"vendor_name": "DATAHUB", "data": "platform: snowflake"}
                ],
            }
        ],
        "metrics": [
            {
                **MODEL["metrics"][0],
                "custom_extensions": [
                    {"vendor_name": "DATAHUB", "data": "owner: ana@example.com"}
                ],
            }
        ],
    }
    inline = "  name: revenue\n  expression: {sql: SUM(orders.amount)}"
    repo = write(
        tmp_path,
        {
            "domains/sales/semantic/orders.yaml": yaml.safe_dump(model),
            "domains/sales/guides/revenue.md": INLINE.format(block=inline),
        },
    )
    found = standards.metric_findings(repo)
    assert sorted(rules(found)) == [
        ("domains/sales/guides/revenue.md", "DEF002"),
        ("domains/sales/semantic/orders.yaml", "OSS004"),
    ]
    assert "unknown key 'owner'" in next(f.message for f in found if f.rule == "OSS004")


def test_ontology_parses_as_turtle(tmp_path):
    repo = write(
        tmp_path,
        {
            "ontology/core.ttl": "@prefix ex: <http://e/> .\nex:A a ex:B .\n",
            "ontology/bad.ttl": "nope",
        },
    )

    def parse(text: str) -> None:
        if not text.startswith("@prefix"):
            raise ValueError("bad syntax\nat line 1")

    assert messages(standards.rdf_findings(repo, parse)) == [
        ("ontology/bad.ttl", "error", "not valid Turtle: bad syntax")
    ]
    assert [lvl for _, lvl, _ in messages(standards.rdf_findings(repo, None))] in (
        ["warning"],
        ["error"],
    )


def test_rdflib_parses_real_turtle(tmp_path):
    pytest.importorskip("rdflib")
    repo = write(
        tmp_path,
        {
            "ontology/core.ttl": "@prefix ex: <http://e/> .\nex:A a ex:B .\n",
            "ontology/bad.ttl": "ex:A a",
        },
    )
    assert [p for p, _, _ in messages(standards.rdf_findings(repo))] == [
        "ontology/bad.ttl"
    ]


def test_profile_names_ossie_not_osi(tmp_path):
    repo = write(
        tmp_path,
        {"ctx.yaml": "profile:\n  version: '0.6'\n  okf: '0.2'\n  osi: '0.1'\n"},
    )
    found = messages(standards.profile_findings(repo))
    assert [(lvl, m.split(";")[0]) for _, lvl, m in found] == [
        ("error", "profile.osi: OSI is now Apache Ossie"),
        ("warning", "profile 0.6"),
    ]


def test_a_new_repo_conforms_to_every_standard(tmp_path):
    opts = scaffold.InitOptions(
        project="Acme",
        domains=[scaffold.parse_domain("sales:Sales")],
        standards=("ossie", "rdf"),
    )
    files = scaffold.build(opts)
    files["semantic/orders.yaml"] = yaml.safe_dump(MODEL)
    repo = write(tmp_path, files)
    assert messages(standards.findings(repo)) == []
    assert files["index.md"].startswith('---\nokf_version: "0.2"\n---\n')
    assert "* [Sales](domain.md)" in files["domains/sales/index.md"]
    assert yaml.safe_load(files["ctx.yaml"])["profile"] == {
        "name": "context-as-code",
        "version": "0.8",
        "okf": "0.2",
        "ossie": standards.OSSIE_VERSION,
        "rdf": "1.1",
    }


def test_migrate_okf_brings_a_0_6_repo_to_conformance(tmp_path):
    old = {
        "ctx.yaml": "profile:\n  name: context-as-code\n  version: '0.6'\n  okf: '0.2'\n  osi: '0.1'\nproject: Acme\n",
        "README.md": "# Acme context\n\nHello.\n",
        "domains/sales/index.md": "---\nid: domain:sales\ntype: Domain\ntitle: Sales\nowners: [ana]\n---\n\n# Sales\n",
        "domains/sales/guides/orders.md": "---\nid: guide:orders\ntype: Guide\nname: Orders\ndescription: d\n---\n\nUse it.\n",
        "domains/sales/tables/orders.md": "---\nid: table:db.s.orders\ntype: Table\ntitle: orders\ndomain: domain:sales\n"
        "grain: one row per order\nstatus: curated\n---\n",
        "shared/decisions/adr-1.md": "---\nid: decision:adr-1\ntype: Decision\ntitle: One\nstatus: accepted\n---\n",
    }
    repo = write(tmp_path, old)
    assert standards.findings(repo)
    changed = migrate.okf(tmp_path)
    assert "domains/sales/domain.md" in changed and "index.md" in changed
    assert standards.findings(repo) == []
    assert (tmp_path / "domains/sales/domain.md").read_text() == old[
        "domains/sales/index.md"
    ]
    assert (
        "title: Orders\n" in (tmp_path / "domains/sales/guides/orders.md").read_text()
    )
    assert (
        "decision_status: accepted\n"
        in (tmp_path / "shared/decisions/adr-1.md").read_text()
    )
    assert (
        "status: stable\n" in (tmp_path / "domains/sales/tables/orders.md").read_text()
    )
    assert (
        (tmp_path / "README.md")
        .read_text()
        .startswith('---\ntype: Readme\ntitle: "Acme context"\n---\n\n# Acme')
    )
    assert f"ossie: {standards.OSSIE_VERSION}\n" in (tmp_path / "ctx.yaml").read_text()
    assert migrate.okf(tmp_path) == []  # idempotent


def test_ctx_check_reports_standards(tmp_path):
    write(
        tmp_path, {"shared/guides/g.md": GUIDE, "shared/notes.md": "# no frontmatter\n"}
    )
    run = CliRunner().invoke(main, ["check", "--repo", str(tmp_path)])
    assert run.exit_code == 1
    assert "error OKF001" in run.output and "shared/notes.md" in run.output


def test_spec_matches_the_code():
    """SPEC.md is the contract others build on: its versions, rules and exit codes are the code's."""
    from datahub_context import output
    from datahub_context.rules import RULES

    spec = (Path(__file__).parent.parent / "SPEC.md").read_text(encoding="utf-8")
    assert f"profile {standards.PROFILE_VERSION}" in spec
    assert f"`{output.SCHEMA}`" in spec
    for name, version in standard.pins([m.name for m in standard.choosable()]).items():
        assert version in spec, name
    for code in (
        output.EXIT_OK,
        output.EXIT_FINDINGS,
        output.EXIT_USAGE,
        output.EXIT_ENV,
        output.EXIT_INCONCLUSIVE,
    ):
        assert f"| {code} |" in spec
    # Every rule is in the table, as itself or inside a range like OKF001–OKF008.
    ranges = [
        (m[0][:3], int(m[0][3:6]), int(m[1][3:6]))
        for m in re.findall(r"([A-Z]{3}\d{3})–([A-Z]{3}\d{3})", spec)
    ]
    missing = [
        r
        for r in RULES
        if r not in spec
        and not any(r[:3] == p and lo <= int(r[3:]) <= hi for p, lo, hi in ranges)
    ]
    assert not missing, missing
