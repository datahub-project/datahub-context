# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx import <importer>` run again: each run commits the source to `ctx-import/<name>`, and a real `git merge`
brings the source's changes into main without losing edits made in git."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import cli, importer, integrations
from datahub_context import plugins as pl
from datahub_context import snapshot as sn
from datahub_context.cli import main

BRANCH = "ctx-import/notes"
ORDERS = "domains/sales/guides/orders.md"
REFUNDS = "domains/sales/guides/refunds.md"
BODY = "one\ntwo\nthree\nfour\nfive\nsix\n"
OTHER = "".join(
    f"Returns rule {i}: through the returns desk, never support.\n" for i in range(12)
)


class Notes(pl.Importer):
    docs: ClassVar[dict[str, pl.SourceItem]] = {}

    def items(self, ctx: pl.ImportContext):
        return list(self.docs.values())


def put(iid: str, path: str, body: str = BODY, version: str = "v1") -> None:
    Notes.docs[iid] = pl.SourceItem(iid, path, body, title=iid.title(), version=version)


@pytest.fixture
def repo(make_repo, monkeypatch) -> Path:
    monkeypatch.setattr(
        pl,
        "_entry_points",
        lambda group: (
            [
                SimpleNamespace(
                    name="notes", value="x:Notes", dist=None, load=lambda: Notes
                )
            ]
            if group == "ctx.importers"
            else []
        ),
    )
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda names: set(),
    )
    cli._importers.cache_clear()
    Notes.docs = {}
    put("orders", "sales/orders.md")
    put("refunds", "sales/refunds.md")
    root = make_repo({"ctx.yaml": "domains:\n  sales: {}\n  finance: {}\n"}, "ctx")
    fix_listings(root)  # as ctx init writes them
    commit(root, "listings")
    yield root
    cli._importers.cache_clear()


def run(repo: Path, *args: str) -> dict:
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo), "--json", *args])
    assert r.exit_code in (0, 1), r.output
    return json.loads(r.stdout)


def fix_listings(repo: Path) -> None:
    assert CliRunner().invoke(main, ["check", "-C", str(repo), "--fix"]).exit_code == 0


def merge(repo: Path, rev: str = BRANCH) -> int:
    """Merge with a merge commit, as the import's pull request is; 1 on a conflict. A clean merge passes ctx check."""
    code = subprocess.run(
        ["git", "-C", str(repo), "merge", "--no-ff", "--no-edit", rev],
        capture_output=True,
    ).returncode
    if code == 0:
        checked(repo)
    return code


def commit(repo: Path, msg: str = "edit") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg)


def edit(repo: Path, path: str, old: str, new: str) -> None:
    p = repo / path
    p.write_text(p.read_text().replace(old, new))


def conflicted(repo: Path) -> list[str]:
    return git(repo, "diff", "--name-only", "--diff-filter=U").split()


