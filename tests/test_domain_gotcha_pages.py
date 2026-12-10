# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Domain and gotcha pages are published as documents agents read, so ctx test counts them as changed context: the
evals in their domain run, and a change no eval covers says so rather than that it changes no context page. ctx
test, its dry run and ctx status select by one rule: an eval's or gotcha's domain is its declared `domain:`, else
its folder's."""

import asyncio
import json

from click.testing import CliRunner
from conftest import git

from datahub_context import plugins as pl
from datahub_context import status
from datahub_context.answer import runner
from datahub_context.answer import selection as sel
from datahub_context.builtin.judges import SqlMatchJudge
from datahub_context.cli import main
from datahub_context.pages import Repo
from datahub_context.starters import domain_body, gotchas_body

GOTCHAS = "---\nid: gotchas:marketing\ntype: Gotcha\ntitle: Marketing gotchas\n{extra}---\n\n{text}\n"
DOMAIN = "---\nid: domain:marketing\ntype: Domain\ntitle: Marketing\nowners: [human:ana]\n---\n\n{text}\n"
EVAL = (
    "id: eval:{name}\nquestion: How many new accounts per channel?\ncovers: [table:db.s.{table}]\ntier: locked\n"
    "owners: [human:ana]\ngrading: query\nsnapshot_date: 2026-01-01\n{extra}"
    "reference_query: select channel, count(*) from db.s.{table} group by channel\n"
)
GOTCHA_PATH = "domains/marketing/gotchas.md"


def _gotchas(text: str, extra: str = "domain: domain:marketing\n") -> str:
    return GOTCHAS.format(extra=extra, text=text)


def _eval(name: str, table: str, extra: str = "") -> str:
    return EVAL.format(name=name, table=table, extra=extra)


def _change(make_repo, files: dict[str, str], changes: dict[str, str] | None = None):
    """A repo with the starter domain pages and `files` on main, then a commit writing them (and `changes`)."""
    repo = make_repo(
        {
            "domains/marketing/domain.md": DOMAIN.format(text=domain_body("Marketing")),
            GOTCHA_PATH: _gotchas(gotchas_body("Marketing")),
            **files,
        }
    )
    base = git(repo, "rev-parse", "HEAD").strip()
    written = {
        GOTCHA_PATH: _gotchas(
            "# Marketing gotchas\n\n- Channel names are case sensitive."
        ),
        "domains/marketing/domain.md": DOMAIN.format(
            text="# Marketing\n\nCampaigns and attribution."
        ),
        **(changes or {}),
    }
    for rel, text in written.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "write the domain pages")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def _ctx_test_selects(repo, base: str, head: str) -> list[str]:
    g = sel.Git(repo)
    tables = {
        t for info in sel.touched_pages(g, base, head).values() for t in info["tables"]
    }
    evals, _ = sel.affected_evals(g, base, head, tables)
    return [e["id"] for e in sel.ranked(evals, sel.touched_pages(g, base, head))]


def _dry_run(repo, base: str, head: str) -> dict:
    run = CliRunner().invoke(
        main,
        [
            "test",
            "-C",
            str(repo),
            "--base",
            base,
            "--head",
            head,
            "--dry-run",
            "--json",
        ],
    )
    assert run.exit_code == 0, run.output
    return json.loads(run.output)["plan"]


def _status_selects(repo, base: str, head: str) -> list[str]:
    r = Repo(repo, ref=head)
    changed = r.changed(base)
    return status.affected_evals(r.pages(), status.seen_changes(r, base, changed), r)


def test_domain_and_gotcha_pages_are_changed_context_pages(make_repo):
    repo, base, head = _change(make_repo, {})
    assert sel.touched_pages(sel.Git(repo), base, head) == {
        "domains/marketing/domain.md": {
            "id": "domain:marketing",
            "kind": "domain",
            "tables": ["domain:marketing"],
        },
        GOTCHA_PATH: {
            "id": "gotchas:marketing",
            "kind": "gotcha",
            "tables": ["gotchas:marketing", "domain:marketing"],
        },
    }


def test_a_gotcha_only_change_selects_the_same_evals_in_ctx_test_its_dry_run_and_ctx_status(
    make_repo,
):
    repo, base, head = _change(
        make_repo,
        {
            "domains/marketing/evals/channels.yaml": _eval("channels", "campaigns"),
            "domains/growth/evals/events.yaml": _eval("events", "events"),
        },
    )
    assert _ctx_test_selects(repo, base, head) == ["eval:channels"]
    plan = _dry_run(repo, base, head)
    assert plan["evals"] == ["eval:channels"] and not plan["baseline"]
    assert _status_selects(repo, base, head) == ["eval:channels"]


