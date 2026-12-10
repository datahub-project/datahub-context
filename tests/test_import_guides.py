# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx import guides`: finding nothing is not success, every skipped file is reported, and the page type comes
from --type, the source's `type:` or a folder named for a type, else Guide (listed)."""

import json
import shutil
from pathlib import Path

import click
import pytest
import requests
import yaml
from click.testing import CliRunner
from jsonschema import Draft202012Validator

from datahub_context import importer, output
from datahub_context.cli import main
from datahub_context.importer import import_git_guides

BASE = Draft202012Validator(output.envelope_schema())
NONE_EXIST = lambda names: set()  # noqa: E731


def fm_of(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])


@pytest.fixture
def ctx_repo(make_repo) -> Path:
    return make_repo({"ctx.yaml": "domains:\n  sales: {}\n"}, "ctx")


@pytest.fixture
def run(ctx_repo, monkeypatch):
    """Run `ctx import guides` against a fake DataHub where only db.s.orders exists."""
    for k in ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda names: names & {"db.s.orders"},
    )

    def go(src: Path, *args: str):
        return CliRunner().invoke(
            main,
            [
                "import",
                "guides",
                "-C",
                str(ctx_repo),
                "--from",
                str(src),
                "--source-repo",
                "example-org/analytics",
                *args,
            ],
        )

    return go


MIXED = {
    "runbooks/restart.md": "# Restart the loader\n\n1. stop\n2. start\n",
    "tables/db.s.accounts.md": "# Accounts\n\nOne row per account.\n",
    "sales/decide.md": "---\ntype: Decision\ntitle: Use orders\n---\n\nUse DB.S.ORDERS.\n",
    "sales/orders.md": "# Orders\n\nUse DB.S.ORDERS.\n",
    "top.md": "# Top\n\nplain\n",
    "metrics.yaml": "a: 1\n",
    "empty.md": "",
    "README.md": "# About\n",
    "AGENTS.md": "# Agents\n\nRun make check.\n",
}


def test_missing_path_is_a_usage_error_naming_it(run, make_repo):
    src = make_repo({"docs/a.md": "# A\n"}, "src")
    r = run(src)  # --path defaults to guides, which this repo does not have
    assert r.exit_code == 2
    assert "--path guides: no such folder" in r.output and "pass --path" in r.output
    r = run(src, "--path", "nope", "--json")
    assert r.exit_code == 2
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["ok"] is False and "--path nope" in env["error"] and env["next"] == []


def test_path_outside_the_checkout_is_a_usage_error(run, make_repo, tmp_path):
    src = make_repo({"guides/a.md": "# A\n"}, "src")
    r = run(src, "--path", str(tmp_path))
    assert r.exit_code == 2 and "outside --from" in r.output


def test_a_folder_with_nothing_to_import_exits_1_and_says_what_it_looked_for(
    run, make_repo
):
    src = make_repo(
        {"guides/schema.yaml": "a: 1\n", "guides/README.md": "# x\n"}, "src"
    )
    r = run(src)
    assert r.exit_code == 1
    assert "no files to import: found no *.md page under" in r.output
    assert "pass --path" in r.output
    assert "guides/schema.yaml" in r.output  # what was there is listed, with why
    r = run(src, "--json")
    assert r.exit_code == 1
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["ok"] is False and env["imported"] == []
    assert {s["path"] for s in env["skipped"]} == {
        "guides/schema.yaml",
        "guides/README.md",
    }


def test_an_empty_folder_exits_1(run, make_repo):
    src = make_repo({"x.md": "# x\n"}, "src")
    (src / "guides").mkdir()
    r = run(src)
    assert r.exit_code == 1 and "(no files there)" in r.output


def test_every_skipped_file_is_reported_with_why(run, make_repo, ctx_repo):
    src = make_repo(MIXED, "src")
    r = run(src, "--path", ".")
    assert r.exit_code == 0, r.output
    assert "Skipped 4 file(s)" in r.output
    for path in ("metrics.yaml", "empty.md", "README.md"):
        assert path in r.output
    assert "not Markdown (.yaml)" in r.output
    r = run(
        src, "--path", ".", "--json"
    )  # a second run: everything is already imported
    assert r.exit_code == 0
    env = json.loads(r.stdout)
    BASE.validate(env)
    why = {s["path"]: s["reason"] for s in env["skipped"]}
    assert why["metrics.yaml"].startswith("not Markdown (.yaml)")
    assert why["empty.md"] == "empty"
    assert why["README.md"] == "a folder README, not a page"
    assert why["AGENTS.md"] == "instructions for coding agents, not a page"
    assert why["runbooks/restart.md"] == (
        "already imported: as runbooks/restart.md; --force re-imports it there"
    )
    assert env["imported"] == [] and env["next"] == []


