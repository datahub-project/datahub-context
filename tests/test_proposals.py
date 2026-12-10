# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import pytest

from datahub_context.pages import Repo
from datahub_context.proposals import prs
from datahub_context.proposals import render as R
from datahub_context.proposals.style import observation, restates, ste


def test_style_rules():
    assert (
        ste("Filter `IS_TEST = FALSE` before you count accounts.", "rule", {}) is None
    )
    assert "semicolon" in ste("Filter X; count Y.", "rule", {})
    assert "Do not" in ste("Never count test accounts.", "rule", {})
    assert "-ing" in ste("Filter rows before counting accounts.", "rule", {})
    assert "restrict to" not in (
        ste("Filter test rows out.", "rule", {"restrict to": "filter"}) or ""
    )
    assert "Vocabulary" in ste(
        "Restrict to live rows.", "rule", {"restrict to": "filter"}
    )
    assert observation("In 40 of 50 queries people filter tests.")
    assert restates(
        "Use `USAGE.MONTH` for rollups.", ["Use `USAGE.MONTH` for monthly rollups."]
    )


def test_add_to_section_appends_or_creates():
    body = "# T\n\nintro\n\n## Rules\n\n- a\n\n## Other\n\nx\n"
    out = R.add_to_section(body, "Rules", ["- b"])
    assert out.index("- b") < out.index("## Other") and out.index("- a") < out.index(
        "- b"
    )
    assert R.add_to_section("# T\n\nintro\n", "Pitfalls", ["- c"]).endswith(
        "## Pitfalls\n\n- c\n"
    )


def test_violations_issue_quotes_the_rule_as_text_and_dry_run_writes_it(tmp_path):
    from datahub_context.proposals import prs

    v = {
        "page": "guide:revenue",
        "rule": "Join `db.s.accounts` and keep `is_test = false`.",
        "note": "These queries skip the join.",
        "evidence": [
            {
                "anchor": "urn:a",
                "pattern": "p1",
                "title": "Revenue by month",
                "queries": 24,
            }
        ],
    }
    title, body = prs.violations_issue(
        [v], "guide:revenue", lambda u: f"https://dh/{u}"
    )
    assert title == "Queries skip stated rules (guide:revenue)"
    assert "says: Join `db.s.accounts` and keep `is_test = false`." in body
    assert "Opened by the DataHub Context Maintenance Agent" in body
    path = prs.file_violations(
        None, "example-org/analytics", [v], "guide:revenue", str, str(tmp_path)
    )
    assert path and (tmp_path / "violations-issue.md").read_text().startswith(
        f"# {title}"
    )
    assert (
        prs.plural(1, "addition") == "1 addition"
        and prs.plural(2, "addition") == "2 additions"
    )


def test_branch_slug_keeps_the_scope_the_start_of_the_label_and_its_hash():
    from datahub_context.proposals.prs import branch_slug

    long = "dim_customer namespace columns and null handling-4a469d"
    slug = branch_slug("domain:analytics", long)
    assert slug == "domain-analytics-dim-customer-namespace-columns-and-n-4a469d"
    assert len(slug) <= 60
    assert (
        branch_slug("domain:analytics", "additions-3f4bae")
        == "domain-analytics-additions-3f4bae"
    )
    assert branch_slug("domain:cs", "test accounts") == "domain-cs-test-accounts"
    other = branch_slug("domain:analytics", long.replace("4a469d", "0b1c2d"))
    assert other != slug and other.endswith("-0b1c2d")
    assert len(branch_slug("a" * 30, long, limit=10)) <= 10


def test_link_goes_in_frontmatter_and_passes_checks():
    page = "---\nid: guide:a\ntype: Guide\ndepends_on:\n- guide:b\n---\n\n# A\n"
    f = {
        "path": "a.md",
        "kind": "depends_on",
        "references": "guide:c",
        "text": "Test exclusions.",
    }
    files = R.render([f], lambda p: page)
    assert "depends_on:\n- guide:b\n- guide:c\n" in files["a.md"]
    assert all(
        c["pass"] for x in R.validate(files, lambda p: page) for c in x["checks"]
    )


def test_violations_issue_and_wording():
    v = {
        "page": "guide:a",
        "rule": "Filter `X`.",
        "note": "Queries skip it.",
        "evidence": [{"anchor": "urn:a", "pattern": "p1", "title": "T", "queries": 1}],
    }
    title, body = prs.violations_issue([v], "guide:a", lambda u: "https://x/" + u)
    assert (
        title == "Queries skip stated rules (guide:a)"
        and "[T](https://x/urn:a): 1 query of this shape" in body
        and body.endswith(prs.FOOTER)
    )
    assert (
        prs.plural(1, "query", "queries") == "1 query"
        and prs.plural(2, "change") == "2 changes"
    )


