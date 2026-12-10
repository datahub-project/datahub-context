# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import datetime as dt

import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import standards
from datahub_context.cli import main
from datahub_context.lint import lint, mixed_change
from datahub_context.pages import Repo, parse

TODAY = dt.date(2026, 10, 10)


def page(**fm) -> str:
    fm = {"id": "guide:g", "type": "Guide", "title": "G", "description": "d", **fm}
    return (
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\nUse the orders table.\n"
    )


def evl(**fm) -> str:
    """An eval with the header ctx writes (SPEC §5.2), so a test sees only the findings it is about."""
    return 'apiVersion: "1.0"\nkind: Eval\n' + yaml.safe_dump(
        {"id": "eval:e", "question": "q?", "reference_answer": "select 1", **fm},
        sort_keys=False,
    )


def findings(path: str, text: str) -> list[tuple[str, str]]:
    p = parse(path, text)
    assert p is not None
    return [(f.level, f.message) for f in lint([p], today=TODAY)]


def test_value_graded_eval_needs_an_anchor():
    path = "shared/evals/e.yaml"
    locked = findings(path, evl(tier="locked", grading="answer"))
    assert [lvl for lvl, _ in locked] == ["error"]
    assert "snapshot_date or stable_source" in locked[0][1]
    assert [
        lvl for lvl, _ in findings(path, evl(tier="candidate", grading="number"))
    ] == ["warning"]
    assert findings(path, evl(tier="retired", grading="answer")) == []
    assert findings(path, evl(tier="locked", grading="query")) == []
    assert (
        findings(path, evl(tier="locked", grading="both", snapshot_date="2026-09-30"))
        == []
    )
    assert (
        findings(
            path, evl(tier="locked", grading="answer", stable_source="table:db.s.snap")
        )
        == []
    )


def test_eval_anchor_values_are_validated():
    path = "shared/evals/e.yaml"
    bad_date = findings(
        path, evl(tier="locked", grading="query", snapshot_date="last week")
    )
    assert bad_date == [("error", "snapshot_date: not a date (YYYY-MM-DD)")]
    bad_source = findings(
        path, evl(tier="locked", grading="answer", stable_source="snap")
    )
    assert any(lvl == "error" and "stable_source" in msg for lvl, msg in bad_source)


def test_stale_after_is_an_okf_instant():
    path = "shared/guides/g.md"
    assert findings(path, page(stale_after="2026-12-31T00:00:00Z")) == []
    assert findings(path, page(stale_after="2026-10-01T00:00:00Z")) == [
        ("warning", "stale since 2026-10-01: re-verify the page and move stale_after")
    ]
    # Unquoted YAML timestamps arrive as datetimes.
    when = dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc)
    assert findings(path, page(stale_after=when))[0][0] == "warning"
    # Other shapes are the OKF check's to report (see test_standards.py).
    assert findings(path, page(stale_after="90d")) == []


def test_mixed_change():
    ctx = "domains/sales/guides/orders.md"
    assert mixed_change([ctx, "ctx.yaml", ".github/workflows/x.yml"]) == []
    assert mixed_change(["shared/evals/e.yaml", "shared/evals/e.sql"]) == []
    assert mixed_change([ctx, "domains/sales/evals/.gitkeep"]) == []
    # Without the files, every eval counts as an edit covering the change.
    found = mixed_change([ctx, "domains/sales/evals/e.sql"])
    assert len(found) == 1 and found[0].level == "warning"
    assert "rather than loosening it" in found[0].message


def commit(root, msg):
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", msg)


def test_ctx_check_leaves_an_eval_edit_to_the_repos_rules(make_repo):
    files = {
        "shared/guides/g.md": page(),
        "shared/evals/e.yaml": evl(tier="candidate", grading="query"),
    }
    root = make_repo({**files, **standards.indexes(files)})
    git(root, "switch", "-q", "-c", "pr")
    (root / "shared/guides/g.md").write_text(page(description="changed"))
    commit(root, "context")
    assert Repo(root).changed("main") == ["shared/guides/g.md"]
    run = CliRunner().invoke(main, ["check", "--repo", str(root), "--base", "main"])
    assert run.exit_code == 0, run.output

    (root / "shared/evals/e.yaml").write_text(
        evl(tier="candidate", grading="query", x=1)
    )
    commit(root, "eval")
    # CHG001 is not in the recommended preset: a repo selects it (tests/test_rules.py).
    run = CliRunner().invoke(main, ["check", "--repo", str(root), "--base", "main"])
    assert run.exit_code == 0 and "CHG001" not in run.output