def test_type_comes_from_frontmatter_then_folder_then_defaults_to_guide(
    run, make_repo, ctx_repo
):
    src = make_repo(MIXED, "src")
    r = run(src, "--path", ".", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    BASE.validate(env)
    got = {i["source"]: (i["path"], i["type"], i["type_from"]) for i in env["imported"]}
    assert got == {
        "runbooks/restart.md": ("runbooks/restart.md", "Runbook", "folder"),
        "tables/db.s.accounts.md": (
            "shared/tables/db.s.accounts.md",
            "Table",
            "folder",
        ),
        "sales/decide.md": (
            "domains/sales/decisions/decide.md",
            "Decision",
            "frontmatter",
        ),
        "sales/orders.md": ("domains/sales/guides/orders.md", "Guide", "default"),
        "top.md": ("shared/guides/top.md", "Guide", "default"),
    }
    assert env["defaulted"] == [
        "domains/sales/guides/orders.md",
        "shared/guides/top.md",
    ]
    assert env["next"] == ["ctx check"]
    runbook = fm_of((ctx_repo / "runbooks/restart.md").read_text())
    assert runbook["id"] == "runbook:restart" and runbook["type"] == "Runbook"
    assert "description" not in runbook  # a runbook does not need one; no placeholder
    table = fm_of((ctx_repo / "shared/tables/db.s.accounts.md").read_text())
    assert table["type"] == "Table" and table["grain"].startswith("TODO")
    decision = fm_of((ctx_repo / "domains/sales/decisions/decide.md").read_text())
    assert decision["type"] == "Decision" and decision["domain"] == "domain:sales"
    assert decision["covers"] == ["table:db.s.orders"]
    # the fields left to fill are todo items, and the human summary names them
    todo = {(t["path"], t["detail"].split(":")[0]) for t in env["todo"]}
    assert ("shared/guides/top.md", "description") in todo
    assert ("shared/guides/top.md", "covers") in todo
    assert ("shared/tables/db.s.accounts.md", "grain") in todo
    assert ("shared/tables/db.s.accounts.md", "domain") in todo
    assert ("domains/sales/guides/orders.md", "covers") not in todo
    assert all(t["kind"] == "edit" for t in env["todo"])


def test_a_table_named_only_in_the_first_heading_is_covered(run, make_repo, ctx_repo):
    src = make_repo({"guides/orders.md": "# db.s.orders\n\nHow to read it.\n"}, "src")
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    page = fm_of((ctx_repo / "shared/guides/orders.md").read_text())
    assert page["covers"] == ["table:db.s.orders"]


def test_human_summary_lists_the_guides_typed_by_default_and_how_to_change_them(
    run, make_repo
):
    src = make_repo(MIXED, "src")
    r = run(src, "--path", ".")
    assert r.exit_code == 0, r.output
    assert "Imported 5 page(s): 1 Decision, 2 Guide, 1 Runbook, 1 Table." in r.output
    assert "Typed Guide by default (2)" in r.output
    # Some files here are typed by their folder or `type:`: re-importing --path . with --type would retype them.
    assert "edit `type:` in the page" in r.output and "--type <" not in r.output
    assert "To fill in" in r.output
    assert "shared/guides/top.md: description, covers" in r.output


def test_type_option_sets_the_type_of_every_file(run, make_repo, ctx_repo):
    src = make_repo(
        {
            "ops/restart.md": "# Restart\n\nsteps\n",
            "ops/rotate.md": "---\ntype: Guide\n---\n\n# Rotate\n",
        },
        "src",
    )
    r = run(src, "--path", "ops", "--type", "runbook", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    assert {(i["path"], i["type"], i["type_from"]) for i in env["imported"]} == {
        ("runbooks/restart.md", "Runbook", "--type"),
        ("runbooks/rotate.md", "Runbook", "--type"),
    }
    assert env["defaulted"] == []
    assert any("--type Runbook wins" in n for n in env["notes"])
    assert fm_of((ctx_repo / "runbooks/rotate.md").read_text())["type"] == "Runbook"


def test_type_option_rejects_an_unknown_type(run, make_repo):
    src = make_repo({"guides/a.md": "# A\n"}, "src")
    r = run(src, "--type", "Wiki")
    assert r.exit_code == 2 and "Wiki" in r.output


def test_folder_named_for_a_type_is_not_a_domain():
    rel = Path("sales/runbooks/x.md")
    assert importer._type_of(rel, {}, None)[:2] == ("Runbook", "folder")
    assert importer._type_of(Path("x.md"), {"type": "runbook"}, None)[:2] == (
        "Runbook",
        "frontmatter",
    )
    assert importer._type_of(Path("x.md"), {}, None)[:2] == ("Guide", "default")


@pytest.mark.parametrize("form", [".", "./guides", "guides/", "abs"])
def test_migrated_from_is_a_clean_repo_relative_path(make_repo, form):
    src = make_repo({"guides/sales/orders.md": "# Orders\n\nx\n"}, "src")
    path = str(src / "guides") if form == "abs" else form
    res = import_git_guides(src, "example-org/analytics/", path, NONE_EXIST)
    (text,) = res.files.values()
    mf = fm_of(text)["migrated_from"]
    assert mf.startswith("example-org/analytics/guides/sales/orders.md@"), mf
    assert "./" not in mf and "//" not in mf


def test_default_path_keeps_its_old_shape(make_repo):
    src = make_repo({"guides/sales/orders.md": "# Orders\n\nx\n"}, "src")
    res = import_git_guides(src, "example-org/analytics", "guides", NONE_EXIST)
    assert list(res.files) == ["domains/sales/guides/orders.md"]
    fm = fm_of(res.files["domains/sales/guides/orders.md"])
    assert list(fm) == [
        "id",
        "type",
        "title",
        "description",
        "domain",
        "covers",
        "related",
        "migrated_from",
    ]
    assert fm["description"] == importer.GUIDE_TODO and fm["type"] == "Guide"


# ---------------------------------------------------------------- re-import, collisions, conflicts

# The reviewer's three files: placement changed between builds (a type folder under a domain, a source `type:`, a
# folder named for a type at the top).
MOVED = {
    "guides/sales/runbooks/restart.md": "# Restart\n",
    "guides/sales/howto.md": "---\ntype: Runbook\ntitle: H\n---\nbody\n",
    "guides/decisions/use-x.md": "# Use X\n",
}
# Where an older 0.1 build put them: every file a guide in domains/<first folder>/guides/, migrated_from with the
# --path as given (here `./guides`, so `./` in the middle).
OLD_LAYOUT = {
    "domains/sales/guides/restart.md": "guides/sales/runbooks/restart.md",
    "domains/sales/guides/howto.md": "guides/sales/howto.md",
    "domains/decisions/guides/use-x.md": "guides/decisions/use-x.md",
}


def pages_from(ctx: Path) -> dict[str, str]:
    """migrated_from (without the commit) -> page, failing on a source imported twice."""
    seen: dict[str, str] = {}
    for p in sorted(ctx.rglob("*.md")):
        if ".git" in p.parts:
            continue
        mf = fm_of(p.read_text()).get("migrated_from")
        if mf:
            key = mf.rsplit("@", 1)[0].replace("/./", "/")
            assert key not in seen, f"{key} imported twice: {seen[key]} and {p}"
            seen[key] = p.relative_to(ctx).as_posix()
    return seen


def write_old_layout(ctx: Path) -> None:
    for page_path, source in OLD_LAYOUT.items():
        (ctx / page_path).parent.mkdir(parents=True, exist_ok=True)
        (ctx / page_path).write_text(
            f"---\nid: guide:{Path(page_path).stem}\ntype: Guide\ntitle: X\ndescription: d\ncovers: []\n"
            "related: []\n"
            f"migrated_from: example-org/analytics/./{source}@0000000\n---\nold\n"
        )


def test_a_source_an_older_build_imported_elsewhere_is_already_imported(
    run, make_repo, ctx_repo
):
    write_old_layout(ctx_repo)
    src = make_repo(MOVED, "src")
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["imported"] == []
    why = {s["path"]: s["reason"] for s in env["skipped"]}
    assert why["guides/sales/runbooks/restart.md"] == (
        "already imported: as domains/sales/guides/restart.md; --force re-imports it there"
    )
    assert set(pages_from(ctx_repo).values()) == set(OLD_LAYOUT)  # nothing new
    assert not (ctx_repo / "runbooks").exists()


def test_force_reimports_over_the_existing_page_and_says_where_it_now_belongs(
    run, make_repo, ctx_repo
):
    write_old_layout(ctx_repo)
    src = make_repo(MOVED, "src")
    r = run(src, "--force", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    assert {i["path"] for i in env["imported"]} == set(OLD_LAYOUT)  # in place
    assert set(pages_from(ctx_repo).values()) == set(OLD_LAYOUT)
    restart = fm_of((ctx_repo / "domains/sales/guides/restart.md").read_text())
    assert restart["type"] == "Runbook" and restart["id"] == "runbook:restart"
    assert any(
        "re-imported over domains/sales/guides/restart.md" in n
        and "now a Runbook (was Guide), which ctx places at runbooks/restart.md" in n
        and "move it there by hand" in n
        for n in env["notes"]
    )
    assert not (ctx_repo / "runbooks").exists()


def test_a_second_run_in_the_new_layout_imports_nothing_twice(run, make_repo, ctx_repo):
    src = make_repo(MOVED, "src")
    r = run(src)
    assert r.exit_code == 0, r.output
    first = pages_from(ctx_repo)
    assert set(first.values()) == {
        "runbooks/restart.md",
        "runbooks/howto.md",
        "shared/decisions/use-x.md",
    }
    for args in ((), ("--force",)):
        r = run(src, *args)
        assert r.exit_code == 0, r.output
        assert pages_from(ctx_repo) == first


def test_files_landing_on_one_page_get_their_domain_in_the_name(
    run, make_repo, ctx_repo
):
    src = make_repo(
        {
            "guides/finance/runbooks/restart.md": "# Restart finance\n",
            "guides/ops/runbooks/restart.md": "# Restart ops\n",
        },
        "src",
    )
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    assert {i["source"]: i["path"] for i in env["imported"]} == {
        "guides/finance/runbooks/restart.md": "runbooks/finance-restart.md",
        "guides/ops/runbooks/restart.md": "runbooks/ops-restart.md",
    }
    fin = fm_of((ctx_repo / "runbooks/finance-restart.md").read_text())
    assert fin["id"] == "runbook:finance-restart" and fin["domain"] == "domain:finance"
    assert fm_of((ctx_repo / "runbooks/ops-restart.md").read_text())["id"] == (
        "runbook:ops-restart"
    )
    assert any(
        "would also land on runbooks/restart.md; imported as runbooks/finance-restart.md"
        in n
        for n in env["notes"]
    )


def test_files_still_landing_on_one_page_are_a_conflict_and_exit_1(
    run, make_repo, ctx_repo
):
    src = make_repo({"guides/x.md": "# G\n", "x.md": "# top\n"}, "src")
    r = run(src, "--path", ".")
    assert r.exit_code == 1
    assert (
        "x.md (would land on shared/guides/x.md, which guides/x.md already takes)"
        in (r.output)
    )
    assert "1 file(s) not imported" in r.output
    (ctx_repo / "shared/guides/x.md").unlink()
    r = run(src, "--path", ".", "--json")
    assert r.exit_code == 1
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["ok"] is False and "not imported" in env["error"]
    assert [i["source"] for i in env["imported"]] == ["guides/x.md"]
    assert {s["path"]: s["reason"] for s in env["skipped"]}["x.md"].startswith(
        "conflict: would land on shared/guides/x.md"
    )


def test_a_page_this_import_did_not_write_is_a_conflict(run, make_repo, ctx_repo):
    mine = "---\nid: guide:onboarding\ntype: Guide\ntitle: Mine\ndescription: x\n---\nhand written\n"
    (ctx_repo / "shared/guides").mkdir(parents=True)
    (ctx_repo / "shared/guides/onboarding.md").write_text(mine)
    src = make_repo(
        {"guides/onboarding.md": "# Onboarding\n", "guides/b.md": "# B\n"}, "src"
    )
    r = run(src, "--json")
    assert r.exit_code == 1
    env = json.loads(r.stdout)
    BASE.validate(env)
    why = {s["path"]: s["reason"] for s in env["skipped"]}
    assert why["guides/onboarding.md"] == (
        "conflict: shared/guides/onboarding.md exists and this import did not write it; "
        "--force overwrites that page"
    )
    assert [i["path"] for i in env["imported"]] == ["shared/guides/b.md"]
    assert (ctx_repo / "shared/guides/onboarding.md").read_text() == mine
    r = run(src)  # b.md is now already imported; onboarding is still a conflict
    assert r.exit_code == 1 and "conflict (1)" in r.output
    r = run(src, "--force")
    assert r.exit_code == 0, r.output
    assert "migrated_from" in (ctx_repo / "shared/guides/onboarding.md").read_text()


# ---------------------------------------------------------------- table ids, hidden folders, DataHub


def test_a_table_page_whose_name_is_not_a_table_gets_a_todo(run, make_repo, ctx_repo):
    src = make_repo(
        {"tables/orders.md": "# Orders\n", "tables/db.s.accounts.md": "# Accounts\n"},
        "src",
    )
    r = run(src, "--path", ".", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    ids = {t["path"] for t in env["todo"] if t["detail"].split(":")[0] == "id"}
    assert ids == {"shared/tables/orders.md"}
    assert (
        fm_of((ctx_repo / "shared/tables/orders.md").read_text())["id"]
        == "table:orders"
    )
    shutil.rmtree(ctx_repo / "shared")
    r = run(src, "--path", ".")
    assert "shared/tables/orders.md: id, grain, domain" in r.output
    assert "a Table id names the table as database.schema.table" in r.output


def test_hidden_folders_are_reported_and_git_is_not_walked(run, make_repo):
    src = make_repo(
        {
            "guides/.drafts/x.md": "# hidden\n",
            "guides/a.md": "# A\n",
            "guides/.notes.md": "# n\n",
        },
        "src",
    )
    r = run(src, "--path", ".", "--json")
    assert r.exit_code == 0, r.output
    why = {s["path"]: s["reason"] for s in json.loads(r.stdout)["skipped"]}
    assert why == {
        "guides/.drafts/": "in a hidden folder: not imported (pass --path with it to import it)",
        "guides/.notes.md": "a hidden file",
    }


def test_nothing_to_write_needs_no_datahub(run, make_repo, monkeypatch):
    src = make_repo({"guides/a.md": "# A\n\nUse DB.S.ORDERS.\n"}, "src")
    assert run(src).exit_code == 0

    def no_creds(env):
        raise click.ClickException("no DataHub credentials")

    monkeypatch.setattr("datahub_context.cli._datahub", no_creds)
    r = run(src)  # everything already imported
    assert r.exit_code == 0, r.output
    assert "already imported (1)" in r.output


def test_datahub_is_asked_only_about_tables_pages_name(make_repo):
    src = make_repo({"guides/a.md": "# A\n\nno tables\n"}, "src")

    def boom(names):
        raise AssertionError(f"asked DataHub about {names}")

    res = import_git_guides(src, "example-org/analytics", "guides", boom)
    assert list(res.files) == ["shared/guides/a.md"]


def test_a_datahub_network_error_is_an_environment_error(run, make_repo, monkeypatch):
    src = make_repo({"guides/a.md": "# A\n\nUse DB.S.ORDERS.\n"}, "src")

    def down(names):
        raise requests.ConnectionError("connection refused")

    monkeypatch.setattr(
        importer, "tenant_exists", lambda dh, platforms=(), template=None: down
    )
    r = run(src)
    assert r.exit_code == 3, r.output
    assert "connection refused" in r.output and "Traceback" not in r.output


# ---------------------------------------------------------------- ids: stable once written, unique across the repo


def check_output(ctx: Path) -> str:
    return CliRunner().invoke(main, ["check", "-C", str(ctx)]).output


def commit_all(root: Path) -> None:
    import subprocess

    for args in (("add", "-A"), ("commit", "-q", "-m", "x", "--allow-empty")):
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                *args,
            ],
            check=True,
            capture_output=True,
        )


def add_page(ctx: Path, rel: str, text: str) -> None:
    (ctx / rel).parent.mkdir(parents=True, exist_ok=True)
    (ctx / rel).write_text(text)


ONCALL = "---\nid: guide:oncall\ntype: Guide\ntitle: Oncall\ndescription: d\ncovers: []\nrelated: [{ref}]\n---\nx\n"


def test_force_reimport_in_place_keeps_the_page_id(run, make_repo, ctx_repo):
    """A later file taking the same name (so ctx would now call it finance-restart) does not change the id that
    other pages name."""
    src = make_repo(
        {"guides/finance/runbooks/restart.md": "# Restart finance\n"}, "src"
    )
    assert run(src).exit_code == 0
    add_page(ctx_repo, "shared/guides/oncall.md", ONCALL.format(ref="runbook:restart"))
    add_page(src, "guides/ops/runbooks/restart.md", "# Restart ops\n")
    commit_all(src)
    assert run(src).exit_code == 0
    r = run(src, "--force", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    assert (
        fm_of((ctx_repo / "runbooks/restart.md").read_text())["id"] == "runbook:restart"
    )
    assert (
        fm_of((ctx_repo / "runbooks/ops-restart.md").read_text())["id"]
        == "runbook:ops-restart"
    )
    assert any(
        "re-imported over runbooks/restart.md" in n
        and "another file now has its name, so ctx names it runbooks/finance-restart.md"
        in n
        for n in env["notes"]
    )
    assert not any("now a Runbook" in n for n in env["notes"])
    out = check_output(ctx_repo)
    assert "REF001" not in out and "SCH002" not in out


def test_a_kind_change_keeps_the_name_and_lists_what_names_the_old_id(
    run, make_repo, ctx_repo
):
    src = make_repo({"guides/finance/restart.md": "# Restart finance\n"}, "src")
    assert run(src).exit_code == 0
    add_page(ctx_repo, "shared/guides/oncall.md", ONCALL.format(ref="guide:restart"))
    add_page(
        ctx_repo,
        "shared/evals/restart.yaml",
        "id: eval:restart\nquestion: how?\ncovers: [guide:restart]\n",
    )
    r = run(src, "--type", "Runbook", "--force", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    BASE.validate(env)
    page = fm_of((ctx_repo / "domains/finance/guides/restart.md").read_text())
    assert page["id"] == "runbook:restart" and page["type"] == "Runbook"
    assert any(
        "its id is now runbook:restart (was guide:restart)" in n
        and "shared/guides/oncall.md (related)" in n
        and "shared/evals/restart.yaml (covers)" in n
        for n in env["notes"]
    )
    edits = {
        (t["path"], t["detail"].split(":", 1)[0])
        for t in env["todo"]
        if t["kind"] == "edit"
    }
    assert {
        ("shared/guides/oncall.md", "related"),
        ("shared/evals/restart.yaml", "covers"),
    } <= edits
    assert any(
        "now a Runbook (was Guide), which ctx places at runbooks/restart.md" in n
        for n in env["notes"]
    )


def test_ids_are_unique_across_runs(run, make_repo, ctx_repo):
    src = make_repo({"guides/mkt/a.md": "# A mkt\n"}, "src")
    assert run(src).exit_code == 0
    add_page(src, "guides/finance/a.md", "# A fin\n")
    commit_all(src)
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    assert fm_of((ctx_repo / "domains/mkt/guides/a.md").read_text())["id"] == "guide:a"
    assert (
        fm_of((ctx_repo / "domains/finance/guides/a.md").read_text())["id"]
        == "guide:finance-a"
    )
    assert any(
        "id guide:a is domains/mkt/guides/a.md's; imported as guide:finance-a" in n
        for n in json.loads(r.stdout)["notes"]
    )
    assert "SCH002" not in check_output(ctx_repo)


def test_a_taken_id_gets_the_domain_and_a_taken_table_id_is_a_conflict(
    run, make_repo, ctx_repo
):
    src = make_repo(
        {
            "guides/finance/guides/x.md": "# x f\n",
            "guides/mkt/guides/x.md": "# x m\n",
            "guides/ops/guides/x.md": "# x o\n",
            "guides/finance/tables/db.s.orders.md": "# o f\n",
            "guides/mkt/tables/db.s.orders.md": "# o m\n",
        },
        "src",
    )
    r = run(src, "--json")
    assert r.exit_code == 1
    env = json.loads(r.stdout)
    BASE.validate(env)
    ids = {
        i["path"]: fm_of((ctx_repo / i["path"]).read_text())["id"]
        for i in env["imported"]
    }
    assert ids == {
        "domains/finance/guides/x.md": "guide:x",
        "domains/mkt/guides/x.md": "guide:mkt-x",
        "domains/ops/guides/x.md": "guide:ops-x",
        "domains/finance/tables/db.s.orders.md": "table:db.s.orders",
    }
    why = {s["path"]: s["reason"] for s in env["skipped"]}
    assert why["guides/mkt/tables/db.s.orders.md"] == (
        "conflict: its id table:db.s.orders is domains/finance/tables/db.s.orders.md's: two pages cannot "
        "describe one table"
    )
    assert not (ctx_repo / "domains/mkt/tables").exists()
    assert "SCH002" not in check_output(ctx_repo)


def test_a_taken_id_with_no_domain_gets_a_number(run, make_repo, ctx_repo):
    add_page(
        ctx_repo,
        "shared/guides/other.md",
        "---\nid: guide:a\ntype: Guide\ntitle: O\ndescription: d\n---\nx\n",
    )
    src = make_repo({"guides/a.md": "# A\n"}, "src")
    r = run(src)
    assert r.exit_code == 0, r.output
    assert fm_of((ctx_repo / "shared/guides/a.md").read_text())["id"] == "guide:a-2"


# ---------------------------------------------------------------- advice, bad dates, the context root, git files


def test_retype_advice_never_retypes_pages_typed_by_folder_or_frontmatter(
    run, make_repo, ctx_repo
):
    mixed = make_repo(
        {
            "guides/finance/runbooks/restart.md": "# R\n",
            "guides/finance/howto.md": "# H\n",
        },
        "mixed",
    )
    r = run(mixed)
    assert r.exit_code == 0, r.output
    assert "edit `type:` in the page" in r.output and "--type <" not in r.output
    only = make_repo({"docs/finance/faq.md": "# F\n", "docs/b.md": "# B\n"}, "only")
    r = run(only, "--path", "docs")
    assert r.exit_code == 0, r.output
    assert (
        "re-import it with --path docs --type <" in r.output
    )  # the same --path: domains stay as they are


def test_a_date_yaml_cannot_read_skips_the_source_file(run, make_repo):
    src = make_repo(
        {
            "guides/a.md": "---\ntitle: A\nreviewed: 2024-13-45\n---\nbody\n",
            "guides/b.md": "# B\n",
        },
        "src",
    )
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    why = {s["path"]: s["reason"] for s in json.loads(r.stdout)["skipped"]}
    assert why["guides/a.md"].startswith(
        "frontmatter is not valid YAML: month must be in 1..12"
    )


def test_a_repo_page_yaml_cannot_read_is_noted_and_the_import_goes_on(
    run, make_repo, ctx_repo
):
    add_page(
        ctx_repo,
        "shared/guides/z.md",
        "---\nid: guide:z\ntype: Guide\ntitle: Z\nreviewed: 2024-13-45\n---\nx\n",
    )
    src = make_repo({"guides/b.md": "# B\n"}, "src")
    r = run(src)
    assert r.exit_code == 0, r.output
    assert (
        "shared/guides/z.md: unreadable (frontmatter is not valid YAML: month must be in 1..12"
        in r.output
    )
    assert (ctx_repo / "shared/guides/b.md").exists()


def test_an_embedded_context_root_and_listings_are_not_imported(make_repo, monkeypatch):
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda names: set(),
    )
    data = make_repo(
        {
            "context/ctx.yaml": "domains:\n  finance: {}\n",
            "context/index.md": "# listing\n",
            "context/domains/finance/domain.md": "---\nid: domain:finance\ntype: Domain\n---\nx\n",
            "docs/a.md": "# A\n",
            "docs/index.md": "# Docs\n",
            "docs/log.md": "# Log\n",
        },
        "data",
    )
    args = [
        "import",
        "guides",
        "-C",
        str(data),
        "--root",
        "context",
        "--from",
        str(data),
    ]
    r = CliRunner().invoke(
        main, [*args, "--source-repo", "example-org/analytics", "--path", ".", "--json"]
    )
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    assert [i["source"] for i in env["imported"]] == ["docs/a.md"]
    why = {s["path"]: s["reason"] for s in env["skipped"]}
    assert why["context/"] == "the context root: ctx's own pages are not imported"
    assert why["docs/index.md"].startswith("a listing: OKF reserves index.md")
    assert why["docs/log.md"].startswith("a listing: OKF reserves log.md")
    assert not any(p.startswith("context/") and p != "context/" for p in why)
    r = CliRunner().invoke(
        main,
        [
            *args,
            "--source-repo",
            "example-org/analytics",
            "--path",
            "context",
            "--json",
        ],
    )
    assert (
        r.exit_code == 2 and "the context root itself" in json.loads(r.stdout)["error"]
    )


def test_git_files_are_not_reported_as_hidden(run, make_repo):
    src = make_repo(
        {
            "guides/a.md": "# A\n",
            "guides/x/.gitkeep": "",
            "guides/.gitignore": "*.tmp\n",
        },
        "src",
    )
    (src / "guides/sub").mkdir()
    (src / "guides/sub/.git").write_text(
        "gitdir: ../../.git/modules/sub\n"
    )  # a submodule's .git is a file
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["skipped"] == []


def test_every_envelope_carries_source_and_path(run, make_repo, ctx_repo):
    src = make_repo({"guides/schema.yaml": "a: 1\n", "x/a.md": "# A\n"}, "src")
    for args, code in (
        (("--path", "nope"), 2),
        ((), 1),
    ):  # a usage error; nothing to import
        r = run(src, *args, "--json")
        assert r.exit_code == code
        env = json.loads(r.stdout)
        BASE.validate(env)
        assert env["source"] == "example-org/analytics" and env["path"] == (
            args[1] if args else "guides"
        )
    add_page(
        ctx_repo,
        "shared/guides/a.md",
        "---\nid: guide:mine\ntype: Guide\ntitle: M\ndescription: d\n---\nx\n",
    )
    r = run(src, "--path", "x", "--json")  # a conflict
    assert r.exit_code == 1
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert (
        env["ok"] is False
        and env["source"] == "example-org/analytics"
        and env["path"] == "x"
    )


# ---------------------------------------------------------------- a taken page, imported beside it


def _also_exist(monkeypatch, names: set) -> None:
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda found: found & names,
    )


def test_a_taken_page_is_skipped_unless_renamed_beside_it(run, make_repo, ctx_repo):
    first = make_repo({"guides/onboarding.md": "# Onboarding\n\nfirst\n"}, "first")
    assert run(first).exit_code == 0
    second = make_repo({"guides/onboarding.md": "# Onboarding\n\nsecond\n"}, "second")
    # As the setup guide says: skipped, "their page is taken", exit 1; the first page is left as it is.
    before = (ctx_repo / "shared/guides/onboarding.md").read_text()
    plugin = ("--source-repo", "example-org/plugin")
    r = run(second, *plugin)
    assert r.exit_code == 1
    assert "not imported: their page is taken" in r.output
    assert "--rename-on-conflict imports it beside that page" in r.output
    assert (ctx_repo / "shared/guides/onboarding.md").read_text() == before
    assert not (ctx_repo / "shared/guides/onboarding-plugin.md").exists()

    r = run(second, *plugin, "--rename-on-conflict", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["renamed"] == [
        {
            "path": "shared/guides/onboarding-plugin.md",
            "source": "guides/onboarding.md",
            "beside": "shared/guides/onboarding.md",
        }
    ]
    page = (ctx_repo / "shared/guides/onboarding-plugin.md").read_text()
    assert fm_of(page)["id"] == "guide:onboarding-plugin" and page.endswith("second\n")
    assert (ctx_repo / "shared/guides/onboarding.md").read_text() == before
    assert any(
        "shared/guides/onboarding.md is taken (a page in the repo); imported beside it as "
        "shared/guides/onboarding-plugin.md" in n
        for n in env["notes"]
    )


def test_rename_defaults_to_the_source_repo_name_and_numbers_a_taken_one(
    run, make_repo, ctx_repo
):
    src = make_repo({"guides/x.md": "# G\n", "x.md": "# top\n"}, "src")
    add_page(
        ctx_repo,
        "shared/guides/x-analytics.md",
        "---\nid: guide:x-analytics\ntype: Guide\ntitle: T\n---\nx\n",
    )
    r = run(src, "--path", ".", "--rename-on-conflict", "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    assert {i["source"]: i["path"] for i in env["imported"]} == {
        "guides/x.md": "shared/guides/x.md",
        "x.md": "shared/guides/x-analytics-2.md",
    }
    assert (
        fm_of((ctx_repo / "shared/guides/x-analytics-2.md").read_text())["id"]
        == "guide:x-analytics-2"
    )


def test_a_table_page_is_never_renamed(run, make_repo, ctx_repo):
    add_page(
        ctx_repo,
        "domains/sales/tables/db.s.orders.md",
        "---\nid: table:db.s.orders\ntype: Table\ntitle: O\n---\nx\n",
    )
    src = make_repo({"guides/sales/tables/db.s.orders.md": "# Orders\n"}, "src")
    r = run(src, "--rename-on-conflict", "--json")
    assert r.exit_code == 1
    env = json.loads(r.stdout)
    (why,) = [s["reason"] for s in env["skipped"]]
    assert why.startswith("conflict:") and "a Table page is not renamed" in why
    assert env["renamed"] == []


def test_a_suffix_that_is_not_a_slug_is_a_usage_error(run, make_repo):
    src = make_repo({"guides/a.md": "# A\n"}, "src")
    r = run(src, "--suffix", "Plug In")
    assert r.exit_code == 2 and "--suffix" in r.output and "plug-in" in r.output


def test_pages_that_now_cover_the_same_tables_are_listed_after_the_import(
    run, make_repo, ctx_repo, monkeypatch
):
    _also_exist(monkeypatch, {"db.s.orders", "db.s.items"})
    add_page(
        ctx_repo,
        "shared/guides/orders.md",
        "---\nid: guide:orders\ntype: Guide\ntitle: O\ndescription: d\n"
        "covers: [table:db.s.orders, table:db.s.items]\n---\nx\n",
    )
    src = make_repo(
        {
            "guides/order-counts.md": "# Order counts\n\nJoin DB.S.ORDERS to DB.S.ITEMS.\n",
            "guides/other.md": "# Other\n\nUse DB.S.ORDERS.\n",
        },
        "src",
    )
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["overlaps"] == [
        {
            "path": "shared/guides/orders.md",
            "other": "shared/guides/order-counts.md",
            "kind": "guide",
            "tables": ["table:db.s.items", "table:db.s.orders"],
        }
    ]
    (ctx_repo / "shared/guides/order-counts.md").unlink()
    r = run(src, "--force")
    assert r.exit_code == 0, r.output
    assert "note: 1 pair(s) of pages cover the same tables" in r.output
    assert "ctx explain OVL001" in r.output
    assert (
        "shared/guides/orders.md  and  shared/guides/order-counts.md: the same 2 tables"
        in r.output
    )


# ---------------------------------------------------------------- tables DataHub lacks; the source commit


def test_tables_datahub_lacks_are_listed_per_page(run, make_repo, ctx_repo):
    src = make_repo(
        {
            "guides/sales/orders.md": "# Orders\n\nJoin DB.S.ORDERS to DB.S.GONE and DB.S.LOST.\n"
        },
        "src",
    )
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    env = json.loads(r.stdout)
    BASE.validate(env)
    assert env["uncovered"] == [
        {
            "path": "domains/sales/guides/orders.md",
            "source": "guides/sales/orders.md",
            "tables": ["db.s.gone", "db.s.lost"],
        }
    ]
    assert fm_of((ctx_repo / "domains/sales/guides/orders.md").read_text())[
        "covers"
    ] == ["table:db.s.orders"]
    assert any(
        n.startswith(
            "domains/sales/guides/orders.md: names 2 table(s) DataHub has no dataset for, left out of "
            "covers: db.s.gone, db.s.lost"
        )
        for n in env["notes"]
    )
    (ctx_repo / "domains/sales/guides/orders.md").unlink()
    r = run(src, "--force")
    assert "names 2 table(s) DataHub has no dataset for" in r.output


def test_import_datahub_lists_tables_datahub_lacks():
    from datahub_context.datahub import Document

    doc = Document(
        "urn:li:document:a",
        "Orders",
        "Use DB.S.ORDERS and DB.S.GONE and DB.S.LINKED.",
        "Norm",
        "datahub",
        None,
        None,
        tables=["table:db.s.linked"],
    )
    res = importer.import_datahub_docs(
        [doc], lambda names: names & {"db.s.orders"}, "t", []
    )
    assert res.uncovered == [
        {
            "path": "shared/guides/orders.md",
            "source": "urn:li:document:a",
            "tables": ["db.s.gone"],
        }
    ]
    assert any("names 1 table(s) DataHub has no dataset for" in n for n in res.notes)


def _git_in(root: Path, *args: str) -> str:
    import subprocess

    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_migrated_from_names_the_default_branch_commit_not_ctx_s_own(make_repo):
    """`--from .` on a setup branch: HEAD is ctx's own commit, which main may never have."""
    src = make_repo({"docs/a.md": "# A\n\nx\n", "docs/b.md": "# B\n\nx\n"}, "src")
    on_main = _git_in(src, "rev-parse", "--short=7", "HEAD")
    _git_in(src, "switch", "-q", "-c", "ctx-setup")
    (src / "ctx.yaml").write_text("profile: x\n")
    (src / "docs/b.md").write_text("# B\n\nchanged on the branch\n")
    _git_in(src, "add", "-A")
    _git_in(src, "commit", "-q", "-m", "chore: initialize (ctx init)")
    (src / "docs/c.md").write_text("# C\n\nnever committed\n")
    res = import_git_guides(src, "example-org/analytics", "docs", NONE_EXIST)
    mf = {
        i["source"]: fm_of(res.files[i["path"]])["migrated_from"] for i in res.imported
    }
    assert mf == {
        "docs/a.md": f"example-org/analytics/docs/a.md@{on_main}",
        "docs/b.md": "example-org/analytics/docs/b.md",
        "docs/c.md": "example-org/analytics/docs/c.md",
    }
    assert any(
        n.startswith("2 file(s) are not on main as imported")
        and "docs/b.md, docs/c.md" in n
        for n in res.notes
    )


def test_migrated_from_reads_a_clone_s_origin_head(make_repo, tmp_path):
    upstream = make_repo({"guides/a.md": "# A\n"}, "upstream")
    clone = tmp_path / "clone"
    _git_in(tmp_path, "clone", "-q", str(upstream), str(clone))
    on_main = _git_in(clone, "rev-parse", "--short=7", "HEAD")
    _git_in(clone, "switch", "-q", "-c", "feature")
    _git_in(clone, "commit", "-q", "--allow-empty", "-m", "ctx's own")
    assert importer.default_branch(clone) == "origin/main"
    res = import_git_guides(clone, "example-org/analytics", "guides", NONE_EXIST)
    (text,) = res.files.values()
    assert (
        fm_of(text)["migrated_from"] == f"example-org/analytics/guides/a.md@{on_main}"
    )


def test_a_page_recorded_without_a_commit_is_already_imported(run, make_repo, ctx_repo):
    src = make_repo({"guides/a.md": "# A\n"}, "src")
    (src / "guides/a.md").write_text("# A\n\nuncommitted\n")
    r = run(src)
    assert r.exit_code == 0, r.output
    assert fm_of((ctx_repo / "shared/guides/a.md").read_text())["migrated_from"] == (
        "example-org/analytics/guides/a.md"
    )
    assert "migrated_from records no commit" in r.output
    r = run(src, "--json")
    env = json.loads(r.stdout)
    assert [s["reason"] for s in env["skipped"]] == [
        "already imported: as shared/guides/a.md; --force re-imports it there"
    ]


def test_the_overlap_note_follows_rules_ignore_and_the_later_page_s_ctx_ignore(
    run, make_repo, ctx_repo, monkeypatch
):
    _also_exist(monkeypatch, {"db.s.orders", "db.s.items"})
    covers = "covers: [table:db.s.orders, table:db.s.items]\n"
    # The existing page sorts after the imported one, so ctx check would report the pair on it.
    add_page(
        ctx_repo,
        "shared/guides/zz-orders.md",
        "---\nid: guide:zz-orders\ntype: Guide\ntitle: O\ndescription: d\n"
        + covers
        + "---\nx\n",
    )
    src = make_repo({"guides/a.md": "# A\n\nJoin DB.S.ORDERS to DB.S.ITEMS.\n"}, "src")
    env = json.loads(run(src, "--json").stdout)
    assert [(o["path"], o["other"]) for o in env["overlaps"]] == [
        ("shared/guides/zz-orders.md", "shared/guides/a.md")
    ]
    # ctx_ignore on the earlier page does not silence it; on the later page it does, as in ctx check.
    a = ctx_repo / "shared/guides/a.md"
    a.write_text(
        a.read_text().replace("related: []", "related: []\nctx_ignore: [OVL001]")
    )
    assert json.loads(run(src, "--force", "--json").stdout)["overlaps"]
    (ctx_repo / "shared/guides/zz-orders.md").write_text(
        "---\nid: guide:zz-orders\ntype: Guide\ntitle: O\ndescription: d\n"
        + covers
        + "ctx_ignore: [OVL001]\n---\nx\n"
    )
    assert json.loads(run(src, "--force", "--json").stdout)["overlaps"] == []
    (ctx_repo / "shared/guides/zz-orders.md").write_text(
        "---\nid: guide:zz-orders\ntype: Guide\ntitle: O\ndescription: d\n"
        + covers
        + "---\nx\n"
    )
    assert json.loads(run(src, "--force", "--json").stdout)["overlaps"]
    (ctx_repo / "ctx.yaml").write_text(
        "domains:\n  sales: {}\nrules:\n  ignore: [OVL001]\n"
    )
    assert json.loads(run(src, "--force", "--json").stdout)["overlaps"] == []


def test_only_a_hex_commit_at_the_end_of_migrated_from_is_a_commit(ctx_repo):
    from datahub_context.reconcile import _GIT_ORIGIN

    add_page(
        ctx_repo,
        "shared/guides/a.md",
        "---\nid: guide:a\ntype: Guide\nmigrated_from: example-org/analytics/docs/a@b.md@1a2b3c4\n---\nx\n",
    )
    add_page(
        ctx_repo,
        "shared/guides/b.md",
        "---\nid: guide:b\ntype: Guide\nmigrated_from: example-org/analytics/docs/team@2026.md\n---\nx\n",
    )
    assert importer.scan_repo(ctx_repo).sources == {
        "example-org/analytics/docs/a@b.md": "shared/guides/a.md",
        "example-org/analytics/docs/team@2026.md": "shared/guides/b.md",
    }
    assert (
        _GIT_ORIGIN.match("example-org/analytics/docs/team@2026.md").group(2)
        == "docs/team@2026.md"
    )
    assert (
        _GIT_ORIGIN.match("example-org/analytics/docs/a.md@1a2b3c4").group(2)
        == "docs/a.md"
    )


# ---------------------------------------------------------------- plain lower-case table names in prose


def test_a_plain_lower_case_table_name_in_prose_covers_its_table(
    run, make_repo, ctx_repo
):
    """Snowflake names are lower case in DataHub, and docs name them so in sentences: such a name covers its
    table when DataHub has the dataset."""
    src = make_repo(
        {
            "guides/sales/orders.md": "# Orders\n\nCount rows of db.s.orders, one per order.\n"
        },
        "src",
    )
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    assert fm_of((ctx_repo / "domains/sales/guides/orders.md").read_text())[
        "covers"
    ] == ["table:db.s.orders"]
    assert json.loads(r.stdout)["uncovered"] == []


def test_dotted_words_in_prose_are_neither_covered_nor_listed_missing(
    run, make_repo, ctx_repo
):
    """A lower-case `a.b.c` in a sentence may be anything; only a dataset DataHub has makes it a table, so the
    others are not covers and not "tables DataHub has no dataset for"."""
    text = (
        "# Orders\n\nSet release.notes.draft and app.config.local first, then read db.s.orders. "
        "See docs.example.com and v1.2.3.\n"
    )
    src = make_repo({"guides/sales/orders.md": text}, "src")
    r = run(src, "--json")
    assert r.exit_code == 0, r.output
    assert fm_of((ctx_repo / "domains/sales/guides/orders.md").read_text())[
        "covers"
    ] == ["table:db.s.orders"]
    env = json.loads(r.stdout)
    assert env["uncovered"] == []
    assert not any("has no dataset for" in n for n in env["notes"])


def test_prose_names_are_looked_up_with_the_others_in_one_batch():
    asked: list[set[str]] = []

    def exists(names):
        asked.append(set(names))
        return names & {"db.s.orders"}

    ((covers, missing),) = importer.covers_and_missing(
        ["Join DB.S.GONE to db.s.orders and config.local.env."], exists
    )
    assert covers == {"table:db.s.orders"} and missing == ["db.s.gone"]
    assert asked == [{"db.s.gone", "db.s.orders", "config.local.env"}]
