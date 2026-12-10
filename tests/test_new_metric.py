# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx new metric` and `ctx new semantic-model`: Apache Ossie a person can start by hand. What they write passes
`ctx check` but for its placeholders (NEW001), and once those are filled `ctx deploy --dry-run` turns it into
DataHub Metrics and Semantic Models."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import deploy as dp
from datahub_context import new as nw
from datahub_context import ossie, ruleset, scaffold, standards
from datahub_context.builtin.standards.ossie import model as ossie_model
from datahub_context.cli import main
from datahub_context.pages import Repo

TEMPLATE = "urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)"


def ctx(*args: str):
    return CliRunner().invoke(main, list(args))


def commit(root: Path, message: str = "c") -> None:
    git(root, "add", "-A")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo from `ctx init`, with the revenue domain and table links, committed."""
    opts = scaffold.InitOptions(
        project="Acme",
        domains=[scaffold.parse_domain("revenue:Revenue")],
        standards=("ossie",),
    )
    root = tmp_path / "acme"
    scaffold.write(root, scaffold.build(opts))
    cfg = yaml.safe_load((root / "ctx.yaml").read_text())
    cfg["sync"] = {"table_dataset_urn": TEMPLATE}
    (root / "ctx.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    (root / ".ctx").mkdir(exist_ok=True)
    (root / ".ctx/datahub.yaml").write_text(
        "version: 1\npublish:\n  repo: example-org/analytics\npages: {}\n"
    )
    git(root, "init", "-q", "-b", "main")
    commit(root, "init")
    return root


def new(repo: Path, *args: str) -> dict:
    r = ctx("new", *args, "-C", str(repo), "--json")
    doc = json.loads(r.output)
    assert doc["schema"] == "ctx/v1" and isinstance(doc["next"], list)
    return doc


def findings(repo: Path) -> list[dict]:
    r = ctx("check", "-C", str(repo), "--json")
    return json.loads(r.output)["findings"]


def test_a_metric_starts_the_domains_model_then_joins_it(repo):
    doc = new(repo, "metric", "active_accounts", "--domain", "revenue")
    assert doc["ok"] and doc["action"] == "created"
    assert doc["path"] == "domains/revenue/semantic/revenue.yaml"
    # id is the file's own (the model's Ossie name), as for every kind; metric_id is the metric's.
    assert (doc["id"], doc["metric_id"]) == (
        "revenue",
        "metric:revenue.active_accounts",
    )
    assert doc["todo"][0]["kind"] == "edit" and doc["next"] == ["ctx check"]
    # Valid Ossie; only the placeholders are reported, as not written yet.
    assert {(f["rule"], f["level"]) for f in doc["findings"]} == {("NEW001", "warning")}
    model = yaml.safe_load((repo / doc["path"]).read_text())
    assert model["version"] == ossie.OSSIE_VERSION and model["name"] == "revenue"
    # One table: the metric is that dataset's, reading its columns as source.<column> (no fields to declare).
    (dataset,) = model["datasets"]
    assert (dataset["name"], dataset["source"]) == ("main", ossie.SOURCE_PLACEHOLDER)
    assert "metrics" not in model
    metric = dataset["metrics"][0]
    assert metric["expression"] == {"sql": ossie.EXPRESSION_PLACEHOLDER}
    assert ossie.extension(metric, "metric") == (
        {"display_name": "Active accounts", "owners": ["TODO(owner)"]},
        None,
    )

    # The next metric joins the same model; the file's comments stay.
    second = new(repo, "metric", "arr", "--domain", "revenue", "--title", "ARR: annual")
    assert second["action"] == "added" and second["path"] == doc["path"]
    text = (repo / doc["path"]).read_text()
    assert text.startswith("# An Apache Ossie") and text.count("# The measure") == 2
    model = yaml.safe_load(text)
    assert [m["name"] for m in model["datasets"][0]["metrics"]] == [
        "active_accounts",
        "arr",
    ]
    assert ossie.extension(model["datasets"][0]["metrics"][1], "metric")[0][
        "display_name"
    ] == ("ARR: annual")
    assert not [f for f in findings(repo) if f["level"] == "error"]

    # One home per metric (DEF002): a second definition is refused, like an existing file.
    r = ctx("new", "metric", "arr", "--domain", "revenue", "-C", str(repo))
    assert r.exit_code == 1 and "already defined in" in r.output
    r = ctx("new", "metric", "arr", "--domain", "revenue", "--inline", "-C", str(repo))
    assert r.exit_code == 1
    # Without --domain, the repo's one domain: the same metric, refused.
    assert ctx("new", "metric", "arr", "-C", str(repo)).exit_code == 1
    # A company-wide metric of the same name is another metric.
    conformed = new(repo, "metric", "arr", "--conformed")
    assert conformed["path"] == "semantic/conformed.yaml"
    assert conformed["metric_id"] == "metric:arr"


def test_a_single_domain_repo_starts_its_metrics_in_its_domain(repo):
    doc = new(repo, "metric", "seats")
    assert doc["path"] == "domains/revenue/semantic/revenue.yaml"
    assert doc["metric_id"] == "metric:revenue.seats"
    r = ctx("new", "metric", "x", "--domain", "revenue", "--conformed", "-C", str(repo))
    assert r.exit_code == 2 and "--conformed" in r.output
    r = ctx("new", "guide", "x", "--conformed", "-C", str(repo))
    assert r.exit_code == 2 and "--conformed" in r.output


def test_a_metric_without_a_domain_is_company_wide_in_every_repo(tmp_path):
    root = tmp_path / "p"
    scaffold.write(root, scaffold.build(scaffold.InitOptions(project="Acme", domains=[
        scaffold.parse_domain("revenue:Revenue"), scaffold.parse_domain("growth:Growth"),
    ], standards=("ossie",))))  # fmt: skip
    doc = new(root, "metric", "arr")
    assert (doc["path"], doc["metric_id"]) == ("semantic/conformed.yaml", "metric:arr")


DECLARED = """version: {v}
name: billing
datasets:
  - {{name: main, source: db.s.accounts}}