def test_new_unchanged_updated(repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD").strip()
    doc = run(repo)
    snap = doc["snapshot"]
    assert snap["parent"] == head and snap["changes"]["added"] == [ORDERS, REFUNDS]
    record = yaml.safe_load(git(repo, "show", f"{BRANCH}:.ctx/imports/notes.yaml"))
    assert record["items"]["orders"] == {
        "path": ORDERS,
        "source": "sales/orders.md",
        "version": "v1",
    }
    assert merge(repo) == 0 and (repo / ORDERS).exists()
    page_id = yaml.safe_load((repo / ORDERS).read_text().split("---\n")[1])["id"]

    tip = git(repo, "rev-parse", BRANCH).strip()
    doc = run(repo)  # nothing changed in the source: no commit
    assert (
        doc["snapshot"]["commit"] is None
        and git(repo, "rev-parse", BRANCH).strip() == tip
    )

    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    doc = run(repo)
    assert (
        doc["snapshot"]["changes"]["changed"] == [ORDERS]
        and doc["snapshot"]["parent"] == tip
    )
    assert merge(repo) == 0
    text = (repo / ORDERS).read_text()
    assert "SIX" in text and "notes:orders@v2" in text
    assert (
        yaml.safe_load(text.split("---\n")[1])["id"] == page_id
    )  # ids never change on a re-run


def test_an_edit_in_main_merges_and_one_on_the_same_lines_conflicts(
    repo: Path, tmp_path: Path
) -> None:
    run(repo)
    merge(repo)
    edit(repo, ORDERS, "one\n", "ONE, as the team says\n")
    edit(repo, REFUNDS, "six\n", "six, per the team\n")
    commit(repo)
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    put("refunds", "sales/refunds.md", BODY.replace("six", "SIX"), "v2")
    report = tmp_path / "body.md"
    doc = run(repo, "--report", str(report))
    assert doc["snapshot"]["conflicts"] == [
        REFUNDS
    ]  # git merge-tree says so before the merge
    text = report.read_text()
    assert f"### Changed\n\n- `{ORDERS}`\n- `{REFUNDS}`" in text
    assert (
        f"### Conflicts with `main`\n\n- `{REFUNDS}`" in text and "merge commit" in text
    )
    assert merge(repo) == 1
    assert conflicted(repo) == [REFUNDS]
    orders = (repo / ORDERS).read_text()
    assert "ONE, as the team says" in orders and "SIX" in orders  # both sides kept


def test_a_page_gone_from_the_source_is_deleted_and_an_edited_one_conflicts(
    repo: Path,
) -> None:
    run(repo)
    merge(repo)
    edit(repo, REFUNDS, "one\n", "ONE\n")
    commit(repo)
    put("returns", "sales/returns.md", OTHER)
    del Notes.docs["orders"]
    del Notes.docs["refunds"]
    doc = run(repo)
    assert doc["snapshot"]["changes"]["removed"] == [ORDERS, REFUNDS]
    assert yaml.safe_load(git(repo, "show", f"{BRANCH}:.ctx/imports/notes.yaml"))[
        "items"
    ].keys() == {"returns"}
    assert merge(repo) == 1
    assert not (repo / ORDERS).exists()  # untouched: deleted
    assert conflicted(repo) == [REFUNDS]  # edited: modify/delete, a person decides


def test_a_rename_in_the_source_moves_the_page_with_the_person_s_edit(
    repo: Path,
) -> None:
    run(repo)
    merge(repo)
    page_id = yaml.safe_load((repo / ORDERS).read_text().split("---\n")[1])["id"]
    edit(repo, ORDERS, "two\n", "two, and a gotcha\n")
    commit(repo)
    put(
        "orders", "finance/orders.md", version="v2"
    )  # moved to another folder in the source
    doc = run(repo)
    moved = "domains/finance/guides/orders.md"
    # its frontmatter (domain, version) changed with the move, so it is a move with its text changed
    assert doc["snapshot"]["changes"]["moved"] == [
        {"from": ORDERS, "path": moved, "changed": True}
    ]
    assert merge(repo) == 0
    assert not (repo / ORDERS).exists()
    text = (repo / moved).read_text()
    assert "two, and a gotcha" in text and "domain:finance" in text
    assert yaml.safe_load(text.split("---\n")[1])["id"] == page_id


def test_a_page_a_person_deleted_stays_deleted_unless_the_source_changes_it(
    repo: Path,
) -> None:
    run(repo)
    merge(repo)
    git(repo, "rm", "-q", ORDERS)
    commit(repo, "we do not want this page")
    put("returns", "sales/returns.md", OTHER)
    run(repo)
    assert merge(repo) == 0
    assert not (repo / ORDERS).exists()
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    run(repo)
    assert merge(repo) == 1 and conflicted(repo) == [ORDERS]


def test_a_fresh_clone_continues_from_origin(repo: Path, tmp_path: Path) -> None:
    first = run(repo)["snapshot"]["commit"]
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    assert not git(clone, "branch", "--list", BRANCH).strip()
    put("returns", "sales/returns.md", OTHER)
    snap = run(clone)["snapshot"]
    assert snap["parent"] == first and snap["from_origin"]
    assert snap["changes"]["added"] == ["domains/sales/guides/returns.md"]
    assert git(clone, "rev-parse", f"{BRANCH}^").strip() == first


def test_a_fresh_clone_without_the_branch_does_not_start_a_new_history(
    repo: Path, tmp_path: Path
) -> None:
    run(repo)
    merge(repo)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", "--single-branch", str(repo), str(clone))
    git(repo, "branch", "-q", "-D", BRANCH)  # gone from origin too
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(clone)])
    assert r.exit_code == 3 and "pass --base HEAD to start a new history" in r.output


