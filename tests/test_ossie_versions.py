# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Ossie 0.3.0.dev0 and the 0.2.0.dev0 repos earlier ctx wrote: each model is checked against the version it
declares, ctx reads both extension shapes, `ctx new` writes the pinned version, and `ctx upgrade` moves a repo
over without touching the lines it need not change."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from datahub_context import migrate, scaffold
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.builtin.standards.ossie import text as ossie_text
from datahub_context.builtin.standards.ossie import upgrade as up
from datahub_context.cli import main
from datahub_context.pages import Repo

LEGACY = """# An Apache Ossie 0.2.0.dev0 semantic model. ctx check validates it.
# Revenue metrics.
version: "0.2.0.dev0"
name: revenue
datasets:
  - name: accounts
    source: db.s.accounts
    custom_extensions:
      - vendor_name: DATAHUB
        data: 'urn: "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.accounts,PROD)"'
metrics:
  - name: arr
    # The measure.
    expression:
      sql: SUM(accounts.arr)
    custom_extensions:
    # What DataHub needs.
    - vendor_name: OTHER_TOOL
      data: '{"folder": "finance"}'
    - vendor_name: DATAHUB
      data: |
        display_name: ARR
        owners: [ana@example.com]
        verified: {by: "human:ana", at: 2026-11-20T10:00:00Z}
custom_extensions:
  - {vendor_name: DATAHUB, data: "glossary_terms: [revenue.arr]"}
"""

PAGE = """---
id: guide:mrr
type: Guide
title: MRR
description: d
domain: domain:revenue
defines: [metric:revenue.mrr]
metric:
  name: mrr
  expression: {sql: SUM(accounts.mrr)}
  custom_extensions:
    - vendor_name: DATAHUB
      data: |
        display_name: MRR
---

MRR.
"""


def ctx(*args: str):
    return CliRunner().invoke(main, list(args))


def _extensions(doc: dict) -> list:
    """Every DATAHUB extension's data in a model, as ctx reads it."""
    objs = [doc, *doc.get("datasets", []), *doc.get("metrics", [])]
    return [
        ossie.extension(o, "metric" if "expression" in o else "dataset")[0]
        for o in objs[1:]
    ] + [ossie.extension(doc, "model")[0]]


def test_a_legacy_model_moves_to_0_3_keeping_its_other_lines():
    new = up.upgrade_model(LEGACY, "semantic/revenue.yaml")
    assert '\nversion: "0.3.0.dev0"\n' in new and "custom_extensions" not in new
    assert new.startswith(
        "# An Apache Ossie 0.3.0.dev0 semantic model. ctx check validates it.\n"
    )
    # Comments and the lines around the extensions stay as they were.
    for kept in (
        "# Revenue metrics.",
        "    # The measure.",
        "    # What DataHub needs.",
        "      sql: SUM(accounts.arr)",
    ):
        assert kept in new.split("\n")
    doc = yaml.safe_load(new)
    assert not list(ossie.validator("0.3.0.dev0").iter_errors(doc))
    assert list(ossie.validator("0.3.0.dev0").iter_errors(yaml.safe_load(LEGACY)))
    # DataHub reads the same metadata; another vendor's JSON string becomes its object; the stamp's time its text.
    assert (
        _extensions(doc)
        == _extensions(yaml.safe_load(LEGACY))[:1]
        + [
            {
                **_extensions(yaml.safe_load(LEGACY))[1],
                "verified": {"by": "human:ana", "at": "2026-11-20T10:00:00Z"},
            }
        ]
        + _extensions(yaml.safe_load(LEGACY))[2:]
    )
    assert doc["metrics"][0]["nonportable_extensions"][0]["data"] == {
        "folder": "finance"
    }
    assert up.upgrade_model(new, "semantic/revenue.yaml") == new  # idempotent


def test_a_model_ctx_cannot_rewrite_in_place_is_refused():
    opaque = LEGACY.replace("""'{"folder": "finance"}'""", "opaque-blob")
    with pytest.raises(up.NotUpgradable, match="OTHER_TOOL"):
        up.upgrade_model(opaque, "semantic/revenue.yaml")


def test_a_json_model_moves_whole():
    doc = yaml.safe_load(LEGACY)
    out = json.loads(up.upgrade_model(json.dumps(doc), "semantic/revenue.json"))
    assert out["version"] == "0.3.0.dev0" and "custom_extensions" not in json.dumps(out)
    assert not list(ossie.validator("0.3.0.dev0").iter_errors(out))


