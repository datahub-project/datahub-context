# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Rules are opt-in: a repo chooses which run (ctx.yaml `rules:`), and ctx requires none."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import migrate, ruleset, scaffold
from datahub_context.cli import main
from datahub_context.lint import Finding
from datahub_context.rules import RULES

RECOMMENDED = ruleset.PRESETS[ruleset.DEFAULT_PRESET]
SKILLS = frozenset(r for r in ruleset.RULES if r.startswith("SKL"))


def ctx(*args: str):
    return CliRunner().invoke(main, list(args))


def envelope(run) -> dict:
    out = run.stdout
    return json.loads(out[out.index("{") :])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "acme"
    opts = scaffold.InitOptions(
        project="Acme", domains=[scaffold.parse_domain("revenue:Revenue")]
    )
    scaffold.write(root, scaffold.build(opts))
    git(root, "init", "-q", "-b", "main")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    return root


def set_rules(repo: Path, rules) -> None:
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    if rules is ...:
        cfg.pop("rules", None)
    else:
        cfg["rules"] = rules
    (repo / "ctx.yaml").write_text(yaml.safe_dump(cfg, sort_keys=False))


# ---------------------------------------------------------------- resolving the block


def test_without_a_block_the_default_preset_runs():
    rules = ruleset.resolve({})
    # The skill rules are in no preset; they join it and find nothing in a repo without skills (SPEC §11.3).
    assert rules.active == RECOMMENDED | SKILLS and rules.source == "default"
    # Style and practice rules are left out; format and mechanics are in.
    assert {
        "WRD001",
        "WRD002",
        "STG001",
        "STG002",
        "DEF001",
        "DEF003",
        "CHG001",
    }.isdisjoint(RECOMMENDED)
    assert {"OKF003", "SCH001", "REF001", "DPL001"} <= RECOMMENDED


def test_an_empty_block_runs_nothing():
    assert ruleset.resolve({"rules": {}}).active == frozenset()
    assert ruleset.resolve({"rules": None}).active == frozenset()


def test_select_ignore_and_prefixes():
    rules = ruleset.resolve(
        {
            "rules": {
                "extends": "recommended-2026.11",
                "select": ["WRD"],
                "ignore": ["LAY001", "OKF"],
            }
        }
    )
    assert {"WRD001", "WRD002"} <= rules.active
    assert "LAY001" not in rules.active and not any(
        r.startswith("OKF") for r in rules.active
    )
    # Every rule the repo can run: an opt-in standard's only where the profile names it.
    odc = {r for r in RULES if r.startswith("ODC")}
    assert (
        ruleset.resolve({"rules": {"extends": "all"}}).active == frozenset(RULES) - odc
    )
    assert ruleset.resolve(
        {"profile": {"odcs": "3.2.0"}, "rules": {"extends": "all"}}
    ).active == frozenset(RULES)


def test_severity_and_plugin_ids():
    rules = ruleset.resolve(
        {
            "rules": {
                "extends": "all",
                "severity": {"WRD": "error"},
                "ignore": ["ACME001"],
            }
        }
    )
    found = [
        Finding("a.md", "warning", "dated", rule="WRD001"),
        Finding("a.md", "warning", "a plugin's", rule="XYZ001"),
        Finding("a.md", "warning", "ignored plugin rule", rule="ACME001"),
    ]
    out = ruleset.apply(found, rules)
    assert [(f.rule, f.level) for f in out] == [
        ("WRD001", "error"),
        ("XYZ001", "warning"),
    ]
    assert rules.unknown == ("ACME001",)


@pytest.mark.parametrize(
    "block, message",
    [
        ({"extends": "recommended"}, "no preset 'recommended'"),
        ({"severity": {"WRD001": "fatal"}}, "error or warning"),
        ({"selcet": ["WRD"]}, "unknown key selcet"),
        ("all", "a map"),
    ],
)
def test_a_block_ctx_cannot_apply_says_why(block, message):
    with pytest.raises(ruleset.RulesConfigError, match=message):
        ruleset.resolve({"rules": block})


# ---------------------------------------------------------------- the commands


BROKEN = (
    "---\nid: guide:g\ntitle: G\n---\n\nUse x.\n"  # no type: OKF003, and SCH001 with it
)


