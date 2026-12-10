# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What `ctx deploy` writes for a page: the connector's OKF import plus ctx's `fm.*` properties."""

import datetime as dt
import json
from pathlib import Path

import pytest

from datahub_context import deploy as dp
from datahub_context.identity import file_urn

pytest.importorskip("datahub.ingestion.source.github_documents.github_documents_source")

REPO = "example-org/analytics"
PATH = "shared/routing/decks.md"
FRONTMATTER = """---
id: routing:decks
type: Routing
title: Decks and where they live
status: stable
audience: internal
owners: [analyst@example.com, "@example-org/sales", TODO(owner)]
tags: [sales]
glossary_terms: ["urn:li:glossaryTerm:revenue"]
stale_after: 2027-01-28T00:00:00Z
verified: {by: "human:analyst", at: 2026-10-01T00:00:00Z}
---
"""
BODY = "\n# Decks\n\nUse the hub copy.\n"
PAGE = FRONTMATTER + BODY
PLAIN = "# Plain notes\n\nNo frontmatter here.\n"
INDEX = '---\nokf_version: "0.2"\n---\n# Index\n'


@pytest.fixture
def repo(make_repo) -> Path:
    return make_repo({PATH: PAGE, "shared/notes.md": PLAIN, "index.md": INDEX})


