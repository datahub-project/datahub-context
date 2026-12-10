# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Importer plugins (entry point ctx.importers): `ctx import <importer>` places, ids and records each document by
the rules of `ctx import guides`; the plugin only reads its source."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
import yaml
from click.testing import CliRunner
from conftest import git
from jsonschema import Draft202012Validator

from datahub_context import cli, importer, output
from datahub_context import plugins as pl
from datahub_context.cli import main
from datahub_context.importer import import_items, scan_repo

BASE = Draft202012Validator(output.envelope_schema())
NONE_EXIST = lambda names: set()  # noqa: E731


def fm_of(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])


def snap(repo: Path, path: str) -> str:
    """A file of the importer's last snapshot: ctx import writes there, never to the checkout."""
    return git(repo, "show", f"ctx-import/notes:{path}")


class Notes(pl.Importer):
    """A source of notes held in memory: what a real importer reads from an API."""

    summary = "Notes from the test source"
    options: ClassVar[tuple[pl.ImportOption, ...]] = (
        pl.ImportOption("folder", "Only this folder", multiple=True),
        pl.ImportOption("approved_only", "Only approved notes", flag=True),
    )
    docs: ClassVar[list[pl.SourceItem]] = []
    asked: ClassVar[list[pl.ImportContext]] = []
    unavailable: ClassVar[str | None] = None

    def available(self, ctx: pl.ImportContext) -> str | None:
        return self.unavailable

    def items(self, ctx: pl.ImportContext):
        self.asked.append(ctx)
        folders = ctx.options.get("folder") or []
        for d in self.docs:
            if not folders or any(
                d.path.startswith(f.strip("/") + "/") for f in folders
            ):
                yield d


DOCS = [
    pl.SourceItem(
        "doc_1",
        "sales/orders.md",
        "Use DB.S.ORDERS for orders.\n",
        title="Orders",
        version="c1",
        url="https://x/1",
    ),
    pl.SourceItem(
        "doc_2",
        "runbooks/restart",
        "1. stop\n2. start\n",
        title="Restart the loader",
        version="c7",
    ),
    pl.SourceItem(
        "doc_3",
        "sales/decide.md",
        "---\ntype: Decision\ntitle: Use orders\n---\n\nUse orders.\n",
    ),
    pl.SourceItem("doc_4", "top.md", "# Top\n\nplain\n"),
]


@pytest.fixture
def ctx_repo(make_repo) -> Path:
    return make_repo({"ctx.yaml": "domains:\n  sales: {}\n"}, "ctx")


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> list:
    extra: list = [
        SimpleNamespace(name="notes", value="x:Notes", dist=None, load=lambda: Notes)
    ]
    real = pl._entry_points
    monkeypatch.setattr(
        pl,
        "_entry_points",
        lambda group: extra if group == "ctx.importers" else real(group),
    )
    cli._importers.cache_clear()
    Notes.docs = list(DOCS)
    Notes.asked = []
    Notes.unavailable = None
    yield extra
    cli._importers.cache_clear()


@pytest.fixture
def run(ctx_repo, installed, monkeypatch):
    for k in ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda names: names & {"db.s.orders"},
    )

    def go(*args: str):
        return CliRunner().invoke(main, ["import", "notes", "-C", str(ctx_repo), *args])

    return go


def test_an_importer_adds_its_own_import_command(run, ctx_repo) -> None:
    r = CliRunner().invoke(main, ["import", "--help"])
    assert "notes" in r.output and "Notes from the test source" in r.output
    r = CliRunner().invoke(main, ["import", "notes", "--help"])
    assert r.exit_code == 0, r.output
    for flag in (
        "--folder",
        "--approved-only",
        "--report",
        "--adopt",
        "--rename-on-conflict",
        "--type",
        "--json",
    ):
        assert flag in r.output