def test_ctx_check_reports_only_the_repos_rules(repo):
    (repo / "shared/guides/g.md").write_text(BROKEN)
    ctx("check", "-C", str(repo), "--fix")
    assert ctx("check", "-C", str(repo)).exit_code == 1
    set_rules(repo, {})
    run = ctx("check", "-C", str(repo), "--json")
    assert run.exit_code == 0 and envelope(run)["findings"] == []
    set_rules(
        repo,
        {
            "extends": "recommended-2026.11",
            "severity": {"OKF003": "warning", "SCH001": "warning"},
        },
    )
    run = ctx("check", "-C", str(repo), "--json")
    assert run.exit_code == 0 and {f["level"] for f in envelope(run)["findings"]} == {
        "warning"
    }


def test_a_bad_block_stops_ctx_check(repo):
    set_rules(repo, {"extends": "strictest"})
    run = ctx("check", "-C", str(repo))
    assert run.exit_code == 2 and "no preset 'strictest'" in run.output
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    assert "no preset 'strictest'" in doc["rules"]["error"]
    assert any(
        t["path"] == "ctx.yaml" and "strictest" in t["detail"] for t in doc["todo"]
    )


def test_ctx_test_static_uses_the_repos_rules(repo):
    (repo / "shared/guides/g.md").write_text(BROKEN)
    ctx("check", "-C", str(repo), "--fix")
    assert ctx("test", "-C", str(repo), "--static").exit_code == 1
    set_rules(
        repo,
        {
            "extends": "recommended-2026.11",
            "ignore": ["OKF003", "SCH001", "KND001", "DPL001"],
        },
    )
    run = ctx("test", "-C", str(repo), "--static", "--json")
    assert run.exit_code == 0, run.output


def test_status_says_where_the_rules_come_from(repo):
    rules = envelope(ctx("status", "-C", str(repo), "--json"))["rules"]
    assert rules["source"] == "ctx.yaml" and rules["presets"] == ["recommended-2026.11"]
    assert rules["active"] == len(RECOMMENDED | SKILLS) and rules["error"] is None


def test_explain_rules_is_the_manual(repo):
    doc = envelope(ctx("explain", "rules", "-C", str(repo), "--json"))
    rows = {r["id"]: r for r in doc["rules"]}
    assert set(rows) == set(RULES)
    assert (
        rows["WRD001"]["recommended"] is False and rows["WRD001"]["runs_here"] is False
    )
    assert rows["OKF003"]["recommended"] is True and rows["OKF003"]["runs_here"] is True
    assert (
        doc["default_preset"] == "recommended-2026.11"
        and "recommended-2026.11" in doc["presets"]
    )
    text = ctx("explain", "rules", "-C", str(repo)).output
    assert "Rules: what ctx check and ctx test report" in text and "WRD001" in text


# ---------------------------------------------------------------- init and upgrade


def test_init_writes_the_rules_and_none_of_the_unused_keys():
    text = scaffold.build(scaffold.InitOptions(project="p", domains=[]))["ctx.yaml"]
    cfg = yaml.safe_load(text)
    assert cfg["rules"] == {"extends": "recommended-2026.11"}
    assert not set(migrate.UNUSED_KEYS) & set(cfg)
    assert "`ctx explain rules`" in text  # the block says how to change it


OLD_CFG = """profile:
  name: context-as-code
  version: '0.8'
project: Acme
id_scheme:
  table: table:<database.schema.table>
domains:
  revenue:
    name: Revenue
    path: domains/revenue
layout: standard
data_repos: []
# who approves what
gates:
  context_prs:
    approvers: CODEOWNERS
agent:
  name: DataHub Context Maintenance Agent
style:
  standard: ASD-STE100
vocabulary:
  verbs: {}
"""


def test_upgrade_drops_the_unused_keys_and_writes_the_rules():
    new = migrate.upgraded_ctx_yaml(OLD_CFG)
    cfg = yaml.safe_load(new)
    assert not set(migrate.UNUSED_KEYS) & set(cfg) and "who approves what" not in new
    assert cfg["rules"] == {"extends": "recommended-2026.11"}
    assert (
        cfg["vocabulary"] == {"verbs": {}}
        and cfg["domains"]["revenue"]["path"] == "domains/revenue"
    )
    assert migrate.upgraded_ctx_yaml(new) == new
    # A repo that already chose its rules keeps them.
    chosen = new.replace("extends: recommended-2026.11", "extends: all")
    assert migrate.upgraded_ctx_yaml(chosen) == chosen


def test_status_flags_a_repo_without_the_block(repo):
    set_rules(repo, ...)
    doc = envelope(ctx("status", "-C", str(repo), "--json"))
    assert doc["rules"]["source"] == "default"
    assert (
        any(s.startswith("ctx.yaml") for s in doc["tooling"]["stale"])
        and "ctx upgrade" in doc["next"]
    )
    ctx("upgrade", "-C", str(repo))
    assert yaml.safe_load((repo / "ctx.yaml").read_text())["rules"] == {
        "extends": "recommended-2026.11"
    }


