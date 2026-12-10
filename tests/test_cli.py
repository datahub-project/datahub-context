# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The CLI contract agents rely on: one JSON envelope, exit codes, a `next` list, and fixes that converge."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import answer_check, scaffold
from datahub_context.cli import main
from datahub_context.rules import RULES


def ctx(*args: str, env: dict | None = None):
    return CliRunner().invoke(main, list(args), env=env)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A fresh repo from `ctx init`, committed."""
    opts = scaffold.InitOptions(
        project="Acme",
        domains=[scaffold.parse_domain("revenue:Revenue")],
        repo_id="0" * 32,  # ctx init always writes one
    )
    root = tmp_path / "acme"
    scaffold.write(root, scaffold.build(opts))
    git(root, "init", "-q", "-b", "main")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    return root


def envelope(run) -> dict:
    doc = json.loads(run.output)
    assert doc["schema"] == "ctx/v1"
    assert isinstance(doc["next"], list)
    return doc


def test_a_new_repo_is_clean(repo):
    run = ctx("check", "-C", str(repo), "--json")
    assert run.exit_code == 0, run.output
    doc = envelope(run)
    assert doc["ok"] and doc["findings"] == [] and doc["next"] == []


def test_every_finding_names_a_rule_and_a_fix(repo):
    (repo / "domains/revenue/notes.md").write_text("# no frontmatter\n")
    run = ctx("check", "-C", str(repo), "--json")
    assert run.exit_code == 1
    doc = envelope(run)
    rules = {f["rule"] for f in doc["findings"]}
    assert rules == {"OKF001", "IDX001"}
    assert all(
        f["rule"] in RULES and f["docs"] == f"ctx explain {f['rule']}"
        for f in doc["findings"]
    )
    idx = next(f for f in doc["findings"] if f["rule"] == "IDX001")
    assert idx["fix"] == {"cmd": "ctx check --fix", "safe": True}
    assert doc["next"][0] == "ctx check --fix"  # safe fixes first


def test_check_fix_converges(repo):
    index = repo / "domains/revenue/index.md"
    index.write_text("# stale\n")
    assert ctx("check", "-C", str(repo)).exit_code == 1
    first = envelope(ctx("check", "-C", str(repo), "--fix", "--json"))
    assert first["fixed"] == ["domains/revenue/index.md"] and first["ok"]
    second = envelope(ctx("check", "-C", str(repo), "--fix", "--json"))
    assert second["fixed"] == []
    assert git(repo, "status", "--porcelain") == ""


def select_rules(repo, *ids):
    """Opt the repo into rules outside the recommended preset, as a team would in ctx.yaml."""
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    cfg.setdefault("rules", {}).setdefault("select", []).extend(ids)
    (repo / "ctx.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))


def test_check_paths_and_strict(repo):
    select_rules(repo, "WRD001")  # a wording rule: opt-in
    (repo / "shared/guides/g.md").write_text(
        "---\nid: guide:g\ntype: Guide\ntitle: G\ndescription: d\n---\n\nCurrently use orders.\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    assert ctx("check", "-C", str(repo)).exit_code == 0  # a warning
    assert ctx("check", "-C", str(repo), "--strict").exit_code == 1
    doc = envelope(ctx("check", "-C", str(repo), "domains", "--json"))
    assert doc["findings"] == []
    doc = envelope(ctx("check", "-C", str(repo), "shared/guides", "--json"))
    assert [(f["rule"], f["line"]) for f in doc["findings"]] == [("WRD001", 8)]


def test_explain():
    run = ctx("explain", "okf004")
    assert (
        run.exit_code == 0
        and "OKF004" in run.output
        and "fix: ctx upgrade" in run.output
    )
    out = ctx("explain").output
    assert all(r in out for r in RULES) and "ctx explain <topic>" in out
    assert "domains" in out and "lifecycle" in out
    assert ctx("explain", "NOPE").exit_code == 2


def test_new_writes_pages_that_pass_check(repo):
    cases = [
        (
            "guide",
            "churn-by-segment",
            "--domain",
            "revenue",
            "--covers",
            "table:db.s.accounts",
        ),
        (
            "eval",
            "weekly-active",
            "--domain",
            "revenue",
            "--question",
            "How many accounts were active?",
        ),
        (
            "table",
            "db.s.accounts",
            "--domain",
            "revenue",
            "--grain",
            "one row per account",
        ),
        ("decision", "billing-is-the-source", "--domain", "revenue"),
        ("runbook", "nightly-load"),
        ("routing", "finance-questions"),
    ]
    for kind, name, *rest in cases:
        doc = envelope(ctx("new", kind, name, *rest, "-C", str(repo), "--json"))
        # A fresh page is valid but not written yet: NEW001, a warning, until someone writes it.
        assert doc["ok"] and {f["rule"] for f in doc["findings"]} <= {"NEW001"}, (
            kind,
            doc,
        )
        assert doc["todo"][0]["kind"] == "edit" and doc["next"] == ["ctx check"]
        assert (repo / doc["path"]).exists()
    # New pages and their new evals in one change: nothing to loosen, so no CHG001.
    doc = envelope(ctx("check", "-C", str(repo), "--json"))
    assert "CHG001" not in {f["rule"] for f in doc["findings"]}
    table = (repo / "domains/revenue/tables/db.s.accounts.md").read_text()
    assert "grain: one row per account\n" in table
    assert (
        ctx(
            "new", "guide", "churn-by-segment", "--domain", "revenue", "-C", str(repo)
        ).exit_code
        == 1  # exists: a state conflict, not a usage error
    )
    assert ctx("new", "guide", "x", "--domain", "nope", "-C", str(repo)).exit_code == 2


def test_status_says_what_to_run_next(repo):
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    assert doc["tooling"]["current"] and doc["branch"]["changed"] == []
    ctx(
        "new",
        "guide",
        "g",
        "--domain",
        "revenue",
        "--covers",
        "table:db.s.a",
        "-C",
        str(repo),
    )
    ctx(
        "new",
        "eval",
        "e",
        "--domain",
        "revenue",
        "--question",
        "q?",
        "--covers",
        "table:db.s.a",
        "-C",
        str(repo),
    )
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    assert doc["branch"]["affected_evals"] == ["eval:e"]
    assert not doc["branch"][
        "mixed"
    ]  # a new guide and its new eval: one change is fine


def test_status_says_which_tooling_files_are_out_of_date_and_why(repo):
    """A rehearsal: status listed "ctx.yaml (the rules: block, unused keys, the profile, or the datahub target's
    deploy setting)", the possibilities rather than the cause."""
    wf = repo / ".github/workflows/ctx-check.yml"
    wf.write_text(wf.read_text() + "# a local edit\n")
    cfg = repo / "ctx.yaml"
    cfg.write_text(cfg.read_text() + "style: {tone: plain}\n")
    stale = envelope(ctx("status", "-C", str(repo), "--json"))["tooling"]["stale"]
    assert (
        ".github/workflows/ctx-check.yml (this ctx writes a different version)" in stale
    )
    assert "ctx.yaml (unused keys removed (style))" in stale


