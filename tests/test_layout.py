# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Profile 0.8: a page's frontmatter says what it is and which domain it belongs to; folders are a convention."""

import datetime as dt
from pathlib import Path

import yaml

from datahub_context import migrate, new, ossie
from datahub_context.lint import lint, mixed_change
from datahub_context.pages import Layout, Repo, parse

TODAY = dt.date(2026, 10, 10)
CONFIG = {
    "domains": {
        "sales": {"name": "Sales", "path": "domains/sales"},
        "finance": {"name": "Finance"},
        "finance.revenue": {"name": "Revenue"},
    }
}


def md(**fm) -> str:
    fm = {"id": "guide:g", "type": "Guide", "title": "G", "description": "d", **fm}
    return (
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\nUse the orders table.\n"
    )


def rules(files: dict[str, str], config: dict | None = None) -> list[tuple[str, str]]:
    layout = Layout.from_config(config or CONFIG)
    pages = [p for path, text in files.items() if (p := parse(path, text, layout))]
    return [(f.rule, f.path) for f in lint(pages, today=TODAY, config=config or CONFIG)]


def test_kind_comes_from_type_not_folder():
    p = parse("notes/orders.md", md())
    assert p is not None and p.kind == "guide"
    assert parse("domains/sales/guides/readme.md", md(type="Reference")) is None
    evl = yaml.safe_dump({"id": "eval:e", "question": "q?"})
    assert parse("anywhere/e.yaml", evl).kind == "eval"
    assert parse("anywhere/model.yaml", yaml.safe_dump({"name": "m"})) is None


def test_id_prefix_must_agree_with_type():
    assert ("KND001", "shared/guides/g.md") in rules(
        {"shared/guides/g.md": md(id="runbook:g")}
    )


def test_domain_comes_from_frontmatter_then_folder():
    layout = Layout.from_config(CONFIG)
    assert parse("domains/sales/guides/g.md", md(), layout).domain == "sales"
    moved = parse("notes/g.md", md(domain="domain:finance"), layout)
    assert moved.domain == "finance" and moved.folder_domain is None
    other = parse("domains/sales/guides/g.md", md(domain="domain:finance"), layout)
    assert other.domain == "finance" and other.folder_domain == "sales"
    assert ("DOM002", "domains/sales/guides/g.md") in rules(
        {"domains/sales/guides/g.md": md(domain="domain:finance")}
    )
    assert ("DOM001", "shared/guides/g.md") in rules(
        {"shared/guides/g.md": md(domain="domain:ops")}
    )


def test_nested_domains_live_under_their_parent():
    layout = Layout.from_config(CONFIG)
    assert layout.path_of("finance.revenue") == "domains/finance/revenue"
    p = parse("domains/finance/revenue/guides/g.md", md(), layout)
    assert p.domain == "finance.revenue"
    # A nested domain's metric: everything before the last dot is the domain.
    found = rules(
        {
            "domains/finance/revenue/guides/g.md": md(
                defines=["metric:finance.revenue.net"]
            )
        }
    )
    assert not [r for r, _ in found if r.startswith("DEF")]


def test_nested_domain_needs_a_declared_parent_and_a_free_name():
    found = rules({}, {"domains": {"ops.daily": {}, "sales": {}, "sales.guides": {}}})
    assert found == [("DOM003", "ctx.yaml"), ("DOM003", "ctx.yaml")]


def test_layout_standard_warns_outside_the_standard_folders():
    files = {"notes/g.md": md(), "shared/guides/ok.md": md(id="guide:ok")}
    assert rules(files) == [("LAY001", "notes/g.md")]
    assert rules(files, {**CONFIG, "layout": "custom"}) == []


def test_ctx_new_writes_into_the_domain_folder():
    path, _ = new.build(
        "guide", "net", "finance.revenue", [], domain_path="domains/finance/revenue"
    )
    assert path == "domains/finance/revenue/guides/net.md"
    path, _ = new.build("guide", "net", "finance.revenue", [])
    assert path == "domains/finance/revenue/guides/net.md"


def test_semantic_models_follow_the_domain_folder():
    layout = Layout.from_config(
        {"domains": {"finance": {"path": "teams/finance"}, "sales": {}}}
    )
    files = {
        "teams/finance/semantic/m.yaml": "semantic_model: []\n",
        "domains/sales/semantic/m.yaml": "semantic_model: []\n",
        "semantic/m.yaml": "semantic_model: []\n",
        "notes/semantic.yaml": "semantic_model: []\n",
    }
    found = {m.path: m.domain for m in ossie.models(list(files), files.get, layout)}
    assert found == {
        "teams/finance/semantic/m.yaml": "finance",
        "domains/sales/semantic/m.yaml": "sales",
        "semantic/m.yaml": None,
    }


def _repo(tmp: Path, files: dict[str, str]) -> Repo:
    for rel, text in files.items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / rel).write_text(text, encoding="utf-8")
    return Repo(tmp)