def test_a_conflict_resolved_on_the_pr_branch_then_the_next_snapshot_merges_cleanly(
    repo: Path,
) -> None:
    run(repo)
    merge(repo)
    edit(repo, ORDERS, "six\n", "six, per the team\n")
    commit(repo)
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    pr = run(repo)["snapshot"]["pr_branch"]
    git(repo, "branch", pr, BRANCH)
    git(repo, "checkout", "-q", pr)
    assert (
        merge(repo, "main") == 1
    )  # GitHub's "Resolve conflicts": main merged into the PR's branch
    git(repo, "checkout", "--ours", ORDERS)  # keep the source's version
    commit(repo, "resolve")
    git(repo, "checkout", "-q", "main")
    assert merge(repo, pr) == 0
    assert "SIX" in (repo / ORDERS).read_text()
    put("refunds", "sales/refunds.md", BODY.replace("one", "ONE"), "v2")
    snap = run(repo)["snapshot"]
    assert snap["changes"]["changed"] == [REFUNDS] and snap["conflicts"] == []
    assert merge(repo) == 0


def test_a_squashed_import_is_said(repo: Path) -> None:
    first = run(repo)["snapshot"]["commit"]
    git(repo, "merge", "-q", "--squash", BRANCH)
    commit(repo, "squashed")
    put("returns", "sales/returns.md", OTHER)
    doc = run(repo)
    assert doc["snapshot"]["squashed"]
    assert any("squashed or rebased" in n for n in doc["notes"])
    git(
        repo, "merge", "-q", "-s", "ours", "--no-edit", first
    )  # what the note says to do
    assert merge(repo) == 0
    put("returns", "sales/returns.md", OTHER, version="v2")
    assert not run(repo)["snapshot"]["squashed"]


def test_adopt_records_pages_imported_straight_into_main(repo: Path) -> None:
    run(
        repo
    )  # as an import straight into main did before: its pages, then the team's edit
    git(repo, "checkout", BRANCH, "--", ORDERS, REFUNDS)
    git(repo, "branch", "-q", "-D", BRANCH)
    edit(repo, ORDERS, "one\n", "ONE, edited in git\n")
    fix_listings(repo)  # as the earlier import's `next: ctx check` had them written
    commit(repo, "imported straight into main, then edited")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo)])
    assert r.exit_code == 2 and "--adopt" in r.output
    (repo / "scratch.txt").write_text("x")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo), "--adopt"])
    assert r.exit_code == 2 and "commit or stash" in r.output
    (repo / "scratch.txt").unlink()
    files = set(git(repo, "ls-files").split())
    doc = run(repo, "--adopt")
    snap = doc["snapshot"]["commit"]
    assert doc["snapshot"]["adopted"]
    assert git(repo, "rev-parse", "HEAD^2").strip() == snap
    # main keeps its pages as they are; only the record comes along
    assert set(git(repo, "ls-files").split()) - files == {".ctx/imports/notes.yaml"}
    assert "ONE, edited in git" in (repo / ORDERS).read_text()
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo), "--adopt"])
    assert r.exit_code == 2 and "exists already" in r.output
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    assert not run(repo)["snapshot"]["squashed"]
    assert merge(repo) == 0
    text = (repo / ORDERS).read_text()
    assert "ONE, edited in git" in text and "SIX" in text  # edit kept, change taken


