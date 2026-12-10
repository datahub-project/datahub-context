# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Certifying metrics (SPEC §7.9): a metric a person verified comes out of `ctx deploy` certified in DataHub, by the
same policy and rules as a page. An inline metric is reviewed with its page and follows it; a metric in a semantic
model carries its own `verified` stamp in its DATAHUB extension, which covers its definition the way a page's stamp
covers its text."""

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_lifecycle import DEPLOYER, _Graph

from datahub_context import deploy as dp
from datahub_context import lifecycle as lc
from datahub_context.cli import main
from datahub_context.pages import Repo

MODEL = "semantic/core.yaml"
PAGE = "shared/guides/revenue.md"
CFG = {"lifecycle": {"certification": {"requires": [lc.HUMAN_VERIFIED]}}}
MAU = dp.metric_urn(dp.METRIC_PLATFORM, "shared", "mau")
NET = dp.metric_urn(dp.METRIC_PLATFORM, "shared", "net_revenue")
ALICE = 'verified: {by: "human:alice@example.com", at: "2026-11-01T00:00:00Z"}'


def model(expression: str = "COUNT(DISTINCT events.user_id)", ext: str = ALICE) -> str:
    return f"""version: "0.2.0.dev0"
name: core
datasets:
  - name: events
    source: db.s.events
metrics:
  - name: mau
    expression:
      sql: {expression}
    custom_extensions:
      - vendor_name: DATAHUB
        data: |
          display_name: Monthly active users
          owners: [lead@example.com]
          {ext}
  - name: wau
    expression:
      sql: COUNT(DISTINCT events.user_id)
