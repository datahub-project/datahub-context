# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import datetime as dt
import json
import subprocess
from pathlib import Path

import pytest

from datahub_context import deploy as dp
from datahub_context.identity import file_urn

PAGE = """---
id: routing:decks
type: Routing
title: Decks and where they live
audience: customer-safe
owners: [human:pmm]
stale_after: 2027-01-28T00:00:00Z
---

# Decks

Use the hub copy.
"""


def test_frontmatter_becomes_title_and_properties():
    fm, body = dp.split_frontmatter(PAGE)
    assert body.startswith("# Decks")
    props = dp.fm_properties(fm)
    assert props["fm.audience"] == "customer-safe"
    assert props["fm.owners"] == '["human:pmm"]'
    assert props["fm.stale_after"] == "2027-01-28T00:00:00Z"
    assert dp.fm_properties({"d": dt.date(2027, 1, 2)})["fm.d"] == "2027-01-02"


def test_text_without_frontmatter_is_unchanged():
    assert dp.split_frontmatter("# Title\n") == (None, "# Title\n")
    assert dp.split_frontmatter("---\n: [\n---\nbody") == (None, "---\n: [\n---\nbody")


def test_tooling_and_listings_are_not_published():
    assert dp.publishable("shared/routing/decks.md", "")
    assert not dp.publishable("index.md", "")
    assert not dp.publishable("domains/sales/index.md", "")
    assert not dp.publishable("AGENTS.md", "")
    assert not dp.publishable(".github/pull_request_template.md", "")
    assert not dp.publishable(".claude/skills/ctx-import/SKILL.md", "")
    assert not dp.publishable("ontology/README.md", "")
    assert not dp.publishable("models/README.md", "context/")
    assert dp.publishable("context/shared/guides/g.md", "context/")


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    (root / "shared/routing").mkdir(parents=True)
    (root / "shared/routing/decks.md").write_text(PAGE)
    (root / "index.md").write_text("# listing\n")
    (root / "notes.txt").write_text("x\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return root


def test_local_client_answers_like_the_github_api(clone):
    pytest.importorskip("datahub.ingestion.source.github_documents.github_api")
    c = dp.LocalGitClient(str(clone), "HEAD")
    files, truncated = c.list_matching_files("o/r", "main", "", [".md"])
    assert [f.path for f in files] == ["shared/routing/decks.md"] and not truncated
    # The blob sha is git's, the same one GitHub's tree API reports.
    assert (
        files[0].sha == _git(clone, "rev-parse", "HEAD:shared/routing/decks.md").strip()
    )
    assert c.fetch_file_content("o/r", "shared/routing/decks.md", "main") == PAGE
    assert c.fetch_file_content("o/r", "missing.md", "main") is None
    assert (
        c.get_latest_commit_sha("o/r", "main")
        == _git(clone, "rev-parse", "HEAD").strip()
    )


def test_dry_run_publishes_with_the_connectors_urns(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={"type": "file", "config": {"filename": str(out)}},
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    docs = {
        m["entityUrn"]: m["aspect"]["json"]
        for m in json.loads(out.read_text())
        if m["aspectName"] == "documentInfo"
    }
    page = docs[file_urn("example-org/context", "shared/routing/decks.md")]
    assert page["title"] == "Decks and where they live"
    # The body as it follows the frontmatter in the file, blank line included (the OKF import's split).
    assert page["contents"]["text"] == "\n" + BODY
    assert page["customProperties"]["fm.audience"] == "customer-safe"
    assert page["source"]["sourceType"] == "EXTERNAL"
    assert not any(
        (d.get("customProperties") or {}).get("github_file_path") == "index.md"
        for d in docs.values()
    )


def test_the_source_lists_every_document_it_publishes(clone, tmp_path):
    """The repo's root, each folder and each page, with the URN each publishes to: what ctx deploy lists."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    rec = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={"type": "file", "config": {"filename": str(tmp_path / "mcps.json")}},
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    pipeline = Pipeline.create(rec)
    pipeline.run()
    docs = pipeline.source.documents
    assert [(d["path"], d["kind"]) for d in docs] == [
        ("", "root"),
        ("shared", "folder"),
        ("shared/routing", "folder"),
        ("shared/routing/decks.md", "page"),
    ]
    assert docs[-1]["urn"] == file_urn("example-org/context", "shared/routing/decks.md")
    written = {
        m["entityUrn"]
        for m in json.loads((tmp_path / "mcps.json").read_text())
        if m["aspectName"] == "documentInfo"
    }
    assert {d["urn"] for d in docs} == written


def test_a_linked_domain_is_set_on_the_document(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph={"docs": {"shared/routing/decks.md": {"domain": "urn:li:domain:f1"}}},
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    domains = {
        m["entityUrn"]: m["aspect"]["json"]["domains"]
        for m in json.loads(out.read_text())
        if m["aspectName"] == "domains"
    }
    assert domains == {
        file_urn("example-org/context", "shared/routing/decks.md"): ["urn:li:domain:f1"]
    }


def test_a_domain_reaches_a_page_published_before_it_was_linked(clone, tmp_path):
    """The source skips a file it already published; the domain is still written."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    out = tmp_path / "mcps.json"
    urn = file_urn("example-org/context", "shared/routing/decks.md")
    rec = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph={
            "docs": {"never/published.md": {"domain": "urn:li:domain:f1", "urn": urn}}
        },
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    written = [
        m["aspect"]["json"]["domains"]
        for m in json.loads(out.read_text())
        if m["aspectName"] == "domains" and m["entityUrn"] == urn
    ]
    assert written == [["urn:li:domain:f1"]]


def test_a_pinned_page_publishes_to_its_pinned_document(clone, tmp_path):
    """A moved page's map entry (identity: backlink) names its old document; deploy publishes to it."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    out = tmp_path / "mcps.json"
    pinned = "urn:li:document:github.example-org.context.old.decks-0123456789abcdef"
    rec = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph={
            "docs": {"shared/routing/decks.md": {"urn": pinned, "identity": "backlink"}}
        },
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    infos = {
        m["entityUrn"]
        for m in json.loads(out.read_text())
        if m["aspectName"] == "documentInfo"
        and m["aspect"]["json"]["customProperties"].get("github_file_path")
        == "shared/routing/decks.md"
    }
    assert infos == {pinned}


METRIC_PAGE = """---
id: guide:monthly-active-users
type: Guide
title: Monthly Active Users
description: How to count monthly active users.
owners: [analyst@example.com, "@example-org/engagement", TODO(owner)]
defines: [metric:engagement.mau]
covers: [table:db.s.events]
related: [domain:engagement, guide:missing, metric:engagement.weekly_active_users]
related_assets: ["urn:li:dashboard:(looker,engagement)"]
glossary_terms: [engagement.active_user]
metric:
  name: mau
  expression:
    dialects:
      - {dialect: SNOWFLAKE, expression: COUNT(DISTINCT events.user_id)}
  ai_context: {synonyms: [MAU]}
---

Distinct users with a qualifying event in the month.
"""

DOMAIN_PAGE = """---
id: domain:engagement
type: Domain
title: Engagement
owners: [lead@example.com]
---

Engagement metrics.
"""

MODEL = """version: "0.2.0.dev0"
name: engagement_model
description: Engagement measures.
datasets:
  - name: sessions
    source: db.s.sessions
    custom_extensions:
      - vendor_name: DATAHUB
        data: |
          platform: databricks
  - name: users
    source: db.s.users
metrics:
  - name: weekly_active_users
    expression:
      sql: COUNT(DISTINCT sessions.user_id)
    ai_context: Count users with a session in the week.
    custom_extensions:
      - vendor_name: DATAHUB
        data: |
          display_name: Weekly Active Users (WAU)
          owners: [growth@example.com]
"""


@pytest.fixture
def metrics_repo(tmp_path: Path) -> Path:
    root = tmp_path / "m"
    (root / "domains/engagement/guides").mkdir(parents=True)
    (root / "domains/engagement/semantic").mkdir(parents=True)
    (root / "domains/engagement/guides/mau.md").write_text(METRIC_PAGE)
    (root / "domains/engagement/domain.md").write_text(DOMAIN_PAGE)
    (root / "domains/engagement/semantic/engagement.yaml").write_text(MODEL)
    (root / "ctx.yaml").write_text(
        "domains:\n  engagement: {name: Engagement, path: domains/engagement}\n"
        "sync:\n  table_dataset_urn: urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)\n"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return root


def _plan(root: Path) -> dict:
    from datahub_context.pages import Repo

    repo = Repo(root, ref="HEAD")
    return dp.plan(repo, "example-org/metrics", repo.config(), {})


MAU = "urn:li:metric:(urn:li:dataPlatform:datahub,engagement,mau)"
WAU = "urn:li:metric:(urn:li:dataPlatform:datahub,engagement,weekly_active_users)"


def test_frontmatter_references_become_edges(metrics_repo):
    g = _plan(metrics_repo)
    mau = g["docs"]["domains/engagement/guides/mau.md"]
    # The page links its dashboard and its table. A document cannot link a Metric (DocumentInfo's relationship
    # allows datasets, terms, dashboards ...); the metric links back to its page instead.
    assert mau["related_assets"] == [
        "urn:li:dashboard:(looker,engagement)",
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.events,PROD)",
    ]
    # The domain page is not one of ctx's page kinds, but it publishes, so it can be referenced.
    assert mau["related_documents"] == [
        file_urn("example-org/metrics", "domains/engagement/domain.md")
    ]
    assert mau["terms"] == ["urn:li:glossaryTerm:engagement.active_user"]
    # Only owners with a DataHub identity: a GitHub team and the placeholder are left out.
    assert mau["owners"] == ["urn:li:corpuser:analyst@example.com"]
    assert g["docs"]["domains/engagement/domain.md"]["owners"] == [
        "urn:li:corpuser:lead@example.com"
    ]
    # No identity map yet: the domain is not linked, and deploy says so rather than guessing a DataHub Domain.
    assert g["unresolved"] == [
        "domain:engagement (no DataHub domain in .ctx/datahub.yaml; ctx reconcile --write links it)",
        "guide:missing",
    ]
    assert g["docs"]["domains/engagement/domain.md"]["domain"] is None


def test_a_datahub_that_accepts_metric_links_gets_them(metrics_repo):
    from datahub_context.pages import Repo

    repo = Repo(metrics_repo, ref="HEAD")
    g = dp.plan(
        repo, "example-org/metrics", repo.config(), {"related_asset_types": ["metric"]}
    )
    # The metric the page defines and the model metric it mentions.
    assert {MAU, WAU} <= set(
        g["docs"]["domains/engagement/guides/mau.md"]["related_assets"]
    )


def test_an_inline_ossie_metric_publishes_with_the_pages_metadata(metrics_repo):
    g = _plan(metrics_repo)
    m = next(x for x in g["metrics"] if x["id"] == "mau")
    assert (m["platform"], m["path"]) == ("datahub", "engagement")
    assert m["semantic_model"] == (
        "urn:li:semanticModel:(urn:li:dataPlatform:datahub,engagement,engagement_pages)"
    )
    assert m["expressions"] == [["SNOWFLAKE", "COUNT(DISTINCT events.user_id)"]]
    assert m["ai_context"] == {"synonyms": ["MAU"]}
    assert (m["id"], m["name"]) == ("mau", "Monthly Active Users")
    # No description in the Ossie metric: the page body explains it.
    assert m["description"].startswith("Distinct users")
    # Ossie has no owners, terms or tables; with no DATAHUB extension they come from the page.
    assert m["owners"] == ["urn:li:corpuser:analyst@example.com"]
    assert m["terms"] == ["urn:li:glossaryTerm:engagement.active_user"]
    assert m["upstream_datasets"] == [
        "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.events,PROD)"
    ]
    assert m["links"] == [
        [
            "https://github.com/example-org/metrics/blob/main/domains/engagement/guides/mau.md",
            "Defined in git: domains/engagement/guides/mau.md",
        ]
    ]


def test_a_semantic_model_publishes_its_metrics_through_the_datahub_extension(
    metrics_repo,
):
    g = _plan(metrics_repo)
    model = next(x for x in g["models"] if x["id"] == "engagement_model")
    assert model["definition"].startswith('version: "0.2.0.dev0"')
    m = next(x for x in g["metrics"] if x["id"] == "weekly_active_users")
    assert m["semantic_model"] == (
        "urn:li:semanticModel:(urn:li:dataPlatform:datahub,engagement,engagement_model)"
    )
    # Ossie's portable sql is published as ANSI SQL.
    assert m["expressions"] == [["ANSI_SQL", "COUNT(DISTINCT sessions.user_id)"]]
    assert m["ai_context"] == {
        "instructions": "Count users with a session in the week."
    }
    # Only the dataset the expression names, on the platform its DATAHUB extension gives.
    assert m["upstream_datasets"] == [
        "urn:li:dataset:(urn:li:dataPlatform:databricks,db.s.sessions,PROD)"
    ]
    assert m["owners"] == ["urn:li:corpuser:growth@example.com"]
    assert m["name"] == "Weekly Active Users (WAU)"
    assert m["links"][0][0].endswith("/domains/engagement/semantic/engagement.yaml")


def test_tables_are_not_linked_without_a_dataset_template(metrics_repo):
    from datahub_context.pages import Repo

    repo = Repo(metrics_repo, ref="HEAD")
    g = dp.plan(repo, "example-org/metrics", {}, {})
    assert "table:db.s.events" in g["unresolved"]
    assert next(x for x in g["metrics"] if x["id"] == "mau")["upstream_datasets"] == []


def test_ossie_extension_and_dialects():
    from datahub_context import ossie

    data, problem = ossie.extension(
        {"custom_extensions": [{"vendor_name": "DATAHUB", "data": "owners: [a@b.c]"}]},
        "metric",
    )
    assert data == {"owners": ["a@b.c"]} and problem is None
    assert "unknown key" in str(
        ossie.extension(
            {"custom_extensions": [{"vendor_name": "DATAHUB", "data": "owner: a"}]},
            "metric",
        )[1]
    )
    assert ossie.extension(
        {"custom_extensions": [{"vendor_name": "OTHER", "data": "x"}]}, "metric"
    ) == ({}, None)
    assert ossie.expressions(
        {
            "dialects": [
                {"dialect": "OSSIE_SQL_2026", "expression": "a"},
                {"dialect": "DAX", "expression": "b"},
            ]
        }
    ) == [("ANSI_SQL", "a"), ("OTHER", "b")]
    assert dp.owner_urn("urn:li:corpGroup:data") == "urn:li:corpGroup:data"
    assert dp.owner_urn("human:pmm") is None


def test_dry_run_publishes_edges_and_the_metrics(metrics_repo, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    pytest.importorskip("datahub.sdk.metric")
    from datahub.ingestion.run.pipeline import Pipeline

    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=metrics_repo,
        prefix="",
        owner_repo="example-org/metrics",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph=json.loads(json.dumps(_plan(metrics_repo))),
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    mcps = json.loads(out.read_text())
    by = {(m["entityUrn"], m["aspectName"]): m["aspect"]["json"] for m in mcps}
    doc = file_urn("example-org/metrics", "domains/engagement/guides/mau.md")
    assert all(
        "metric" not in a["asset"] for a in by[(doc, "documentInfo")]["relatedAssets"]
    )
    assert by[(MAU, "institutionalMemory")]["elements"][0]["url"].endswith(
        "/blob/main/domains/engagement/guides/mau.md"
    )
    # The OKF import maps glossary_terms: a bare name resolves by term name in DataHub, so with no DataHub
    # to ask it stays unresolved (in okfProperties.raw) rather than guessed as an id.
    assert (doc, "glossaryTerms") not in by
    assert (
        by[(MAU, "metricInfo")]["expression"]["dialects"][0]["dialect"] == "SNOWFLAKE"
    )
    assert by[(MAU, "aiContext")]["synonyms"] == ["MAU"]
    assert by[(WAU, "metricUpstreams")]["datasetUpstreams"] == [
        {
            "destinationUrn": "urn:li:dataset:(urn:li:dataPlatform:databricks,db.s.sessions,PROD)"
        }
    ]
    model = (
        "urn:li:semanticModel:(urn:li:dataPlatform:datahub,engagement,engagement_model)"
    )
    assert by[(model, "semanticModelInfo")]["name"] == "engagement_model"


def _info(title, text, **props):
    from types import SimpleNamespace

    return SimpleNamespace(
        title=title, contents=SimpleNamespace(text=text), customProperties=props
    )


BODY = "# Decks\n\nUse the hub copy.\n"
TITLE = "Decks and where they live"


def test_a_page_edited_in_datahub_is_detected():
    stamp = dp.published_hash(TITLE, BODY)
    no_history = lambda commit, path: None  # noqa: E731
    path = "shared/routing/decks.md"
    assert dp.page_view(path, PAGE) == (TITLE, BODY)
    # DataHub shows what ctx published.
    assert not dp.edited_in_datahub(
        path, PAGE, _info(TITLE, BODY, ctx_published_hash=stamp), no_history
    )
    # The text or the title was changed in DataHub.
    edited = _info(TITLE, BODY + "A DataHub edit.\n", ctx_published_hash=stamp)
    assert dp.edited_in_datahub(
        path, PAGE.replace("hub copy", "new copy"), edited, no_history
    )
    assert dp.edited_in_datahub(
        path, PAGE, _info("Renamed", BODY, ctx_published_hash=stamp), no_history
    )
    # DataHub already holds exactly the repo's new page: nothing would be lost.
    new_page = PAGE + "A DataHub edit.\n"
    assert not dp.edited_in_datahub(path, new_page, edited, no_history)


def test_a_page_published_before_stamps_is_checked_against_its_commit():
    path = "shared/routing/decks.md"
    old = {"abc": PAGE}
    show = lambda commit, p: old.get(commit) if p == path else None  # noqa: E731
    changed_repo = PAGE.replace("hub copy", "new copy")
    assert not dp.edited_in_datahub(
        path, changed_repo, _info(TITLE, BODY, github_commit_sha="abc"), show
    )
    edited = _info(TITLE, BODY + "x\n", github_commit_sha="abc")
    assert dp.edited_in_datahub(path, changed_repo, edited, show)
    # The deployed commit is not in this clone (a shallow CI checkout): unknown.
    assert (
        dp.edited_in_datahub(
            path,
            changed_repo,
            _info(TITLE, BODY + "x\n", github_commit_sha="zzz"),
            show,
        )
        is None
    )


class _Graph:
    """The reads the source makes of a DataHub holding one document."""

    def __init__(self, urn, info, aspects=None):
        self.urn, self.info, self.aspects = urn, info, aspects or {}

    def get_aspect(self, urn, aspect_class):
        if urn != self.urn:
            return None
        if aspect_class.__name__ == "DocumentInfoClass":
            return self.info
        return self.aspects.get(aspect_class.__name__)

    def exists(self, urn):
        return False

    def __getattr__(self, name):
        raise AttributeError(name)


def _run_against(clone, tmp_path, info, aspects=None, **keep):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext

    urn = file_urn("example-org/context", "shared/routing/decks.md")
    config = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={},
        **keep,
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    ctx.graph = _Graph(urn, info, aspects)  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    written = [
        wu.metadata.aspect
        for wu in source.get_workunits_internal()
        if getattr(wu.metadata, "aspectName", None) == "documentInfo"
        and wu.metadata.entityUrn == urn
    ]
    return source, written


def _edit_repo(clone):
    (clone / "shared/routing/decks.md").write_text(PAGE.replace("hub copy", "new copy"))
    _git(clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "edit")


def _edited(**props):
    from types import SimpleNamespace

    info = _info(
        TITLE,
        BODY + "Edited in DataHub.\n",
        ctx_published_hash=dp.published_hash(TITLE, BODY),
        **props,
    )
    info.lastModified = SimpleNamespace(
        actor="urn:li:corpuser:jane", time=1794400000000
    )
    return info


def _unchanged_hash():
    """The source's hash of PAGE: with it, the source would skip the file as already published."""
    from datahub.ingestion.source.repository_documents.source import (
        compute_source_hash,
    )
    from datahub.metadata.schema_classes import OkfBundleClass

    bundle = OkfBundleClass(
        location="https://github.com/example-org/context", rootPath="."
    )
    return compute_source_hash(PAGE, bundle=bundle, enable_okf=True)


def test_deploy_replaces_a_page_edited_in_datahub(clone, tmp_path):
    published = _info(TITLE, BODY, ctx_published_hash=dp.published_hash(TITLE, BODY))
    _edit_repo(clone)
    source, written = _run_against(clone, tmp_path, published)
    assert [w.contents.text for w in written] == [
        "\n" + BODY.replace("hub copy", "new copy")
    ]
    assert written[0].customProperties[dp.PUBLISHED_HASH_KEY] == dp.published_hash(
        TITLE, written[0].contents.text
    )
    assert not source.drift.overwritten

    # Git wins: the edit made in DataHub is replaced, and the run says who made it.
    source, written = _run_against(clone, tmp_path, _edited())
    assert len(written) == 1
    assert source.drift.overwritten == ["shared/routing/decks.md"]
    assert source.drift.details["shared/routing/decks.md"] == {
        "fields": ["content"],
        "by": "urn:li:corpuser:jane",
        "at": "2026-11-11T12:26:40Z",
        "repo_changed": True,  # the file changed in the repo too since it was deployed
    }

    # Kept on request, for every page or one.
    for keep in ({"keep_edits": True}, {"keep_paths": ["shared/routing/decks.md"]}):
        source, written = _run_against(clone, tmp_path, _edited(), **keep)
        assert written == [] and source.drift.kept == ["shared/routing/decks.md"]
        assert source.report.files_skipped_unchanged == 0

    # Kept while the open write-back pull request proposes it: listed as proposed, not as kept on request.
    source, written = _run_against(
        clone, tmp_path, _edited(), proposed_paths=["shared/routing/decks.md"]
    )
    assert written == [] and source.drift.proposed == ["shared/routing/decks.md"]
    assert not source.drift.kept and not source.drift.overwritten
    # --keep wins: the edit is the run's to keep, whatever write-back proposes.
    source, written = _run_against(
        clone,
        tmp_path,
        _edited(),
        keep_paths=["shared/routing/decks.md"],
        proposed_paths=["shared/routing/decks.md"],
    )
    assert (
        source.drift.kept == ["shared/routing/decks.md"] and not source.drift.proposed
    )
    # A pull request that changes other pages proposes nothing here: git wins.
    source, written = _run_against(
        clone, tmp_path, _edited(), proposed_paths=["shared/routing/other.md"]
    )
    assert len(written) == 1 and source.drift.overwritten == ["shared/routing/decks.md"]


def test_deploy_replaces_an_edit_even_when_the_file_did_not_change(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    edited = _edited(source_content_hash=_unchanged_hash())
    source, written = _run_against(clone, tmp_path, edited)
    assert len(written) == 1 and source.drift.overwritten == ["shared/routing/decks.md"]

    source, written = _run_against(
        clone, tmp_path, edited, keep_paths=["shared/routing/decks.md"]
    )
    assert written == [] and source.drift.kept == ["shared/routing/decks.md"]


def _tag(urn, origin=None):
    from datahub.metadata.schema_classes import (
        MetadataAttributionClass,
        TagAssociationClass,
    )

    attribution = (
        MetadataAttributionClass(
            time=0, actor="urn:li:corpuser:datahub", sourceDetail={"origin": origin}
        )
        if origin
        else None
    )
    return TagAssociationClass(tag=urn, attribution=attribution)


def test_metadata_drift():
    class _A:
        def __init__(self, origin):
            self.sourceDetail = {"origin": origin}

    want = {"tags": ({"urn:li:tag:a"}, True)}
    # In step: the file's tag, attributed to it.
    assert dp.metadata_drift(want, {"tags": [("urn:li:tag:a", _A("okf"))]}) == ([], {})
    # Removed in DataHub.
    assert dp.metadata_drift(want, {"tags": []}) == (["tags"], {})
    # Still claimed by the file, but the file dropped it.
    gone = {"tags": [("urn:li:tag:a", _A("okf"))]}
    assert dp.metadata_drift({"tags": (set(), True)}, gone) == (["tags"], {})
    # ...unless an entry did not resolve: the import then removes nothing, so no deploy could repair it.
    assert dp.metadata_drift({"tags": (set(), False)}, gone) == ([], {})
    # Added in DataHub with no attribution: reported, not drift deploy repairs.
    assert dp.metadata_drift(
        want, {"tags": [("urn:li:tag:a", _A("okf")), ("urn:li:tag:x", None)]}
    ) == ([], {"tags": ["urn:li:tag:x"]})
    # Another source's value is that source's.
    assert dp.metadata_drift(
        want, {"tags": [("urn:li:tag:a", _A("okf")), ("urn:li:tag:y", _A("pii"))]}
    ) == ([], {})
    # A file value present without attribution (written back from DataHub) counts as present.
    assert dp.metadata_drift(want, {"tags": [("urn:li:tag:a", None)]}) == ([], {})


def test_expected_values_match_the_okf_import(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    source, _ = _run_against(clone, tmp_path, None)
    # Trimmed as the import trims; a non-string entry is unresolved, so removals are off for the key.
    assert source._expected_values([" billing", "billing"], "tags") == (
        {"urn:li:tag:billing"},
        True,
    )
    assert source._expected_values(["billing", 2024], "tags") == (
        {"urn:li:tag:billing"},
        False,
    )
    assert source._expected_values("billing", "tags") == ({"urn:li:tag:billing"}, True)
    assert source._expected_values(None, "tags") == (set(), True)
    # An invalid URN is one unresolved entry, not a failed check.
    assert source._expected_values(["urn:li:corpuser:x"], "tags") == (set(), False)


def test_an_unchanged_page_whose_tags_changed_in_datahub_is_rewritten(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.metadata.schema_classes import GlobalTagsClass

    published = _info(
        TITLE,
        BODY,
        ctx_published_hash=dp.published_hash(TITLE, BODY),
        source_content_hash=_unchanged_hash(),
    )
    # Nothing changed: skipped.
    source, written = _run_against(clone, tmp_path, published)
    assert written == [] and not source.drift.overwritten

    # The page has no tags; DataHub holds one the file once had, still attributed to it: rewritten.
    stale = {"GlobalTagsClass": GlobalTagsClass(tags=[_tag("urn:li:tag:old", "okf")])}
    source, written = _run_against(clone, tmp_path, published, stale)
    assert len(written) == 1 and source.drift.overwritten == ["shared/routing/decks.md"]
    assert source.drift.details["shared/routing/decks.md"]["fields"] == ["tags"]

    # A tag added in DataHub with no attribution is listed, not removed, and the page stays skipped.
    added = {"GlobalTagsClass": GlobalTagsClass(tags=[_tag("urn:li:tag:billing")])}
    source, written = _run_against(clone, tmp_path, published, added)
    assert written == [] and not source.drift.overwritten
    assert source.drift.added_in_datahub == {
        "shared/routing/decks.md": {"tags": ["urn:li:tag:billing"]}
    }


def test_values_added_in_datahub_are_listed_on_a_changed_page_too(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.metadata.schema_classes import GlobalTagsClass

    _edit_repo(clone)
    published = _info(TITLE, BODY, ctx_published_hash=dp.published_hash(TITLE, BODY))
    added = {"GlobalTagsClass": GlobalTagsClass(tags=[_tag("urn:li:tag:pii")])}
    source, written = _run_against(clone, tmp_path, published, added)
    assert len(written) == 1 and not source.drift.overwritten  # the repo's own change
    assert source.drift.added_in_datahub == {
        "shared/routing/decks.md": {"tags": ["urn:li:tag:pii"]}
    }


def test_a_check_that_breaks_exits_3_not_1(monkeypatch):
    from click.testing import CliRunner

    from datahub_context import cli

    def boom(**kwargs):
        raise ConnectionError("DataHub is down")

    monkeypatch.setattr(cli, "_deploy", boom)
    result = CliRunner().invoke(cli.main, ["deploy", "--check"])
    assert result.exit_code == 3 and "could not check" in result.output
    # A deploy that breaks is not a check: the error is raised as before.
    result = CliRunner().invoke(cli.main, ["deploy"])
    assert isinstance(result.exception, ConnectionError)


def test_a_repo_change_not_yet_deployed_is_not_a_change_in_datahub(clone, tmp_path):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    _edit_repo(clone)
    published = _info(TITLE, BODY, ctx_published_hash=dp.published_hash(TITLE, BODY))
    source, written = _run_against(clone, tmp_path, published)
    assert len(written) == 1 and not source.drift.overwritten
    assert source.drift.not_deployed == ["shared/routing/decks.md"]


def test_only_a_text_edit_names_who_made_it(clone, tmp_path):
    from types import SimpleNamespace

    drift = dp.Drift()
    info = SimpleNamespace(
        lastModified=SimpleNamespace(actor="urn:li:corpuser:ci", time=0)
    )
    drift.note("a.md", ["tags"], info)
    assert drift.details["a.md"] == {"fields": ["tags"]}
    drift.note("b.md", ["content"], info)
    assert drift.details["b.md"]["by"] == "urn:li:corpuser:ci"


OWNED = PAGE.replace(
    "owners: [human:pmm]", "owners: [commerce-analytics@example.com, lead@example.com]"
)
LEFT_OUT = "urn:li:corpuser:commerce-analytics@example.com"


@pytest.mark.parametrize("okf", [True, False])
def test_an_owner_left_out_is_not_linked_and_stays_in_the_frontmatter(
    clone, tmp_path, okf
):
    # A bare id DataHub has no user for is left out; an email it has no user for yet is linked as written.
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    from datahub_context.pages import Repo

    (clone / "shared/routing/decks.md").write_text(
        OWNED.replace("lead@example.com]", "lead@example.com, jdoe]")
    )
    _git(clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "own")
    graph = dp.plan(Repo(clone), "example-org/context", {}, {"okf": okf})
    missing = {LEFT_OUT, "urn:li:corpuser:jdoe"}

    def gql(_q, variables):
        return {
            "entities": [
                {"urn": u, "exists": u not in missing} for u in variables["urns"]
            ]
        }

    assert [o.owner for o in dp.check_owners(graph, gql)] == [
        "commerce-analytics@example.com",
        "jdoe",
    ]
    assert graph["owners_left_out"] == ["urn:li:corpuser:jdoe"]
    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=clone,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": okf},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph=graph,
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    urn = file_urn("example-org/context", "shared/routing/decks.md")
    mcps = [m for m in json.loads(out.read_text()) if m.get("entityUrn") == urn]
    ownership = json.dumps([m for m in mcps if m["aspectName"] == "ownership"])
    assert "lead@example.com" in ownership and LEFT_OUT in ownership
    assert "jdoe" not in ownership
    # The frontmatter record keeps every entry: okfProperties.raw, and the fm.owners property.
    info = next(m for m in mcps if m["aspectName"] == "documentInfo")["aspect"]["json"]
    assert "jdoe" in info["customProperties"]["fm.owners"]
    if okf:
        okf_props = next(m for m in mcps if m["aspectName"] == "okfProperties")
        assert "jdoe" in okf_props["aspect"]["json"]["raw"]


def test_an_owner_left_out_is_not_expected_in_datahub(clone, tmp_path):
    source, _ = _run_against(clone, tmp_path, None)
    owners = ["commerce-analytics@example.com", "lead@example.com"]
    assert source._expected_values(owners, "owners") == (
        {LEFT_OUT, "urn:li:corpuser:lead@example.com"},
        True,
    )
    source._owners_left_out = frozenset({LEFT_OUT})
    assert source._expected_values(owners, "owners") == (
        {"urn:li:corpuser:lead@example.com"},
        True,
    )


def test_plan_records_the_owners_of_pages_models_and_metric_extensions(metrics_repo):
    model = metrics_repo / "domains/engagement/semantic/engagement.yaml"
    model.write_text(
        MODEL.replace(
            "description: Engagement measures.\n",
            "description: Engagement measures.\ncustom_extensions:\n  - vendor_name: DATAHUB\n"
            "    data: |\n      owners: [' modeler@example.com', jdoe, 'TODO(owner)']\n",
        )
    )
    _git(
        metrics_repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "o"
    )
    g = _plan(metrics_repo)
    user = "urn:li:corpuser:{}".format
    # The model's own owners, then its metric's DATAHUB extension: one entry per owner for the file.
    assert g["owners"]["domains/engagement/semantic/engagement.yaml"] == {
        "named": [
            ["modeler@example.com", user("modeler@example.com")],
            ["jdoe", user("jdoe")],
            ["growth@example.com", user("growth@example.com")],
        ],
        "unnamed": [],
    }
    assert g["owners"]["domains/engagement/guides/mau.md"] == {
        "named": [["analyst@example.com", user("analyst@example.com")]],
        "unnamed": [],
    }
    # Trimmed, and a bare id read as the user it would be (check_owners leaves it out unless DataHub has it).
    m = next(x for x in g["models"] if x["id"] == "engagement_model")
    assert m["owners"] == [user("jdoe"), user("modeler@example.com")]


def test_a_page_the_okf_import_does_not_map_is_rewritten_for_an_owner_datahub_lacks(
    clone, tmp_path, monkeypatch
):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext
    from datahub.ingestion.source.github_documents.github_documents_source import (
        GitHubDocumentsSource,
    )
    from datahub.metadata.schema_classes import (
        OwnerClass,
        OwnershipClass,
        OwnershipTypeClass,
    )

    path = "shared/routing/decks.md"
    urn = file_urn("example-org/context", path)
    lead = "urn:li:corpuser:lead@example.com"

    def source_with(owners, **keep):
        config = dp.recipe(
            repo_path=clone,
            prefix="",
            owner_repo="example-org/context",
            branch="main",
            ref="HEAD",
            target={"okf": False},
            sink={},
            graph={"docs": {path: {"owners": [lead]}}},
            **keep,
        )["source"]["config"]
        config["stateful_ingestion"] = {"enabled": False}
        ctx = PipelineContext(run_id="t")
        aspects = {
            "OwnershipClass": OwnershipClass(
                owners=[
                    OwnerClass(owner=o, type=OwnershipTypeClass.TECHNICAL_OWNER)
                    for o in owners
                ]
            )
        }
        # DataHub holds no DocumentInfo here, so no edit, state or link difference is seen.
        ctx.graph = _Graph(urn, None, aspects)  # type: ignore[assignment]
        source = dp.LocalGitHubDocumentsSource.create(config, ctx)
        source.client.last_file = (path, PAGE)
        return source

    # The file is unchanged: only the owners decide.
    monkeypatch.setattr(
        GitHubDocumentsSource, "_should_skip_unchanged_file", lambda *a, **k: True
    )
    missing = source_with([])
    assert not missing._should_skip_unchanged_file(urn, is_okf_concept=False)
    # Listed as DataHub differing from the repo (what --check reports), and rewritten (git wins).
    assert missing.drift.overwritten == [path]
    assert missing.drift.details[path]["fields"] == ["owners"]
    assert missing.drift.values[path]["owners"] == {
        "only_in_repo": [lead],
        "only_in_datahub": [],
    }
    # A page this run keeps is not rewritten.
    kept = source_with([], keep_paths=[path])
    assert kept._should_skip_unchanged_file(urn, is_okf_concept=False)
    assert kept.drift.kept == [path] and not kept.drift.overwritten
    # DataHub has the owner (and one added there): skipped, nothing to say.
    both = source_with([lead, "urn:li:corpuser:other"])
    assert both._should_skip_unchanged_file(urn, is_okf_concept=False)
    assert not both.drift.details
    # An OKF page's owners are the import's: this check does not apply.
    okf = source_with([])
    assert okf._should_skip_unchanged_file(urn, is_okf_concept=True)
    assert not okf.drift.details


# ---------------------------------------------------------------- a page that links to itself

TABLE_PAGE = """---
id: table:demo_db.customer.orders
type: Table
title: Orders
covers: [table:demo_db.customer.orders]
related: [guide:refunds]
---

One row per order.
"""

GUIDE_PAGE = """---
id: guide:refunds
type: Guide
title: Refunds
covers: [table:demo_db.customer.orders]
related: [guide:refunds]
---

Refunds are negative orders.
"""

TABLE = "domains/sales/tables/orders.md"
GUIDE = "domains/sales/guides/refunds.md"
ORDERS = "urn:li:dataset:(urn:li:dataPlatform:snowflake,demo_db.customer.orders,PROD)"


@pytest.fixture
def self_linking_repo(tmp_path: Path) -> Path:
    root = tmp_path / "s"
    for path, text in ((TABLE, TABLE_PAGE), (GUIDE, GUIDE_PAGE)):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    (root / "ctx.yaml").write_text(
        "domains:\n  sales: {name: Sales, path: domains/sales}\n"
        "sync:\n  table_dataset_urn: urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)\n"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    return root


def _self_plan(root: Path) -> dict:
    from datahub_context.pages import Repo

    repo = Repo(root, ref="HEAD")
    return dp.plan(repo, "example-org/analytics", repo.config(), {})


def test_a_table_page_covering_its_own_table_is_not_related_to_itself(
    self_linking_repo,
):
    g = _self_plan(self_linking_repo)
    table = g["docs"][TABLE]
    # Its own table is its dataset already, and its other links stay.
    assert table["related_assets"] == [ORDERS]
    assert table["related_documents"] == [file_urn("example-org/analytics", GUIDE)]
    # The guide covers the table: its dataset and the table's page; naming itself in `related` is dropped.
    guide = g["docs"][GUIDE]
    assert guide["related_assets"] == [ORDERS]
    assert guide["related_documents"] == [file_urn("example-org/analytics", TABLE)]
    assert g["self_links"] == {
        GUIDE: ["related: guide:refunds"],
        TABLE: ["covers: table:demo_db.customer.orders"],
    }
    assert not [u for u in g["unresolved"] if "orders" in u or "refunds" in u]


def test_the_self_links_are_said_in_one_line():
    assert dp.self_link_note({}) is None
    # A Table page's own table: its dataset is linked already, so the link is implied.
    assert (
        dp.self_link_note({TABLE: ["covers: table:demo_db.customer.orders"]})
        == f"{TABLE}: covers its own table; that link is implied and was skipped"
    )
    assert (
        dp.self_link_note({GUIDE: ["related: guide:refunds"]})
        == f"{GUIDE}: links to itself in related; that link was skipped"
    )
    # Any other self-link makes the line neutral: nothing about it is implied.
    assert dp.self_link_note(
        {
            GUIDE: ["related: guide:refunds", "depends_on: guide:refunds"],
            "m.md": ["covers: metric:sales.revenue"],
            TABLE: ["covers: table:demo_db.customer.orders"],
        }
    ) == (
        f"{GUIDE}: links to itself in related, links to itself in depends_on; m.md: links to itself in covers; "
        f"{TABLE}: covers its own table; those links were skipped"
    )
    two_tables = {f"t{i}.md": [f"covers: table:db.s.t{i}"] for i in range(2)}
    assert dp.self_link_note(two_tables).endswith(
        "; those links are implied and were skipped"
    )


def test_many_self_linking_pages_stay_one_line():
    many = {f"p{i:02}.md": [f"related: guide:p{i:02}"] for i in range(13)}
    note = dp.self_link_note(many)
    assert "\n" not in note
    assert "p09.md: links to itself in related; and 3 more files;" in note
    assert "p10.md" not in note
    assert dp.self_link_note(many, files=13).count(".md") == 13


def test_a_metric_page_covering_its_own_metric_is_not_related_to_itself(tmp_path):
    root = tmp_path / "m"
    path = "domains/sales/metrics/revenue.md"
    (root / path).parent.mkdir(parents=True)
    (root / path).write_text(
        "---\nid: metric:sales.revenue\ntype: Metric\ntitle: Revenue\n"
        "covers: [metric:sales.revenue]\n"
        "metric:\n  name: revenue\n  expression:\n    sql: SUM(orders.amount)\n---\n\nRevenue.\n"
    )
    (root / "ctx.yaml").write_text(
        "domains:\n  sales: {name: Sales, path: domains/sales}\n"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init")
    from datahub_context.pages import Repo

    repo = Repo(root, ref="HEAD")
    # A DataHub that cannot link a Metric: the id is the page's own, so it is not a related document either.
    g = dp.plan(repo, "example-org/analytics", repo.config(), {})
    assert g["docs"][path]["related_documents"] == []
    assert g["self_links"] == {path: ["covers: metric:sales.revenue"]}
    # One that can: the page links its metric, which is not itself.
    g = dp.plan(
        repo,
        "example-org/analytics",
        repo.config(),
        {"related_asset_types": ["metric"]},
    )
    assert g["docs"][path]["related_assets"] == [
        "urn:li:metric:(urn:li:dataPlatform:datahub,sales,revenue)"
    ]
    assert g["self_links"] == {}


def _dry_run_mcps(root: Path, graph: dict, tmp_path: Path) -> tuple[list, object]:
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=root,
        prefix="",
        owner_repo="example-org/analytics",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph=json.loads(json.dumps(graph)),
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    pipeline = Pipeline.create(rec)
    pipeline.run()
    return json.loads(out.read_text()), pipeline.source


def test_a_dry_run_publishes_a_self_covering_table_page_with_its_other_links(
    self_linking_repo, tmp_path
):
    mcps, source = _dry_run_mcps(
        self_linking_repo, _self_plan(self_linking_repo), tmp_path
    )
    by = {(m["entityUrn"], m["aspectName"]): m["aspect"]["json"] for m in mcps}
    table, guide = (file_urn("example-org/analytics", p) for p in (TABLE, GUIDE))
    info = by[(table, "documentInfo")]
    assert [a["asset"] for a in info["relatedAssets"]] == [ORDERS]
    assert [d["document"] for d in info["relatedDocuments"]] == [guide]
    assert [d["document"] for d in by[(guide, "documentInfo")]["relatedDocuments"]] == [
        table
    ]
    assert source.links_not_written == {}


def test_a_link_datahub_refuses_leaves_out_that_link_not_the_deploy(
    self_linking_repo, tmp_path
):
    """The backstop when the plan let one through: the SDK raises on a URN it cannot read, or a document related
    to itself; the page publishes without that link, and the file and the link's kind are named."""
    g = _self_plan(self_linking_repo)
    table, guide = (file_urn("example-org/analytics", p) for p in (TABLE, GUIDE))
    g["docs"][TABLE]["related_assets"] = ["urn:li:dataset:orders", ORDERS]
    g["docs"][GUIDE]["related_documents"] = [guide, table]
    mcps, source = _dry_run_mcps(self_linking_repo, g, tmp_path)
    by = {(m["entityUrn"], m["aspectName"]): m["aspect"]["json"] for m in mcps}
    assert [a["asset"] for a in by[(table, "documentInfo")]["relatedAssets"]] == [
        ORDERS
    ]
    assert [d["document"] for d in by[(guide, "documentInfo")]["relatedDocuments"]] == [
        table
    ]
    assert sorted(source.links_not_written) == [GUIDE, TABLE]
    # The SDK's own wording is not ours to pin: the kind and the URN are.
    assert source.links_not_written[TABLE][0].startswith(
        "related asset urn:li:dataset:orders: "
    )
    assert source.links_not_written[GUIDE] == [
        f"related document {guide}: the page itself"
    ]


def test_deploy_says_which_pages_link_to_themselves(monkeypatch, tmp_path):
    from test_lifecycle import _deploy_cli

    from datahub_context import lifecycle as lc

    root = _self_cli_repo(tmp_path)
    env = {"HOME": str(tmp_path)}
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--dry-run", env=env)
    assert r.exit_code == 0, r.output
    assert f"  {SELF_NOTE}\n" in r.output
    assert "Traceback" not in r.output
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--dry-run", "--json", env=env)
    doc = json.loads(r.stdout)
    assert doc["ok"]
    assert doc["links_skipped"] == {
        "shared/tables/orders.md": ["covers: table:demo_db.customer.orders"]
    }


def test_an_asset_urn_datahub_cannot_read_is_unresolved_before_the_run(
    self_linking_repo,
):
    (self_linking_repo / TABLE).write_text(
        TABLE_PAGE.replace(
            "related: [guide:refunds]\n",
            "related: [guide:refunds]\nrelated_assets: [urn:li:dataset:orders]\n",
        )
    )
    _git(
        self_linking_repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qam",
        "bad urn",
    )
    g = _self_plan(self_linking_repo)
    # Never sent, so never expected in DataHub either.
    assert g["docs"][TABLE]["related_assets"] == [ORDERS]
    bad = [u for u in g["unresolved"] if u.startswith("urn:li:dataset:orders")]
    assert len(bad) == 1
    assert bad[0].startswith(
        f"urn:li:dataset:orders in {TABLE} (not a URN DataHub can read: "
    )


def _links_source(root: Path, graph: dict, path: str, info):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext

    config = dp.recipe(
        repo_path=root,
        prefix="",
        owner_repo="example-org/analytics",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={},
        graph=json.loads(json.dumps(graph)),
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    urn = file_urn("example-org/analytics", path)
    ctx.graph = _Graph(urn, info)  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    source.client.last_file = (path, (root / path).read_text())
    return source, urn


def test_links_never_written_are_never_missing(self_linking_repo):
    """A page whose links DataHub already has is not rewritten for the links ctx leaves out: its own URN, and an
    asset URN DataHub cannot read (left out by the plan)."""
    from types import SimpleNamespace

    (self_linking_repo / TABLE).write_text(
        TABLE_PAGE.replace(
            "related: [guide:refunds]\n",
            "related: [guide:refunds]\nrelated_assets: [urn:li:dataset:orders]\n",
        )
    )
    _git(
        self_linking_repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qam",
        "bad urn",
    )
    g = _self_plan(self_linking_repo)
    table, guide = (file_urn("example-org/analytics", p) for p in (TABLE, GUIDE))
    info = SimpleNamespace(
        relatedAssets=[SimpleNamespace(asset=ORDERS)],
        relatedDocuments=[SimpleNamespace(document=guide)],
    )
    source, urn = _links_source(self_linking_repo, g, TABLE, info)
    assert not source._links_differ(urn)
    # A related document that is the document itself (as the source can resolve it) is not expected either.
    g["docs"][TABLE]["related_documents"] = [guide, table]
    source, urn = _links_source(self_linking_repo, g, TABLE, info)
    assert not source._links_differ(urn)
    # A link DataHub lacks still is.
    info.relatedDocuments = []
    source, urn = _links_source(self_linking_repo, g, TABLE, info)
    assert source._links_differ(urn)


def _self_cli_repo(tmp_path: Path, text: str = TABLE_PAGE) -> Path:
    from test_lifecycle import _cli_repo
    from test_lifecycle import _git as _cli_git

    root = _cli_repo(tmp_path)
    (root / "ctx.yaml").write_text(
        (root / "ctx.yaml").read_text()
        + "sync:\n  table_dataset_urn: urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)\n"
    )
    (root / "shared/tables").mkdir(parents=True)
    (root / "shared/tables/orders.md").write_text(text)
    _cli_git(root, "add", "-A")
    _cli_git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "t")
    return root


SELF_NOTE = "shared/tables/orders.md: covers its own table; that link is implied and was skipped"
REFUSED = {"shared/guides/mau.md": ["owner urn:li:corpuser:x: refused"]}
REFUSED_LINE = "shared/guides/mau.md: left out, DataHub refuses it: owner urn:li:corpuser:x: refused"


BAD_URN_TABLE = TABLE_PAGE.replace(
    "related: [guide:refunds]\n",
    "related: [guide:refunds]\nrelated_assets: [urn:li:dataset:orders]\n",
)
UNREADABLE = "left out: urn:li:dataset:orders in shared/tables/orders.md (not a URN DataHub can read: "


def test_a_publish_reports_skipped_refused_and_unreadable_links_everywhere(
    monkeypatch, tmp_path
):
    from test_lifecycle import _deploy_cli

    from datahub_context import lifecycle as lc

    root = _self_cli_repo(tmp_path, BAD_URN_TABLE)
    summary = tmp_path / "summary.md"
    env = {
        "HOME": str(tmp_path),
        "GITHUB_ACTIONS": "true",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    r = _deploy_cli(monkeypatch, root, lc.Report(), env=env, links_not_written=REFUSED)
    assert r.exit_code == 0, r.output
    assert "Traceback" not in r.output
    assert f"  {SELF_NOTE}\n" in r.output
    assert "    shared/guides/mau.md: owner urn:li:corpuser:x: refused\n" in r.output
    # A self-link is harmless: a publish says it in its summary line, not as an annotation.
    assert "::notice title=ctx deploy::" not in r.output
    assert f"::warning title=ctx deploy::{REFUSED_LINE}\n" in r.output
    assert f"::warning title=ctx deploy::{UNREADABLE}" in r.output
    text = summary.read_text()
    # A publish's job summary lists them under what needs a look.
    assert "## ctx deploy: published " in text and "### Needs a look" in text
    assert f"- {SELF_NOTE}\n" in text and f"- {REFUSED_LINE}\n" in text
    assert f"- {UNREADABLE}" in text

    summary.unlink()
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        env={**env, "GITHUB_ACTIONS": ""},
        links_not_written=REFUSED,
    )
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["published"]
    assert doc["links_skipped"] == {
        "shared/tables/orders.md": ["covers: table:demo_db.customer.orders"]
    }
    assert doc["links_not_written"] == REFUSED
    assert SELF_NOTE in doc["warning"] and REFUSED_LINE in doc["warning"]
    assert UNREADABLE in doc["warning"]


def test_a_dry_run_annotates_a_self_link(monkeypatch, tmp_path):
    from test_lifecycle import _deploy_cli

    from datahub_context import lifecycle as lc

    env = {"HOME": str(tmp_path), "GITHUB_ACTIONS": "true"}
    r = _deploy_cli(
        monkeypatch, _self_cli_repo(tmp_path), lc.Report(), "--dry-run", env=env
    )
    assert r.exit_code == 0, r.output
    assert f"::notice title=ctx deploy::{SELF_NOTE}\n" in r.output


def test_a_check_reports_no_links(monkeypatch, tmp_path):
    """The hourly --check is about drift: the deploy's link notes stay out of its annotations, summary and JSON."""
    from test_lifecycle import _deploy_cli

    from datahub_context import lifecycle as lc

    root = _self_cli_repo(tmp_path, BAD_URN_TABLE)
    summary = tmp_path / "summary.md"
    env = {
        "HOME": str(tmp_path),
        "GITHUB_ACTIONS": "true",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    r = _deploy_cli(
        monkeypatch, root, lc.Report(), "--check", env=env, links_not_written=REFUSED
    )
    assert r.exit_code == 0, r.output
    assert "::notice title=ctx deploy" not in r.output
    assert "::warning title=ctx deploy" not in r.output
    assert not summary.exists() or "links left out" not in summary.read_text()
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--check",
        "--json",
        env={**env, "GITHUB_ACTIONS": ""},
        links_not_written=REFUSED,
    )
    warning = json.loads(r.stdout).get("warning") or ""
    assert SELF_NOTE not in warning and REFUSED_LINE not in warning
    assert "left out" not in warning


def test_a_dry_run_summary_lists_skipped_and_refused_links(monkeypatch, tmp_path):
    from test_lifecycle import _deploy_cli

    from datahub_context import lifecycle as lc

    root = _self_cli_repo(tmp_path)
    summary = tmp_path / "summary.md"
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)}
    r = _deploy_cli(
        monkeypatch, root, lc.Report(), "--dry-run", env=env, links_not_written=REFUSED
    )
    assert r.exit_code == 0, r.output
    assert f"  {SELF_NOTE}\n" in r.output
    text = summary.read_text()
    # Under "Needs a look", once: a dry run writes no second section.
    assert "### Needs a look" in text
    assert f"- {SELF_NOTE}\n" in text and f"- {REFUSED_LINE}\n" in text
    assert "links left out" not in text