def test_ctx_import_leaves_the_working_tree_index_and_head_alone(repo: Path) -> None:
    (repo / "ctx.yaml").write_text("domains:\n  sales: {}\n# staged\n")
    git(repo, "add", "ctx.yaml")
    (repo / "notes.txt").write_text("not staged\n")
    before = [
        git(repo, *a)
        for a in (
            ("rev-parse", "HEAD"),
            ("status", "--porcelain"),
            ("ls-files", "-s"),
            ("diff", "--cached"),
        )
    ]
    run(repo)
    put("orders", "sales/orders.md", version="v2")
    run(repo)
    after = [
        git(repo, *a)
        for a in (
            ("rev-parse", "HEAD"),
            ("status", "--porcelain"),
            ("ls-files", "-s"),
            ("diff", "--cached"),
        )
    ]
    assert after == before
    assert not (repo / "domains").exists()


def test_the_text_output_says_the_next_steps_and_why_the_pr_has_its_own_branch(
    repo: Path,
) -> None:
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo)])
    assert r.exit_code == 0, r.output
    sha = git(repo, "rev-parse", "--short=7", BRANCH).strip()
    assert f"git push origin {BRANCH} {BRANCH}:{BRANCH}-{sha}" in r.output
    assert (
        "merge it with a merge commit" in r.output and "Resolve conflicts" in r.output
    )
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo)])
    assert r.exit_code == 0 and "nothing committed" in r.output


def imported_straight_into_main(repo: Path) -> None:
    """As an import straight into main did before the snapshot branch: its pages, then the team's edit."""
    run(repo)
    git(repo, "checkout", BRANCH, "--", ORDERS, REFUNDS)
    git(repo, "branch", "-q", "-D", BRANCH)
    edit(repo, ORDERS, "one\n", "ONE, edited in git\n")
    fix_listings(repo)  # as the earlier import's `next: ctx check` had them written
    commit(repo, "imported straight into main, then edited")


def test_an_adopt_a_hook_refuses_is_undone_so_the_next_import_cannot_revert_the_edits(
    repo: Path,
) -> None:
    imported_straight_into_main(repo)
    head = git(repo, "rev-parse", "HEAD").strip()
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo), "--adopt"])
    assert r.exit_code == 3 and "exit 1" in r.output
    # as it was: no merge in progress, no snapshot branch to merge unadopted
    assert git(repo, "rev-parse", "HEAD").strip() == head
    assert not git(repo, "status", "--porcelain").strip()
    assert not (repo / ".git/MERGE_HEAD").exists()
    assert not git(repo, "branch", "--list", BRANCH).strip()
    hook.unlink()
    assert run(repo, "--adopt")["snapshot"]["adopted"]
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    run(repo)
    assert merge(repo) == 0
    text = (repo / ORDERS).read_text()
    assert "ONE, edited in git" in text and "SIX" in text


def test_adopt_refuses_a_detached_head(repo: Path) -> None:
    imported_straight_into_main(repo)
    git(repo, "checkout", "-q", "--detach")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo), "--adopt"])
    assert r.exit_code == 2 and "HEAD is detached" in r.output
    assert not git(repo, "branch", "--list", BRANCH).strip()


def test_a_record_path_outside_the_context_root_is_refused(
    repo: Path, tmp_path: Path
) -> None:
    run(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n")
    git(repo, "checkout", "-q", BRANCH)
    rec = yaml.safe_load((repo / ".ctx/imports/notes.yaml").read_text())
    rec["items"]["gone"] = {"path": "../" * 20 + str(outside).lstrip("/")}
    (repo / ".ctx/imports/notes.yaml").write_text(yaml.safe_dump(rec))
    commit(repo, "a record someone else pushed")
    git(repo, "checkout", "-q", "main")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo)])
    assert r.exit_code == 2 and "not a path inside the context root" in r.output
    assert outside.read_text() == "keep\n"