"""


def page(stamp: bool = True, body: str = "Invoiced amount less refunds.\n") -> str:
    verified = (
        "verified: {by: human:alice@example.com, at: 2026-11-01T00:00:00Z}\n"
        if stamp
        else ""
    )
    return (
        "---\nid: guide:revenue\ntype: Guide\ntitle: Net revenue\ndefines: [metric:net_revenue]\n"
        "metric:\n  name: net_revenue\n  expression:\n    sql: SUM(invoices.amount) - SUM(invoices.refunds)\n"
        f"{verified}---\n\n{body}"
    )


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


def write(root: Path, files: dict[str, str], msg: str = "c") -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    _git(root, "add", "-A")
    _git(
        root,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qm",
        msg,
        "--allow-empty",
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    write(root, {MODEL: model(), PAGE: page()}, "init")
    return root


def run(
    repo: Path, graph: _Graph, cfg: dict | None = None
) -> tuple[lc.Report, dict[str, dict]]:
    """Plan the repo and its certifications against the fake DataHub, then write them: the report, and each
    written certification aspect by URN."""
    plan = dp.plan(
        Repo(repo, ref="HEAD"), "example-org/context", CFG if cfg is None else cfg, {}
    )
    show = lambda c, p: _git_or_none(repo, c, p)  # noqa: E731
    git = lambda *a: _git(repo, *a)  # noqa: E731

    def metric_change(path: str, name: str):
        def view(p: str, text: str) -> tuple[str, str]:
            return dp.ossie.metric_view(dp.ossie.model_metric(text, p, name))

        return lc.last_change(git, show, "HEAD", path, view)

    report = lc.Report()
    certs = dp.Certifications(graph, report)
    certs.sleep = lambda _s: None
    certs.plan(
        plan,
        lambda p: lc.last_change(git, show, "HEAD", p, dp.page_view),
        metric_change,
    )
    written: dict[str, dict] = {}

    def emit(mcp):
        written[mcp.entityUrn] = {
            "type": mcp.entityType,
            **json.loads(mcp.aspect.value),
        }

    certs.write(emit)
    return report, written


def _git_or_none(root: Path, commit: str, path: str) -> str | None:
    try:
        return _git(root, "show", f"{commit}:{path}")
    except subprocess.CalledProcessError:
        return None


def test_a_verified_model_metric_and_an_inline_metric_are_certified(repo):
    report, written = run(repo, _Graph())
    mau, net = written[MAU], written[NET]
    assert mau["type"] == "metric" and mau["current"]["status"] == "CERTIFIED"
    assert (
        mau["current"]["source"] == "INGESTION"
        and mau["current"]["certified"]["actor"] == DEPLOYER
    )
    # The note names the reviewer and the file that holds the stamp.
    assert (
        mau["current"]["note"]
        == f"ctx: verified by human:alice@example.com on 2026-11-01 in {MODEL}"
    )
    # An inline metric is reviewed with its page: its page's stamp and file.
    assert (
        net["current"]["note"]
        == f"ctx: verified by human:alice@example.com on 2026-11-01 in {PAGE}"
    )
    # Its page is certified too; wau has no stamp, so it is neither certified nor listed.
    assert sorted(report.certified) == sorted(
        [PAGE, "metric:mau", "metric:net_revenue"]
    )
    assert report.not_certified == {}
    assert dp.metric_urn(dp.METRIC_PLATFORM, "shared", "wau") not in written


def test_without_requires_no_metric_is_certified_and_each_says_why(repo):
    report, written = run(repo, _Graph(), cfg={})
    assert written == {}
    why = "certification is off: ctx.yaml lifecycle.certification.requires is not set"
    assert report.not_certified == {
        PAGE: why,
        "metric:mau": why,
        "metric:net_revenue": why,
    }


def test_a_definition_change_after_the_stamp_ends_it_and_says_what_changed(repo):
    write(
        repo,
        {MODEL: model(expression="COUNT(DISTINCT events.account_id)")},
        "count accounts",
    )
    report, written = run(repo, _Graph())
    assert MAU not in written
    why = report.not_certified["metric:mau"]
    assert why.startswith(
        "the human verified stamp predates the metric's last change: commit "
    )
    assert why.endswith(
        "changed its definition; a person verifies the metric again to certify it"
    )


def test_another_metric_or_the_extension_changing_keeps_the_stamp(repo):
    """A stamp covers its metric's definition: other metrics in the file, and the metric's owners, are not it."""
    text = model().replace("owners: [lead@example.com]", "owners: [other@example.com]")
    text = text.replace("  - name: wau\n", "  - name: wau\n    description: Weekly.\n")
    write(repo, {MODEL: text}, "owners and another metric")
    report, written = run(repo, _Graph())
    assert MAU in written and "metric:mau" in report.certified


def test_a_stamp_added_after_the_definition_covers_it(repo):
    write(
        repo, {MODEL: model(expression="SUM(events.n)", ext="")}, "redefine, unreviewed"
    )
    report, _ = run(repo, _Graph())
    assert (
        "metric:mau" not in report.certified
        and "metric:mau" not in report.not_certified
    )
    # A new review: the stamp that was on the old definition, re-added as it was, would not be one.
    write(
        repo,
        {MODEL: model(expression="SUM(events.n)", ext=ALICE.replace("11-01", "11-15"))},
        "alice reviews it",
    )
    report, written = run(repo, _Graph())
    assert "metric:mau" in report.certified and MAU in written


def test_a_certification_made_in_datahub_is_left_alone(repo):
    manual = {
        "status": "CERTIFIED",
        "lastModified": 1,
        "source": "MANUAL",
        "note": "checked by finance",
    }
    report, written = run(repo, _Graph(cert=manual))
    assert written == {} and report.certified == []


def test_ctx_s_grant_is_revoked_when_the_definition_changes_and_the_policy_says_so(
    repo,
):
    ours = {
        "status": "CERTIFIED",
        "lastModified": 1,
        "source": "INGESTION",
        "note": f"ctx: verified by human:alice@example.com on 2026-11-01 in {MODEL}",
    }
    write(repo, {MODEL: model(expression="SUM(events.n)")}, "redefine")
    cfg = {
        "lifecycle": {
            "certification": {
                "requires": [lc.HUMAN_VERIFIED],
                "on_content_change": "revoke",
            }
        }
    }
    report, written = run(repo, _Graph(cert=ours), cfg)
    assert "metric:mau" in report.revoked and "current" not in written[MAU]
    # flag (the default) lists it instead.
    report, written = run(repo, _Graph(cert=ours))
    assert "metric:mau" in report.outdated and MAU not in written


def test_a_token_that_cannot_certify_metrics_says_so(repo):
    report, written = run(repo, _Graph(can_certify=False))
    assert written == {}
    assert report.not_certified["metric:mau"] == (
        f"the token's user {DEPLOYER} lacks Certify (CERTIFY_ENTITY) on metrics"
    )


def test_privileges_are_asked_for_metrics_as_metrics():
    asked = []

    def gql(query, variables):
        asked.extend(v["resourceSpec"]["resourceType"] for v in variables.values())
        return {
            f"p{n}": {"privileges": ["CERTIFY_ENTITY"]} for n in range(len(variables))
        }

    assert dp.granted_many(gql, DEPLOYER, [MAU, "urn:li:document:x"]) == {
        MAU: True,
        "urn:li:document:x": True,
    }
    assert asked == ["METRIC", "DOCUMENT"]


def test_doctor_asks_about_every_metric(repo):
    assert dp.metric_urns(Repo(repo, ref="HEAD"), {}) == sorted(
        [MAU, NET, dp.metric_urn(dp.METRIC_PLATFORM, "shared", "wau")]
    )


@pytest.mark.parametrize(
    "ext, ok",
    [
        (ALICE, True),
        ('verified: [{by: "human:alice@example.com", at: "2026-11-01"}]', True),
        ('verified: "human:alice@example.com"', False),
        ("verified: {by: human:alice@example.com}", False),
    ],
)
def test_check_validates_the_stamp_s_shape(repo, ext, ok):
    write(repo, {MODEL: model(ext=ext)})
    out = json.loads(
        CliRunner().invoke(main, ["check", "-C", str(repo), "--json"]).output
    )
    oss004 = [f for f in out["findings"] if f["rule"] == "OSS004"]
    assert (oss004 == []) is ok, oss004


def test_the_deploy_source_certifies_metrics_after_the_pipeline(repo):
    """Through `ctx deploy`'s source: metrics publish in the pipeline, their certifications after it, and the
    source finds a model metric's last change by itself (a certification made in DataHub before it)."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext

    write(
        repo,
        {MODEL: model(expression="SUM(events.n)", ext="")},
        "redefine after a manual certification",
    )
    plan = dp.plan(Repo(repo, ref="HEAD"), "example-org/context", CFG, {})
    config = dp.recipe(
        repo_path=repo, prefix="", owner_repo="example-org/context", branch="main", ref="HEAD",
        target={"okf": True}, sink={}, graph=plan,
    )["source"]["config"]  # fmt: skip
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    manual = {
        "status": "CERTIFIED",
        "lastModified": 1,
        "source": "MANUAL",
        "note": "finance",
    }
    ctx.graph = _Graph(cert=manual)  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    source.certifications.sleep = lambda _s: None
    names = [
        getattr(wu.metadata, "aspectName", None)
        for wu in source.get_workunits_internal()
    ]
    assert "metricInfo" in names and "certification" not in names
    source.certifications.write(lambda _mcp: None)
    # Certified in DataHub, then its definition changed in a later commit: flagged, never replaced.
    assert "metric:mau" in source.lifecycle.outdated