metrics:
  - name: arr
    expression: {{sql: SUM(main.arr)}}
nonportable_extensions:
  - vendor_name: DATAHUB
    data:
      domain: "{d}"
"""


def _models(root: Path) -> dict[str, str | None]:
    r = Repo(root)
    return {
        m.path: m.domain
        for m in ossie_model.models(standards.bundle_files(r), r.read, r.layout())
    }


def test_a_model_names_its_domain_where_its_folder_does_not(repo):
    # A model under semantic/ is company-wide, even in a repo with one domain, unless it says otherwise.
    (repo / "semantic").mkdir(exist_ok=True)
    (repo / "semantic/company.yaml").write_text(
        DECLARED.format(v=ossie.OSSIE_VERSION, d="").split("nonportable_extensions")[0]
    )
    (repo / "semantic/billing.yaml").write_text(
        DECLARED.format(v=ossie.OSSIE_VERSION, d="domain:revenue")
    )
    assert _models(repo) == {
        "semantic/company.yaml": None,
        "semantic/billing.yaml": "revenue",
    }
    assert not findings(repo)
    # Its metric is revenue.arr, so a second home for it is refused (DEF002).
    r = ctx("new", "metric", "arr", "--domain", "revenue", "-C", str(repo))
    assert r.exit_code == 1 and "semantic/billing.yaml" in r.output


def test_a_model_cannot_name_a_domain_the_repo_does_not_declare(repo):
    (repo / "semantic").mkdir(exist_ok=True)
    (repo / "semantic/billing.yaml").write_text(
        DECLARED.format(v=ossie.OSSIE_VERSION, d="finanse")
    )
    hits = [f for f in findings(repo) if f["rule"] == "DOM001"]
    assert hits and "finanse" in hits[0]["message"] and hits[0]["level"] == "error"


def test_a_model_in_one_domains_folder_that_declares_another_is_warned(tmp_path):
    root = tmp_path / "p"
    scaffold.write(root, scaffold.build(scaffold.InitOptions(project="Acme", domains=[
        scaffold.parse_domain("revenue:Revenue"), scaffold.parse_domain("growth:Growth"),
    ], standards=("ossie",))))  # fmt: skip
    folder = root / "domains/growth/semantic"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "billing.yaml").write_text(
        DECLARED.format(v=ossie.OSSIE_VERSION, d="revenue")
    )
    assert _models(root) == {"domains/growth/semantic/billing.yaml": "revenue"}
    hits = [f for f in findings(root) if f["rule"] == "DOM002"]
    assert [(h["path"], h["level"]) for h in hits] == [
        ("domains/growth/semantic/billing.yaml", "warning")
    ]
    assert "domains/revenue/semantic/" in hits[0]["message"]
    # Declaring the folder's own domain says nothing new.
    (folder / "billing.yaml").write_text(
        DECLARED.format(v=ossie.OSSIE_VERSION, d="growth")
    )
    assert not [f for f in findings(root) if f["rule"] == "DOM002"]


def test_a_metric_names_its_model_when_the_domain_has_several(repo):
    new(repo, "semantic-model", "billing", "--domain", "revenue", "--metric", "arr")
    new(repo, "semantic-model", "usage", "--domain", "revenue", "--metric", "seats")
    r = ctx("new", "metric", "mrr", "--domain", "revenue", "-C", str(repo))
    assert r.exit_code == 2 and "--model" in r.output
    doc = new(repo, "metric", "mrr", "--domain", "revenue", "--model", "billing")
    assert doc["path"] == "domains/revenue/semantic/billing.yaml"
    r = ctx("new", "metric", "x", "--domain", "revenue", "--model", "nope")
    assert r.exit_code == 2
    # The model exists: --covers names a new model's tables, not this one's.
    r = ctx(
        "new", "metric", "y", "--domain", "revenue", "--model", "usage",
        "--covers", "table:db.s.seats", "-C", str(repo),
    )  # fmt: skip
    assert r.exit_code == 2 and "--covers" in r.output


def test_a_semantic_model_has_a_dataset_per_table_and_one_metric(repo):
    r = ctx("new", "semantic-model", "billing", "--domain", "revenue", "-C", str(repo))
    assert r.exit_code == 2 and "--metric" in r.output
    doc = new(
        repo, "semantic-model", "billing", "--domain", "revenue", "--metric", "arr",
        "--covers", "table:db.s.accounts", "--covers", "table:db.s.invoices",
    )  # fmt: skip
    assert doc["ok"] and (doc["id"], doc["metric_id"]) == (
        "billing",
        "metric:revenue.arr",
    )
    model = yaml.safe_load((repo / doc["path"]).read_text())
    assert model["datasets"] == [
        {"name": "accounts", "source": "db.s.accounts"},
        {"name": "invoices", "source": "db.s.invoices"},
    ]
    assert [f["message"] for f in doc["findings"]] == [
        "metric arr: expression is still TODO(expression)"
    ]
    r = ctx(
        "new", "semantic-model", "billing", "--domain", "revenue", "--metric", "mrr",
        "-C", str(repo),
    )  # fmt: skip
    assert r.exit_code == 1 and "exists" in r.output
    r = ctx(
        "new", "semantic-model", "b", "--metric", "m", "--covers", "guide:g", "-C",
        str(repo),
    )  # fmt: skip
    assert r.exit_code == 2


def test_an_inline_metric_is_a_guide_that_defines_it(repo):
    doc = new(
        repo, "metric", "net_revenue", "--domain", "revenue", "--inline",
        "--covers", "table:db.s.invoices", "--title", "Net revenue",
    )  # fmt: skip
    assert doc["path"] == "domains/revenue/guides/net-revenue.md"
    assert (doc["id"], doc["metric_id"]) == (
        "guide:net-revenue",
        "metric:revenue.net_revenue",
    )
    assert {f["rule"] for f in doc["findings"]} == {"NEW001"}
    fm = yaml.safe_load((repo / doc["path"]).read_text().split("---\n")[1])
    assert fm["defines"] == ["metric:revenue.net_revenue"]
    assert fm["metric"] == {
        "name": "net_revenue",
        "expression": {"sql": ossie.EXPRESSION_PLACEHOLDER},
    }
    assert fm["covers"] == ["table:db.s.invoices"] and fm["type"] == "Guide"
    # Defined on the page, so the domain's model may not define it too.
    r = ctx("new", "metric", "net_revenue", "--domain", "revenue", "-C", str(repo))
    assert r.exit_code == 1 and "net-revenue.md" in r.output


def test_bad_names_are_usage_errors(repo):
    for name in ("Net Revenue", "a.b", "1x"):
        assert ctx("new", "metric", name, "-C", str(repo)).exit_code == 2
    assert ctx("new", "guide", "g", "--inline", "-C", str(repo)).exit_code == 2


@pytest.mark.parametrize(
    "model",
    [
        'version: "0.3.0.dev0"\nname: m\ndatasets:\n  - name: a\n    source: db.s.a\n',
        'version: "0.3.0.dev0"\nname: m\ndatasets:\n- name: a\n  source: db.s.a\nmetrics: []\n',
        'version: "0.3.0.dev0"\nname: m\ndatasets:\n- name: a\n  source: db.s.a\nmetrics:\n- name: x\n'
        "  expression: {sql: COUNT(a.id)}\n\n# trailing\nnonportable_extensions:\n- vendor_name: OTHER\n  data: {y: 1}",
        'version: "0.3.0.dev0"\nname: m\nmetrics:\n    - name: x  # kept\n      expression:\n'
        "        sql: COUNT(a.id)\ndatasets:\n    - name: a\n      source: db.s.a\n",
        # 0.2.0.dev0 has no source.<column> on a dataset's metric: its metrics stay on the model.
        'version: "0.2.0.dev0"\nname: m\ndatasets:\n  - name: a\n    source: db.s.a\n',
        'version: "0.2.0.dev0"\nname: m\ndatasets:\n- name: a\n  source: db.s.a\nmetrics: []\n',
    ],
)
def test_adding_a_metric_keeps_the_rest_of_the_model(model):
    out = nw.add_metric(model, "m.yaml", "added", "Added")
    before, after = yaml.safe_load(model), yaml.safe_load(out)
    names = [m["name"] for m, _ in ossie.metrics_of(after)]
    assert names == [m["name"] for m, _ in ossie.metrics_of(before)] + ["added"]
    # A 0.3.0.dev0 model whose metrics are still none takes it on its one dataset; one with metrics adds it to them.
    scope = next(d for m, d in ossie.metrics_of(after) if m["name"] == "added")
    legacy = before["version"] == "0.2.0.dev0"
    assert (scope is None) == (legacy or bool(before.get("metrics")))
    assert ("source.<column>" in out) == (scope is not None)

    def without_added(doc: dict) -> dict:
        def strip(o: dict) -> dict:
            ms = [m for m in o.get("metrics") or [] if m["name"] != "added"]
            return {k: v for k, v in o.items() if k != "metrics"} | (
                {"metrics": ms} if ms else {}
            )

        return strip({**doc, "datasets": [strip(d) for d in doc["datasets"]]})

    assert without_added(after) == without_added(before)
    for line in model.splitlines():
        if line.strip() not in ("metrics: []",):
            assert line in out


def test_a_model_ctx_new_cannot_add_to_is_left_alone():
    flow = 'version: "0.2.0.dev0"\nname: m\ndatasets: [{name: a, source: db.s.a}]\nmetrics: [{name: x, expression: {sql: "1"}}]\n'
    with pytest.raises(nw.Unappendable):
        nw.add_metric(flow, "m.yaml", "y", "Y")
    doc = json.loads(
        nw.add_metric(json.dumps(yaml.safe_load(flow)), "m.json", "y", "Y")
    )
    assert [m["name"] for m in doc["metrics"]] == ["x", "y"]


def test_a_metric_with_its_placeholder_is_not_published(repo):
    new(repo, "metric", "arr", "--domain", "revenue")
    commit(repo)
    at = Repo(repo, ref="HEAD")
    g = dp.plan(at, "example-org/analytics", at.config(), {})
    assert g["metrics"] == []
    assert any(
        u.startswith("metric:revenue.arr (its expression is still")
        for u in g["unresolved"]
    )


def _fill(path: Path, **subs: str) -> None:
    text = path.read_text()
    for old, value in subs.items():
        assert old in text, old
        text = text.replace(old, value)
    path.write_text(text)


def _dry_run(monkeypatch, root: Path, out: Path) -> tuple:
    """`ctx deploy --dry-run` with DataHub faked: no server is read, and the planned metadata runs through the
    real pipeline into `out`."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    pytest.importorskip("datahub.sdk.metric")
    import datahub.ingestion.graph.client as client
    import datahub.ingestion.run.pipeline as pipeline

    from datahub_context import integrations

    create = pipeline.Pipeline.create
    recipes: list[dict] = []

    def create_offline(rec, *a, **k):
        recipes.append(rec)
        rec = {k: v for k, v in rec.items() if k != "datahub_api"}
        rec["sink"] = {"type": "file", "config": {"filename": str(out)}}
        return create(rec, *a, **k)

    monkeypatch.setattr(
        integrations, "datahub_credentials", lambda *_: ("http://x", "t")
    )
    monkeypatch.setattr(
        client, "DataHubGraph", lambda *_a, **_k: SimpleNamespace(name="graph")
    )
    monkeypatch.setattr(pipeline.Pipeline, "create", create_offline)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--dry-run"])
    return r, recipes