def test_evidence_names_the_shape_and_counts_a_shared_pattern_once():
    e = {
        "anchor": "urn:a",
        "anchors": ["urn:a", "urn:b"],
        "pattern": "p1",
        "title": "How many?",
        "shape": "aggregate, no grouping",
        "queries": 261,
    }
    assert prs.evidence_line(e, lambda u: u) == (
        "[aggregate, no grouping](urn:a): 261 queries of this shape, e.g. “How many?” (also in 1 other anchor; counted once)"
    )


def test_an_eval_proposal_quotes_the_page_it_follows(tmp_path):
    (tmp_path / "shared/evals").mkdir(parents=True)
    (tmp_path / "shared/evals/e.yaml").write_text(
        "id: eval:e\nreference_answer: \"where d = date_trunc('month', x)\"\n"
    )
    p = {
        "id": "p1",
        "page": "eval:e",
        "path": "shared/evals/e.yaml",
        "change_kind": "align eval",
        "target_rule": "reference_answer follows guide:g",
        "current_text": "date_trunc('month', x)",
        "proposed_text": "x - 1",
        "rationale": "r",
        "page_quote": "Use the latest snapshot.",
        "aligns_with": "guide:g",
        "evidence": [],
    }
    assert (
        prs.open_proposal_pr(
            Repo(tmp_path), "o/r", p, str, dry_run_dir=str(tmp_path / "out")
        )
        == 0
    )
    body = (tmp_path / "out/proposal-p1/pr.md").read_text()
    assert body.startswith("# eval(e): follow guide:g")
    assert "> Use the latest snapshot." in body and "published" in body
    assert (
        "where d = x - 1"
        in (tmp_path / "out/proposal-p1/files/shared/evals/e.yaml").read_text()
    )


def test_link_keeps_an_indented_depends_on_list():
    f = {"path": "a.md", "kind": "depends_on", "references": "guide:c", "text": "x"}
    for fm, want in (
        ("depends_on:\n  - guide:b\n", "depends_on:\n  - guide:b\n  - guide:c\n"),
        ("depends_on:\n- guide:b\n", "depends_on:\n- guide:b\n- guide:c\n"),
    ):
        page = f"---\nid: guide:a\ntype: Guide\n{fm}---\n\n# A\n"
        files = R.render([f], lambda p, page=page: page)
        assert want in files["a.md"], files["a.md"]
        assert all(
            c["pass"]
            for x in R.validate(files, lambda p, page=page: page)
            for c in x["checks"]
        )


def test_a_dry_run_proposal_whose_text_moved_is_an_error(tmp_path):
    (tmp_path / "shared/evals").mkdir(parents=True)
    (tmp_path / "shared/evals/e.yaml").write_text("id: eval:e\nquestion: Q?\n")
    p = {
        "id": "p1",
        "page": "eval:e",
        "path": "shared/evals/e.yaml",
        "change_kind": "align eval",
        "target_rule": "question follows guide:g",
        "current_text": "gone",
        "proposed_text": "x",
        "rationale": "r",
        "page_quote": "q",
        "aligns_with": "guide:g",
        "evidence": [],
    }
    with pytest.raises(ValueError, match="no longer appears"):
        prs.open_proposal_pr(
            Repo(tmp_path), "o/r", p, str, dry_run_dir=str(tmp_path / "o")
        )


def test_link_into_a_depends_on_with_no_value_passes_checks():
    f = {"path": "a.md", "kind": "depends_on", "references": "guide:c", "text": "x"}
    page = "---\nid: guide:a\ntype: Guide\ndepends_on:\n---\n\n# A\n"
    files = R.render([f], lambda p: page)
    assert "- guide:c" in files["a.md"]
    assert all(
        c["pass"] for x in R.validate(files, lambda p: page) for c in x["checks"]
    )


def test_the_evidence_comment_finds_a_link_at_its_lists_indent():
    f = {"path": "a.md", "kind": "depends_on", "references": "guide:c", "text": "x"}
    lines = ["---", "depends_on:", "  - guide:b", "  - guide:c", "---"]
    assert prs._line_of(f, lines) == 3


def test_a_proposal_whose_text_moved_is_an_error_before_any_git(tmp_path):
    (tmp_path / "e.yaml").write_text("id: eval:e\nquestion: Q?\n")
    p = {"id": "p1", "path": "e.yaml", "current_text": "gone", "proposed_text": "x"}
    with pytest.raises(ValueError, match="no longer appears"):
        prs.open_proposal_pr(Repo(tmp_path), "o/r", {**p, "page": "eval:e"}, str)