class _NoMetricType(_Graph):
    """A DataHub with certification but no Metric in its GraphQL: any query naming Metric fails validation."""

    def execute_graphql(self, query, variables=None):
        if "on Metric" in query:
            raise RuntimeError("Validation error: Unknown type Metric")
        return super().execute_graphql(query, variables)


def test_a_datahub_without_the_metric_type_still_certifies_pages(repo):
    report, written = run(repo, _NoMetricType())
    assert PAGE in report.certified and MAU not in written and NET not in written
    why = report.not_certified["metric:mau"]
    assert why.startswith("not certified: could not read the metrics' certification: ")


def test_a_repo_with_only_pages_never_names_metric(tmp_path):
    root = tmp_path / "p"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    write(root, {PAGE: page().replace("metric:\n", "x_metric:\n")}, "a page, no metric")
    report, _ = run(root, _NoMetricType())
    assert report.certified == [PAGE] and report.not_certified == {}


def test_a_malformed_stamp_keeps_the_metric_s_owners_and_name(repo):
    write(repo, {MODEL: model(ext="verified: {by: human:alice@example.com}")})
    plan = dp.plan(Repo(repo, ref="HEAD"), "example-org/context", CFG, {})
    (mau,) = [m for m in plan["metrics"] if m["id"] == "mau"]
    assert mau["name"] == "Monthly active users" and mau["owners"]
    assert mau["certification"]["lifecycle"]["stamped"] is False


def test_pointing_a_metric_at_another_table_ends_its_stamp(repo):
    write(
        repo,
        {MODEL: model().replace("source: db.s.events", "source: db.s.events_test")},
        "retarget",
    )
    report, written = run(repo, _Graph())
    assert MAU not in written
    assert report.not_certified["metric:mau"].endswith(
        "changed its definition; a person verifies the metric again to certify it"
    )


def test_doctor_names_the_privilege_metrics_lack():
    from datahub_context import doctor

    def gql(query, variables):
        if "__type" in query:
            return {"__type": {"name": "Certification"}}
        return {
            k.replace("i", "p", 1): {
                "privileges": ["CERTIFY_ENTITY"]
                if v["resourceSpec"]["resourceType"] == "DOCUMENT"
                else []
            }
            for k, v in variables.items()
        }

    check = doctor.certify(gql, DEPLOYER, ["urn:li:document:x", MAU])
    assert check.detail == f"1 of 2 pages and metrics: {MAU}"
    assert check.fix == "Certify (CERTIFY_ENTITY) on metrics"


def test_doctor_skips_metrics_deploy_does_not_publish(repo):
    write(
        repo,
        {
            MODEL: model().replace(
                "COUNT(DISTINCT events.user_id)\n    custom",
                "TODO(expression)\n    custom",
            )
        },
    )
    assert MAU not in dp.metric_urns(Repo(repo, ref="HEAD"), {})