def test_filled_in_metrics_deploy_as_datahub_metrics(repo, monkeypatch, tmp_path):
    """The whole loop a person follows: scaffold, fill the placeholders, check, dry-run deploy."""
    model = new(repo, "metric", "active_accounts", "--domain", "revenue")["path"]
    new(
        repo,
        "metric",
        "arr",
        "--domain",
        "revenue",
        "--title",
        "Annual recurring revenue",
    )
    page = new(
        repo, "metric", "net_revenue", "--domain", "revenue", "--inline",
        "--covers", "table:db.s.invoices", "--title", "Net revenue",
    )["path"]  # fmt: skip
    _fill(
        repo / model,
        **{
            "- name: main": "- name: accounts",
            ossie.SOURCE_PLACEHOLDER: "db.s.accounts",
            "TODO(owner)": "revenue-lead@example.com",
        },
    )
    text = (repo / model).read_text()
    # The metrics are the accounts dataset's, so they read its table's columns as source.<column>.
    text = text.replace(
        ossie.EXPRESSION_PLACEHOLDER, "COUNT(DISTINCT source.account_id)", 1
    ).replace(ossie.EXPRESSION_PLACEHOLDER, "SUM(source.arr)", 1)
    (repo / model).write_text(text)
    _fill(
        repo / page,
        **{
            ossie.EXPRESSION_PLACEHOLDER: "SUM(invoices.amount) - SUM(invoices.refunds)",
            "<!-- What the metric measures, in a sentence or two. DataHub shows it as the metric's "
            "description. -->": "Invoiced amount less refunds.",
        },
    )
    assert not [f for f in findings(repo) if f["path"] in (model, page)]
    commit(repo, "metrics")

    out = tmp_path / "mcps.json"
    r, recipes = _dry_run(monkeypatch, repo, out)
    assert r.exit_code == 0, r.output
    assert (
        recipes and recipes[0]["sink"]["type"] == "file"
    )  # a dry run never writes to DataHub
    by = {
        (m["entityUrn"], m["aspectName"]): m["aspect"]["json"]
        for m in json.loads(out.read_text())
    }
    urn = "urn:li:metric:(urn:li:dataPlatform:datahub,revenue,{})".format
    arr = by[(urn("arr"), "metricInfo")]
    # The DATAHUB extension's display name; Ossie's portable sql as ANSI SQL.
    assert arr["name"] == "Annual recurring revenue"
    assert arr["expression"]["dialects"] == [
        {"dialect": "ANSI_SQL", "expression": "SUM(source.arr)"}
    ]
    assert (urn("active_accounts"), "metricInfo") in by
    assert by[(urn("arr"), "metricUpstreams")]["datasetUpstreams"] == [
        {"destinationUrn": TEMPLATE.format(fqn="db.s.accounts")}
    ]
    assert by[(urn("net_revenue"), "metricUpstreams")]["datasetUpstreams"] == [
        {"destinationUrn": TEMPLATE.format(fqn="db.s.invoices")}
    ]
    sm = "urn:li:semanticModel:(urn:li:dataPlatform:datahub,revenue,{})".format
    assert by[(sm("revenue"), "semanticModelInfo")]["name"] == "revenue"
    assert (sm("revenue_pages"), "semanticModelInfo") in by