def _deploy(repo: Path, out: Path, **kw) -> list[dict]:
    from datahub.ingestion.run.pipeline import Pipeline

    rec = dp.recipe(
        repo_path=repo,
        prefix="",
        owner_repo=REPO,
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={"type": "file", "config": {"filename": str(out)}},
        **kw,
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    return json.loads(out.read_text())


def _aspects(mcps: list[dict], urn: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for m in mcps:
        if m["entityUrn"] == urn:
            out.setdefault(m["aspectName"], []).append(m["aspect"]["json"])
    return out


def test_deployed_page_keeps_what_readers_filter_on(repo, tmp_path):
    """The invariants downstream readers depend on, the same before and after the OKF import."""
    urn = file_urn(REPO, PATH)
    assert urn.startswith("urn:li:document:github.example-org.analytics.")
    info = _aspects(_deploy(repo, tmp_path / "mcps.json"), urn)["documentInfo"][-1]
    props = info["customProperties"]
    assert {k: v for k, v in props.items() if k.startswith("fm.")} == {
        "fm.id": "routing:decks",
        "fm.type": "Routing",
        "fm.title": "Decks and where they live",
        "fm.status": "stable",
        "fm.audience": "internal",
        "fm.owners": '["analyst@example.com","@example-org/sales","TODO(owner)"]',
        "fm.tags": '["sales"]',
        "fm.glossary_terms": '["urn:li:glossaryTerm:revenue"]',
        "fm.stale_after": "2027-01-28T00:00:00Z",
        "fm.verified": '{"by":"human:analyst","at":"2026-10-01 00:00:00+00:00"}',
    }
    assert props["github_repo"] == REPO
    assert props["github_file_path"] == PATH
    assert info["title"] == "Decks and where they live"
    assert (
        info["source"]["externalUrl"] == f"https://github.com/{REPO}/blob/main/{PATH}"
    )
    assert info["lastModified"]["actor"] and info["lastModified"]["time"] > 0
    text = info["contents"]["text"]
    assert "---" not in text and "type: Routing" not in text
    assert text.lstrip("\n") == BODY.lstrip("\n")


def test_markdown_without_frontmatter_deploys_as_the_file(repo, tmp_path):
    urn = file_urn(REPO, "shared/notes.md")
    aspects = _aspects(_deploy(repo, tmp_path / "mcps.json"), urn)
    info = aspects["documentInfo"][-1]
    assert info["title"] == "notes.md"
    assert info["contents"]["text"] == PLAIN
    assert not any(k.startswith("fm.") for k in info["customProperties"])
    assert info["customProperties"]["github_repo"] == REPO
    assert not (aspects.get("okfProperties") or [{}])[-1].get("raw")


def test_a_page_carries_okf_properties_with_its_frontmatter_block(repo, tmp_path):
    from datahub.ingestion.source.repository_documents.source import (
        compute_file_content_hash,
    )

    urn = file_urn(REPO, PATH)
    aspects = _aspects(_deploy(repo, tmp_path / "mcps.json"), urn)
    okf = aspects["okfProperties"][-1]
    assert okf["raw"] == FRONTMATTER
    assert okf["type"] == "Routing" and okf["declaredId"] == "routing:decks"
    assert okf["conceptId"] == "shared/routing/decks"
    assert okf["bundle"]["rootPath"] == "." and okf["bundle"]["okfVersion"] == "0.2"
    assert okf["status"] == "stable"
    at = dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc).timestamp() * 1000
    assert okf["verified"] == [{"by": "human:analyst", "at": int(at)}]
    assert aspects["subTypes"][-1]["typeNames"] == ["Routing"]
    # The file is the frontmatter block followed by the body DataHub holds, and content_hash is that body's.
    info = aspects["documentInfo"][-1]
    assert okf["raw"] + info["contents"]["text"] == PAGE
    assert info["customProperties"]["content_hash"] == compute_file_content_hash(
        info["contents"]["text"]
    )


def _ops(mcp: dict) -> list[dict]:
    body = mcp["aspect"]["json"]
    return body["patch"] if isinstance(body, dict) else body


def test_owners_tags_and_terms_are_the_okf_imports(repo, tmp_path):
    """Technical owners, tags and terms attributed to the file; ctx adds no unattributed copies."""
    urn = file_urn(REPO, PATH)
    edges = {
        "owners": ["urn:li:corpuser:analyst@example.com"],
        "terms": ["urn:li:glossaryTerm:revenue"],
    }
    mcps = _deploy(repo, tmp_path / "mcps.json", graph={"docs": {PATH: edges}})
    mine = [m for m in mcps if m["entityUrn"] == urn]
    by_aspect = {(m["aspectName"], m["changeType"]) for m in mine}
    assert ("ownership", "UPSERT") not in by_aspect
    assert ("glossaryTerms", "UPSERT") not in by_aspect
    patches = {
        m["aspectName"]: [o["value"] for o in _ops(m) if o["op"] == "add"]
        for m in mine
        if m["changeType"] == "PATCH"
    }
    (owner,) = patches["ownership"]
    assert owner["owner"] == "urn:li:corpuser:analyst@example.com"
    assert owner["type"] == "TECHNICAL_OWNER"
    assert owner["attribution"]["sourceDetail"]["origin"] == "okf"
    assert [t["tag"] for t in patches["globalTags"]] == ["urn:li:tag:sales"]
    assert [t["urn"] for t in patches["glossaryTerms"]] == [
        "urn:li:glossaryTerm:revenue"
    ]


def test_a_page_the_okf_import_does_not_map_publishes_as_before(make_repo, tmp_path):
    """No `type`: no okfProperties; ctx still strips the frontmatter and writes fm.*, owners and terms."""
    from datahub.ingestion.source.repository_documents.source import (
        compute_file_content_hash,
    )

    page = "---\ntitle: Untyped\nowners: [analyst@example.com]\n---\n\n# Untyped\n"
    root = make_repo({"shared/untyped.md": page})
    urn = file_urn(REPO, "shared/untyped.md")
    edges = {"owners": ["urn:li:corpuser:analyst@example.com"]}
    mcps = _deploy(
        root, tmp_path / "mcps.json", graph={"docs": {"shared/untyped.md": edges}}
    )
    aspects = _aspects(mcps, urn)
    info = aspects["documentInfo"][-1]
    assert info["title"] == "Untyped" and info["contents"]["text"] == "# Untyped\n"
    assert info["customProperties"]["fm.owners"] == '["analyst@example.com"]'
    assert info["customProperties"]["content_hash"] == compute_file_content_hash(
        "# Untyped\n"
    )
    assert not (aspects.get("okfProperties") or [{}])[-1].get("raw")
    # Added with a patch, so an owner a person added in DataHub stays.
    patch = aspects["ownership"][-1]
    ops = patch["patch"] if isinstance(patch, dict) else patch
    (op,) = ops
    assert op["op"] == "add"
    assert op["value"]["owner"] == "urn:li:corpuser:analyst@example.com"
    assert op["value"]["type"] == "TECHNICAL_OWNER"


def _okf_view(source, urn: str) -> dict:
    """The OKF aspects and association patches a source emits for one document, attribution times dropped."""
    from datahub.emitter.mcp import MetadataChangeProposalWrapper
    from datahub.metadata.schema_classes import OkfPropertiesClass

    def untimed(value):
        if isinstance(value, dict):
            return {k: untimed(v) for k, v in value.items() if k != "time"}
        if isinstance(value, list):
            return [untimed(v) for v in value]
        return value

    out: dict = {}
    for wu in source.get_workunits_internal():
        m = wu.metadata
        if getattr(m, "entityUrn", None) != urn:
            continue
        if isinstance(m, MetadataChangeProposalWrapper):
            if isinstance(m.aspect, OkfPropertiesClass):
                out["okfProperties"] = m.aspect
            elif m.aspectName == "subTypes":
                out["subTypes"] = m.aspect.to_obj()
        elif m.aspectName in ("ownership", "globalTags", "glossaryTerms"):
            out.setdefault(m.aspectName, []).extend(untimed(json.loads(m.aspect.value)))
    return out


def test_ctx_and_the_plain_okf_import_write_the_same_okf_metadata(repo):
    """A page deployed by ctx and the same file imported by the connector carry identical OKF metadata."""
    from datahub.ingestion.api.common import PipelineContext
    from datahub.ingestion.source.github_documents.github_documents_source import (
        GitHubDocumentsSource,
    )
    from datahub.metadata.schema_classes import OkfPropertiesClass

    urn = file_urn(REPO, PATH)
    config = dp.recipe(
        repo_path=repo,
        prefix="",
        owner_repo=REPO,
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={},
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx_view = _okf_view(
        dp.LocalGitHubDocumentsSource.create(config, PipelineContext(run_id="ctx")),
        urn,
    )
    # The connector as a server runs it with OKF on: its defaults, the bundle found by index.md's okf_version.
    plain = GitHubDocumentsSource.create(
        {
            "github_token": "t",
            "repository": REPO,
            "document_import_mode": "EXTERNAL",
            "enable_okf": True,
        },
        PipelineContext(run_id="plain"),
    )
    plain.client = dp.LocalGitClient(
        str(repo), "HEAD"
    )  # the tree and files, read locally
    plain_view = _okf_view(plain, urn)

    assert isinstance(ctx_view["okfProperties"], OkfPropertiesClass)
    assert ctx_view["okfProperties"] == plain_view["okfProperties"]
    assert ctx_view["okfProperties"].raw == FRONTMATTER
    for aspect in ("subTypes", "ownership", "globalTags", "glossaryTerms"):
        assert ctx_view[aspect] == plain_view[aspect], aspect


class _Graph:
    """A DataHub that holds nothing and whose registry says it has no okfProperties, or cannot be read."""

    def __init__(self, readable: bool):
        self.readable = readable

    def get_entity_aspect_specs(self):
        if not self.readable:
            raise PermissionError("403 Forbidden: /openapi/v1/registry")

        class _Specs:
            @staticmethod
            def supports(entity: str, aspect: str) -> bool:
                return False

        return _Specs()

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


@pytest.mark.parametrize("readable", [False, True])
@pytest.mark.parametrize("setting", [None, False, True])
def test_the_repo_setting_alone_decides_whether_okf_is_written(repo, setting, readable):
    """No guess about the server: OKF is on unless the target sets `okf: false`, and on, okfProperties is
    written (a server before 2.4.4 then fails the deploy); off, the page publishes without it, with fm.* and a
    body without YAML."""
    okf = setting is not False
    from datahub.emitter.mcp import MetadataChangeProposalWrapper
    from datahub.ingestion.api.common import PipelineContext

    config = dp.recipe(
        repo_path=repo,
        prefix="",
        owner_repo=REPO,
        branch="main",
        ref="HEAD",
        target={} if setting is None else {"okf": setting},
        sink={},
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="ctx")
    ctx.graph = _Graph(readable)  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    urn = file_urn(REPO, PATH)
    mcps = [
        wu.metadata
        for wu in source.get_workunits_internal()
        if isinstance(wu.metadata, MetadataChangeProposalWrapper)
        and wu.metadata.entityUrn == urn
    ]
    assert ("okfProperties" in {m.aspectName for m in mcps}) is okf
    info = next(m.aspect for m in mcps if m.aspectName == "documentInfo")
    assert info.customProperties["fm.id"] == "routing:decks"
    assert "type: Routing" not in info.contents.text


def test_the_okf_import_links_only_the_owners_ctx_publishes(
    repo, tmp_path, monkeypatch
):
    """The connector's OKF import is handed ctx's owners through its `_map_okf` hook: an owner `check_owners` left
    out and init's placeholder never reach the import, whatever the file says."""
    from datahub.ingestion.source.repository_documents import source as shared

    seen: list = []
    original = shared.map_okf

    def spy(frontmatter, **kwargs):
        seen.append(frontmatter.values.get("owners"))
        return original(frontmatter, **kwargs)

    monkeypatch.setattr(shared, "map_okf", spy)
    left_out = "urn:li:corpuser:analyst@example.com"
    graph = {"owners_left_out": [left_out]}
    mcps = _deploy(repo, tmp_path / "mcps.json", graph=graph)

    assert seen == [["@example-org/sales"]]
    written = json.dumps(_aspects(mcps, file_urn(REPO, PATH)).get("ownership") or [])
    assert "analyst@example.com" not in written and "TODO" not in written


def test_the_okf_import_gets_the_datahub_owner_an_at_entry_resolved_to(
    repo, tmp_path, monkeypatch
):
    """An `@org/team` entry reaches the OKF import as the DataHub owner ctx looked it up as (`github_owners`)."""
    from datahub.ingestion.source.repository_documents import source as shared

    seen: list = []
    original = shared.map_okf

    def spy(frontmatter, **kwargs):
        seen.append(frontmatter.values.get("owners"))
        return original(frontmatter, **kwargs)

    monkeypatch.setattr(shared, "map_okf", spy)
    team = "urn:li:corpGroup:sales"
    graph = {"github_resolved": {"@example-org/sales": team}, "github_errored": []}
    mcps = _deploy(repo, tmp_path / "mcps.json", graph=graph)

    assert seen == [["analyst@example.com", team]]
    assert team in json.dumps(
        _aspects(mcps, file_urn(REPO, PATH)).get("ownership") or []
    )
