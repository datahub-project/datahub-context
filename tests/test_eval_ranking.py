# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""When a change affects more evals than the cap, ctx test runs the highest ranked (SPEC §8.1 step 2): locked, then
evals the change adds or edits, then one per changed page, then the most shared ids, then the riskiest on main,
then by id. The cap comes from ctx.yaml `test.max_evals`, `--max-evals`, or none with `--all-evals`."""

import json
from importlib import resources

import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import plugins as pl
from datahub_context.answer import runner
from datahub_context.answer import selection as sel
from datahub_context.cli import capped_help, main

C = sel.Candidate


def _order(cands, recent=None):
    return [c.id for c, _ in sel.rank_evals(cands, recent)]


def test_locked_then_fresh_then_one_per_page_then_overlap_then_id():
    cands = [
        C("eval:a", "candidate", 3, frozenset({"guide:x"})),
        C("eval:b", "candidate", 1, frozenset({"guide:y"})),
        C("eval:c", "candidate", 1, frozenset({"guide:x"}), "new"),
        C("eval:d", "locked", 1, frozenset({"guide:x"})),
        C("eval:e", "candidate", 1, frozenset({"guide:x"})),
    ]
    # d locked; c new; then b, the first for guide:y, before a, which shares more ids but adds no page; e last.
    assert _order(cands) == ["eval:d", "eval:c", "eval:b", "eval:a", "eval:e"]


def test_every_changed_page_gets_an_eval_before_any_gets_a_second():
    # Twelve new evals over two pages, alphabetically all on one: the first two picks cover both pages.
    cands = [
        C(f"eval:faq-{i:02}", None, 1, frozenset({"guide:faq"}), "new")
        for i in range(10)
    ]
    cands += [
        C(f"eval:pitch-{i}", None, 1, frozenset({"guide:pitch"}), "new")
        for i in range(2)
    ]
    top = _order(cands)[:2]
    assert top == ["eval:faq-00", "eval:pitch-0"]


def test_recent_failures_and_flips_break_ties_but_never_outrank_the_repo_signals():
    cands = [
        C("eval:a", None, 1, frozenset({"guide:x"})),
        C("eval:b", None, 1, frozenset({"guide:x"})),
        C("eval:c", None, 1, frozenset({"guide:x"})),
        C("eval:d", None, 2, frozenset({"guide:x"})),
    ]
    recent = {
        "eval:b": ["PASS", "FAIL", "PASS"],
        "eval:c": ["FAIL", "PASS"],
        "eval:a": ["PASS", "PASS"],
    }
    # d shares more ids, so it leads even though it has no history; then c (failed last), b (flipped), a.
    assert _order(cands, recent) == ["eval:d", "eval:c", "eval:b", "eval:a"]


def test_each_eval_says_why_it_ranks_where_it_does():
    ranked = sel.rank_evals(
        [
            C("eval:a", "locked", 2, frozenset({"guide:x"}), "edited"),
            C("eval:b", None, 1, frozenset({"guide:x"})),
        ],
        {"eval:b": ["ERROR"]},
    )
    why = {c.id: w for c, w in ranked}
    assert why["eval:a"] == [
        "locked",
        "edited in this change",
        "first eval for `guide:x`",
        "shares 2 ids with the change",
    ]
    assert why["eval:b"] == ["shares 1 id with the change", "errored on main last run"]


def test_the_cap_comes_from_the_flag_then_ctx_yaml_then_six():
    opts = runner.Options(base="a", head="b")
    assert runner.max_evals_for(opts, {}) == 6
    assert runner.max_evals_for(opts, {"test": {"max_evals": 12}}) == 12
    assert runner.max_evals_for(opts, {"test": {"max_evals": "lots"}}) == 6
    assert runner.max_evals_for(opts, {"test": {"max_evals": True}}) == 6
    assert (
        runner.max_evals_for(
            runner.Options(base="a", head="b", max_evals=2), {"test": {"max_evals": 12}}
        )
        == 2
    )
    assert (
        runner.max_evals_for(
            runner.Options(base="a", head="b", all_evals=True, max_evals=2), {}
        )
        is None
    )


class _Harness(pl.EvalHarness):
    name = "t"

    def __init__(self, fn):
        self.fn = fn

    def recent_results(self, target, urns):
        return self.fn(urns)


def test_recent_results_are_asked_for_published_evals_only_and_a_failure_drops_them():
    evals = [
        {"id": "eval:pub", "urn": "urn:li:eval:1", "local": None},
        {
            "id": "eval:new",
            "urn": "urn:li:eval:local-new",
            "local": {"urn": "urn:li:eval:local-new"},
        },
    ]
    asked = []

    def fine(urns):
        asked.append(urns)
        return {"urn:li:eval:1": ["FAIL"], "urn:li:eval:other": ["PASS"]}

    logs: list[str] = []
    plugins = runner.Plugins(harness=_Harness(fine), harness_target=pl.Target())
    assert runner.recent_results(plugins, evals, logs.append) == {"eval:pub": ["FAIL"]}
    assert asked == [["urn:li:eval:1"]]

    def broken(urns):
        raise RuntimeError("tenant down")

    plugins = runner.Plugins(harness=_Harness(broken), harness_target=pl.Target())
    assert runner.recent_results(plugins, evals, logs.append) == {}
    assert "ranking without them" in logs[-1]


GUIDE = (
    "---\nid: guide:{n}\ntype: Guide\ntitle: {n}\nowners: [human:ana]\n---\n\n{body}\n"
)
EVAL = (
    "id: eval:{n}\nquestion: What about {n}?\ncovers: [guide:{g}]\ntier: candidate\nowners: [human:ana]\n"
    "grading: answer\nsnapshot_date: 2026-01-01\nreference: About {n}.\n"
)


def _repo(make_repo, cfg_extra: str = ""):
    repo = make_repo(
        {
            "shared/guides/faq.md": GUIDE.format(n="faq", body="Old."),
            "shared/guides/pitch.md": GUIDE.format(n="pitch", body="Old."),
            **({"ctx.yaml": cfg_extra} if cfg_extra else {}),
        }
    )
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "shared/guides/faq.md").write_text(GUIDE.format(n="faq", body="New."))
    (repo / "shared/guides/pitch.md").write_text(GUIDE.format(n="pitch", body="New."))
    for i in range(4):
        (repo / f"shared/evals/faq-{i}.yaml").parent.mkdir(parents=True, exist_ok=True)
        (repo / f"shared/evals/faq-{i}.yaml").write_text(
            EVAL.format(n=f"faq-{i}", g="faq")
        )
    (repo / "shared/evals/pitch-0.yaml").write_text(EVAL.format(n="pitch-0", g="pitch"))
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def _plan(repo, base, head, *flags):
    args = [
        "test",
        "-C",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--dry-run",
        "--json",
        *flags,
    ]
    run = CliRunner().invoke(main, args)
    assert run.exit_code == 0, run.output
    return json.loads(run.output)["plan"]


def test_the_dry_run_ranks_names_who_was_left_out_and_takes_the_cap_from_ctx_yaml(
    make_repo,
):
    repo, base, head = _repo(make_repo, "test:\n  max_evals: 2\n")
    plan = _plan(repo, base, head)
    # Both pages get an eval before faq gets a second.
    assert plan["evals"] == ["eval:faq-0", "eval:pitch-0"]
    assert plan["left_out"] == ["eval:faq-1", "eval:faq-2", "eval:faq-3"]
    assert plan["why"]["eval:pitch-0"][:2] == [
        "new in this change",
        "first eval for `guide:pitch`",
    ]
    assert _plan(repo, base, head, "--max-evals", "3")["evals"][-1] == "eval:faq-1"
    assert len(_plan(repo, base, head, "--all-evals")["evals"]) == 5


def test_the_dry_run_and_ctx_test_rank_alike(make_repo):
    repo, base, head = _repo(make_repo)
    g = sel.Git(repo)
    pages = sel.touched_pages(g, base, head)
    tables = {t for info in pages.values() for t in info["tables"]}
    evals, _ = sel.affected_evals(g, base, head, tables)
    assert [e["id"] for e in sel.ranked(evals, pages)] == _plan(
        repo, base, head, "--all-evals"
    )["evals"]


def test_the_ci_workflow_runs_every_eval_under_the_all_evals_label():
    wf = (
        resources.files("datahub_context")
        .joinpath("templates/ctx-test.yml")
        .read_text()
    )
    assert "github.event.label.name == 'ctx:all-evals'" in wf
    assert "contains(github.event.pull_request.labels.*.name, 'ctx:all-evals')" in wf
    assert "all=(--all-evals)" in wf
    assert 'CTX_ALL_EVALS_LABEL: "1"' in wf


def test_a_change_cannot_raise_its_own_cap(make_repo):
    repo, base, _ = _repo(make_repo, "test:\n  max_evals: 2\n")
    (repo / "ctx.yaml").write_text("test:\n  max_evals: 50\n")
    git(repo, "commit", "-qam", "raise the cap")
    head = git(repo, "rev-parse", "HEAD").strip()
    assert len(_plan(repo, base, head)["evals"]) == 2


def test_a_cap_below_one_is_refused_or_ignored(make_repo):
    repo, base, head = _repo(make_repo, "test:\n  max_evals: 0\n")
    assert (
        len(_plan(repo, base, head)["evals"]) == 5
    )  # 0 counts as unset: the default 6
    args = [
        "test",
        "-C",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--dry-run",
        "--max-evals",
        "0",
    ]
    assert CliRunner().invoke(main, args).exit_code == 2


def test_an_async_or_odd_recent_results_never_stops_the_run():
    evals = [{"id": "eval:pub", "urn": "urn:li:eval:1", "local": None}]

    class Async(pl.EvalHarness):
        name = "a"

        async def recent_results(self, target, urns):  # type: ignore[override]
            return {}

    logs: list[str] = []
    for h in (Async(), _Harness(lambda urns: ["FAIL"])):
        plugins = runner.Plugins(harness=h, harness_target=pl.Target())
        assert runner.recent_results(plugins, evals, logs.append) == {}
    assert len(logs) == 2 and all("ranking without them" in m for m in logs)


def test_selected_evals_rank_alike_in_ctx_test_and_its_dry_run(make_repo, tmp_path):
    repo, base, head = _repo(make_repo)
    (repo / "shared/evals/other.yaml").write_text(
        EVAL.format(n="other", g="nothing-changed").replace(
            "tier: candidate", "tier: locked"
        )
    )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "an unrelated locked eval")
    head = git(repo, "rev-parse", "HEAD").strip()
    pick = tmp_path / "select.json"
    pick.write_text(json.dumps({"evals": ["eval:other"]}))
    g = sel.Git(repo)
    pages = sel.touched_pages(g, base, head)
    tables = {t for info in pages.values() for t in info["tables"]}
    evals, _ = sel.affected_evals(g, base, head, tables, also={"eval:other"})
    order = [e["id"] for e in sel.ranked(evals, pages)]
    assert order[0] == "eval:other"  # locked and new
    assert (
        _plan(repo, base, head, "--all-evals", "--select", str(pick))["evals"] == order
    )


def test_a_reformatted_eval_is_not_edited_in_ctx_test_or_its_dry_run(make_repo):
    repo, base, _ = _repo(make_repo)
    # On main now: faq-1 exists. A change that edits the faq page and only reorders faq-1's keys.
    git(repo, "checkout", "-q", "-b", "next")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "shared/guides/faq.md").write_text(GUIDE.format(n="faq", body="Newer."))
    lines = EVAL.format(n="faq-1", g="faq").splitlines()
    (repo / "shared/evals/faq-1.yaml").write_text("\n".join(reversed(lines)) + "\n")
    git(repo, "commit", "-qam", "reword faq, reorder an eval")
    head = git(repo, "rev-parse", "HEAD").strip()
    g = sel.Git(repo)
    pages = sel.touched_pages(g, base, head)
    tables = {t for info in pages.values() for t in info["tables"]}
    evals, _ = sel.affected_evals(g, base, head, tables)
    why = {e["id"]: e["why"] for e in sel.ranked(evals, pages)}
    assert not any("edited" in w for w in why["eval:faq-1"])
    assert not any(
        "edited" in w
        for w in _plan(repo, base, head, "--all-evals")["why"]["eval:faq-1"]
    )


def test_an_eval_only_change_runs_every_changed_eval_as_a_baseline_uncapped(make_repo):
    repo = make_repo(
        {
            "shared/guides/faq.md": GUIDE.format(n="faq", body="Old."),
            "ctx.yaml": "test:\n  max_evals: 1\n",
        }
    )
    base = git(repo, "rev-parse", "HEAD").strip()
    for i in range(3):
        (repo / f"shared/evals/faq-{i}.yaml").parent.mkdir(parents=True, exist_ok=True)
        (repo / f"shared/evals/faq-{i}.yaml").write_text(
            EVAL.format(n=f"faq-{i}", g="faq")
        )
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "evals only")
    plan = _plan(repo, base, git(repo, "rev-parse", "HEAD").strip())
    assert plan["baseline"] and len(plan["evals"]) == 3 and not plan["left_out"]


def test_a_capped_run_teaches_how_to_run_the_rest():
    lines = capped_help(6, 8, ["eval:x", "eval:y"])
    assert "ran 6 of 8" in lines[0] and "not run: eval:x, eval:y" in lines[0]
    assert "ctx test --all-evals" in lines[1] and "ctx:all-evals label" in lines[1]
    assert "test.max_evals" in lines[2]


def test_a_malformed_ctx_yaml_at_the_merge_base_means_the_default_cap(make_repo):
    from datahub_context import status
    from datahub_context.pages import Repo

    # Broken on main; the change fixes it.
    repo, base, _ = _repo(make_repo, "test: [unclosed\n")
    (repo / "ctx.yaml").write_text("test:\n  max_evals: 50\n")
    git(repo, "commit", "-qam", "fix ctx.yaml")
    head = git(repo, "rev-parse", "HEAD").strip()
    assert status.config_at_merge_base(Repo(repo, ref=head), base) == {}
    assert sel.config_max_evals(["not", "a", "mapping"]) == 6  # type: ignore[arg-type]
    assert len(_plan(repo, base, head)["evals"]) == 5


def test_upgrade_moves_a_workflow_max_evals_into_ctx_yaml(tmp_path):
    from datahub_context import migrate

    wf = tmp_path / "ctx-test.yml"
    wf.write_text("run: ctx test --repo . --max-evals 10 --report github\n")
    cfg = tmp_path / "ctx.yaml"
    cfg.write_text("profile:\n  name: context-as-code\n")
    assert "test.max_evals: 10" in (migrate._carry_eval_cap(wf, cfg) or "")
    assert yaml.safe_load(cfg.read_text())["test"] == {"max_evals": 10}
    assert (
        migrate._carry_eval_cap(wf, cfg) is None
    )  # ctx.yaml already says; nothing twice