def test_two_tables_with_one_name_get_distinct_datasets(repo):
    doc = new(
        repo, "semantic-model", "billing", "--domain", "revenue", "--metric", "arr",
        "--covers", "table:db.s.accounts", "--covers", "table:db.t.accounts",
        "--covers", "table:db.s.invoices",
    )  # fmt: skip
    model = yaml.safe_load((repo / doc["path"]).read_text())
    assert [d["name"] for d in model["datasets"]] == [
        "s_accounts",
        "t_accounts",
        "invoices",
    ]
    assert nw.dataset_names(["a.s.x", "b.s.x"]) == ["a_s_x", "b_s_x"]
    assert not [f for f in doc["findings"] if f["rule"] == "OSS005"]


def test_a_repeated_dataset_name_is_an_opt_in_warning(repo):
    path = repo / "domains/revenue/semantic/m.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'version: "0.2.0.dev0"\nname: m\ndatasets:\n  - {name: a, source: db.s.a}\n'
        "  - {name: a, source: db.t.a}\n"
    )
    # Added after recommended-2026.11 was frozen: an existing repo hears of it only once it opts in.
    assert "OSS005" not in ruleset.PRESETS["recommended-2026.11"]
    assert "OSS002" in ruleset.PRESETS["recommended-2026.11"]
    assert not [f for f in findings(repo) if f["path"].endswith("semantic/m.yaml")]
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    cfg.setdefault("rules", {}).setdefault("select", []).append("OSS005")
    (repo / "ctx.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    found = [f for f in findings(repo) if f["path"].endswith("semantic/m.yaml")]
    assert [(f["rule"], f["level"]) for f in found] == [("OSS005", "warning")]
    assert "2 datasets are named a" in found[0]["message"]


def test_adding_to_a_crlf_model_keeps_its_line_endings(repo):
    new(repo, "metric", "arr", "--domain", "revenue")
    path = repo / "domains/revenue/semantic/revenue.yaml"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert new(repo, "metric", "mrr", "--domain", "revenue")["action"] == "added"
    raw = path.read_bytes()
    assert raw.count(b"\n") == raw.count(b"\r\n") > 0
    assert [m["name"] for m, _ in ossie.metrics_of(yaml.safe_load(raw))] == [
        "arr",
        "mrr",
    ]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("m.yaml", "version: [\n"),  # does not parse
        ("m.yaml", 'version: "0.2.0.dev0"\nname: m\n---\nname: n\n'),  # two documents
        ("m.yaml", "- a\n- b\n"),  # not a mapping
        ("m.yaml", "name: m\nmetrics: {a: 1}\n"),  # metrics is not a list
        ("m.json", "{"),
        ("m.json", "[1]"),
    ],
)
def test_a_model_that_is_not_one_mapping_is_unappendable(path, text):
    with pytest.raises(nw.Unappendable):
        nw.add_metric(text, path, "x", "X")