def test_ctx_yaml_changes_name_each_step_and_the_profile_pins_it_moves():
    from datahub_context import migrate

    text = "profile:\n  version: 0.6\nstyle: x\n"
    got = migrate.ctx_yaml_changes(text)
    assert got[0].startswith("profile: version 0.6 → ")
    assert "unused keys removed (style)" in got
    assert migrate.ctx_yaml_changes(migrate.upgraded_ctx_yaml(text)) == []


def test_upgrade_refreshes_tooling_and_dry_run_writes_nothing(repo):
    gate = repo / ".github/ctx-gate/gate.py"
    gate.parent.mkdir(parents=True)
    gate.write_text("# an old copy\n")
    (repo / ".github/workflows/eval-gate.yml").write_text("name: old\n")
    git(
        repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qam",
        "old",
        "--allow-empty",
    )
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "old gate")
    assert not envelope(ctx("status", "-C", str(repo), "--json"))["tooling"]["current"]
    doc = envelope(ctx("upgrade", "-C", str(repo), "--dry-run", "--json"))
    assert ".github/workflows/eval-gate.yml (removed)" in doc["changed"]
    assert git(repo, "status", "--porcelain") == ""
    envelope(ctx("upgrade", "-C", str(repo), "--json"))
    assert not gate.exists()
    assert not (repo / ".github/workflows/eval-gate.yml").exists()
    # It came from eval-gate.yml, so branch protection may still require eval-gate: the job stays for now.
    jobs = yaml.safe_load((repo / ".github/workflows/ctx-test.yml").read_text())["jobs"]
    assert (
        list(jobs) == ["ctx-test", "eval-gate"]
        and jobs["eval-gate"]["needs"] == "ctx-test"
    )
    assert envelope(ctx("status", "-C", str(repo), "--json"))["tooling"]["current"]
    assert envelope(ctx("upgrade", "-C", str(repo), "--json"))["changed"] == []


def test_snapshot_captures_the_working_tree_and_leaves_it_alone(repo):
    head = git(repo, "rev-parse", "HEAD").strip()
    assert answer_check.snapshot(repo) == head
    (repo / "shared/guides/new.md").write_text("---\ntype: Guide\n---\n")
    (repo / "README.md").write_text("changed\n")
    before = git(repo, "status", "--porcelain")
    snap = answer_check.snapshot(repo)
    assert snap != head
    assert set(git(repo, "diff", "--name-only", head, snap).split()) == {
        "README.md",
        "shared/guides/new.md",
    }
    assert git(repo, "status", "--porcelain") == before
    assert git(repo, "rev-parse", "HEAD").strip() == head


def test_help_groups_commands_and_version():
    out = ctx("--help").output
    for section in ("Author:", "Inspect:", "Adopt:", "Maintain:"):
        assert section in out
    assert "index" not in out.split("Author:")[1]  # hidden alias
    assert ctx("--version").exit_code == 0