def test_an_inline_metric_moves_and_the_page_keeps_its_text():
    new = up.upgrade_page(PAGE)
    assert "nonportable_extensions:" in new and new.endswith("---\n\nMRR.\n")
    fm = yaml.safe_load(new.split("---\n")[1])
    assert fm["metric"]["nonportable_extensions"][0]["data"] == {"display_name": "MRR"}
    assert not list(ossie.metric_validator("0.3.0.dev0").iter_errors(fm["metric"]))


@pytest.fixture
def legacy_repo(tmp_path: Path) -> Path:
    """A repo as earlier ctx wrote it: profile.ossie 0.2.0.dev0, a 0.2.0.dev0 model and an inline metric."""
    opts = scaffold.InitOptions(
        project="Acme",
        domains=[scaffold.parse_domain("revenue:Revenue")],
        standards=("ossie", "rdf"),
    )
    root = tmp_path / "acme"
    scaffold.write(root, scaffold.build(opts))
    cfg = root / "ctx.yaml"
    cfg.write_text(
        cfg.read_text().replace(f"ossie: {ossie.OSSIE_VERSION}", "ossie: 0.2.0.dev0")
    )
    (root / "domains/revenue/semantic").mkdir(parents=True, exist_ok=True)
    (root / "domains/revenue/semantic/revenue.yaml").write_text(LEGACY)
    (root / "domains/revenue/guides").mkdir(parents=True, exist_ok=True)
    (root / "domains/revenue/guides/mrr.md").write_text(PAGE)
    migrate.write_indexes(root)
    return root


def errors(root: Path) -> list[dict]:
    r = ctx("check", "-C", str(root), "--json")
    return [f for f in json.loads(r.output)["findings"] if f["level"] == "error"]


def test_a_legacy_repo_keeps_checking_clean_and_writing_its_version(legacy_repo):
    assert errors(legacy_repo) == []
    r = ctx(
        "new",
        "metric",
        "seats",
        "--domain",
        "revenue",
        "--model",
        "revenue",
        "-C",
        str(legacy_repo),
        "--json",
    )
    assert json.loads(r.output)["ok"]
    doc = yaml.safe_load(
        (legacy_repo / "domains/revenue/semantic/revenue.yaml").read_text()
    )
    assert "custom_extensions" in doc["metrics"][-1] and errors(legacy_repo) == []
    # A new model follows the pin too.
    ctx(
        "new",
        "semantic-model",
        "usage",
        "--domain",
        "revenue",
        "--metric",
        "logins",
        "-C",
        str(legacy_repo),
    )
    usage = yaml.safe_load(
        (legacy_repo / "domains/revenue/semantic/usage.yaml").read_text()
    )
    # Its one-table metric stays on the model: source.<column> on a dataset's metric is 0.3.0.dev0's.
    assert (
        usage["version"] == "0.2.0.dev0"
        and "custom_extensions" in usage["metrics"][0]
        and "metrics" not in usage["datasets"][0]
    )
    text = (legacy_repo / "domains/revenue/semantic/usage.yaml").read_text()
    assert "source.<column>" not in text and errors(legacy_repo) == []


def test_a_0_3_model_in_a_legacy_repo_is_checked_as_0_3(legacy_repo):
    (legacy_repo / "semantic").mkdir(exist_ok=True)
    (legacy_repo / "semantic/company.yaml").write_text(
        up.upgrade_model(LEGACY.replace("revenue", "company"), "x.yaml")
    )
    assert errors(legacy_repo) == []


def test_ctx_upgrade_moves_the_repo_and_its_pin(legacy_repo):
    notes: list[dict[str, str]] = []
    changed = migrate.upgrade(legacy_repo, notes=notes)
    assert {
        "domains/revenue/semantic/revenue.yaml",
        "domains/revenue/guides/mrr.md",
        "ctx.yaml",
    } <= set(changed)
    assert f"ossie: {ossie.OSSIE_VERSION}" in (legacy_repo / "ctx.yaml").read_text()
    assert (
        "custom_extensions"
        not in (legacy_repo / "domains/revenue/semantic/revenue.yaml").read_text()
    )
    assert (
        not [n for n in notes if "Ossie" in n["detail"]] and errors(legacy_repo) == []
    )
    assert not {"domains/revenue/semantic/revenue.yaml"} & set(
        migrate.upgrade(legacy_repo)
    )