def test_mixed_change_reads_the_files_not_their_folders(tmp_path):
    repo = _repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(CONFIG),
            "notes/g.md": md(),
            "checks/e.yaml": yaml.safe_dump({"id": "eval:e", "question": "q?"}),
            "checks/e.sql": "select 1\n",
            "README.md": "# r\n",
        },
    )
    changed = ["notes/g.md", "checks/e.yaml", "checks/e.sql", "README.md"]
    found = mixed_change(changed, repo.change_kind())  # no scope: every eval counts
    assert [f.rule for f in found] == ["CHG001"]
    assert mixed_change(["checks/e.yaml", "checks/e.sql"], repo.change_kind()) == []


def test_upgrade_writes_layout_paths_and_domains(tmp_path):
    cfg = (
        "profile:\n  name: context-as-code\n  version: '0.7'\n"
        "domains:\n  sales:\n    name: Sales\n"
    )
    _repo(
        tmp_path,
        {
            "ctx.yaml": cfg,
            "domains/sales/guides/g.md": md(),
            "domains/sales/guides/odd.md": md(id="ref:odd", type="Reference"),
        },
    )
    migrate.okf(tmp_path)
    after = yaml.safe_load((tmp_path / "ctx.yaml").read_text())
    assert after["layout"] == "standard"
    assert after["domains"]["sales"]["path"] == "domains/sales"
    assert after["profile"]["version"] == "0.8"
    guide = yaml.safe_load(
        (tmp_path / "domains/sales/guides/g.md").read_text().split("---\n")[1]
    )
    assert guide["domain"] == "domain:sales"
    todo = migrate.kind_changes(tmp_path)
    assert [t["path"] for t in todo] == ["domains/sales/guides/odd.md"]
    assert migrate.okf(tmp_path) == []  # idempotent


