# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A document adopted by URN keeps it: `ctx import datahub` records it in the identity map as `ctx reconcile`
records an adopted identity (`identity: adopted`), and deploy publishes the page onto that document, so DataHub
holds one document, not the original beside a new one."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from datahub_context import deploy as dp
from datahub_context import reconcile as rc
from datahub_context.cli import main
from datahub_context.datahub import Document
from datahub_context.identity import file_urn
from datahub_context.pages import Repo

OWNER = "example-org/analytics"
TENANT = "https://datahub.example.com"
URN = "urn:li:document:7c1f0a52-refund"
PAGE = "shared/guides/refund-handling.md"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _doc(
    urn: str = URN, title: str = "Refund handling", subtype: str | None = None
) -> Document:
    return Document(
        urn=urn,
        title=title,
        text="Refunds are booked against db.s.accounts on the day they settle.",
        subtype=subtype,
        platform="datahub",
        state=None,
        backlink=None,
        domain=None,
    )


class FakeDataHub:
    """The documents a DataHub serves by URN, at `ui`."""

    def __init__(self, ui: str = TENANT, docs: list[Document] | None = None):
        self.ui = ui
        self.docs = docs if docs is not None else [_doc()]

    def document(self, urn, domain=False):
        return next((d for d in self.docs if d.urn == urn), None)

    def documents(self, **_):
        return list(self.docs)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "ctx"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    r = CliRunner().invoke(main, ["init", str(root), "--domain", "analytics"])
    assert r.exit_code == 0, r.output
    _git(root, "remote", "add", "origin", f"https://github.com/{OWNER}.git")
    # What `ctx init` with credentials writes: the DataHub this repo publishes to, and its domains.
    (root / ".ctx").mkdir(exist_ok=True)
    (root / rc.MAP_PATH).write_text(
        rc.dump_map({"version": 1, "tenant": TENANT, "domains": {}})
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    monkeypatch.setattr(
        "datahub_context.importer.tenant_exists",
        lambda dh, *a, **k: lambda names: set(),
    )
    return root


def _use(monkeypatch, fake: FakeDataHub) -> None:
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: fake)


def _adopt(root: Path, *args: str):
    return CliRunner().invoke(main, ["import", "datahub", "-C", str(root), *args])


def _pages(root: Path) -> dict:
    return rc.load_map((root / rc.MAP_PATH).read_text()).get("pages") or {}


def test_adopting_by_urn_records_the_document_in_the_identity_map(repo, monkeypatch):
    _use(monkeypatch, FakeDataHub())
    r = _adopt(repo, "--urn", URN)
    assert r.exit_code == 0, r.output
    assert _pages(repo) == {PAGE: {"urn": URN, "identity": "adopted"}}
    assert (
        "Recorded 1 in .ctx/datahub.yaml (identity: adopted), so deploy publishes it onto its DataHub "
        "document instead of beside it." in r.output
    )
    doc = rc.load_map((repo / rc.MAP_PATH).read_text())
    assert doc["tenant"] == TENANT and doc["publish"]["repo"] == OWNER
    # Staged with the page, so the pull request carries both.
    assert rc.MAP_PATH in _git(repo, "diff", "--cached", "--name-only")


def test_a_dry_run_records_nothing(repo, monkeypatch):
    _use(monkeypatch, FakeDataHub())
    before = (repo / rc.MAP_PATH).read_text()
    r = _adopt(repo, "--urn", URN, "--dry-run")
    assert r.exit_code == 0, r.output
    assert "Would record 1 in .ctx/datahub.yaml (identity: adopted)" in r.output
    assert (repo / rc.MAP_PATH).read_text() == before
    assert not (repo / PAGE).exists()


def test_importing_again_records_it_once(repo, monkeypatch):
    _use(monkeypatch, FakeDataHub())
    assert _adopt(repo, "--urn", URN).exit_code == 0
    r = _adopt(repo, "--urn", URN, "--force")
    assert r.exit_code == 0, r.output
    assert _pages(repo) == {PAGE: {"urn": URN, "identity": "adopted"}}
    text = (repo / rc.MAP_PATH).read_text()
    assert text.count(URN) == 1
    # Moved, then imported again: the moved page keeps the document; the new file is not given it twice.
    _git(repo, "mv", PAGE, "shared/guides/refunds.md")
    pages = rc.load_map(text)["pages"]
    pages["shared/guides/refunds.md"] = pages.pop(PAGE)
    (repo / rc.MAP_PATH).write_text(rc.dump_map({**rc.load_map(text), "pages": pages}))
    r = _adopt(repo, "--urn", URN)
    assert r.exit_code == 0, r.output
    assert (
        f"not recorded in .ctx/datahub.yaml: {URN} is already the document of shared/guides/refunds.md"
        in (r.output)
    )
    assert (repo / rc.MAP_PATH).read_text().count(URN) == 1