def test_eval_written_by_new_is_yaml(repo):
    ctx("new", "eval", "e", "--question", "q?", "-C", str(repo))
    doc = yaml.safe_load((repo / "shared/evals/e.yaml").read_text())
    assert (
        doc["id"] == "eval:e"
        and doc["tier"] == "candidate"
        and doc["grading"] == "query"
        and doc["reference_query"].startswith("--")
    )


def test_new_says_when_it_renames_underscores_to_dashes(repo):
    out = ctx(
        "new", "eval", "weekly_active_users", "--question", "q?", "-C", str(repo)
    ).output
    assert (repo / "shared/evals/weekly-active-users.yaml").exists()
    assert (
        "note: named weekly-active-users, not weekly_active_users: ctx names files and ids with dashes"
        in out
    )
    assert (
        "note:"
        not in ctx("new", "eval", "plain", "--question", "q?", "-C", str(repo)).output
    )
    # A table keeps its name's underscores: nothing was renamed.
    out = ctx(
        "new", "table", "table:db.s.order_items", "--domain", "revenue", "-C", str(repo)
    ).output
    assert "created" in out and "note:" not in out, out


def commit_all(repo: Path, msg: str) -> None:
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)


def test_test_dry_run_is_offline_and_matches_the_selection(repo, tmp_path):
    ctx(
        "new",
        "eval",
        "e1",
        "--domain",
        "revenue",
        "--question",
        "q?",
        "--covers",
        "table:db.s.a",
        "-C",
        str(repo),
    )
    ctx(
        "new",
        "eval",
        "e2",
        "--domain",
        "revenue",
        "--question",
        "q?",
        "--covers",
        "table:db.s.b",
        "-C",
        str(repo),
    )
    commit_all(repo, "evals")
    git(repo, "switch", "-qc", "change")
    ctx(
        "new",
        "guide",
        "g",
        "--domain",
        "revenue",
        "--covers",
        "table:db.s.a",
        "-C",
        str(repo),
    )
    env = {
        "DATAHUB_GMS_URL": "",
        "DATAHUB_GMS_TOKEN": "",
        "HOME": str(tmp_path),
    }  # no credentials needed
    doc = envelope(
        ctx("test", "-C", str(repo), "--base", "main", "--dry-run", "--json", env=env)
    )
    plan = doc["plan"]
    # e1 lives only in the repo: it runs from its YAML, with the same answerer and judge
    assert (
        plan["affected"] == 1
        and plan["evals"] == ["eval:e1"]
        and plan["from_repo"] == ["eval:e1"]
    )


def test_test_skips_a_page_that_reads_the_same_and_select_adds_evals(repo, tmp_path):
    for name, table in (("e1", "table:db.s.a"), ("e2", "table:db.s.b")):
        ctx(
            "new",
            "eval",
            name,
            "--domain",
            "revenue",
            "--question",
            "q?",
            "--covers",
            table,
            "-C",
            str(repo),
        )
    ctx(
        "new",
        "guide",
        "g",
        "--domain",
        "revenue",
        "--covers",
        "table:db.s.a",
        "-C",
        str(repo),
    )
    guide = next(repo.rglob("g.md"))
    commit_all(repo, "base")
    git(repo, "switch", "-qc", "change")
    _, fm, body = guide.read_text().split("---\n", 2)
    data = yaml.safe_load(fm)
    data["name"] = data.pop("title")  # the connector reads either key
    guide.write_text(
        "---\n" + yaml.safe_dump(data) + "---\n" + body.replace(" ", "  ") + "\n\n"
    )
    env = {"DATAHUB_GMS_URL": "", "DATAHUB_GMS_TOKEN": "", "HOME": str(tmp_path)}

    def plan(*extra: str) -> dict:
        args = (
            "test",
            "-C",
            str(repo),
            "--base",
            "main",
            "--dry-run",
            "--json",
            *extra,
        )
        return envelope(ctx(*args, env=env))["plan"]

    rel = str(guide.relative_to(repo))
    p = plan()
    assert p["evals"] == [] and p["unseen"] == [rel] and p["untested"] == []
    guide.write_text(guide.read_text() + "Exclude refunds.\n")
    p = plan()
    assert p["evals"] == ["eval:e1"] and p["unseen"] == []
    select = tmp_path / "select.json"
    select.write_text(json.dumps({"evals": ["eval:e2", "eval:e1"]}))
    assert plan("--select", str(select))["evals"] == ["eval:e1", "eval:e2"]