def test_documents_land_where_ctx_import_guides_puts_them(run, ctx_repo) -> None:
    r = run("--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert not list(BASE.iter_errors(doc)) and doc["ok"] and doc["source"] == "notes"
    placed = {i["source"]: i["path"] for i in doc["imported"]}
    assert placed == {
        "notes:doc_1": "domains/sales/guides/orders.md",
        "notes:doc_2": "runbooks/restart.md",
        "notes:doc_3": "domains/sales/decisions/decide.md",
        "notes:doc_4": "shared/guides/top.md",
    }
    assert not (ctx_repo / "domains").exists()  # the checkout is untouched
    orders = snap(ctx_repo, "domains/sales/guides/orders.md")
    front = fm_of(orders)
    assert front["id"] == "guide:orders" and front["title"] == "Orders"
    assert front["domain"] == "domain:sales" and front["covers"] == [
        "table:db.s.orders"
    ]
    assert front["migrated_from"] == "notes:doc_1@c1"
    assert orders.endswith(
        "---\nUse DB.S.ORDERS for orders.\n"
    )  # the body, byte for byte
    restart = fm_of(snap(ctx_repo, "runbooks/restart.md"))
    assert restart["type"] == "Runbook" and restart["migrated_from"] == "notes:doc_2@c7"
    decide = fm_of(snap(ctx_repo, "domains/sales/decisions/decide.md"))
    assert decide["type"] == "Decision" and decide["title"] == "Use orders"
    assert decide["migrated_from"] == "notes:doc_3"  # no version from the source
    assert {i["source"]: i.get("url") for i in doc["imported"]}[
        "notes:doc_1"
    ] == "https://x/1"
    assert "verified" not in orders  # an import never vouches for a page


def test_force_is_gone_and_says_what_to_do_instead(run) -> None:
    r = run("--force")
    assert r.exit_code == 2
    assert "resolve that page's conflict with the snapshot's version" in r.output


def test_the_importer_s_options_come_from_flags_else_ctx_yaml(run, ctx_repo) -> None:
    r = run("--folder", "sales", "--approved-only", "--json")
    assert r.exit_code == 0, r.output
    assert Notes.asked[-1].options == {"folder": ["sales"], "approved_only": True}
    assert {i["source"] for i in json.loads(r.stdout)["imported"]} == {
        "notes:doc_1",
        "notes:doc_3",
    }
    cfg = ctx_repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text()
        + "import:\n  notes:\n    folder: runbooks\n    domains: {sales: finance}\n"
    )
    r = run("--json")
    assert r.exit_code == 0, r.output
    assert Notes.asked[-1].options == {"folder": ["runbooks"], "approved_only": False}
    assert Notes.asked[-1].settings["domains"] == {"sales": "finance"}


def test_ctx_yaml_maps_a_source_folder_to_a_domain(run, ctx_repo) -> None:
    cfg = ctx_repo / "ctx.yaml"
    cfg.write_text(
        "domains:\n  finance: {}\nimport:\n  notes:\n    domains: {sales: finance}\n"
    )
    r = run("--folder", "sales", "--json")
    assert r.exit_code == 0, r.output
    assert {i["path"] for i in json.loads(r.stdout)["imported"]} == {
        "domains/finance/guides/orders.md",
        "domains/finance/decisions/decide.md",
    }


def test_items_that_cannot_be_pages_are_skipped_with_why() -> None:
    items = [
        pl.SourceItem("", "a.md", "x\n"),
        pl.SourceItem("has@at", "b.md", "x\n"),
        pl.SourceItem("ok", "c.md", "x\n"),
        pl.SourceItem("ok", "d.md", "x\n"),
        pl.SourceItem("up", "../e.md", "x\n"),
        pl.SourceItem("empty", "f.md", "   \n"),
        pl.SourceItem("readme", "g/README.md", "x\n"),
        pl.SourceItem("badfm", "h.md", "---\nk: [\n---\nx\n"),
    ]
    res = import_items("notes", items, NONE_EXIST)
    reasons = {s["path"]: s["reason"] for s in res.skipped}
    assert set(res.files) == {"shared/guides/c.md"}
    assert "an item needs an id" in reasons["notes:a.md"]
    assert "an item needs an id" in reasons["notes:has@at"]
    assert "twice" in reasons["notes:ok"]
    assert "cannot be a page's path" in reasons["notes:up"]
    assert reasons["notes:empty"] == "empty"
    assert "README" in reasons["notes:readme"]
    assert reasons["notes:badfm"].startswith("frontmatter is not valid YAML")