def test_from_map_records_each_document_it_adopts(repo, monkeypatch, tmp_path):
    other = _doc("urn:li:document:churn", "Churn window", "Norm")
    _use(monkeypatch, FakeDataHub(docs=[_doc(subtype="Norm"), other]))
    listed = tmp_path / "candidates.yaml"
    listed.write_text(yaml.safe_dump({"adopt": [{"urn": URN}, {"urn": other.urn}]}))
    monkeypatch.setattr(
        "datahub_context.reconcile.candidates_path", lambda repo: listed
    )
    r = _adopt(repo, "--from-map", "--yes")
    assert r.exit_code == 0, r.output
    assert _pages(repo) == {
        "shared/guides/churn-window.md": {"urn": other.urn, "identity": "adopted"},
        PAGE: {"urn": URN, "identity": "adopted"},
    }


def test_a_document_read_from_another_datahub_is_not_recorded(repo, monkeypatch):
    """A setup guide adopts from a proof-of-concept instance, then publishes to production: that URN is not on the
    DataHub this repo publishes to, so the page publishes there as a new document."""
    _use(monkeypatch, FakeDataHub(ui="https://poc.example.com"))
    r = _adopt(repo, "--urn", URN)
    assert r.exit_code == 0, r.output
    assert (repo / PAGE).exists() and _pages(repo) == {}
    assert (
        "not recorded in .ctx/datahub.yaml: the documents were read from https://poc.example.com, and this repo "
        f"publishes to {TENANT}" in r.output
    )


def test_a_document_the_map_lists_as_a_copy_is_not_recorded(repo, monkeypatch):
    doc = rc.load_map((repo / rc.MAP_PATH).read_text())
    doc["pages"] = {
        "shared/guides/refunds.md": {
            "urn": file_urn(OWNER, "shared/guides/refunds.md"),
            "identity": "new",
            "supersedes": [{"urn": URN, "title": "Refund handling", "match": "exact"}],
        }
    }
    (repo / rc.MAP_PATH).write_text(rc.dump_map(doc))
    _use(monkeypatch, FakeDataHub())
    r = _adopt(repo, "--urn", URN)
    assert r.exit_code == 0, r.output
    assert PAGE not in _pages(repo)
    assert f"it lists {URN} as a copy of shared/guides/refunds.md" in r.output


def test_a_page_adopted_and_moved_before_its_first_commit_keeps_its_entry(
    repo, monkeypatch
):
    """The setup guide moves team pages into their domain with git mv, then runs ctx check --fix."""
    _use(monkeypatch, FakeDataHub())
    assert _adopt(repo, "--urn", URN).exit_code == 0
    _git(repo, "checkout", "-q", "-b", "ctx-setup")
    dest = "domains/analytics/guides/refund-handling.md"
    (repo / dest).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", PAGE, dest)
    r = CliRunner().invoke(main, ["check", "-C", str(repo), "--json"])
    rules = [f["rule"] for f in json.loads(r.stdout)["findings"]]
    assert "IDN001" in rules
    r = CliRunner().invoke(main, ["check", "-C", str(repo), "--fix"])
    assert _pages(repo) == {dest: {"urn": URN, "identity": "adopted"}}


def test_reconcile_keeps_an_adopted_page_and_adds_one_the_map_lacks():
    rec = rc.Reconciliation(
        pages=[
            rc.Identity("a.md", "guide:a", URN, "adopted"),
            rc.Identity("b.md", "guide:b", "urn:li:document:b", "backlink"),
            rc.Identity("c.md", "guide:c", file_urn(OWNER, "c.md"), "new"),
        ],
        out_of_scope=[],
        adopt=[],
        ambient=[],
        undecided=[],
    )
    old = {"pages": {"a.md": {"urn": URN, "identity": "adopted"}}}
    assert rc.keep_identities(old, rec) == (["b.md"], [])
    assert old["pages"] == {
        "a.md": {"urn": URN, "identity": "adopted"},
        "b.md": {"urn": "urn:li:document:b", "identity": "backlink"},
    }