def test_upgrade_says_what_each_removed_key_held():
    notes = migrate.unused_key_notes(OLD_CFG)
    assert [n["detail"].split("`")[1] for n in notes] == [
        "id_scheme",
        "data_repos",
        "gates",
        "agent",
        "style",
    ]
    assert "it held: table" in notes[0]["detail"] and all(
        n["path"] == "ctx.yaml" for n in notes
    )
    assert migrate.unused_key_notes(migrate.upgraded_ctx_yaml(OLD_CFG)) == []


# ---------------------------------------------------------------- CHG001: an existing eval edited with its context


def _commit(repo: Path, msg: str) -> None:
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", msg)


@pytest.fixture
def evals_repo(repo: Path) -> Path:
    """main has a guide on orders, an eval covering it, and an eval on another table; CHG001 is selected."""
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["CHG001"]})
    for args in (
        ("guide", "orders", "--covers", "table:db.s.orders"),
        ("eval", "orders", "--covers", "table:db.s.orders", "--question", "q?"),
        ("eval", "users", "--covers", "table:db.s.users", "--question", "u?"),
    ):
        assert ctx("new", *args, "--domain", "revenue", "-C", str(repo)).exit_code == 0
    ctx("check", "-C", str(repo), "--fix")
    _commit(repo, "main")
    git(repo, "switch", "-q", "-c", "change")
    guide = repo / "domains/revenue/guides/orders.md"
    guide.write_text(guide.read_text() + "\nUse ORDERS; never sum line items.\n")
    return repo


def chg001(repo: Path) -> list[dict]:
    doc = envelope(ctx("check", "-C", str(repo), "--base", "main", "--json"))
    return [f for f in doc["findings"] if f["rule"] == "CHG001"]


def edit(path: Path, old: str, new: str) -> None:
    path.write_text(path.read_text().replace(old, new))


def test_chg001_is_opt_in():
    assert "CHG001" not in RECOMMENDED


def test_a_new_eval_with_its_page_is_fine(evals_repo):
    ctx(
        "new",
        "eval",
        "orders-2",
        "--domain",
        "revenue",
        "--covers",
        "table:db.s.orders",
        "--question",
        "q2?",
        "-C",
        str(evals_repo),
    )
    assert chg001(evals_repo) == []


def test_editing_an_eval_of_another_table_is_fine(evals_repo):
    edit(evals_repo / "domains/revenue/evals/users.yaml", "u?", "users?")
    assert chg001(evals_repo) == []


def test_editing_the_eval_that_grades_the_change_warns(evals_repo):
    edit(evals_repo / "domains/revenue/evals/orders.yaml", "q?", "orders?")
    found = chg001(evals_repo)
    assert [(f["path"], f["level"]) for f in found] == [
        ("domains/revenue/evals/orders.yaml", "warning")
    ]
    doc = envelope(ctx("check", "-C", str(evals_repo), "--base", "main", "--json"))
    assert doc["ok"]  # a warning: the reviewer judges it
    review = next(t for t in doc["todo"] if t["kind"] == "review" and "eval_files" in t)
    assert review["eval_files"] == ["domains/revenue/evals/orders.yaml"]
    assert review["context_files"] == ["domains/revenue/guides/orders.md"]


def test_removing_the_eval_that_grades_the_change_warns(evals_repo):
    (evals_repo / "domains/revenue/evals/orders.yaml").unlink()
    assert [f["path"] for f in chg001(evals_repo)] == [
        "domains/revenue/evals/orders.yaml"
    ]


def test_a_repo_can_make_chg001_block(evals_repo):
    set_rules(
        evals_repo,
        {
            "extends": "recommended-2026.11",
            "select": ["CHG001"],
            "severity": {"CHG001": "error"},
        },
    )
    edit(evals_repo / "domains/revenue/evals/orders.yaml", "q?", "orders?")
    assert ctx("check", "-C", str(evals_repo), "--base", "main").exit_code == 1


# ---------------------------------------------------------------- REF004, added after recommended-2026.11

BAD_URNS = """---
id: guide:orders
type: Guide
title: Orders
related_assets:
  - urn:li:dataset:orders
  - urn:li:dataset:(urn:li:dataPlatform:snowflake,demo_db.customer.orders,PROD)
applies_to: ["urn:li:dataset:(demo_db"]
---

How to count orders.
"""