def test_the_answer_check_finds_pages_and_evals_by_frontmatter(tmp_path, monkeypatch):
    import subprocess

    from datahub_context.answer import selection as gate

    g = gate.Git(tmp_path)

    def sh(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    eval_doc = {"id": "eval:close", "question": "q?", "covers": ["table:db.s.ledger"]}
    _repo(
        tmp_path,
        {
            "checks/close.yaml": yaml.safe_dump(eval_doc),
            "notes/model.yaml": yaml.safe_dump({"name": "not an eval"}),
        },
    )
    sh("init", "-q", "-b", "main")
    sh("add", "-A")
    sh("commit", "-qm", "base")
    _repo(tmp_path, {"playbooks/close.md": md(covers=["table:db.s.ledger"])})
    sh("add", "-A")
    sh("commit", "-qm", "head")
    monkeypatch.chdir(tmp_path)
    touched = gate.touched_pages(g, "HEAD~1", "HEAD")
    assert touched == {
        "playbooks/close.md": {
            "id": "guide:g",
            "kind": "guide",
            "tables": ["guide:g", "table:db.s.ledger"],
        }
    }
    evals, new = gate.affected_evals(g, "HEAD~1", "HEAD", {"table:db.s.ledger"})
    assert [e["id"] for e in evals] == ["eval:close"] and new == []


def test_a_page_reads_the_same_when_only_its_form_changes():
    from datahub_context.answer import visible

    page = md(covers=["table:db.s.ledger"])
    _, fm, body = page.split("---\n", 2)
    data = yaml.safe_load(fm)
    data["name"] = data.pop("title")
    reformatted = (
        "---\n"
        + yaml.safe_dump(data, sort_keys=True)
        + "---\n\n"
        + body.replace(" ", "\n")
    )
    assert visible.reads_the_same(page, reformatted)
    assert not visible.reads_the_same(page, page.replace("orders", "refunds"))
    assert not visible.reads_the_same(page, md(covers=["table:db.s.other"]))
    assert not visible.reads_the_same(None, page)  # new in the change
    # A stamp-only change counts: a verified stamp is a trust signal retrieval ranks by.
    stamped = page.replace(
        "---\n", "---\nverified: {by: 'human:ana', at: 2026-11-14T00:00:00Z}\n", 1
    )
    assert not visible.reads_the_same(page, stamped)
    assert visible.same_yaml("id: eval:e\nq: a\n", "q: 'a'\nid: eval:e\n")


def test_the_answer_check_does_not_stage_a_page_that_reads_the_same(
    tmp_path, monkeypatch
):
    import json
    import subprocess

    from datahub_context.answer import selection as gate

    g = gate.Git(tmp_path)

    def sh(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    on_ledger = {"id": "eval:close", "question": "q?", "covers": ["table:db.s.ledger"]}
    elsewhere = {"id": "eval:other", "question": "q?", "covers": ["table:db.s.x"]}
    page = md(covers=["table:db.s.ledger"])
    _repo(
        tmp_path,
        {
            "checks/close.yaml": yaml.safe_dump(on_ledger),
            "checks/other.yaml": yaml.safe_dump(elsewhere),
            "guides/close.md": page,
            "guides/fees.md": page.replace("guide:g", "guide:f"),
        },
    )
    sh("init", "-q", "-b", "main")
    sh("add", "-A")
    sh("commit", "-qm", "base")
    _repo(
        tmp_path,
        {
            "guides/close.md": page.replace("title:", "name:") + "\n",
            "guides/fees.md": page.replace("guide:g", "guide:f") + "Exclude refunds.\n",
            "checks/other.yaml": yaml.safe_dump(elsewhere, default_flow_style=True),
        },
    )
    sh("add", "-A")
    sh("commit", "-qm", "head")
    monkeypatch.chdir(tmp_path)
    touched = gate.touched_pages(g, "HEAD~1", "HEAD")
    assert gate.unseen_changes(g, "HEAD~1", "HEAD", touched) == ["guides/close.md"]
    assert gate.changed_evals(g, "HEAD~1", "HEAD") == []  # reformatted only
    select = tmp_path / "select.json"
    select.write_text(json.dumps({"evals": ["eval:other"]}))
    evals, _ = gate.affected_evals(
        g, "HEAD~1", "HEAD", {"table:db.s.ledger"}, also=gate.selected(str(select))
    )
    assert sorted(e["id"] for e in evals) == ["eval:close", "eval:other"]
    assert gate.selected(str(tmp_path / "missing.json")) == set()


def test_a_policy_is_a_page_with_what_it_applies_to():
    path, text = new.build(
        "policy", "pii-retention", "finance", ["table:db.s.ledger", "urn:li:domain:x"]
    )
    assert path == "domains/finance/policies/pii-retention.md"
    p = parse(path, text, Layout.from_config(CONFIG))
    assert p.kind == "policy" and p.domain == "finance"
    found = rules({path: text})
    assert [r for r, _ in found] == ["NEW001"]  # only the unwritten body
    bad = md(id="policy:p", type="Policy", owners=["a@x"])
    assert ("SCH001", "shared/policies/p.md") in rules({"shared/policies/p.md": bad})


def test_a_policy_change_runs_the_evals_on_what_it_applies_to():
    from datahub_context.status import affected_evals

    layout = Layout.from_config(CONFIG)
    policy = parse(
        "shared/policies/p.md",
        md(
            id="policy:p",
            type="Policy",
            owners=["a@x"],
            applies_to=["table:db.s.ledger"],
        ),
        layout,
    )
    on_table = parse(
        "shared/evals/e.yaml",
        yaml.safe_dump(
            {"id": "eval:e", "question": "q?", "covers": ["table:db.s.ledger"]}
        ),
        layout,
    )
    on_policy = parse(
        "shared/evals/f.yaml",
        yaml.safe_dump({"id": "eval:f", "question": "q?", "covers": ["policy:p"]}),
        layout,
    )
    assert affected_evals([policy, on_table, on_policy], [policy.path]) == [
        "eval:e",
        "eval:f",
    ]


def test_domains_link_to_datahub_by_name_never_created():
    from datahub_context import reconcile as rc

    tree = {
        None: [("urn:li:domain:f1", "Finance"), ("urn:li:domain:o1", "Ops")],
        "urn:li:domain:f1": [("urn:li:domain:r1", "Revenue")],
        "urn:li:domain:o1": [],
    }
    specs = {
        "finance": {"name": "Finance"},
        "finance.revenue": {"name": "Revenue"},
        "ops": {"name": "Ops"},
        "ops.daily": {"name": "Daily"},
        "sales": {"name": "Sales"},
    }
    old = {"sales": {"urn": "urn:li:domain:s9", "match": "manual"}}
    m = rc.match_domains(specs, old, lambda parent: tree[parent])
    assert m.linked == {
        "finance": {"urn": "urn:li:domain:f1", "match": "name"},
        "ops": {"urn": "urn:li:domain:o1", "match": "name"},
        "sales": {"urn": "urn:li:domain:s9", "match": "manual"},
        "finance.revenue": {"urn": "urn:li:domain:r1", "match": "name"},
    }
    assert [k for k, _ in m.unmatched] == ["ops.daily"]
    assert "ctx never creates DataHub domains" in rc.domains_report(m)


def test_a_domain_matches_a_datahub_name_that_differs_only_in_punctuation():
    from datahub_context import reconcile as rc

    tree = {
        None: [("urn:li:domain:e1", "E-Commerce"), ("urn:li:domain:m1", "Marketing")]
    }
    specs = {"ecommerce": {"name": "Ecommerce"}, "e_commerce": {}, "marketing": {}}
    m = rc.match_domains(specs, {}, lambda parent: tree[parent])
    assert m.linked == {
        "ecommerce": {"urn": "urn:li:domain:e1", "match": "name"},
        "e_commerce": {"urn": "urn:li:domain:e1", "match": "name"},
        "marketing": {"urn": "urn:li:domain:m1", "match": "name"},
    }
    # A match by more than case is linked with a note to check it, by declared name or by slug alike.
    assert [k for k, _ in m.notes] == ["e_commerce", "ecommerce"]
    assert "E-Commerce" in dict(m.notes)["ecommerce"]


def test_closest_domains_skip_names_with_nothing_to_compare():
    from datahub_context import reconcile as rc

    top = [("urn:li:domain:a", "販売"), ("urn:li:domain:b", "Finance")]
    m = rc.match_domains(
        {"legal": {"name": "法務"}, "finanse": {}}, {}, lambda parent: top
    )
    why = dict(m.unmatched)
    assert why["legal"] == "no DataHub domain named 法務 at the top level"
    assert why["finanse"].endswith("closest: Finance (urn:li:domain:b)")


def test_status_says_an_unlinked_domain_needs_reconcile_not_an_admin(tmp_path):
    """Status never looks in DataHub, so it cannot say a Domain is missing there: reconcile looks and links it."""
    from datahub_context.status import collect

    cfg = {"domains": {"finance": {"name": "Finance"}, "ops": {"name": "Ops"}}}
    _repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(cfg),
            ".ctx/datahub.yaml": yaml.safe_dump(
                {"domains": {"finance": {"urn": "urn:li:domain:f1", "match": "name"}}}
            ),
        },
    )
    details = [t["detail"] for t in collect(tmp_path)["todo"]]
    assert (
        "domain ops isn't linked yet: run `ctx reconcile --write` (it links the DataHub Domain of the same "
        "name, or tells you none exists)" in details
    )
    assert not [d for d in details if d.startswith("domain finance") or "admin" in d]