def test_a_json_model_with_null_metrics_gets_a_list():
    out = json.loads(
        nw.add_metric('{"name": "m", "metrics": null}', "m.json", "x", "X")
    )
    assert [m["name"] for m in out["metrics"]] == ["x"]


def test_an_inline_metric_without_defines_is_still_its_home(repo):
    page = repo / "domains/revenue/guides/arr.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text(
        "---\nid: guide:arr\ntype: Guide\ntitle: ARR\ndescription: d\ndomain: domain:revenue\n"
        "metric:\n  name: arr\n  expression: {sql: SUM(x.arr)}\n---\n\nARR.\n"
    )
    r = ctx("new", "metric", "arr", "--domain", "revenue", "-C", str(repo))
    assert r.exit_code == 1 and "guides/arr.md" in r.output
    assert not list((repo / "domains/revenue").rglob("semantic/*.yaml"))


def test_a_domain_starting_with_a_digit_gets_a_model_name(tmp_path):
    opts = scaffold.InitOptions(
        project="Acme",
        domains=[scaffold.parse_domain("2024-plan:Plan")],
        standards=("ossie",),
    )
    root = tmp_path / "p"
    scaffold.write(root, scaffold.build(opts))
    doc = new(root, "metric", "arr", "--domain", "2024_plan")
    assert doc["id"] == "d_2024_plan" and doc["path"].endswith("/d_2024_plan.yaml")


def test_check_counts_the_metrics_and_semantic_models(repo):
    # None yet: the line stays as it was.
    assert "✓ 0 pages, 0 evals:" in ctx("check", "-C", str(repo)).output
    new(repo, "metric", "arr", "--domain", "revenue")
    new(repo, "metric", "mrr", "--domain", "revenue")
    new(
        repo,
        "metric",
        "net_revenue",
        "--domain",
        "revenue",
        "--inline",
        "--title",
        "Net revenue",
    )
    r = ctx("check", "-C", str(repo))
    assert re.search(r"✓ 1 page, 3 metrics, 1 semantic model, 0 evals:", r.output), (
        r.output
    )
    summary = json.loads(ctx("check", "-C", str(repo), "--json").output)["summary"]
    assert (summary["metrics"], summary["semantic_models"]) == (3, 1)