def test_an_eval_that_declares_its_domain_is_selected_wherever_it_lives(make_repo):
    repo, base, head = _change(
        make_repo,
        {
            "shared/evals/channels.yaml": _eval(
                "channels", "campaigns", "domain: domain:marketing\n"
            ),
            "shared/evals/other.yaml": _eval("other", "events"),
        },
    )
    assert _ctx_test_selects(repo, base, head) == ["eval:channels"]
    assert _dry_run(repo, base, head)["evals"] == ["eval:channels"]
    assert _status_selects(repo, base, head) == ["eval:channels"]


def test_a_gotcha_and_an_eval_in_one_change_is_not_an_eval_only_baseline(make_repo):
    repo, base, head = _change(
        make_repo,
        {},
        {"domains/marketing/evals/channels.yaml": _eval("channels", "campaigns")},
    )
    plan = _dry_run(repo, base, head)
    assert not plan["baseline"] and plan["evals"] == ["eval:channels"]
    assert _ctx_test_selects(repo, base, head) == ["eval:channels"]


def test_a_gotcha_with_no_domain_takes_its_folder(make_repo):
    repo, base, head = _change(
        make_repo,
        {"domains/marketing/evals/channels.yaml": _eval("channels", "campaigns")},
        {GOTCHA_PATH: _gotchas("- Channel names are case sensitive.", extra="")},
    )
    assert (
        "domain:marketing"
        in sel.touched_pages(sel.Git(repo), base, head)[GOTCHA_PATH]["tables"]
    )
    assert _ctx_test_selects(repo, base, head) == ["eval:channels"]
    assert _status_selects(repo, base, head) == ["eval:channels"]


def test_a_nested_undeclared_domain_maps_the_gotcha_and_its_evals_alike(make_repo):
    nested, close = (
        "domains/finance/revenue/gotchas.md",
        "domains/finance/revenue/evals/close.yaml",
    )
    repo, base, head = _change(
        make_repo,
        {close: _eval("close", "ledger")},
        {
            nested: _gotchas("- Close runs on day 3.", extra="").replace(
                "gotchas:marketing", "gotchas:revenue"
            )
        },
    )
    g = sel.Git(repo)
    domain = sel.touched_pages(g, base, head)[nested]["tables"][1]
    assert domain in sel.eval_covers(sel.eval_at(g, head, close) or {}, close)
    assert "eval:close" in _ctx_test_selects(repo, base, head)
    assert "eval:close" in _status_selects(repo, base, head)


def test_evals_that_also_cover_a_table_the_gotcha_names_run_first(make_repo):
    covers = "domain: domain:marketing\ncovers: [table:db.s.events]\n"
    repo, base, head = _change(
        make_repo,
        {
            "domains/marketing/evals/a_channels.yaml": _eval("a_channels", "campaigns"),
            "domains/marketing/evals/z_events.yaml": _eval("z_events", "events"),
        },
        {GOTCHA_PATH: _gotchas("- Events arrive late.", extra=covers)},
    )
    assert _ctx_test_selects(repo, base, head) == ["eval:z_events", "eval:a_channels"]
    assert _dry_run(repo, base, head)["evals"] == ["eval:z_events", "eval:a_channels"]


def test_a_starter_page_is_served_as_none_on_the_side_that_still_has_it(make_repo):
    """Deploy holds init's starter text back (UNPUBLISHED): main's side sees what production sees, no page."""
    repo, base, head = _change(make_repo, {})
    g = sel.Git(repo)
    pages = sel.touched_pages(g, base, head)
    urns = {p: f"urn:li:document:{i}" for i, p in enumerate(pages)}
    main_side = {v.path: v.body for v in runner.arm_pages(g, base, pages, urns)}
    pr_side = {v.path: v.body for v in runner.arm_pages(g, head, pages, urns)}
    assert main_side == dict.fromkeys(pages)
    assert all(pr_side.values())


class _NeverAsked(pl.EvalHarness):
    name = "never"

    async def start(self, run: pl.SessionContext) -> pl.Session:
        raise AssertionError("no eval covers the change, so no session starts")


def test_a_change_to_pages_no_eval_covers_says_so(make_repo, tmp_path):
    repo, base, head = _change(
        make_repo, {"domains/growth/evals/events.yaml": _eval("events", "events")}
    )
    plugins = runner.Plugins(_NeverAsked(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    code = asyncio.run(
        runner.run(repo, plugins, runner.Options(base=base, head=head), out)
    )
    summary = (out / "summary.md").read_text()
    assert code == 0 and "## ctx test report · ➖ Not checked" in summary
    assert "This PR changes 2 context pages no eval covers, so no eval ran" in summary
    assert "domain:marketing, gotchas:marketing" in summary
    assert "changes no context page" not in summary