def test_deploy_sets_the_linked_datahub_domain(tmp_path):
    from datahub_context.deploy import plan

    cfg = {"domains": {"finance": {"name": "Finance"}, "ops": {"name": "Ops"}}}
    repo = _repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(cfg),
            ".ctx/datahub.yaml": yaml.safe_dump(
                {"domains": {"finance": {"urn": "urn:li:domain:f1", "match": "name"}}}
            ),
            "domains/finance/guides/g.md": md(),
            "domains/ops/guides/h.md": md(id="guide:h"),
            "shared/guides/s.md": md(id="guide:s"),
        },
    )
    g = plan(repo, "example-org/analytics", cfg, {})
    assert g["docs"]["domains/finance/guides/g.md"]["domain"] == "urn:li:domain:f1"
    assert g["docs"]["shared/guides/s.md"]["domain"] is None
    assert g["docs"]["domains/ops/guides/h.md"]["domain"] is None
    assert any(u.startswith("domain:ops ") for u in g["unresolved"])


def test_agent_files_reach_claude_code_from_the_installed_package(tmp_path):
    from click.testing import CliRunner

    from datahub_context import scaffold
    from datahub_context.cli import main

    files = scaffold.build(scaffold.InitOptions(project="Demo", domains=[]))
    assert files["CLAUDE.md"] == "@AGENTS.md\n"
    assert {p for p in files if p.startswith(".claude/skills/")} == {
        f".claude/skills/{s}/SKILL.md"
        for s in ("ctx-author", "ctx-connect", "ctx-import")
    }
    embedded = scaffold.build(
        scaffold.InitOptions(project="Demo", domains=[], embedded=True)
    )
    assert embedded["CLAUDE.md"] == "@context/AGENTS.md\n"
    # Upgrade writes CLAUDE.md only when absent: once it exists it is the team's.
    (tmp_path / "ctx.yaml").write_text("profile: {name: context-as-code}\n")
    (tmp_path / "CLAUDE.md").write_text("# ours\n")
    migrate.upgrade(tmp_path)
    assert (tmp_path / "CLAUDE.md").read_text() == "# ours\n"
    assert (tmp_path / ".claude/skills/ctx-connect/SKILL.md").exists()

    run = CliRunner().invoke(main, ["explain", "domains", "--json"])
    assert run.exit_code == 0 and "never creates DataHub Domains" in run.output


def test_status_outside_a_repo_says_how_to_start(tmp_path, monkeypatch):
    import json

    from click.testing import CliRunner

    from datahub_context.cli import main

    monkeypatch.delenv("DATAHUB_GMS_URL", raising=False)
    monkeypatch.delenv("DATAHUB_GMS_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    run = CliRunner().invoke(main, ["status", "-C", str(tmp_path / "x"), "--json"])
    (tmp_path / "x").mkdir(exist_ok=True)
    run = CliRunner().invoke(main, ["status", "-C", str(tmp_path / "x"), "--json"])
    assert run.exit_code == 3
    doc = json.loads(run.output)
    assert doc["next"] == ["ctx init <dir> --from-datahub"]
    assert "DATAHUB_GMS_TOKEN" in doc["todo"][0]["detail"]


def test_a_moved_page_keeps_its_datahub_document(tmp_path):
    import subprocess

    from click.testing import CliRunner

    from datahub_context import reconcile as rc
    from datahub_context.cli import main
    from datahub_context.identity import file_urn

    def sh(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    _repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump({"domains": {"sales": {"name": "Sales"}}}),
            "domains/sales/guides/g.md": md(),
            "domains/sales/guides/h.md": md(id="guide:h"),
            "domains/sales/evals/e.yaml": yaml.safe_dump(
                {"id": "eval:e", "question": "q?"}
            ),
            ".ctx/datahub.yaml": yaml.safe_dump(
                {
                    "version": 1,
                    "publish": {"repo": "example-org/analytics"},
                    "pages": {
                        "domains/sales/guides/h.md": {
                            "urn": "urn:li:document:adopted-h",
                            "identity": "adopted",
                        }
                    },
                }
            ),
        },
    )
    sh("init", "-q", "-b", "main")
    sh("add", "-A")
    sh("commit", "-qm", "base")
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, capture_output=True, text=True
    ).stdout.strip()
    (tmp_path / "playbooks").mkdir()
    for name in ("g.md", "h.md"):
        (tmp_path / "domains/sales/guides" / name).rename(tmp_path / "playbooks" / name)
    (tmp_path / "domains/sales/evals/e.yaml").rename(
        tmp_path / "playbooks/e.yaml"
    )  # not a document
    found = rc.moves(Repo(tmp_path), base, "example-org/analytics")
    assert {(m.old, m.new, m.urn) for m in found} == {
        (
            "domains/sales/guides/g.md",
            "playbooks/g.md",
            file_urn("example-org/analytics", "domains/sales/guides/g.md"),
        ),
        ("domains/sales/guides/h.md", "playbooks/h.md", "urn:li:document:adopted-h"),
    }
    run = CliRunner().invoke(
        main, ["check", "-C", str(tmp_path), "--base", base, "--json"]
    )
    assert "IDN001" in run.output
    CliRunner().invoke(main, ["check", "-C", str(tmp_path), "--base", base, "--fix"])
    pages = yaml.safe_load((tmp_path / ".ctx/datahub.yaml").read_text())["pages"]
    assert pages == {
        "playbooks/g.md": {
            "urn": file_urn("example-org/analytics", "domains/sales/guides/g.md"),
            "identity": "backlink",
        },
        "playbooks/h.md": {"urn": "urn:li:document:adopted-h", "identity": "adopted"},
    }
    assert rc.moves(Repo(tmp_path), base, "example-org/analytics") == []