def test_a_urn_datahub_cannot_read_is_an_opt_in_warning(repo):
    path = repo / "domains/revenue/guides/orders.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(BAD_URNS)

    def ref004() -> list[dict]:
        doc = envelope(ctx("check", "-C", str(repo), "--json"))
        return [f for f in doc["findings"] if f["rule"] == "REF004"]

    # Frozen: the preset an existing repo runs (written by init, or the default without a block) never gains it.
    assert "REF004" not in RECOMMENDED and "REF004" in RULES
    assert not ref004()
    set_rules(repo, ...)
    assert not ref004()
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["REF004"]})
    found = ref004()
    assert [(f["path"], f["level"]) for f in found] == [
        ("domains/revenue/guides/orders.md", "warning")
    ] * 2
    messages = sorted(f["message"] for f in found)
    assert messages[0].startswith(
        "applies_to: urn:li:dataset:(demo_db is not a URN DataHub can read"
    )
    assert messages[1].startswith(
        "related_assets: urn:li:dataset:orders is not a URN DataHub can read"
    )
    # The valid dataset URN is not reported.
    assert not [m for m in messages if "PROD)" in m]
    r = ctx("explain", "REF004")
    assert r.exit_code == 0 and "urn:li:dataPlatform" in r.output


def test_ref004_reads_a_dataset_urn_without_acryl_datahub(repo, monkeypatch):
    import sys

    from datahub_context import identity

    # As without the deploy extra: importing acryl-datahub's URN classes fails.
    monkeypatch.setitem(sys.modules, "datahub.metadata.urns", None)
    ok = "urn:li:dataset:(urn:li:dataPlatform:snowflake,demo_db.customer.orders,PROD)"
    assert identity.unparseable_urn(ok) is None
    assert identity.unparseable_urn("urn:li:dashboard:(looker,engagement)") is None
    assert "urn:li:dataset:(urn:li:dataPlatform" in identity.unparseable_urn(
        "urn:li:dataset:orders"
    )
    assert (
        identity.unparseable_urn("urn:li:dataset:(demo_db") == "unbalanced parentheses"
    )
    assert identity.unparseable_urn("urn:li:") == "not urn:li:<type>:<id>"
    path = repo / "domains/revenue/guides/orders.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(BAD_URNS)
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["REF004"]})
    doc = envelope(ctx("check", "-C", str(repo), "--json"))
    found = sorted(f["message"] for f in doc["findings"] if f["rule"] == "REF004")
    assert [m.split(" is ")[0] for m in found] == [
        "applies_to: urn:li:dataset:(demo_db",
        "related_assets: urn:li:dataset:orders",
    ]


# ---------------------------------------------------------------- OVL001, added after recommended-2026.11


def _guide(repo: Path, rel: str, pid: str, covers: list[str], **extra) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {
        "id": pid,
        "type": "Guide",
        "title": pid,
        "description": "d",
        "covers": covers,
        **extra,
    }
    path.write_text(
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nUse the tables.\n"
    )


def _ovl001(repo: Path) -> list[dict]:
    doc = envelope(ctx("check", "-C", str(repo), "--json"))
    return [f for f in doc["findings"] if f["rule"] == "OVL001"]


def test_pages_covering_the_same_tables_are_an_opt_in_warning(repo):
    two = ["table:db.s.orders", "table:db.s.items"]
    _guide(repo, "domains/revenue/guides/orders.md", "guide:orders", two)
    _guide(
        repo, "shared/guides/order-counts.md", "guide:order-counts", list(reversed(two))
    )
    # Frozen: the preset an existing repo runs never gains it, with or without a rules block.
    assert "OVL001" not in RECOMMENDED and "OVL001" in RULES
    assert not _ovl001(repo)
    set_rules(repo, ...)
    assert not _ovl001(repo)
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["OVL001"]})
    (found,) = _ovl001(repo)
    assert (
        found["path"] == "shared/guides/order-counts.md" and found["level"] == "warning"
    )
    assert found["message"].startswith(
        "covers the same 2 tables: table:db.s.items, table:db.s.orders, as domains/revenue/guides/orders.md does"
    )
    r = ctx("explain", "OVL001")
    assert (
        r.exit_code == 0 and "related" in r.output and "ctx import guides" in r.output
    )