def test_a_folder_that_links_out_of_the_tree_is_not_written_through(
    repo: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "domains").symlink_to(outside)
    commit(repo, "domains lives elsewhere")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo)])
    assert r.exit_code == 3 and "not a path inside the context root" in r.output
    assert not any(outside.rglob("*"))


def test_a_crlf_checkout_config_neither_fails_nor_changes_the_blobs(repo: Path) -> None:
    git(repo, "config", "core.autocrlf", "true")
    git(repo, "config", "core.safecrlf", "true")
    doc = run(repo)
    assert doc["ok"], doc
    assert "\r" not in git(repo, "show", f"{BRANCH}:{ORDERS}")
    assert merge(repo) == 0


def test_a_run_that_moved_the_branch_meanwhile_makes_this_one_fail(
    repo: Path, monkeypatch
) -> None:
    run(repo)
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    real = sn.Tree.commit

    def racing(self, paths, message):
        made = real(self, paths, message)
        other = git(
            repo,
            "commit-tree",
            "-p",
            self.parent,
            "-m",
            "another run",
            f"{self.parent}^{{tree}}",
        ).strip()
        git(repo, "update-ref", f"refs/heads/{BRANCH}", other)
        return made

    monkeypatch.setattr(sn.Tree, "commit", racing)
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(repo)])
    assert r.exit_code == 3 and "cannot lock ref" in r.output
    assert git(repo, "log", "-1", "--format=%s", BRANCH).strip() == "another run"


def test_a_local_branch_behind_origin_s_continues_from_origin_s(
    repo: Path, tmp_path: Path
) -> None:
    run(repo)
    merge(repo)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    git(clone, "branch", "-q", BRANCH, f"origin/{BRANCH}")
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    run(
        repo
    )  # another machine (or the scheduled run) moves the branch on, and it is merged
    merge(repo)
    git(clone, "pull", "-q", "--no-rebase", "origin", "main")
    edit(clone, ORDERS, "SIX\n", "SIX, per the team\n")
    commit(clone)
    put("refunds", "sales/refunds.md", BODY.replace("one", "ONE"), "v2")
    snap = run(clone)["snapshot"]
    assert (
        snap["parent"] == git(repo, "rev-parse", BRANCH).strip() and snap["from_origin"]
    )
    assert snap["changes"]["changed"] == [REFUNDS] and snap["conflicts"] == []
    assert merge(clone) == 0  # not a conflict with a change main merged already
    assert "SIX, per the team" in (clone / ORDERS).read_text()


def test_a_local_branch_that_diverged_from_origin_s_stops(
    repo: Path, tmp_path: Path
) -> None:
    run(repo)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    git(clone, "branch", "-q", BRANCH, f"origin/{BRANCH}")
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    run(repo)
    put("orders", "sales/orders.md", BODY.replace("one", "ONE"), "v3")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(clone)])
    assert r.exit_code == 0  # local is behind: it continues from origin's
    git(repo, "update-ref", f"refs/heads/{BRANCH}", f"{BRANCH}^")
    put("orders", "sales/orders.md", BODY.replace("two", "TWO"), "v4")
    run(repo)  # origin's branch now forks from the clone's
    put("orders", "sales/orders.md", BODY.replace("three", "THREE"), "v5")
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(clone)])
    assert r.exit_code == 3 and "have diverged" in r.output


def test_an_id_given_twice_records_the_item_imported(repo: Path, monkeypatch) -> None:
    class Twice(Notes):
        def items(self, ctx):
            return [
                pl.SourceItem(
                    "orders", "sales/orders.md", BODY, title="O", version="v1"
                ),
                pl.SourceItem(
                    "orders", "sales/other.md", OTHER, title="X", version="v9"
                ),
            ]

    monkeypatch.setattr(
        pl,
        "_entry_points",
        lambda group: (
            [
                SimpleNamespace(
                    name="notes", value="x:Twice", dist=None, load=lambda: Twice
                )
            ]
            if group == "ctx.importers"
            else []
        ),
    )
    cli._importers.cache_clear()
    run(repo)
    rec = yaml.safe_load(git(repo, "show", f"{BRANCH}:.ctx/imports/notes.yaml"))
    assert rec["items"]["orders"] == {
        "path": ORDERS,
        "source": "sales/orders.md",
        "version": "v1",
    }