def test_decision_runbook_and_routing_changes_run_the_evals_that_cover_them(
    tmp_path, monkeypatch
):
    import subprocess

    from datahub_context.answer import runner
    from datahub_context.answer import selection as gate
    from datahub_context.status import affected_evals, untested_pages

    g = gate.Git(tmp_path)

    def sh(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )

    decision = md(id="decision:d", type="Decision", covers=["table:db.s.ledger"])
    runbook = md(id="runbook:r", type="Runbook")
    routing = md(id="routing:x", type="Routing")
    evals = {
        "eval:on-decision": ["decision:d"],
        "eval:on-ledger": ["table:db.s.ledger"],
        "eval:on-runbook": ["runbook:r"],
        "eval:on-routing": ["routing:x"],
        "eval:elsewhere": ["table:db.s.other"],
    }
    files = {
        f"shared/evals/{eid.split(':')[1]}.yaml": yaml.safe_dump(
            {"id": eid, "question": "q?", "covers": covers}
        )
        for eid, covers in evals.items()
    }
    _repo(
        tmp_path,
        {
            **files,
            "shared/decisions/d.md": decision,
            "runbooks/r.md": runbook,
            "shared/routing/x.md": routing,
        },
    )
    sh("init", "-q", "-b", "main")
    sh("add", "-A")
    sh("commit", "-qm", "base")
    changed = {
        "shared/decisions/d.md": decision + "Decided otherwise.\n",
        "runbooks/r.md": runbook + "Restart it twice.\n",
        "shared/routing/x.md": routing + "Look here first.\n",
    }
    _repo(tmp_path, changed)
    sh("add", "-A")
    sh("commit", "-qm", "head")
    monkeypatch.chdir(tmp_path)

    touched = gate.touched_pages(g, "HEAD~1", "HEAD")
    assert touched == {
        "shared/decisions/d.md": {
            "id": "decision:d",
            "kind": "decision",
            "tables": ["decision:d", "table:db.s.ledger"],
        },
        "runbooks/r.md": {
            "id": "runbook:r",
            "kind": "runbook",
            "tables": ["runbook:r"],
        },
        "shared/routing/x.md": {
            "id": "routing:x",
            "kind": "routing",
            "tables": ["routing:x"],
        },
    }
    tables = {t for info in touched.values() for t in info["tables"]}
    selected, _ = gate.affected_evals(g, "HEAD~1", "HEAD", tables)
    want = ["eval:on-decision", "eval:on-ledger", "eval:on-routing", "eval:on-runbook"]
    assert sorted(e["id"] for e in selected) == want

    # Each side is staged with the page as that side has it, as for a guide.
    urns = {p: f"urn:li:document:{i}" for i, p in enumerate(touched)}
    main = {p.path: p.body for p in runner.arm_pages(g, "HEAD~1", touched, urns)}
    pr = {p.path: p.body for p in runner.arm_pages(g, "HEAD", touched, urns)}
    assert main["runbooks/r.md"] == runbook
    assert pr["runbooks/r.md"] == changed["runbooks/r.md"]

    # ctx status and ctx test --dry-run use the same rule.
    pages = Repo(tmp_path).pages()
    assert sorted(affected_evals(pages, list(changed))) == want
    assert untested_pages(pages, list(changed)) == []
    assert untested_pages(
        [p for p in pages if p.id != "eval:on-routing"], list(changed)
    ) == ["shared/routing/x.md"]