def test_ctx_ignore_silences_a_rule_for_one_page(repo):
    select_rules(repo, "WRD001")  # a wording rule: opt-in
    page = "---\nid: guide:g\ntype: Guide\ntitle: G\ndescription: d\n{extra}---\n\nCurrently use orders.\n"
    (repo / "shared/guides/g.md").write_text(page.format(extra=""))
    ctx("check", "-C", str(repo), "--fix")
    assert [
        f["rule"] for f in envelope(ctx("check", "-C", str(repo), "--json"))["findings"]
    ] == ["WRD001"]
    (repo / "shared/guides/g.md").write_text(
        page.format(extra="ctx_ignore: [WRD001]\n")
    )
    doc = envelope(ctx("check", "-C", str(repo), "--json"))
    assert doc["findings"] == [] and doc["summary"]["ignored"] == 1


def test_init_then_upgrade_is_a_fixed_point(repo):
    doc = envelope(ctx("upgrade", "-C", str(repo), "--dry-run", "--json"))
    assert doc["changed"] == [] and doc["next"] == [] and doc["diff"] is None


IMPORTED_EVAL = (
    "id: eval:owner\ntier: candidate\ngrading: answer\nquestion: Who owns accounts?\n"
    "reference_answer: The analytics team.\nprovenance: {datahub: 'urn:li:eval:abc'}\n"
)


def test_upgrade_keeps_imported_evals_datahub_s(repo):
    (repo / "shared/evals").mkdir(parents=True, exist_ok=True)
    (repo / "shared/evals/owner.yaml").write_text(IMPORTED_EVAL)
    commit_all(repo, "imported eval")
    out = ctx("upgrade", "-C", str(repo)).stdout
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    assert cfg["publish"]["targets"] == [
        {"datahub": {"okf": True, "deploy": "dry_run", "evals": False}}
    ]
    assert (
        "# evals imported from DataHub stay DataHub's"
        in (repo / "ctx.yaml").read_text()
    )
    assert (
        "review: ctx.yaml: 1 evals were imported from DataHub (provenance.datahub)"
        in out
    )
    commit_all(repo, "upgraded")
    # Idempotent: the key is set now, so a second upgrade changes nothing and says nothing about it.
    doc = envelope(ctx("upgrade", "-C", str(repo), "--dry-run", "--json"))
    assert doc["changed"] == [] and not [
        t for t in doc["todo"] if "evals" in t["detail"]
    ]


def test_upgrade_leaves_evals_on_without_imported_evals_or_when_set(repo):
    (repo / "shared/evals").mkdir(parents=True, exist_ok=True)
    (repo / "shared/evals/own.yaml").write_text(
        IMPORTED_EVAL.replace("provenance: {datahub: 'urn:li:eval:abc'}\n", "")
    )
    commit_all(repo, "a repo-born eval")
    doc = envelope(ctx("upgrade", "-C", str(repo), "--dry-run", "--json"))
    assert "ctx.yaml" not in doc["changed"]
    (repo / "shared/evals/owner.yaml").write_text(IMPORTED_EVAL)
    cfg = repo / "ctx.yaml"
    cfg.write_text(cfg.read_text().replace("okf: true", "okf: true\n      evals: true"))
    commit_all(repo, "imported, and evals chosen")
    doc = envelope(ctx("upgrade", "-C", str(repo), "--dry-run", "--json"))
    assert "ctx.yaml" not in doc["changed"]


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("  - datahub\n", {"evals": False}),
        ("  - datahub: {okf: true}\n", {"okf": True, "evals": False}),
        ("  - datahub: {}\n", {"evals": False}),
        (
            "  - datahub:\n      okf: true\n      drift_check: false\n",
            {"okf": True, "drift_check": False, "evals": False},
        ),
    ],
)
def test_upgrade_writes_evals_off_in_each_target_form(target, expected):
    from datahub_context.migrate import _with_evals_off

    text = f"project: p\npublish:\n  targets:\n{target}rules: {{}}\n"
    got = yaml.safe_load(_with_evals_off(text))
    assert got["publish"]["targets"] == [{"datahub": expected}] and got["rules"] == {}
    # A form ctx cannot edit by line is left to the user.
    assert _with_evals_off("publish:\n  targets:\n  - datahub: !custom x\n") is None