def test_overlap_needs_two_shared_tables_most_of_both_and_one_kind(repo):
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["OVL001"]})
    # One shared table: two guides about one table are common.
    _guide(repo, "shared/guides/a.md", "guide:a", ["table:db.s.orders"])
    _guide(repo, "shared/guides/b.md", "guide:b", ["table:db.s.orders"])
    # Two shared of five: under 80%.
    _guide(
        repo,
        "shared/guides/c.md",
        "guide:c",
        ["table:db.s.t1", "table:db.s.t2", "table:db.s.t3"],
    )
    _guide(
        repo,
        "shared/guides/d.md",
        "guide:d",
        ["table:db.s.t1", "table:db.s.t2", "table:db.s.t4", "table:db.s.t5"],
    )
    # Another kind with the same tables: a decision and a guide about one pair is the point of a decision.
    dec = repo / "shared/decisions/use-x.md"
    dec.parent.mkdir(parents=True, exist_ok=True)
    dec.write_text(
        "---\nid: decision:use-x\ntype: Decision\ntitle: X\ndecision_status: accepted\n"
        "covers: [table:db.s.t1, table:db.s.t2, table:db.s.t3]\n---\n\nUse X.\n"
    )
    assert not _ovl001(repo)
    # The same tables, case aside, and four of five (80%): reported.
    _guide(
        repo,
        "shared/guides/e.md",
        "guide:e",
        ["TABLE:DB.S.T1", "table:db.s.t2", "table:db.s.t3"],
    )
    four = [f"table:db.s.u{i}" for i in range(1, 5)]
    _guide(repo, "shared/guides/f.md", "guide:f", four)
    _guide(repo, "shared/guides/g.md", "guide:g", [*four, "table:db.s.u5"])
    found = _ovl001(repo)
    assert [(f["path"], f["message"].split(": ")[0]) for f in found] == [
        ("shared/guides/e.md", "covers the same 3 tables"),
        ("shared/guides/g.md", "covers 4 of the 5 tables the two cover"),
    ]


def test_pages_that_name_each_other_or_ignore_it_are_not_reported(repo):
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["OVL001"]})
    two = ["table:db.s.orders", "table:db.s.items"]
    _guide(repo, "shared/guides/a.md", "guide:a", two)
    _guide(repo, "shared/guides/b.md", "guide:b", two, related=["guide:a"])
    assert not _ovl001(repo)
    _guide(repo, "shared/guides/b.md", "guide:b", two)
    assert len(_ovl001(repo)) == 1
    _guide(repo, "shared/guides/b.md", "guide:b", two, ctx_ignore=["OVL001"])
    assert not _ovl001(repo)


# Released 2026-11: the preset's rules, as released. A later rule goes in `_AFTER_2026_11`, never here.
RECOMMENDED_2026_11 = frozenset(
    "DEF002 DOM001 DOM002 DOM003 DPL001 DPL002 EVL001 EVL002 IDN001 IDX001 KND001 LAY001 LIF001 NEW001 OKF001 "
    "OKF002 OKF003 OKF004 OKF005 OKF006 OKF007 OKF008 OSS001 OSS002 OSS003 OSS004 PRF001 PRF002 PRF003 RDF001 "
    "RDF002 REF001 REF002 REF003 SCH001 SCH002 STL001".split()
)


def test_the_released_preset_never_changes():
    assert RECOMMENDED == RECOMMENDED_2026_11


def test_overlap_is_computed_only_when_the_repo_runs_it(repo, monkeypatch):
    from datahub_context import overlap

    two = ["table:db.s.orders", "table:db.s.items"]
    _guide(repo, "shared/guides/a.md", "guide:a", two)
    _guide(repo, "shared/guides/b.md", "guide:b", two)
    calls = []
    real = overlap.overlaps
    monkeypatch.setattr(
        overlap, "overlaps", lambda pages: calls.append(1) or real(pages)
    )
    assert not _ovl001(repo) and calls == []
    set_rules(repo, {"extends": "recommended-2026.11", "select": ["OVL001"]})
    assert len(_ovl001(repo)) == 1 and calls


def test_sets_too_different_in_size_are_not_compared():
    from datahub_context import overlap
    from datahub_context.pages import Page

    def page(path, covers):
        return Page(path, "guide", {"id": f"guide:{path}"}, "", "", covers=covers)

    small = page("a.md", ["table:db.s.t1", "table:db.s.t2", "table:db.s.t3"])
    big = page("b.md", [f"table:db.s.t{i}" for i in range(1, 6)])
    assert overlap.overlaps([small, big]) == []  # 3 of 5: 0.6
    same = page("c.md", ["table:db.s.t1", "table:db.s.t2", "table:db.s.t3"])
    assert [(o.path, o.other) for o in overlap.overlaps([small, same])] == [
        ("c.md", "a.md")
    ]