def test_an_untested_page_s_todo_names_what_an_eval_can_cover():
    import json
    from importlib import resources

    from datahub_context.answer import selection as gate
    from datahub_context.status import eval_for, untested_pages

    schema = json.loads(
        resources.files("datahub_context")
        .joinpath("templates/schemas/eval.schema.json")
        .read_text()
    )
    assert schema["properties"]["covers"]["items"]["pattern"] == gate.COVERABLE.pattern

    layout = Layout.from_config(CONFIG)
    routing = parse(
        "shared/routing/x.md",
        md(id="routing:x", type="Routing", covers=["table:db.s.ledger"]),
        layout,
    )
    on_table = parse(
        "shared/policies/p.md",
        md(
            id="policy:p",
            type="Policy",
            owners=["a@x"],
            applies_to=["table:db.s.ledger", "domain:finance", "urn:li:dataset:x"],
        ),
        layout,
    )
    domain_only = parse(
        "shared/policies/q.md",
        md(id="policy:q", type="Policy", owners=["a@x"], applies_to=["domain:finance"]),
        layout,
    )
    # A routing page matches by its own id only, whatever else its frontmatter says.
    assert gate.matched_ids("routing", routing.fm) == ["routing:x"]
    assert "--covers routing:x " in eval_for(routing)
    assert "table:" not in eval_for(routing)
    cmd = eval_for(on_table)
    assert "--covers policy:p --covers table:db.s.ledger " in cmd
    assert "domain:" not in cmd and "urn:" not in cmd
    assert "--covers policy:q " in eval_for(domain_only)
    # Ids are shell-quoted: a `$` in a warehouse identifier must survive a paste.
    dollar = parse(
        "shared/policies/d.md",
        md(
            id="policy:d",
            type="Policy",
            owners=["a@x"],
            applies_to=["table:db.s.my$tbl"],
        ),
        layout,
    )
    assert "--covers 'table:db.s.my$tbl' " in eval_for(dollar)
    changed = [routing.path, on_table.path, domain_only.path]
    assert untested_pages([routing, on_table, domain_only], changed) == sorted(changed)
    # An eval naming the policy covers it, and ctx check accepts that eval.
    evl = parse(
        "shared/evals/q.yaml",
        yaml.safe_dump(
            {
                "id": "eval:q",
                "question": "q?",
                "covers": ["policy:q"],
                "tier": "candidate",
                "owners": ["a@x"],
                "grading": "answer",
                "reference_answer": "No.",
                "snapshot_date": "2026-11-01",
            }
        ),
        layout,
    )
    assert untested_pages([domain_only, evl], [domain_only.path]) == []
    found = rules({domain_only.path: domain_only.text, evl.path: evl.text})
    assert not [r for r, p in found if p == evl.path and r.startswith("SCH")]
    # A page with no id an eval may name is not listed: no eval could cover it.
    nameless = parse(
        "shared/routing/y.md",
        md(id="routing:y", type="Routing"),
        layout,
    )
    nameless.fm["id"] = "y"
    assert untested_pages([nameless], [nameless.path]) == []


def test_a_retyped_page_says_which_field_its_type_needs():
    found = lint(
        [parse("shared/guides/orders.md", md(id="table:orders", type="Table"))],
        today=TODAY,
        config=CONFIG,
    )
    messages = [f.message for f in found if f.rule == "SCH001"]
    assert any(
        m.startswith(
            "a Table page needs `grain:`; add it to the frontmatter (what one row is"
        )
        for m in messages
    ), messages
    assert any(m.startswith("a Table page needs `domain:`") for m in messages)


def _git_repo(tmp_path: Path, files: dict[str, str], branch: str = "main"):
    import subprocess

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    _repo(tmp_path, files)
    git("init", "-q", "-b", branch)
    git("add", "-A")
    git("commit", "-qm", "import")
    return git


MAP = yaml.safe_dump({"version": 1, "publish": {"repo": "example-org/analytics"}})
TABLE = {
    "id": "table:orders",
    "type": "Table",
    "domain": "sales",
    "grain": "one row per order",
}


def _check(root: Path, *args: str):
    import json

    from click.testing import CliRunner

    from datahub_context.cli import main

    run = CliRunner().invoke(main, ["check", "-C", str(root), *args, "--json"])
    assert run.output.startswith("{"), (run.output, run.exception)
    return run.exit_code, json.loads(run.output)


def test_plain_fix_never_moves_a_page(tmp_path):
    _git_repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(CONFIG),
            ".ctx/datahub.yaml": MAP,
            "shared/guides/orders.md": md(**TABLE),
            "domains/sales/guides/billing/a.md": md(
                id="table:a", type="Table", domain="sales", grain="g"
            ),
            "domains/sales/runbooks/r.md": md(id="runbook:r", type="Runbook"),
        },
    )
    _, doc = _check(tmp_path, "--fix")
    assert doc["moved"] == [] and (tmp_path / "shared/guides/orders.md").exists()
    assert (tmp_path / "domains/sales/guides/billing/a.md").exists()
    lay = {f["path"]: f["message"] for f in doc["findings"] if f["rule"] == "LAY001"}
    assert lay["shared/guides/orders.md"].endswith(
        "`ctx check --fix --move shared/guides/orders.md` moves it to domains/sales/tables/orders.md, or set "
        "layout: custom in ctx.yaml"
    )
    # Offered only where a move would work: not out of a subfolder (it would flatten it).
    assert "--move" not in lay["domains/sales/guides/billing/a.md"]
    # A page whose domain came from its folder now says it (--fix wrote it), so it keeps it in runbooks/.
    assert (
        "domain: domain:sales" in (tmp_path / "domains/sales/runbooks/r.md").read_text()
    )
    assert "--move domains/sales/runbooks/r.md" in lay["domains/sales/runbooks/r.md"]