def _found(*pages: tuple[str, str, str]) -> rc.Reconciliation:
    return rc.Reconciliation(
        pages=[rc.Identity(p, f"guide:{p}", u, how) for p, u, how in pages],
        out_of_scope=[],
        adopt=[],
        ambient=[],
        undecided=[],
    )


def test_reconcile_never_gives_a_page_a_document_the_map_lists_as_a_copy():
    """An owner decided the document is a copy of another page, then someone adopted it as a page of its own:
    recording that page would make deploy refuse the whole map (it supersedes a document it publishes to)."""
    from datahub_context import retire as rt

    old = {
        "tenant": TENANT,
        "pages": {
            "refunds.md": {
                "urn": file_urn(OWNER, "refunds.md"),
                "identity": "new",
                "supersedes": [
                    {"urn": URN, "title": "Refund handling", "match": "decided"}
                ],
            },
            "churn.md": {"urn": "urn:li:document:churn", "identity": "adopted"},
        },
    }
    rec = _found(
        (PAGE, URN, "adopted"),
        ("churn-copy.md", "urn:li:document:churn", "adopted"),
        ("fresh.md", "urn:li:document:fresh", "adopted"),
    )
    added, notes = rc.keep_identities(old, rec, TENANT)
    assert added == ["fresh.md"]
    assert notes == [
        f"{PAGE}: not recorded in .ctx/datahub.yaml: it lists {URN} as a copy of refunds.md; take it out of "
        "that page's supersedes or review, then run ctx reconcile --write again",
        "churn-copy.md: not recorded in .ctx/datahub.yaml: urn:li:document:churn is already the document of "
        "churn.md",
    ]
    assert PAGE not in old["pages"] and "churn-copy.md" not in old["pages"]
    assert rt.plan(old).errors == []


def test_reconcile_against_another_datahub_gives_no_page_a_document():
    old = {"tenant": TENANT, "pages": {}}
    added, notes = rc.keep_identities(
        old, _found((PAGE, URN, "adopted")), "https://poc.example.com"
    )
    assert added == [] and old["pages"] == {}
    assert notes == [
        "1 page not given its DataHub document in .ctx/datahub.yaml: reconcile read https://poc.example.com, and "
        f"this repo publishes to {TENANT}"
    ]


def test_an_adopted_page_deploys_onto_its_document(repo, monkeypatch, tmp_path):
    """End to end: adopt by URN, commit, and deploy with DataHub's connector into a file: the page is written to
    the document it was adopted from, and no other document holds it."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    _use(monkeypatch, FakeDataHub())
    assert _adopt(repo, "--urn", URN).exit_code == 0
    _git(repo, "commit", "-q", "-m", "adopt")
    at = Repo(repo, ref="HEAD")
    graph = dp.plan(at, OWNER, at.config(), {})
    assert graph["docs"][PAGE]["urn"] == URN
    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=repo,
        prefix="",
        owner_repo=OWNER,
        branch="main",
        ref="HEAD",
        target={},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph=graph,
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    pipeline = Pipeline.create(rec)
    pipeline.run()
    infos = {
        m["entityUrn"]: m["aspect"]["json"]
        for m in json.loads(out.read_text())
        if m["aspectName"] == "documentInfo"
    }
    holding = [
        u
        for u, info in infos.items()
        if (info.get("customProperties") or {}).get("github_file_path") == PAGE
    ]
    assert holding == [URN]
    assert file_urn(OWNER, PAGE) not in infos
    assert "Refunds are booked" in infos[URN]["contents"]["text"]
    assert [d["urn"] for d in pipeline.source.documents if d["path"] == PAGE] == [URN]


def test_an_adopted_document_s_file_name_is_cut_at_a_word(repo, monkeypatch):
    """A rehearsal adopted a long title as `…-dbt-model-documentati.md`."""
    title = "Order entry analytics models in Snowflake: the dbt model documentation"
    _use(monkeypatch, FakeDataHub(docs=[_doc(title=title)]))
    r = _adopt(repo, "--urn", URN)
    assert r.exit_code == 0, r.output
    (page,) = (repo / "shared/guides").glob("*.md")
    assert page.name == "order-entry-analytics-models-in-snowflake-the-dbt-model.md"
    assert (
        "id: guide:order-entry-analytics-models-in-snowflake-the-dbt-model\n"
        in page.read_text()
    )