def test_ctx_upgrade_leaves_ossie_alone_when_one_file_cannot_move(legacy_repo):
    model = legacy_repo / "domains/revenue/semantic/revenue.yaml"
    model.write_text(LEGACY.replace("""'{"folder": "finance"}'""", "opaque-blob"))
    before = (
        model.read_text(),
        (legacy_repo / "domains/revenue/guides/mrr.md").read_text(),
    )
    notes: list[dict[str, str]] = []
    migrate.upgrade(legacy_repo, notes=notes)
    assert (
        model.read_text(),
        (legacy_repo / "domains/revenue/guides/mrr.md").read_text(),
    ) == before
    assert "ossie: 0.2.0.dev0" in (legacy_repo / "ctx.yaml").read_text()
    (note,) = [n for n in notes if "Ossie" in n["detail"]]
    assert "revenue.yaml" in note["detail"] and "OTHER_TOOL" in note["detail"]
    assert errors(legacy_repo) == []


def test_upgrade_declares_the_fields_a_model_metric_reads():
    """Ossie resolves `<dataset>.<name>` in a model's metric as the dataset's field; 0.2.0.dev0 models read the
    table's column. The upgrade declares each as the column of the same name, so the metric means what it did."""
    new = up.upgrade_model(LEGACY, "semantic/revenue.yaml")
    doc = yaml.safe_load(new)
    assert doc["datasets"][0]["fields"] == [
        {"name": "arr", "expression": {"sql": "arr"}}
    ]
    assert ossie.undeclared_fields(doc) == []
    # Added after the dataset's own lines, which stay.
    lines = new.split("\n")
    assert lines.index("    fields:") > lines.index("    source: db.s.accounts")
    js = json.loads(up.upgrade_model(json.dumps(yaml.safe_load(LEGACY)), "m.json"))
    assert js["datasets"][0]["fields"] == doc["datasets"][0]["fields"]


ROOT_METRIC = """version: "0.3.0.dev0"
name: billing
datasets:
  - name: accounts
    source: db.s.accounts
    metrics:
      - name: seats
        expression: {sql: SUM(source.seats)}
metrics:
  - name: arr
    expression: {sql: "SUM(accounts.arr_usd) / AGG(accounts.seats)"}
"""


def test_a_model_metric_that_reads_an_undeclared_field_is_an_opt_in_warning(
    legacy_repo,
):
    (legacy_repo / "semantic").mkdir(exist_ok=True)
    (legacy_repo / "semantic/billing.yaml").write_text(ROOT_METRIC)
    before = ctx("check", "-C", str(legacy_repo), "--json")
    assert "OSS006" not in {f["rule"] for f in json.loads(before.output)["findings"]}
    cfg = legacy_repo / "ctx.yaml"
    doc = yaml.safe_load(cfg.read_text())
    doc.setdefault("rules", {}).setdefault("select", []).append("OSS006")
    cfg.write_text(yaml.safe_dump(doc, sort_keys=False))
    r = ctx("check", "-C", str(legacy_repo), "--json")
    (hit,) = [
        f
        for f in json.loads(r.output)["findings"]
        if f["rule"] == "OSS006" and f["path"] == "semantic/billing.yaml"
    ]
    # AGG(accounts.seats) reads the dataset's metric; only the column is reported.
    assert hit["level"] == "warning" and "accounts.arr_usd" in hit["message"]


def test_a_dataset_metric_is_read_like_a_model_metric(legacy_repo):
    """A model from another Ossie tool may keep its metrics on its datasets: ctx gives them ids, one home each,
    and publishes them."""
    (legacy_repo / "semantic").mkdir(exist_ok=True)
    (legacy_repo / "semantic/billing.yaml").write_text(ROOT_METRIC)
    r = Repo(legacy_repo)
    (m,) = [
        m
        for m in ossie.models(r.files(), r.read, r.layout())
        if m.path == "semantic/billing.yaml"
    ]
    assert [(x["name"], d and d["name"]) for x, d in ossie.metrics_of(m.doc)] == [
        ("arr", None),
        ("seats", "accounts"),
    ]
    found = ossie.model_metric(ROOT_METRIC, "semantic/billing.yaml", "seats")
    assert found and [d["name"] for d in found[1]] == ["accounts"]
    # A second home for metric:seats is refused, as for a model's own metric.
    r2 = ctx("new", "metric", "seats", "--conformed", "-C", str(legacy_repo))
    assert r2.exit_code == 1 and "semantic/billing.yaml" in r2.output