def test_move_moves_only_the_named_page_and_keeps_its_document(tmp_path, monkeypatch):
    from datahub_context.identity import file_urn

    git = _git_repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(CONFIG),
            ".ctx/datahub.yaml": MAP,
            "shared/guides/orders.md": md(**TABLE),
            "shared/guides/other.md": md(
                id="table:other", type="Table", domain="sales", grain="g"
            ),
            "domains/sales/tables/done.md": md(
                id="table:done", type="Table", domain="sales", grain="g"
            ),
        },
    )
    # Named as the user would from the page's folder; a page already in place is reported, not a failure.
    monkeypatch.chdir(tmp_path / "shared/guides")
    code, doc = _check(
        tmp_path,
        "--fix",
        "--move",
        "orders.md",
        str(tmp_path / "domains/sales/tables/done.md"),
    )
    assert code == 0, doc
    assert doc["moved"] == [
        {"from": "shared/guides/orders.md", "to": "domains/sales/tables/orders.md"}
    ]
    assert (
        doc["in_place"] == ["domains/sales/tables/done.md"] and doc["not_moved"] == []
    )
    assert (tmp_path / "shared/guides/other.md").exists()  # not named: not moved
    assert "R  shared/guides/orders.md -> domains/sales/tables/orders.md" in git(
        "status", "--short"
    )
    pages = yaml.safe_load((tmp_path / ".ctx/datahub.yaml").read_text())["pages"]
    assert pages["domains/sales/tables/orders.md"] == {
        "urn": file_urn("example-org/analytics", "shared/guides/orders.md"),
        "identity": "backlink",
    }
    left = [
        (f["rule"], f["path"])
        for f in doc["findings"]
        if f["rule"] in ("IDN001", "LAY001")
    ]
    # The summary reports what is left anywhere, as a plain `ctx check` would: other.md was not named.
    assert left == [("LAY001", "shared/guides/other.md")]
    _, plain = _check(tmp_path)
    assert plain["summary"] == doc["summary"]
    assert plain["findings"] == doc["findings"]


def test_fix_with_a_path_reports_and_fails_on_errors_elsewhere(tmp_path):
    """--fix reports the whole repo, as a plain `ctx check` would: an error outside PATHS fails it too."""
    _git_repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(CONFIG),
            "domains/sales/guides/ok.md": md(id="guide:ok"),
            "domains/sales/guides/bad.md": "---\nid: bad\ntype: Guide\n---\n\nx\n",
        },
    )
    code, doc = _check(tmp_path, "domains/sales/guides/ok.md")
    assert code == 0 and not doc["findings"]
    code, doc = _check(tmp_path, "--fix", "domains/sales/guides/ok.md")
    assert code == 1
    assert any(
        f["path"] == "domains/sales/guides/bad.md" and f["level"] == "error"
        for f in doc["findings"]
    )