def page_id(text: str) -> str:
    return yaml.safe_load(text.split("---\n")[1])["id"]


def test_a_place_freed_in_this_snapshot_is_not_taken_so_edits_never_merge_into_another_page(
    repo: Path,
) -> None:
    run(repo)
    merge(repo)
    edit(repo, ORDERS, "covers: []\n", "covers: []\nverified: [human:a@2026-11-01]\n")
    commit(repo, "reviewed")
    del Notes.docs["orders"]
    put(
        "orders2", "sales/orders.md", OTHER
    )  # another document, where the removed one was
    beside = "domains/sales/guides/orders-new.md"
    doc = run(repo)
    snap = doc["snapshot"]
    assert snap["changes"]["removed"] == [ORDERS] and snap["changes"]["added"] == [
        beside
    ]
    assert any(
        "is the page of an item this snapshot removes" in n for n in doc["notes"]
    )
    new_id = page_id(git(repo, "show", f"{BRANCH}:{beside}"))
    assert new_id not in (
        "guide:orders",
        "",
    )  # the removed page's id is not given again
    assert merge(repo) == 1 and conflicted(repo) == [ORDERS]  # edited and removed
    assert "verified" not in (repo / beside).read_text()
    git(repo, "rm", "-q", ORDERS)
    commit(repo, "the source removed it")
    snap = run(repo)[
        "snapshot"
    ]  # the place is free now: the page moves there, its id kept
    assert snap["changes"]["moved"] == [
        {"from": beside, "path": ORDERS, "changed": False}
    ]
    assert merge(repo) == 0
    text = (repo / ORDERS).read_text()
    assert (
        page_id(text) == new_id and "verified" not in text and "Returns rule 0" in text
    )


def test_a_page_does_not_move_onto_a_place_freed_in_this_snapshot(repo: Path) -> None:
    run(repo)
    merge(repo)
    del Notes.docs["orders"]
    put("refunds", "sales/orders.md", version="v2")  # moved where the removed page was
    doc = run(repo)
    assert doc["snapshot"]["changes"]["removed"] == [ORDERS]
    assert not doc["snapshot"]["changes"]["moved"]
    assert any(f"stays at {REFUNDS} for this run" in n for n in doc["notes"])
    doc = run(repo)  # next run: it moves
    assert doc["snapshot"]["changes"]["moved"][0]["path"] == ORDERS


def test_a_new_id_is_unique_against_the_person_s_branch_and_old_ids_stay(
    repo: Path,
) -> None:
    run(repo)
    merge(repo)
    ids = {p: page_id((repo / p).read_text()) for p in (ORDERS, REFUNDS)}
    team = repo / "domains/sales/guides/team-returns.md"
    team.write_text(
        "---\nid: guide:returns\ntype: Guide\ntitle: R\ndescription: How returns work.\n"
        "domain: domain:sales\n---\nthe team's own\n"
    )
    commit(repo, "a page only main has")
    put("returns", "sales/returns.md", OTHER)
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    doc = run(repo)
    returns = "domains/sales/guides/returns.md"
    assert page_id(git(repo, "show", f"{BRANCH}:{returns}")) == "guide:sales-returns"
    assert any(
        "guide:returns is domains/sales/guides/team-returns.md on HEAD" in n
        for n in doc["notes"]
    )
    assert merge(repo) == 0
    assert {p: page_id((repo / p).read_text()) for p in (ORDERS, REFUNDS)} == ids