TWO = """datasets:
  - name: a  # first
    source: db.s.a
    fields:
      - {name: id, expression: {sql: id}}
    # a's note
    description: A
  - name: b
    source: db.s.b
    fields: []

# Model metrics.
metrics: []
"""


@pytest.mark.parametrize(
    ("index", "key", "expect"),
    [
        (0, "fields", ["id", "x"]),
        (1, "fields", ["x"]),
        (1, "metrics", ["x"]),
    ],
)
def test_items_join_a_dataset_where_they_belong_and_nothing_else_moves(
    index, key, expect
):
    out = ossie_text.append_under_dataset(
        TWO, index, key, ["- name: x\n  expression: {sql: x}"]
    )
    before, after = yaml.safe_load(TWO), yaml.safe_load(out)
    assert [f["name"] for f in after["datasets"][index][key]] == expect
    after["datasets"][index][key] = before["datasets"][index].get(key) or []
    if not before["datasets"][index].get(key) and key not in before["datasets"][index]:
        del after["datasets"][index][key]
    assert after == before
    assert all(line in out.split("\n") for line in TWO.split("\n") if "[]" not in line)


def test_a_flow_style_dataset_list_is_not_extended_in_place():
    with pytest.raises(ossie_text.NotInPlace):
        ossie_text.append_under_dataset(
            "datasets: [{name: a}]\n", 0, "fields", ["- name: x"]
        )


COMMENTED = """version: 0.2.0.dev0  # pinned by the analytics team
name: revenue
datasets:
  - name: accounts
    source: db.s.accounts
metrics:
  - name: arr
    expression: {sql: SUM(accounts.arr)}
    custom_extensions:
      - vendor_name: DATAHUB
        data: |
          # Reviewed with finance in Q3.
          display_name: "ARR: annual"
          owners:
            - ana@example.com   # lead
          verified: {by: "human:ana", at: 2026-11-20T10:00:00Z}
      - vendor_name: OTHER_TOOL
        data: '{"folder": "finance"}'  # the folder it shows in
"""


def test_upgrade_keeps_the_comments_and_layout_a_person_wrote_in_data():
    new = up.upgrade_model(COMMENTED, "semantic/revenue.yaml")
    lines = new.split("\n")
    # The version line keeps its quoting and comment; the data keeps every line, its stamp's time now quoted.
    assert lines[0] == "version: 0.3.0.dev0  # pinned by the analytics team"
    for kept in (
        "          # Reviewed with finance in Q3.",
        '          display_name: "ARR: annual"',
        "            - ana@example.com   # lead",
        '          verified: {by: "human:ana", at: "2026-11-20T10:00:00Z"}',
        "        data:  # the folder it shows in",
    ):
        assert kept in lines
    doc = yaml.safe_load(new)
    assert not list(ossie.validator("0.3.0.dev0").iter_errors(doc))
    assert doc["metrics"][0]["nonportable_extensions"][0]["data"]["verified"] == {
        "by": "human:ana",
        "at": "2026-11-20T10:00:00Z",
    }
    assert up.upgrade_model(new, "semantic/revenue.yaml") == new


def test_upgrade_refuses_rather_than_drop_a_comment_it_cannot_keep():
    # A folded string reads as one line, so its lines cannot become the mapping, and its comment would be lost.
    folded = LEGACY.replace(
        "      data: |\n        display_name: ARR\n        owners: [ana@example.com]\n"
        '        verified: {by: "human:ana", at: 2026-11-20T10:00:00Z}\n',
        "      data: >\n        {display_name: ARR}  # finance's name\n",
    )
    assert folded != LEGACY and up.upgraded(yaml.safe_load(folded))
    with pytest.raises(up.NotUpgradable, match="comments"):
        up.upgrade_model(folded, "semantic/revenue.yaml")