def lint_files(files: dict[str, str]) -> list[tuple[str, str, str]]:
    pages = [parse(path, text) for path, text in files.items()]
    return [
        (f.path, f.level, f.message) for f in lint([p for p in pages if p], today=TODAY)
    ]


def test_typed_references_must_resolve_to_repo_pages():
    found = lint_files(
        {
            "shared/guides/g.md": page(
                depends_on=["guide:missing", "table:db.s.orders", "metric:revenue"],
                decided_in=["decision:missing"],
            )
        }
    )
    assert sorted(m for _, lvl, m in found if lvl == "error") == [
        "decided_in: decision:missing is not a page in this repo",
        "depends_on: guide:missing is not a page in this repo",
    ]
    bad = lint_files(
        {"shared/guides/g.md": page(decided_in=["guide:x"], defines=["table:t"])}
    )
    assert {"decided_in/0", "defines/0"} <= {m.split(":")[0] for _, _, m in bad}


def test_depending_on_a_superseded_page_warns():
    found = lint_files(
        {
            "shared/guides/old.md": page(id="guide:old", superseded_by="guide:new"),
            "shared/guides/new.md": page(id="guide:new"),
            "shared/guides/g.md": page(depends_on=["guide:old"]),
        }
    )
    assert found == [
        (
            "shared/guides/g.md",
            "warning",
            "depends_on: guide:old is superseded by guide:new",
        )
    ]


def test_a_concept_has_one_home():
    found = lint_files(
        {
            "shared/guides/a.md": page(id="guide:a", defines=["metric:revenue"]),
            "shared/guides/b.md": page(id="guide:b", defines=["metric:revenue"]),
        }
    )
    assert found == [
        (
            "shared/guides/b.md",
            "error",
            "defines: metric:revenue is already defined in shared/guides/a.md; a concept has one home",
        )
    ]


def test_stage():
    urn = "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.orders,PROD)"
    assert (
        lint_files({"shared/guides/g.md": page(stage="harvested", derived_from=[urn])})
        == []
    )
    assert (
        "needs derived_from"
        in lint_files({"shared/guides/g.md": page(stage="harvested")})[0][2]
    )
    assert (
        lint_files({"shared/guides/g.md": page(derived_from=["orders table"])})[0][1]
        == "error"
    )

    canonical = page(stage="canonical", defines=["metric:revenue"])
    assert "needs an eval" in lint_files({"shared/guides/g.md": canonical})[0][2]
    for covers, tier, ok in [
        (["guide:g"], "candidate", True),
        (["metric:revenue"], "locked", True),
        (["guide:g"], "retired", False),
        (["table:db.s.orders"], "locked", False),
    ]:
        found = lint_files(
            {
                "shared/guides/g.md": canonical,
                "shared/evals/e.yaml": evl(tier=tier, grading="query", covers=covers),
            }
        )
        assert (found == []) is ok, (covers, tier, found)


def test_eval_covers_must_resolve_and_owners_is_a_list():
    found = lint_files(
        {
            "shared/evals/e.yaml": evl(
                tier="candidate",
                grading="query",
                covers=["guide:nope"],
                owners=3,
            )
        }
    )
    assert sorted(m for _, _, m in found) == [
        "covers: guide:nope is not a page in this repo; an eval covers the tables a guide is about (table:...), so it can merge before the guide",
        "eval 1.0: owners: 3 is not valid under any of the given schemas",
    ]
    # SPEC §5.2: a single string is a one-entry list, as the deploy reads it.
    found = lint_files(
        {"shared/evals/e.yaml": evl(tier="candidate", grading="query", owners="@x")}
    )
    assert found == []


def test_domain_concepts_live_in_their_domain():
    sales = "domains/sales/guides/g.md"
    assert lint_files({sales: page(defines=["metric:sales.revenue"])}) == []
    assert lint_files({"shared/guides/g.md": page(defines=["metric:revenue"])}) == []
    assert lint_files({sales: page(defines=["metric:finance.revenue"])}) == [
        (sales, "error", "defines: metric:finance.revenue belongs in domain finance")
    ]
    assert lint_files({sales: page(defines=["metric:revenue"])})[0][2] == (
        "defines: metric:revenue is conformed; define it in shared/ or semantic/, "
        "or as metric:sales.revenue"
    )