def test_an_unreachable_origin_goes_on_from_the_local_branch_and_says_it_may_be_behind(
    repo: Path, tmp_path: Path
) -> None:
    run(repo)
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    git(clone, "branch", "-q", BRANCH, f"origin/{BRANCH}")
    git(clone, "remote", "set-url", "origin", str(tmp_path / "gone"))
    put("orders", "sales/orders.md", BODY.replace("six", "SIX"), "v2")
    report = tmp_path / "body.md"
    doc = run(clone, "--report", str(report))
    assert doc["ok"] and doc["snapshot"]["may_be_behind_origin"]
    assert doc["snapshot"]["parent"] == git(clone, "rev-parse", f"{BRANCH}^").strip()
    assert "may be behind origin's" in doc["notes"][0]
    assert "may be behind origin's" in report.read_text()
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(clone)])
    assert r.exit_code == 0 and "may be behind origin's" in r.output
    fresh = tmp_path / "fresh"
    git(tmp_path, "clone", "-q", str(repo), str(fresh))
    git(fresh, "remote", "set-url", "origin", str(tmp_path / "gone"))
    r = CliRunner().invoke(main, ["import", "notes", "-C", str(fresh)])
    assert (
        r.exit_code == 3 and "could not fetch" in r.output
    )  # no local branch: still stops


def checked(repo: Path, *args: str) -> None:
    """`ctx check` finds no error (in the working tree, or with --ref/--base as the pull request's check runs)."""
    r = CliRunner().invoke(main, ["check", "-C", str(repo), "--json", *args])
    doc = json.loads(r.stdout)
    errors = [f for f in doc["findings"] if f["level"] == "error"]
    assert r.exit_code == 0 and not errors, [
        (f["rule"], f["path"], f["message"]) for f in errors
    ]


def test_a_snapshot_writes_the_listings_its_pages_change_so_the_pull_request_passes_ctx_check(
    repo: Path, tmp_path: Path
) -> None:
    checked(repo)
    base = git(repo, "rev-parse", "HEAD").strip()
    report = tmp_path / "body.md"
    doc = run(repo, "--report", str(report))
    # the check the pull request runs, on the snapshot
    checked(repo, "--ref", BRANCH, "--base", base)
    changed = doc["snapshot"]["changes"]
    assert (
        "index.md" not in str(changed) and "index.md" not in report.read_text()
    )  # listings are not pages
    assert merge(repo) == 0
    checked(repo)
    assert "[sales](sales/index.md)" in (repo / "domains/index.md").read_text()