def test_upgrade_refuses_a_model_0_3_would_reject():
    dup = LEGACY.replace(
        "    source: db.s.accounts\n",
        "    source: db.s.accounts\n    primary_key: [id, id]\n",
        1,
    )
    assert not list(ossie.validator("0.2.0.dev0").iter_errors(yaml.safe_load(dup)))
    with pytest.raises(up.NotUpgradable, match="non-unique"):
        up.upgrade_model(dup, "semantic/revenue.yaml")
    with pytest.raises(up.NotUpgradable, match="non-unique"):
        up.upgrade_model(json.dumps(yaml.safe_load(dup)), "semantic/revenue.json")


def test_an_inline_metric_moves_without_touching_the_pages_other_keys():
    page = PAGE.replace(
        "defines: [metric:revenue.mrr]\n",
        "defines: [metric:revenue.mrr]\nextra:\n  custom_extensions:\n    - {vendor_name: X, data: kept}\n",
    )
    new = up.upgrade_page(page)
    fm = yaml.safe_load(new.split("---\n")[1])
    assert fm["extra"] == {"custom_extensions": [{"vendor_name": "X", "data": "kept"}]}
    assert fm["metric"]["nonportable_extensions"][0]["data"] == {"display_name": "MRR"}


def test_status_does_not_ask_for_an_upgrade_that_would_change_nothing(legacy_repo):
    def tooling() -> dict:
        r = ctx("status", "-C", str(legacy_repo), "--json")
        return json.loads(r.output)["tooling"]

    assert tooling()["current"] is False  # ctx upgrade would move Ossie
    model = legacy_repo / "domains/revenue/semantic/revenue.yaml"
    model.write_text(LEGACY.replace("""'{"folder": "finance"}'""", "opaque-blob"))
    # ctx upgrade keeps the pin (and says why), so status no longer sends people to it for Ossie.
    assert tooling()["current"] is True
    assert migrate.kept_pins(legacy_repo) == {"ossie": "0.2.0.dev0"}
    assert model.read_text() == LEGACY.replace(
        """'{"folder": "finance"}'""", "opaque-blob"
    )


def test_references_in_comments_and_quoted_names_are_not_fields():
    doc = yaml.safe_load(ROOT_METRIC)
    doc["metrics"][0]["expression"] = {
        "sql": 'SUM(accounts.arr_usd) -- not accounts.old\n/* accounts.older */ || "accounts.label"'
        " || `accounts.tag` || accounts.payload:accounts.path"
    }
    assert ossie.undeclared_fields(doc) == [
        ("arr", 0, "arr_usd"),
        ("arr", 0, "payload"),
    ]


def test_a_dataset_metric_named_like_another_in_its_model_is_a_second_home(
    legacy_repo,
):
    (legacy_repo / "semantic").mkdir(exist_ok=True)
    (legacy_repo / "semantic/billing.yaml").write_text(
        ROOT_METRIC.replace("- name: seats", "- name: arr")
    )
    hits = [f for f in errors(legacy_repo) if f["rule"] == "DEF002"]
    assert [h["path"] for h in hits] == ["semantic/billing.yaml"]
    assert "defined twice" in hits[0]["message"]


def test_ctx_upgrade_keeps_a_crlf_files_line_endings(legacy_repo):
    model = legacy_repo / "domains/revenue/semantic/revenue.yaml"
    model.write_bytes(COMMENTED.replace("\n", "\r\n").encode())
    moved, refused = up.upgrade_repo(legacy_repo)
    assert refused == [] and "domains/revenue/semantic/revenue.yaml" in moved
    raw = model.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") and b"# Reviewed with finance" in raw


def test_status_counts_metrics_and_semantic_models_beside_pages(tmp_path):
    """A rehearsal's `ctx status` said "pages 1 guide, 1 table" for a repo whose semantic model held 2 metrics."""
    from click.testing import CliRunner

    from datahub_context.cli import main

    root = tmp_path / "r"
    r = CliRunner().invoke(
        main, ["init", str(root), "--domain", "sales", "--standard", "ossie"]
    )
    assert r.exit_code == 0, r.output
    r = CliRunner().invoke(
        main,
        ["new", "semantic-model", "orders", "--domain", "sales", "--metric", "order_count",
         "--covers", "table:db.s.orders", "-C", str(root)],
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    r = CliRunner().invoke(main, ["status", "-C", str(root)])
    assert "  metrics  1 (1 semantic model)" in r.output, r.output
    doc = json.loads(
        CliRunner().invoke(main, ["status", "-C", str(root), "--json"]).stdout
    )
    assert (doc["metrics"], doc["semantic_models"]) == (1, 1)