def test_one_name_in_several_domains_needs_disambiguation():
    files = {
        "domains/sales/guides/s.md": page(
            id="guide:s", defines=["metric:sales.revenue"]
        ),
        "domains/finance/guides/f.md": page(
            id="guide:f", defines=["metric:finance.revenue"]
        ),
        "domains/finance/guides/c.md": page(
            id="guide:c", defines=["segment:finance.active"]
        ),
    }
    found = lint_files(files)
    assert [(lvl, m.split(";")[0]) for _, lvl, m in found] == [
        (
            "warning",
            "metric 'revenue' has 2 definitions (metric:finance.revenue, metric:sales.revenue)",
        )
    ]
    files["shared/guides/revenue.md"] = page(
        id="guide:revenue",
        disambiguates=["metric:sales.revenue", "metric:finance.revenue"],
    )
    assert lint_files(files) == []
    assert (
        lint_files({"shared/guides/r.md": page(disambiguates=["metric:x"])})[0][1]
        == "error"
    )


def test_table_pages_take_tier_and_freshness():
    def table(**extra):
        fm = {
            "id": "table:db.s.orders",
            "type": "Table",
            "title": "orders",
            "domain": "domain:sales",
            "grain": "one row per order",
            **extra,
        }
        return "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\nOrders.\n"

    path = "domains/sales/tables/db.s.orders.md"
    ok = findings(path, table(tier="canonical", freshness="dbt, daily"))
    assert not [m for lvl, m in ok if lvl == "error"]
    bad = findings(path, table(tier=["raw"]))
    assert any(lvl == "error" and "tier" in m for lvl, m in bad)


def test_claude_folder_is_not_context(tmp_path):
    (tmp_path / "ctx.yaml").write_text("profile: {}\n")
    assert Repo(tmp_path).excluded(".claude/skills/ctx-import/SKILL.md")
    assert not Repo(tmp_path).excluded("domains/sales/guides/g.md")


def test_a_readme_s_two_steps_are_the_ones_ctx_names(tmp_path):
    """The setup guide: `ctx check` reports a README without frontmatter (OKF001) and the person adds `type:
    Readme`. `ctx check --fix` leaves the README to them, and OKF001 names the second step, `ctx check --fix`, which
    refreshes the listings that now include it, so no IDX001 is left."""
    from click.testing import CliRunner

    from datahub_context.cli import main

    root = tmp_path / "repo"
    assert (
        CliRunner().invoke(main, ["init", str(root), "--domain", "sales"]).exit_code
        == 0
    )
    readme = "# Team context\n\nWhat lives here.\n"
    (root / "README.md").write_text(readme)
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--fix"])
    assert "OKF001" in r.output and "fixed README.md" not in r.output, r.output
    assert (root / "README.md").read_text() == readme
    assert (
        "a README takes `type: Readme`; add it, then run `ctx check --fix` to refresh the listings"
        in r.output
    )
    explained = CliRunner().invoke(main, ["explain", "OKF001"]).output
    assert "add it, then run `ctx check --fix`" in " ".join(explained.split())
    (root / "README.md").write_text("---\ntype: Readme\n---\n\n" + readme)
    after = CliRunner().invoke(main, ["check", "-C", str(root)])
    assert "OKF001" not in after.output and "IDX001" in after.output, after.output
    CliRunner().invoke(main, ["check", "-C", str(root), "--fix"])
    again = CliRunner().invoke(main, ["check", "-C", str(root)])
    assert "OKF001" not in again.output and "IDX001" not in again.output, again.output


def test_the_frontmatter_ctx_writes_reads_a_title_with_a_backslash(tmp_path):
    """`ctx upgrade` gives a README frontmatter with a double-quoted title from its first heading: a `\\` there is a
    YAML escape (`C:\\Users` read as `\\U` and eight hex digits), so it must not turn OKF001 into OKF002."""
    from datahub_context.migrate import _with_frontmatter
    from datahub_context.standards import split_frontmatter

    fm, _ = split_frontmatter(
        _with_frontmatter("README.md", "# Paths like C:\\Users\\data\n\nText.\n")
    )
    assert fm == {"type": "Readme", "title": "Paths like C:\\Users\\data"}