def test_check_changed_reports_only_branch_files(repo):
    select_rules(repo, "WRD001")  # a wording rule: opt-in
    (repo / "shared/guides/old.md").write_text(
        "---\nid: guide:old\ntype: Guide\ntitle: O\ndescription: d\n---\n\nCurrently x.\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    commit_all(repo, "old warning")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "change")
    (repo / "shared/guides/new.md").write_text(
        "---\nid: guide:new\ntype: Guide\ntitle: N\ndescription: d\n---\n\nRecently y.\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    paths = {
        f["path"]
        for f in envelope(ctx("check", "-C", str(repo), "--changed", "--json"))[
            "findings"
        ]
    }
    assert paths == {"shared/guides/new.md"}


def test_status_todo_is_structured_and_next_is_runnable(repo):
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    # An empty repo: start a page and an eval, name the domain's owners, and decide when merges publish.
    assert {t["kind"] for t in doc["todo"]} == {"create", "edit", "review"}
    assert [t["detail"] for t in doc["todo"] if t["kind"] == "review"] == [
        "deploy is dry_run: merges dry-run; set deploy: merge to publish (once a dry run's summary looks right)"
    ]
    assert all(
        " " not in step or step.startswith("ctx ") or step == "datahub init"
        for step in doc["next"]
    )


def test_explain_json_has_examples():
    doc = envelope(ctx("explain", "EVL002", "--json"))
    assert doc["rule"]["example"]["good"] and doc["rule"]["fix"] is None
    assert len(envelope(ctx("explain", "--json"))["rules"]) == len(RULES)


def test_ci_installs_a_pinned_ctx(repo):
    wf = (repo / ".github/workflows/ctx-test.yml").read_text()
    assert '"datahub-context>=' in wf and "{{CTX_SPEC}}" not in wf


def test_an_eval_only_pr_passes_even_though_the_listing_changes(repo):
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "switch", "-qc", "eval-first")
    doc = envelope(
        ctx(
            "new",
            "eval",
            "rev",
            "--domain",
            "revenue",
            "--covers",
            "table:db.s.a",
            "--question",
            "q?",
            "-C",
            str(repo),
            "--json",
        )
    )
    assert doc["path"] == "domains/revenue/evals/rev.yaml"  # names keep their hyphens
    assert "index.md" in git(repo, "status", "--porcelain")  # the listing gained evals/
    found = envelope(ctx("check", "-C", str(repo), "--json"))["findings"]
    assert "CHG001" not in {f["rule"] for f in found}


def test_status_outside_a_context_repo_says_init(tmp_path):
    run = ctx("status", "-C", str(tmp_path), "--json")
    assert run.exit_code == 3 and envelope(run)["next"] == [
        "ctx init <dir> --from-datahub"
    ]


def test_untested_pages_are_named(repo):
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    ctx(
        "new",
        "guide",
        "g",
        "--domain",
        "revenue",
        "--covers",
        "table:db.s.a",
        "-C",
        str(repo),
    )
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    assert doc["branch"]["untested"] == ["domains/revenue/guides/g.md"]
    assert any(
        "--covers table:db.s.a" in t["detail"]
        for t in doc["todo"]
        if t["path"] == "domains/revenue/guides/g.md"
    )
    plan = envelope(ctx("test", "-C", str(repo), "--dry-run", "--json"))["plan"]
    assert plan["untested"] == ["domains/revenue/guides/g.md"]