def test_an_imported_item_is_found_again_wherever_its_page_is(tmp_path: Path) -> None:
    page = tmp_path / "anywhere/x.md"
    page.parent.mkdir(parents=True)
    page.write_text(
        "---\nid: guide:x\ntype: Guide\nmigrated_from: notes:doc_9@v3\n---\nx\n"
    )
    git = tmp_path / "shared/guides/g.md"
    git.parent.mkdir(parents=True)
    git.write_text(
        "---\nid: guide:g\nmigrated_from: example-org/analytics/guides/g.md@abc1234\n---\nx\n"
    )
    assert scan_repo(tmp_path).sources == {
        "notes:doc_9": "anywhere/x.md",
        "example-org/analytics/guides/g.md": "shared/guides/g.md",
    }


def test_a_page_taken_by_another_is_a_conflict_or_imported_beside_it(
    run, ctx_repo
) -> None:
    (ctx_repo / "shared/guides").mkdir(parents=True)
    (ctx_repo / "shared/guides/top.md").write_text(
        "---\nid: guide:top\ntype: Guide\ntitle: Top\n---\nmine\n"
    )
    git(ctx_repo, "add", "-A")
    git(ctx_repo, "commit", "-qm", "a page of the team's own")
    r = run("--json")
    assert r.exit_code == 1, r.output
    doc = json.loads(r.stdout)
    assert [
        c["path"] for c in doc["skipped"] if c["reason"].startswith("conflict")
    ] == ["notes:doc_4"]
    r = run("--rename-on-conflict", "--json")
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["renamed"][0]["path"] == "shared/guides/top-notes.md"


def test_an_importer_that_cannot_run_says_why(run) -> None:
    Notes.unavailable = "NOTES_API_KEY is not set"
    r = run()
    assert r.exit_code == 3
    assert "notes cannot run: NOTES_API_KEY is not set" in r.output


def test_an_importer_that_fails_reading_its_source_is_reported_not_raised(run) -> None:
    def broken(self, ctx):
        raise ConnectionError("source is down")

    Notes.items = broken  # type: ignore[method-assign]
    try:
        r = run("--json")
    finally:
        del Notes.items
    assert r.exit_code == 3
    assert (
        "could not read its source: ConnectionError: source is down"
        in json.loads(r.stdout)["error"]
    )


def test_an_importer_named_for_a_ctx_command_or_reusing_an_option_is_left_out(
    installed,
) -> None:
    class Clash(pl.Importer):
        options: ClassVar[tuple[pl.ImportOption, ...]] = (pl.ImportOption("force"),)

        def items(self, ctx: Any):
            return []

    installed[:] = [
        SimpleNamespace(name="guides", value="x:Notes", dist=None, load=lambda: Notes),
        SimpleNamespace(name="clash", value="x:Clash", dist=None, load=lambda: Clash),
        SimpleNamespace(
            name="Bad.Name", value="x:Notes", dist=None, load=lambda: Notes
        ),
    ]
    found = {f.name: f.error for f in pl.discover("importer")}
    assert "a ctx import command of ctx's own" in found["guides"]
    assert "every ctx import command has --force already" in found["clash"]
    assert "lower-case letters" in found["Bad.Name"]
    r = CliRunner().invoke(main, ["plugins", "--json"])
    assert "clash" in r.output


def test_ctx_import_guides_still_records_its_git_provenance(
    make_repo, ctx_repo
) -> None:
    src = make_repo({"guides/g.md": "# G\n\nx\n"}, "src")
    res = importer.import_git_guides(
        src, "example-org/analytics", "guides", NONE_EXIST, into=ctx_repo
    )
    (written,) = res.files.values()
    assert fm_of(written)["migrated_from"].startswith(
        "example-org/analytics/guides/g.md@"
    )