def test_move_takes_a_path_from_the_repo_root_when_embedded(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from datahub_context.cli import main

    _git_repo(
        tmp_path,
        {
            "context/ctx.yaml": yaml.safe_dump(CONFIG),
            "context/.ctx/datahub.yaml": MAP,
            "context/shared/guides/orders.md": md(**TABLE),
        },
    )
    monkeypatch.chdir(tmp_path)
    run = CliRunner().invoke(
        main,
        [
            "check",
            "-C",
            str(tmp_path),
            "--root",
            "context",
            "--fix",
            "--move",
            "context/shared/guides/orders.md",
        ],
    )
    assert (
        "moved shared/guides/orders.md -> domains/sales/tables/orders.md" in run.output
    ), run.output
    assert (tmp_path / "context/domains/sales/tables/orders.md").exists()


def test_move_needs_a_named_page_and_fix(tmp_path):
    _repo(tmp_path, {"ctx.yaml": yaml.safe_dump(CONFIG)})
    from click.testing import CliRunner

    from datahub_context.cli import main

    def run(*args: str) -> int:
        return CliRunner().invoke(main, ["check", "-C", str(tmp_path), *args]).exit_code

    assert run("--fix", "--move") == 2
    assert run("--fix", "--move", ".") == 2
    assert run("--move", "a.md") == 2


def test_move_refuses_what_it_cannot_do_safely(tmp_path):
    git = _git_repo(
        tmp_path,
        {
            "ctx.yaml": yaml.safe_dump(CONFIG),
            ".ctx/datahub.yaml": MAP,
            "shared/guides/undeclared.md": md(
                id="table:u", type="Table", domain="nowhere", grain="g"
            ),
            "domains/sales/guides/disagree.md": md(
                id="table:d", type="Table", domain="finance", grain="g"
            ),
            "domains/sales/runbooks/r.md": md(id="runbook:r", type="Runbook"),
            "shared/guides/x/nested.md": md(
                id="table:n", type="Table", domain="sales", grain="g"
            ),
            "shared/guides/linked.md": md(
                id="table:l", type="Table", domain="sales", grain="g"
            ),
            "shared/guides/links.md": md(id="guide:links")
            + "\nSee [the table](linked.md#grain).\n",
            "shared/guides/ref.md": md(
                id="table:r", type="Table", domain="sales", grain="g"
            ),
            "shared/guides/refs.md": md(id="guide:refs") + "\n[t]: ./ref.md?plain=1\n",
            "shared/guides/retyped.md": md(id="guide:retyped", type="Runbook"),
            "shared/guides/taken.md": md(**{**TABLE, "id": "table:taken"}),
            "domains/sales/tables/taken.md": "not a page, but a file all the same\n",
        },
    )
    named = [
        "shared/guides/undeclared.md",
        "domains/sales/guides/disagree.md",
        "domains/sales/runbooks/r.md",
        "shared/guides/x/nested.md",
        "shared/guides/linked.md",
        "shared/guides/ref.md",
        "shared/guides/retyped.md",
        "shared/guides/taken.md",
        "nothing.md",
    ]
    code, doc = _check(tmp_path, "--fix", "--move", *named)
    why = {x["path"]: x["reason"] for x in doc["not_moved"]}
    assert code == 1 and doc["moved"] == [] and set(why) == set(named)
    assert (
        why["shared/guides/undeclared.md"]
        == why["domains/sales/guides/disagree.md"]
        == "fix its domain first (DOM001/DOM002)"
    )
    assert why["domains/sales/runbooks/r.md"] == (
        "its domain comes from its folder: add `domain: sales` first"
    )
    assert why["shared/guides/x/nested.md"].startswith("it is in a subfolder")
    assert why["shared/guides/linked.md"].startswith("shared/guides/links.md links it")
    assert why["shared/guides/ref.md"].startswith("shared/guides/refs.md links it")
    assert why["shared/guides/retyped.md"].startswith("its id names a guide")
    assert (
        why["shared/guides/taken.md"] == "domains/sales/tables/taken.md already exists"
    )
    # Nothing moved: only the index.md listings --fix writes changed, and the domain it wrote into r.md (after the
    # move was refused), so a second run can move it.
    changed = git("status", "--short", "--", "shared", "domains").split("\n")
    assert all(
        x.endswith(("index.md", "domains/sales/runbooks/r.md")) for x in changed if x
    )


def test_move_into_an_undeclared_domain_folder_needs_the_folder(tmp_path):
    files = {
        "ctx.yaml": yaml.safe_dump({"project": "t"}),
        ".ctx/datahub.yaml": MAP,
        "shared/guides/orders.md": md(**TABLE),
    }
    _git_repo(tmp_path, files)
    code, doc = _check(tmp_path, "--fix", "--move", "shared/guides/orders.md")
    assert code == 1 and doc["not_moved"][0]["reason"].startswith(
        "domains/sales/ does not exist and ctx.yaml declares no domains"
    )
    lay = [f["message"] for f in doc["findings"] if f["rule"] == "LAY001"]
    assert lay and "--move" not in lay[0]
    (tmp_path / "domains/sales").mkdir(parents=True)
    code, doc = _check(tmp_path, "--fix", "--move", "shared/guides/orders.md")
    assert code == 0 and doc["moved"]


def test_move_pins_the_document_without_origin_or_a_base(tmp_path):
    """A repo on master with no origin: the URN comes from publish.repo and the old path, not from git."""
    from datahub_context.identity import file_urn

    files = {"ctx.yaml": yaml.safe_dump(CONFIG), "shared/guides/orders.md": md(**TABLE)}
    _git_repo(tmp_path / "a", {**files, ".ctx/datahub.yaml": MAP}, branch="master")
    code, doc = _check(tmp_path / "a", "--fix", "--move", "shared/guides/orders.md")
    assert code == 0 and doc["moved"]
    pages = yaml.safe_load((tmp_path / "a/.ctx/datahub.yaml").read_text())["pages"]
    assert pages["domains/sales/tables/orders.md"]["urn"] == file_urn(
        "example-org/analytics", "shared/guides/orders.md"
    )
    _git_repo(tmp_path / "b", files, branch="master")
    code, doc = _check(tmp_path / "b", "--fix", "--move", "shared/guides/orders.md")
    assert code == 1 and doc["moved"] == []
    assert doc["not_moved"][0]["reason"].startswith(
        "can't pin its DataHub document: set publish.repo"
    )
    assert (tmp_path / "b/shared/guides/orders.md").exists()
    # LAY001 does not offer a move that would fail.
    lay = [f["message"] for f in doc["findings"] if f["rule"] == "LAY001"]
    assert lay and "--move" not in lay[0]


def test_an_unmatched_domain_names_the_closest_datahub_domains():
    from datahub_context import reconcile as rc

    tree = {
        None: [("urn:li:domain:e1", "E-Commerce Ops"), ("urn:li:domain:f1", "Finance")]
    }
    m = rc.match_domains(
        {"ecommerce": {"name": "Ecommerce"}, "legal": {}},
        {},
        lambda parent: tree[parent],
    )
    why = dict(m.unmatched)
    assert why["ecommerce"] == (
        "no DataHub domain named Ecommerce at the top level; closest: E-Commerce Ops (urn:li:domain:e1)"
    )
    assert why["legal"] == "no DataHub domain named legal at the top level"