def test_an_eval_that_names_a_guide_tests_it(repo):
    """Guidance about no table (messaging, policy) is tested by evals that name the guide itself."""
    (repo / "shared/guides/msg.md").write_text(
        "---\nid: guide:msg\ntype: Guide\ntitle: M\ndescription: d\n---\n\nSay x.\n"
    )
    (repo / "shared/evals/msg.yaml").write_text(
        "id: eval:msg\ntier: candidate\nquestion: What do we say?\ngrading: answer\n"
        "reference_answer: x\ncovers: [guide:msg]\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    commit_all(repo, "msg")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    with (repo / "shared/guides/msg.md").open("a") as f:
        f.write("Say y.\n")
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    assert doc["branch"]["affected_evals"] == ["eval:msg"]
    assert doc["branch"]["untested"] == []
    # ctx test --dry-run uses the same rule: the eval names the guide, so the guide is tested.
    plan = envelope(ctx("test", "-C", str(repo), "--dry-run", "--json"))["plan"]
    assert plan["evals"] == ["eval:msg"] and plan["untested"] == []


def test_duplicate_references_warn(repo):
    (repo / "shared/guides/g.md").write_text(
        "---\nid: guide:g\ntype: Guide\ntitle: G\ndescription: d\nrelated: [guide:h, guide:h]\n---\n\nUse x.\n"
    )
    (repo / "shared/guides/h.md").write_text(
        "---\nid: guide:h\ntype: Guide\ntitle: H\ndescription: d\n---\n\nUse y.\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    rules = [
        f["rule"] for f in envelope(ctx("check", "-C", str(repo), "--json"))["findings"]
    ]
    assert rules == ["REF003"]


@pytest.fixture
def dbt_repo(tmp_path: Path) -> Path:
    """An existing data repo with its own CODEOWNERS, and ctx init --embedded on top."""
    root = tmp_path / "acme-dbt"
    (root / "models").mkdir(parents=True)
    (root / "models/orders.sql").write_text("select 1\n")
    (root / ".github").mkdir()
    (root / ".github/CODEOWNERS").write_text("* @data-team\n")
    git(root, "init", "-q", "-b", "main")
    commit_all(root, "dbt")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    run = CliRunner().invoke(
        main, ["init", str(root), "--embedded", "--domain", "sales"]
    )
    assert run.exit_code == 0, run.output
    assert "todo: add these lines to .github/CODEOWNERS" in run.output
    assert (root / ".github/CODEOWNERS").read_text() == "* @data-team\n"
    return root


def test_embedded_branch_work_is_seen_from_anywhere(dbt_repo):
    commit_all(dbt_repo, "ctx init")
    ctx(
        "new",
        "eval",
        "rev",
        "--domain",
        "sales",
        "--covers",
        "table:a.b.orders",
        "--question",
        "q?",
        "-C",
        str(dbt_repo),
    )
    commit_all(dbt_repo, "eval")
    ctx(
        "new",
        "guide",
        "rev",
        "--domain",
        "sales",
        "--covers",
        "table:a.b.orders",
        "-C",
        str(dbt_repo),
    )
    commit_all(dbt_repo, "guide")
    for cwd in (
        dbt_repo,
        dbt_repo / "context",
        dbt_repo / "context/domains/sales",
        dbt_repo / "models",
    ):
        doc = envelope(ctx("status", "-C", str(cwd), "--json"))
        assert doc["root"] == "context"
        assert "domains/sales/guides/rev.md" in doc["branch"]["changed"], cwd
        assert (
            doc["branch"]["affected_evals"] == ["eval:rev"]
            and not doc["branch"]["mixed"]
        ), cwd
    # one PR with a new eval and its guide passes, committed or not, with or without --ref
    assert ctx("check", "-C", str(dbt_repo), "-q").exit_code == 0
    assert ctx("check", "-C", str(dbt_repo), "--ref", "HEAD", "-q").exit_code == 0


def test_status_in_a_data_repo_suggests_embedded(tmp_path):
    (tmp_path / "dbt_project.yml").write_text("name: x\n")
    assert envelope(ctx("status", "-C", str(tmp_path), "--json"))["next"] == [
        "ctx init . --embedded --from-datahub"
    ]


def test_wording_checks_skip_quotes(repo):
    (repo / "shared/guides/g.md").write_text(
        '---\nid: guide:g\ntype: Guide\ntitle: G\ndescription: d\n---\n\nAnswer "What was revenue last week?" '
        "with the weekly table.\n\n> Recently changed.\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    assert envelope(ctx("check", "-C", str(repo), "--json"))["findings"] == []


def test_a_repo_eval_becomes_a_definition_the_curator_accepts(tmp_path):
    from datahub_context.answer.selection import local_definition

    d = local_definition(
        {
            "id": "eval:weekly-revenue",
            "question": "q?",
            "grading": "query",
            "_reference": "select 1",
        },
        "shared/evals/weekly-revenue.yaml",
    )
    assert d["urn"] == "urn:li:eval:local-weekly-revenue" and d["evalType"] == "SQL"
    assert d["referenceOutputs"] == [{"output": "select 1"}]
    assert d["conditions"][0]["llmJudge"]["guidelines"].startswith("[EVAL_CRITERIA:v1]")


def test_an_eval_only_pr_reports_a_baseline():
    from datahub_context.answer.runner import baseline_summary

    evals = [{"id": "eval:a", "question": "A?"}, {"id": "eval:b", "question": "B?"}]
    lines, code = baseline_summary(
        [{"eval": "eval:a", "result": "FAIL"}, {"eval": "eval:b", "result": "ERROR"}],
        evals,
    )
    assert (
        code == 0
        and any("fails on main" in ln for ln in lines)
        and any("gave no result" in ln for ln in lines)
    )
    assert baseline_summary([{"eval": "eval:a", "result": "ERROR"}], evals[:1])[1] == 4


def test_agent_files_and_excluded_paths_need_no_frontmatter(repo):
    (repo / "CLAUDE.md").write_text("@AGENTS.md\n")
    (repo / "notes").mkdir()
    (repo / "notes" / "scratch.md").write_text("# Scratch\n")
    rules = {
        f["rule"] for f in envelope(ctx("check", "-C", str(repo), "--json"))["findings"]
    }
    assert "OKF001" in rules  # notes/scratch.md; CLAUDE.md never is
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    cfg["exclude"] = ["notes/*"]
    (repo / "ctx.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))
    doc = envelope(ctx("check", "-C", str(repo), "--json"))
    assert doc["findings"] == [], doc[
        "findings"
    ]  # nor listed: index.md is still current
    # --fix writes the same listing check expects, so it never adds them back.
    before = (repo / "index.md").read_text()
    ctx("check", "-C", str(repo), "--fix")
    assert (repo / "index.md").read_text() == before
    assert envelope(ctx("check", "-C", str(repo), "--json"))["findings"] == []


def test_a_teams_own_keys_are_theirs(repo):
    """ctx gives a team's own frontmatter keys no meaning: any value is valid, and nothing is checked on them."""
    g = repo / "domains/revenue/guides"
    (g / "pitch.md").write_text(
        "---\nid: guide:pitch\ntype: Guide\ntitle: P\ndescription: d\naudience: public\nsegment: [smb, mid]\n"
        "---\n\nSay x.\n"
    )
    ctx("check", "-C", str(repo), "--fix")
    found = envelope(ctx("check", "-C", str(repo), "--json"))["findings"]
    assert not [f for f in found if f["path"].endswith("pitch.md")]
    assert "--audience" not in ctx("new", "--help").stdout


def test_upgrade_never_starts_publishing_a_repo(repo):
    wf = repo / ".github/workflows/ctx-deploy.yml"
    assert "ctx deploy --repo ." in wf.read_text()  # ctx init writes it
    wf.unlink()
    commit_all(repo, "no deploy")
    ctx("upgrade", "-C", str(repo))
    assert not wf.exists()


def test_deploy_and_answer_check_install_the_plugins_next_to_ctx(repo):
    # A deploy hook (write_back) runs only if its plugin is installed in the deploy job too.
    for name in ("ctx-deploy.yml", "ctx-test.yml"):
        text = (repo / ".github/workflows" / name).read_text()
        assert "CTX_PLUGINS: ${{ vars.CTX_PLUGINS }}" in text, name
        assert 'for p in $CTX_PLUGINS; do with+=(--with "$p"); done' in text, name
        assert text.count('"${with[@]}"') == 2 and "ctx plugins" in text, name


def test_upgrade_brings_an_older_deploy_workflow_up_to_date(repo):
    wf = repo / ".github/workflows/ctx-deploy.yml"
    old = wf.read_text().replace("          CTX_PLUGINS: ${{ vars.CTX_PLUGINS }}\n", "")
    wf.write_text(old)
    commit_all(repo, "a deploy workflow from before plugins")
    ctx("upgrade", "-C", str(repo))
    assert "CTX_PLUGINS: ${{ vars.CTX_PLUGINS }}" in wf.read_text()


def test_a_publishing_repo_gets_the_hourly_drift_check(repo):
    drift = repo / ".github/workflows/ctx-drift.yml"
    text = drift.read_text()  # ctx init writes it next to ctx-deploy.yml
    assert "ctx deploy --repo . --check" in text and "issues: write" in text
    assert 'for p in $CTX_PLUGINS; do with+=(--with "$p"); done' in text
    # A repo that published before the check gets it on upgrade; one that does not publish never does.
    drift.unlink()
    commit_all(repo, "before the drift check")
    ctx("upgrade", "-C", str(repo))
    assert drift.read_text() == text
    # Turned off in ctx.yaml: upgrade leaves it out, and status does not ask for it.
    drift.unlink()
    cfg = repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text().replace(
            "      okf: true\n", "      okf: true\n      drift_check: false\n"
        )
    )
    assert "drift_check: false" in cfg.read_text()
    commit_all(repo, "no drift check")
    ctx("upgrade", "-C", str(repo))
    assert not drift.exists()
    # Without a deploy workflow there is nothing to check.
    cfg.write_text(cfg.read_text().replace("{drift_check: false}", "{}"))
    (repo / ".github/workflows/ctx-deploy.yml").unlink()
    commit_all(repo, "no deploy")
    ctx("upgrade", "-C", str(repo))
    assert not drift.exists()


def test_the_drift_check_does_nothing_until_datahub_is_configured(repo):
    text = (repo / ".github/workflows/ctx-drift.yml").read_text()
    assert 'if [ -z "$DATAHUB_GMS_URL" ]' in text
    assert "--workflow ctx-deploy.yml" in text  # and waits out a running deploy
    assert text.count("steps.gate.outputs.ready == 'true'") == 7
    assert "head -c 60000" in text


def test_the_drift_workflow_says_when_the_repo_s_tooling_is_out_of_date(repo):
    text = (repo / ".github/workflows/ctx-drift.yml").read_text()
    step = text[
        text.index("name: Is the repo's ctx tooling current?") : text.index(
            "name: Fail on a check"
        )
    ]
    assert 'title="ctx tooling is out of date"' in step
    assert "ctx status --repo . --json" in step and ".tooling.stale[]" in step
    # Opened while ctx upgrade would change something, closed once current, left alone on anything else.
    assert (
        '[ "$current" = "false" ]' in step
        and '[ "$current" = "true" ]' in step
        and "gh issue close" in step
    )
    assert "ctx upgrade" in step and "uv tool upgrade datahub-context" in step
    assert "continue-on-error: true" in step  # never fails the drift check
    # A failed issue lookup stops the step instead of opening a second issue.
    assert '.[0].number // empty")\n' in step
    # The body names no run, and is edited only when it changed: no hourly edit.
    assert "GITHUB_RUN_ID" not in step and "gh issue view" in step
    # After the drift check and its issue, so it can't stop them.
    assert text.index("name: Track it in one issue") < text.index(
        "name: Is the repo's ctx tooling current?"
    )


def test_the_deploy_workflow_keeps_edits_only_on_request(repo):
    text = (repo / ".github/workflows/ctx-deploy.yml").read_text()
    assert "KEEP: ${{ inputs.keep }}" in text and "--keep-edits" in text
    assert "--overwrite" not in text


def test_upgrade_adds_the_import_skill_when_missing(repo):
    skill = repo / ".claude/skills/ctx-import/SKILL.md"
    assert skill.exists()  # ctx init writes it
    skill.unlink()
    commit_all(repo, "no skill")
    doc = envelope(ctx("upgrade", "-C", str(repo), "--json"))
    assert ".claude/skills/ctx-import/SKILL.md" in doc["changed"] and skill.exists()


def test_a_write_back_repo_is_told_that_git_approves_changes():
    from types import SimpleNamespace

    from datahub_context.cli import _write_back_note

    replaced = SimpleNamespace(overwritten=["docs/a.md"])
    assert _write_back_note(replaced, {"write_back": True})
    assert _write_back_note(replaced, {}) == []
    assert _write_back_note(SimpleNamespace(overwritten=[]), {"write_back": True}) == []
    # It names the open pull request the replaced edits are not in, or says none is open.
    pr = SimpleNamespace(number=7, url="https://github.com/o/r/pull/7")
    assert (
        "not in write-back pull request #7"
        in _write_back_note(replaced, {"write_back": True}, [pr])[0]
    )
    other = SimpleNamespace(number=9, url="https://github.com/o/r/pull/9")
    assert (
        "not in any open write-back pull request"
        in _write_back_note(replaced, {"write_back": True}, [pr, other])[0]
    )
    assert (
        "no write-back pull request is open"
        in _write_back_note(replaced, {"write_back": True})[0]
    )
    # Unchecked, it says a proposed edit may have been replaced too.
    (note,) = _write_back_note(
        replaced, {"write_back": True}, (), "GitHub answered 403"
    )
    assert note.startswith("! could not check") and "GitHub answered 403" in note
    # In proposals mode no write-back pull request ever carries an edit, so none is named.
    (note,) = _write_back_note(replaced, {"write_back": {"mode": "proposals"}}, [pr])
    assert "proposals mode" in note and "#7" not in note


def test_the_open_write_back_pull_requests_are_asked_only_when_write_back_opens_them(
    monkeypatch,
):
    from datahub_context import write_back as wb
    from datahub_context.cli import _write_back_proposals

    asked = []
    monkeypatch.setattr(
        wb, "open_proposals", lambda repo, app: asked.append((repo, app)) or ()
    )
    assert _write_back_proposals({}, "o/r", False) == ((), None)
    assert _write_back_proposals(
        {"write_back": {"mode": "direct_commit"}}, "o/r", False
    ) == ((), None)
    # A proposals-mode pull request carries a proposal, never an edit: no edit is kept for it.
    assert _write_back_proposals(
        {"write_back": {"mode": "proposals"}}, "o/r", False
    ) == ((), None)
    assert _write_back_proposals({"write_back": True}, "o/r", True) == ((), None)
    assert asked == []
    assert _write_back_proposals({"write_back": True}, "o/r", False) == ((), None)
    assert _write_back_proposals(
        {"write_back": {"app": "example-app"}}, "o/r", False
    ) == ((), None)
    assert asked == [("o/r", "datahub-cloud-app"), ("o/r", "example-app")]

    def refuse(repo, app):
        raise wb.CannotCheck("GitHub answered 403")

    monkeypatch.setattr(wb, "open_proposals", refuse)
    assert _write_back_proposals({"write_back": True}, "o/r", False) == (
        (),
        "GitHub answered 403",
    )


def test_each_proposed_page_names_its_pull_requests_when_several_are_open():
    from types import SimpleNamespace

    from datahub_context.cli import _proposed_label, _proposed_lines
    from datahub_context.write_back import OpenProposal

    # Deploy lists a page as proposed by its repo path, the path the pull requests change.
    drift = SimpleNamespace(proposed=["docs/a.md", "docs/b.md"], details={})
    one = OpenProposal(3, "https://github.com/o/r/pull/3", frozenset({"docs/a.md"}))
    two = OpenProposal(
        5, "https://github.com/o/r/pull/5", frozenset({"docs/a.md", "docs/b.md"})
    )
    assert _proposed_label(()) == ""
    assert "#3 proposes the change" in _proposed_label((one,))
    assert _proposed_lines(drift, (one,)) == ["docs/a.md", "docs/b.md"]
    assert "open write-back pull requests propose" in _proposed_label((one, two))
    assert _proposed_lines(drift, (one, two)) == [
        "docs/a.md: #3 https://github.com/o/r/pull/3, #5 https://github.com/o/r/pull/5",
        "docs/b.md: #5 https://github.com/o/r/pull/5",
    ]


def test_the_workflows_ask_github_and_keep_the_token_from_ctx(repo):
    for name in ("ctx-deploy.yml", "ctx-drift.yml"):
        text = (repo / ".github/workflows" / name).read_text()
        assert "pull-requests: read" in text
        asked = text.index("gh api --paginate")
        assert "CTX_WRITE_BACK_DIR" in text and "sort=created&direction=asc" in text
        assert '"datahub-sync-back"' in text and '"datahub/proposal/"' in text
        # The token is dropped before ctx runs.
        assert text.index("unset REPO_TOKEN", asked) < text.index(
            "ctx deploy --repo", asked
        )
        assert "GITHUB_TOKEN" not in text