def test_a_source_s_life_merged_with_a_team_s_edits_keeps_every_edit_once(
    repo: Path, tmp_path: Path, monkeypatch
) -> None:
    """Import, edit, re-import, conflict, rename, removal and a freed place, chained: after every merge ctx check
    passes, each report said what the merge did, no edit is lost or doubled, and ids never change."""
    returns = "domains/sales/guides/returns.md"
    policy = "domains/sales/guides/refund-policy.md"
    put("returns", "sales/returns.md", OTHER)
    body = tmp_path / "body.md"

    def imported() -> tuple[dict, str]:
        doc = run(repo, "--report", str(body))
        return doc["snapshot"], body.read_text()

    def same_as_report(snap: dict) -> int:
        """Merge; the files git leaves conflicted are the ones the report listed."""
        code = merge(repo)
        assert conflicted(repo) == (snap["conflicts"] or [])
        return code

    # 1. import, merge
    snap, _ = imported()
    assert snap["changes"]["added"] == [ORDERS, REFUNDS, returns]
    assert same_as_report(snap) == 0
    ids = {p: page_id((repo / p).read_text()) for p in (ORDERS, REFUNDS, returns)}
    # 2. the team edits A
    edit(repo, ORDERS, "two\n", "two, team note\n")
    commit(repo, "team: A")
    # 3. the source changes A on other lines: merges clean
    put("orders", "sales/orders.md", BODY.replace("five", "FIVE"), "v2")
    snap, text = imported()
    assert (
        snap["changes"]["changed"] == [ORDERS] and "None: this merges cleanly." in text
    )
    assert same_as_report(snap) == 0
    # 4. both change one line of A: resolved on the pull request's branch, with main merged in
    edit(repo, ORDERS, "four\n", "four, team\n")
    commit(repo, "team: A again")
    put(
        "orders",
        "sales/orders.md",
        BODY.replace("five", "FIVE").replace("four", "FOUR"),
        "v3",
    )
    snap, text = imported()
    assert (
        snap["conflicts"] == [ORDERS]
        and f"### Conflicts with `main`\n\n- `{ORDERS}`" in text
    )
    pr = snap["pr_branch"]
    git(repo, "branch", pr, BRANCH)
    git(repo, "checkout", "-q", pr)
    assert merge(repo, "main") == 1 and conflicted(repo) == snap["conflicts"]
    resolved = (repo / ORDERS).read_text()
    head, rest = resolved.split("<<<<<<< ", 1)
    rest = rest.split(">>>>>>> ", 1)[1].split("\n", 1)[1]
    (repo / ORDERS).write_text(head + "FOUR, team\n" + rest)
    commit(repo, "resolve: both")
    git(repo, "checkout", "-q", "main")
    assert merge(repo, pr) == 0
    # 5. the team edits B, the source renames it: the edit moves with it
    edit(repo, REFUNDS, "four\n", "four, team\n")
    commit(repo, "team: B")
    put("refunds", "sales/refund-policy.md", version="v2")
    snap, text = imported()
    assert [(m["from"], m["path"]) for m in snap["changes"]["moved"]] == [
        (REFUNDS, policy)
    ]
    assert f"- `{REFUNDS}` -> `{policy}`" in text
    assert same_as_report(snap) == 0 and not (repo / REFUNDS).exists()
    # 6. the source removes C, and a new item D lands on C's place in the same run: D goes beside it
    del Notes.docs["returns"]
    put("faq", "sales/returns.md", "Ask the returns desk.\n")
    beside = "domains/sales/guides/returns-new.md"
    snap, text = imported()
    assert snap["changes"]["removed"] == [returns] and snap["changes"]["added"] == [
        beside
    ]
    assert f"### Removed\n\n- `{returns}`" in text
    assert same_as_report(snap) == 0 and not (repo / returns).exists()
    # 7. on the next run D moves into C's old place
    faq_id = page_id((repo / beside).read_text())
    snap, text = imported()
    assert [(m["from"], m["path"]) for m in snap["changes"]["moved"]] == [
        (beside, returns)
    ]
    assert same_as_report(snap) == 0
    assert page_id((repo / returns).read_text()) == faq_id != ids[returns]

    a, b = (repo / ORDERS).read_text(), (repo / policy).read_text()
    for text, edit_ in ((a, "two, team note"), (a, "FOUR, team"), (b, "four, team")):
        assert text.count(edit_) == 1, edit_  # every edit, once
    assert (
        "FIVE" in a and "four, team\n" not in a and "<<<<<<<" not in a
    )  # nothing undone
    assert page_id(a) == ids[ORDERS] and page_id(b) == ids[REFUNDS]  # ids never change

    # the merged result deploys: every imported page is planned for publishing
    (repo / "ctx.yaml").write_text(
        (repo / "ctx.yaml").read_text()
        + "publish:\n  targets:\n  - datahub: {okf: true, deploy: merge}\n"
    )
    (repo / ".ctx/datahub.yaml").write_text(
        "version: 1\npublish:\n  repo: example-org/analytics\npages: {}\n"
    )
    commit(repo, "publish")

    def no_credentials(*_a):
        raise RuntimeError("no DATAHUB_GMS_URL")

    monkeypatch.setattr(integrations, "datahub_credentials", no_credentials)
    summary = tmp_path / "summary.md"
    env = {
        "HOME": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_ACTIONS": "true",
    }
    r = CliRunner().invoke(
        main, ["deploy", "--repo", str(repo), "--dry-run", "--json"], env=env
    )
    assert r.exit_code == 0 and json.loads(r.stdout)["dry_run"], r.output
    planned = summary.read_text()
    assert "Would publish 3 page(s)" in planned
    assert all(f"`{p}`" in planned for p in (ORDERS, policy, returns))
