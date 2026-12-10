# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`write_back` and the deploy hooks (`ctx.deploy_hooks`): the setting's validation, the entry point, and when
`ctx deploy` runs hooks, refuses to run without one, and fails on one."""

import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from datahub_context import deploy as dp
from datahub_context import deploy_hooks as dh
from datahub_context import lifecycle as lc
from datahub_context import plugins as pl
from datahub_context import write_back as wb
from datahub_context.cli import main
from datahub_context.identity import file_urn
from datahub_context.lint import lint

REAL = pl._entry_points
WRITE_BACK = '{okf: true, write_back: {mode: pull_request, schedule: "0 * * * *"}}'


class EP:
    def __init__(self, name: str, obj, dist: str = "example-plugin"):
        self.name, self._obj, self.value = name, obj, f"example_plugin:{name}"
        self.dist = SimpleNamespace(name=dist, version="1.0")

    def load(self):
        if isinstance(self._obj, Exception):
            raise self._obj
        return self._obj


@pytest.fixture
def hooks(monkeypatch):
    """Deploy hooks to install (no other plugin changes)."""
    extra: list = []

    def eps(group: str):
        return extra if group == "ctx.deploy_hooks" else REAL(group)

    monkeypatch.setattr(pl, "_entry_points", eps)
    return extra


class Recorder(pl.DeployHook):
    """Records what it was given, and whether the pages were published by then."""

    name = "recorder"
    needs_token = True
    handles = frozenset({"write_back"})
    seen: list = []
    published: list = []

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        Recorder.seen.append(ctx)
        verb = "would " if ctx.dry_run else ""
        if ctx.write_back is None:
            return pl.DeployHookResult()
        return pl.DeployHookResult(
            [f"{verb}schedule write-back ({ctx.write_back['mode']})"],
            ["the GitHub App connection was not checked"],
        )


@pytest.fixture(autouse=True)
def _reset():
    Recorder.seen, Recorder.published = [], []


# ---------------------------------------------------------------- the setting


def test_write_back_settings_fill_in_the_defaults():
    assert wb.settings({}) is None
    assert wb.settings({"write_back": False}) is None
    assert wb.settings({"okf": True, "write_back": True}) == {
        "mode": "pull_request",
        "schedule": "0 * * * *",
        "timezone": "UTC",
        "app": "datahub-cloud-app",
    }
    got = wb.settings(
        {
            "write_back": {
                "mode": "direct_commit",
                "schedule": "*/15  * * * *",
                "connection": "urn:li:dataHubConnection:gh",
                "app": "example-datahub-app",
            }
        }
    )
    assert got == {
        "mode": "direct_commit",
        "schedule": "*/15 * * * *",
        "timezone": "UTC",
        "app": "example-datahub-app",
        "connection": "urn:li:dataHubConnection:gh",
    }


@pytest.mark.parametrize(
    ("write_back", "problem"),
    [
        ("nightly", "must be a mapping"),
        (
            {"mode": "merge"},
            "'merge' is not one of pull_request, direct_commit, proposals",
        ),
        ({"schedule": "hourly"}, "it has 1 fields, not 5"),
        ({"schedule": "0 * * * * *"}, "it has 6 fields"),
        ({"schedule": "0 * * * $"}, "'$' is not a cron field"),
        ({"schedule": ""}, "must be a cron expression"),
        ({"connection": "github"}, "is not a connection URN"),
        ({"app": "DataHub App"}, "is not a GitHub App's slug"),
        ({"app": "datahub-cloud-app[bot]"}, "is not a GitHub App's slug"),
        ({"branch": "main"}, "branch: unknown setting"),
    ],
)
def test_write_back_problems(write_back, problem):
    found = wb.problems({"okf": True, "write_back": write_back})
    assert any(problem in p for p in found), found


def test_proposals_is_a_write_back_mode_but_not_the_default():
    assert wb.problems({"okf": True, "write_back": {"mode": "proposals"}}) == []
    assert wb.settings({"write_back": {"mode": "proposals"}})["mode"] == "proposals"
    assert wb.settings({"write_back": True})["mode"] == "pull_request"


def test_write_back_needs_okf():
    assert wb.problems({"okf": False, "write_back": True}) == [
        "publish.targets.datahub.write_back: needs OKF on (remove okf: false from the datahub target), or "
        "write-back drops each page's frontmatter"
    ]
    assert (
        wb.problems({"write_back": True}) == []
    )  # OKF is on unless the target turns it off
    assert wb.problems({"okf": True, "write_back": {"mode": "direct_commit"}}) == []
    assert wb.problems({"write_back": False}) == []
    assert wb.problems(None) == []


def test_ctx_check_reports_an_invalid_write_back(make_repo):
    repo = make_repo(
        {
            "ctx.yaml": "publish:\n  targets:\n  - datahub: {okf: true, write_back: {mode: merge}}\n"
        }
    )
    r = CliRunner().invoke(main, ["check", "-C", str(repo), "--json"])
    found = [f for f in json.loads(r.output)["findings"] if f["rule"] == "DPL002"]
    assert r.exit_code == 1 and len(found) == 1
    assert "write_back.mode: 'merge'" in found[0]["message"]
    assert found[0]["docs"] == "ctx explain DPL002"
    # The bare string `datahub` has no settings to check.
    assert not [
        f
        for f in lint([], config={"publish": {"targets": ["datahub"]}})
        if f.rule == "DPL002"
    ]


# ---------------------------------------------------------------- the entry point


def test_deploy_hooks_load_and_are_listed(hooks, tmp_path):
    class NoRun:
        api = pl.API

    hooks += [EP("recorder", Recorder), EP("norun", NoRun)]
    found = {f.name: f for f in pl.discover("deploy_hook")}
    assert found["recorder"].ok and "no run() method" in found["norun"].error
    env = {"HOME": str(tmp_path), "DATAHUB_GMS_URL": ""}
    doc = json.loads(CliRunner().invoke(main, ["plugins", "--json"], env=env).stdout)
    rows = {r["name"]: r for r in doc["plugins"]["deploy_hook"]}
    assert rows["recorder"]["handles"] == ["write_back"]
    assert rows["norun"]["error"]
    text = CliRunner().invoke(main, ["plugins"], env=env).stdout
    assert "deploy hooks (ctx.deploy_hooks):" in text
    assert "recorder (example-plugin 1.0) (handles write_back): ok" in text


def test_unhandled_settings():
    class Down(Recorder):
        name = "down"

        def available(self, target: pl.Target) -> str | None:
            return "this DataHub has no ingestion"

    def loaded(obj, error=None):
        return pl.Loaded(
            "deploy_hook", obj.name, obj=None if error else obj, error=error
        )

    target = {"okf": True, "write_back": True}
    assert dh.unhandled({}, [], None, None) is None
    assert "write_back needs DataHub Cloud" in dh.unhandled(target, [], None, None)
    broken = dh.unhandled(target, [loaded(Recorder(), error="boom")], None, None)
    assert "failed to load: recorder" in broken and "boom" in broken
    down = dh.unhandled(target, [loaded(Down())], "u", "t")
    assert "no deploy hook that handles it can run here" in down
    assert "this DataHub has no ingestion" in down
    assert dh.unhandled(target, [loaded(Down()), loaded(Recorder())], "u", "t") is None


def test_hooks_get_the_token_and_graph_only_if_they_need_them():
    class Plain(pl.DeployHook):
        name = "plain"

        def run(self, ctx):
            Recorder.seen.append(ctx)
            return None

    class Raises(pl.DeployHook):
        name = "raises"

        def run(self, ctx):
            raise ValueError("bad")

    base = pl.DeployContext(
        Path("."), "example-org/analytics", "main", "abc", "", {}, False
    )
    found = [
        pl.Loaded("deploy_hook", "plain", obj=Plain()),
        pl.Loaded("deploy_hook", "raises", obj=Raises()),
        pl.Loaded("deploy_hook", "gone", error="boom"),
    ]
    graph = object()
    out = {o.name: o for o in dh.run(found, base, "http://x", "t", graph)}
    assert Recorder.seen[0].graph is None and Recorder.seen[0].datahub.token is None
    assert Recorder.seen[0].datahub.url == "http://x"
    assert out["raises"].error == "ValueError: bad" and not out["raises"].environment
    assert out["gone"].skipped == "failed to load: boom"
    assert out["plain"].as_json()["ok"] and not out["plain"].as_json()["changed"]


# ---------------------------------------------------------------- ctx deploy


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path, target: str = WRITE_BACK, prefix: str = "") -> Path:
    root = tmp_path / "repo"
    ctx_root = root / prefix
    (ctx_root / ".ctx").mkdir(parents=True)
    (ctx_root / "ctx.yaml").write_text(
        f"project: t\npublish:\n  targets:\n  - datahub: {target}\n"
    )
    (ctx_root / ".ctx/datahub.yaml").write_text(
        "version: 1\npublish:\n  repo: example-org/analytics\npages: {}\n"
    )
    (ctx_root / "shared/guides").mkdir(parents=True)
    (ctx_root / "shared/guides/g.md").write_text(
        "---\nid: guide:g\ntype: Guide\ntitle: G\n---\n\nSay x.\n"
    )
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "i")
    return root


def _deploy(
    monkeypatch,
    root,
    *args,
    failures=False,
    root_opt=None,
    sink_failures=(),
    gql=None,
    recipes=None,
    ci=False,
    chatter=None,
):
    """`ctx deploy` with the pipeline faked; returns the result and whether the pipeline ran. `recipes` collects
    the recipe each pipeline was created with; `ci`: in GitHub Actions."""
    pytest.importorskip("datahub.ingestion.run.pipeline")
    import datahub.ingestion.graph.client as client
    import datahub.ingestion.run.pipeline as pipeline

    from datahub_context import integrations

    ran: list = []
    report = SimpleNamespace(
        files_processed=1,
        folders_processed=1,
        files_skipped_unchanged=0,
        files_skipped=0,
    )
    source = SimpleNamespace(
        get_report=lambda: report, drift=dp.Drift(), lifecycle=lc.Report()
    )
    sink = SimpleNamespace(
        get_report=lambda: SimpleNamespace(
            total_records_written=3, failures=list(sink_failures)
        )
    )

    def run():
        ran.append("pipeline")
        Recorder.published.append(True)
        if chatter:  # what DataHub's pipeline prints on stdout while it runs
            print(chatter)

    fake = SimpleNamespace(
        run=run, source=source, sink=sink, has_failures=lambda: failures
    )
    graph = SimpleNamespace(name="graph", **({"execute_graphql": gql} if gql else {}))
    monkeypatch.setattr(
        integrations, "datahub_credentials", lambda *_: ("http://x", "t")
    )
    monkeypatch.setattr(client, "DataHubGraph", lambda *_a, **_k: graph)

    def create(rec, *_a, **_k):
        if recipes is not None:
            recipes.append(rec)
        return fake

    monkeypatch.setattr(pipeline.Pipeline, "create", create)
    if ci:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    extra = ["--root", root_opt] if root_opt else []
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), *extra, *args])
    return r, ran, graph


def test_write_back_without_a_hook_fails_before_anything_is_written(
    monkeypatch, tmp_path, hooks
):
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path))
    assert r.exit_code == 3, r.output
    assert "write_back needs DataHub Cloud" in r.output
    assert not ran  # nothing published
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path / "j"), "--json")
    doc = json.loads(r.stdout)
    assert not doc["ok"] and "write_back needs DataHub Cloud" in doc["error"]


def test_with_json_the_pipeline_progress_goes_to_stderr(monkeypatch, tmp_path, hooks):
    """A deploy over a minute long printed the pipeline's progress report before the envelope."""
    r, ran, _ = _deploy(
        monkeypatch, _repo(tmp_path, "{}"), "--json", chatter="Cli report: {...}"
    )
    assert ran == ["pipeline"]
    assert json.loads(r.stdout)["command"] == "deploy"
    assert "Cli report" in r.stderr
    r, _, _ = _deploy(
        monkeypatch, _repo(tmp_path / "text", "{}"), chatter="Cli report: {...}"
    )
    assert "Cli report" in r.stdout  # without --json, as before


def test_in_github_actions_why_a_deploy_failed_is_an_error_annotation(
    monkeypatch, tmp_path, hooks
):
    """A rehearsal: the run's page said only "Process completed with exit code 3"; the reason was in the log."""
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path), ci=True)
    assert r.exit_code == 3 and not ran
    line = next(x for x in r.output.splitlines() if x.startswith("✗ not deployed: "))
    reason = line.removeprefix("✗ ")
    assert f"::error title=ctx deploy::{reason}" in r.output.splitlines()
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path / "local"))
    assert "::error" not in r.output


def test_an_invalid_write_back_is_a_usage_error(monkeypatch, tmp_path, hooks):
    hooks.append(EP("recorder", Recorder))
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path, "{okf: false, write_back: true}"))
    assert r.exit_code == 2 and "needs OKF on" in r.output and not ran


def test_hooks_run_after_the_pages_are_published(monkeypatch, tmp_path, hooks):
    hooks.append(EP("recorder", Recorder))
    root = _repo(tmp_path, prefix="context")
    r, ran, graph = _deploy(monkeypatch, root, "--branch", "trunk")
    assert r.exit_code == 0, r.output
    assert ran == ["pipeline"] and len(Recorder.seen) == 1
    ctx = Recorder.seen[0]
    assert Recorder.published  # the pages were published before the hook ran
    assert ctx.owner_repo == "example-org/analytics" and ctx.branch == "trunk"
    assert ctx.path_prefix == "context/" and not ctx.dry_run
    assert ctx.commit == _git(root, "rev-parse", "HEAD").strip()
    assert ctx.target["write_back"] == {"mode": "pull_request", "schedule": "0 * * * *"}
    assert ctx.graph is graph and ctx.datahub.token == "t"
    assert "deploy hook recorder: schedule write-back (pull_request)" in r.output
    assert (
        "! deploy hook recorder: the GitHub App connection was not checked" in r.output
    )


def test_hooks_get_each_page_s_document_and_whether_it_is_held_back(
    monkeypatch, tmp_path, hooks
):
    hooks.append(EP("recorder", Recorder))
    root = _repo(tmp_path, prefix="context")
    r, _, _ = _deploy(monkeypatch, root)
    assert r.exit_code == 0, r.output
    (doc,) = Recorder.seen[0].documents
    assert doc.path == "context/shared/guides/g.md"
    assert doc.urn == file_urn("example-org/analytics", "context/shared/guides/g.md")
    assert doc.published


def test_deployed_documents_mark_held_pages_and_prefer_the_source_s_urn():
    from datahub_context.cli import _deployed_documents

    graph = {
        "docs": {
            "a.md": {"urn": "urn:li:document:a"},
            "b.md": {
                "urn": "urn:li:document:b",
                "lifecycle": {"held": "status: draft"},
            },
            "c.md": {
                "urn": "urn:li:document:c",
                "lifecycle": {"held": "status: draft"},
            },
        }
    }
    source = SimpleNamespace(
        documents=[
            {"path": "a.md", "urn": "urn:li:document:moved", "kind": "page"},
            {"path": "", "urn": "urn:li:document:root", "kind": "root"},
        ]
    )
    life = lc.Report(kept_certified=["c.md"])
    got = {d.path: d for d in _deployed_documents(source, graph, life)}
    assert set(got) == {"a.md", "b.md", "c.md"}
    assert got["a.md"].urn == "urn:li:document:moved" and got["a.md"].published
    assert got["b.md"].held == "status: draft" and not got["b.md"].published
    assert got["c.md"].published  # held back, but certified by a person in DataHub


def test_a_dry_run_lets_hooks_report_what_they_would_do(monkeypatch, tmp_path, hooks):
    hooks.append(EP("recorder", Recorder))
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path), "--dry-run", "--json")
    doc = json.loads(r.stdout)
    assert r.exit_code == 0 and doc["ok"] and Recorder.seen[0].dry_run
    assert doc["hooks"] == [
        {
            "name": "recorder",
            "dist": "example-plugin",
            "ok": True,
            "changed": True,
            "actions": ["would schedule write-back (pull_request)"],
            "warnings": ["the GitHub App connection was not checked"],
            "error": None,
            "skipped": None,
        }
    ]
    assert "recorder: the GitHub App connection was not checked" in doc["warning"]


def test_hooks_run_without_write_back_so_they_can_remove_it(
    monkeypatch, tmp_path, hooks
):
    hooks.append(EP("recorder", Recorder))
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path, "{okf: true}"))
    assert r.exit_code == 0 and len(Recorder.seen) == 1
    assert Recorder.seen[0].write_back is None
    assert "deploy hook" not in r.output  # nothing to say


def test_a_failing_hook_fails_the_deploy_and_leaves_the_pages(
    monkeypatch, tmp_path, hooks
):
    class Denied(Recorder):
        name = "denied"

        def run(self, ctx):
            raise pl.DeployHookError(
                "the token cannot manage ingestion", environment=True
            )

    class Broken(Recorder):
        name = "broken"

        def run(self, ctx):
            raise RuntimeError("server said no")

    hooks.append(EP("denied", Denied))
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path))
    assert r.exit_code == 3 and ran == ["pipeline"]
    assert "failed after the pages (published:" in r.output
    assert "deploy hook denied: the token cannot manage ingestion" in r.output
    hooks[:] = [EP("broken", Broken)]
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path / "b"), "--json")
    doc = json.loads(r.stdout)
    assert r.exit_code == 1 and not doc["ok"]
    assert doc["error"] == "deploy hook broken: RuntimeError: server said no"
    assert doc["report"]["records_written"] == 3
    # The pages were written before the hook failed: this run published them.
    assert doc["published"] is True


def test_hooks_do_not_run_when_publishing_failed(monkeypatch, tmp_path, hooks):
    hooks.append(EP("recorder", Recorder))
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path), failures=True)
    assert r.exit_code == 1 and ran == ["pipeline"] and not Recorder.seen


def test_a_datahub_without_okf_says_to_upgrade(monkeypatch, tmp_path):
    rejected = {
        "error": "Unknown aspect okfProperties for entity document",
        "info": {"status": 400},
    }
    r, _, _ = _deploy(
        monkeypatch,
        _repo(tmp_path, "{}"),
        "--json",
        failures=True,
        sink_failures=[rejected],
    )
    doc = json.loads(r.stdout)
    assert r.exit_code == 1 and not doc["ok"]
    assert (
        "needs DataHub 1.10 or later, or DataHub Cloud 2.4.4 or later" in doc["error"]
        and "okf: false" in doc["error"]
    )


def test_an_unavailable_hook_is_skipped_and_said(monkeypatch, tmp_path, hooks):
    class Off(pl.DeployHook):
        name = "off"

        def available(self, target):
            return "not on this DataHub"

        def run(self, ctx):
            raise AssertionError("never run")

    hooks.append(EP("off", Off))
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path, "{okf: true}"))
    assert (
        r.exit_code == 0
        and "deploy hook off: skipped (not on this DataHub)" in r.output
    )


def test_the_guide_s_deploy_hook_works():
    text = (Path(__file__).parents[1] / "docs" / "plugins.md").read_text()
    block = re.findall(r"```python\n(.*?)```", text, re.S)[2]
    jobs: dict = {}
    ns: dict = {
        "find_my_job": lambda graph, repo: jobs.get(repo),
        "delete_my_job": lambda graph, have: jobs.clear(),
        "can_manage_jobs": lambda graph: graph == "admin",
        "save_my_job": lambda graph, repo, branch, prefix, wanted: jobs.update(
            {repo: wanted}
        ),
    }
    exec(block, ns)
    hook = ns["WriteBack"]()
    assert hook.handles == {"write_back"} and hook.needs_token

    def ctx(target, dry_run=False, graph="admin"):
        return pl.DeployContext(
            Path("."),
            "example-org/analytics",
            "main",
            "abc",
            "",
            target,
            dry_run,
            graph=graph,
        )

    on = {"okf": True, "write_back": {"mode": "pull_request"}}
    assert hook.run(ctx(on, dry_run=True)).actions == [
        "would schedule write-back for example-org/analytics"
    ]
    assert not jobs
    assert hook.run(ctx(on)).changed and jobs
    assert not hook.run(ctx(on)).changed  # unchanged: nothing written
    with pytest.raises(pl.DeployHookError) as e:
        hook.run(
            ctx({"okf": True, "write_back": {"mode": "direct_commit"}}, graph="ci")
        )
    assert e.value.environment
    assert hook.run(ctx({})).actions == [
        "remove the write-back job for example-org/analytics"
    ]
    assert not jobs


TEMPLATE = "urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)"


def _table_repo(tmp_path: Path, template: str | None) -> Path:
    root = _repo(tmp_path, "{}")
    cfg = root / "ctx.yaml"
    if template:
        cfg.write_text(cfg.read_text() + f"sync:\n  table_dataset_urn: '{template}'\n")
    (root / "shared/guides/g.md").write_text(
        "---\nid: guide:g\ntype: Guide\ntitle: G\ncovers: [table:db.s.t, table:db.s.gone]\n---\n\nSay x.\n"
    )
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "tables")
    return root


def test_plan_records_each_table_link(tmp_path):
    from datahub_context.pages import Repo

    root = _table_repo(tmp_path, TEMPLATE)
    repo = Repo(root)
    g = dp.plan(repo, "example-org/analytics", repo.config(), {})
    assert g["table_template"] and g["table_links"] == {
        "table:db.s.gone": "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.gone,PROD)",
        "table:db.s.t": "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.t,PROD)",
    }
    assert not any(u.startswith("table:") for u in g["unresolved"])


def test_missing_datasets_names_the_tables_datahub_lacks():
    calls = []

    def gql(_q, variables):
        calls.append(variables["urns"])
        return {
            "entities": [
                {"urn": u, "exists": "gone" not in u} for u in variables["urns"]
            ]
        }

    links = {
        f"table:db.s.{i}": TEMPLATE.replace("{fqn}", f"db.s.{i}")
        for i in ("a", "b", "gone")
    }
    assert dp.missing_datasets(gql, links, chunk=2) == {
        "table:db.s.gone": links["table:db.s.gone"]
    }
    assert [len(c) for c in calls] == [2, 1]


def test_deploy_says_when_no_table_can_link(monkeypatch, tmp_path):
    r, ran, _ = _deploy(monkeypatch, _table_repo(tmp_path, None), "--dry-run")
    assert r.exit_code == 0 and ran, r.output
    assert (
        "2 table reference(s) not linked" in r.output
        and "table_dataset_urn:" in r.output
    )
    r, _, _ = _deploy(
        monkeypatch, _table_repo(tmp_path / "j", None), "--dry-run", "--json"
    )
    doc = json.loads(r.stdout)
    assert doc["tables_not_linked"] == ["table:db.s.gone", "table:db.s.t"]


def test_deploy_names_linked_tables_that_datahub_does_not_have(monkeypatch, tmp_path):
    def gql(_q, variables=None):
        return {
            "entities": [
                {"urn": u, "exists": "gone" not in u} for u in variables["urns"]
            ]
        }

    r, ran, _ = _deploy(
        monkeypatch, _table_repo(tmp_path, TEMPLATE), "--dry-run", gql=gql
    )
    assert ran, r.output
    assert "1 of 2 linked table(s) are not in DataHub" in r.output
    assert (
        "table:db.s.gone -> urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.gone,PROD)"
        in r.output
    )
    assert "not linked to their datasets" not in r.output


# ---------------------------------------------------------------- page owners

UNKNOWN = "urn:li:corpuser:commerce-analytics@example.com"
GROUP = "urn:li:corpGroup:analytics"


def _owners_repo(tmp_path: Path, target: str = "{okf: true}") -> Path:
    root = _repo(tmp_path, target)
    (root / "shared/guides/g.md").write_text(
        "---\nid: guide:g\ntype: Guide\ntitle: G\nowners: [commerce-analytics@example.com, lead@example.com, "
        f"'{GROUP}', 'TODO(owner)', '@example-org/analytics']\n---\n\nSay x.\n"
    )
    (root / "shared/guides/h.md").write_text(
        "---\nid: guide:h\ntype: Guide\ntitle: H\nowners: [commerce-analytics@example.com]\n---\n\nSay y.\n"
    )
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "owners")
    return root


def _owners_gql(calls: list):
    """DataHub with the user lead@example.com and the group analytics, and nothing else."""

    def gql(query, variables=None):
        calls.append(list(variables["urns"]))
        known = {LEAD, GROUP}
        return {
            "entities": [{"urn": u, "exists": u in known} for u in variables["urns"]]
        }

    return gql


@pytest.mark.parametrize("okf", ["true", "false"])
def test_an_owner_datahub_does_not_have_yet_is_linked_as_written_and_listed(
    monkeypatch, tmp_path, okf
):
    calls: list = []
    recipes: list = []
    r, ran, _ = _deploy(
        monkeypatch,
        _owners_repo(tmp_path, f"{{okf: {okf}}}"),
        "--dry-run",
        gql=_owners_gql(calls),
        recipes=recipes,
    )
    assert r.exit_code == 0 and ran, r.output
    # One lookup for the whole repo: each owner once, however many pages name it; then the GitHub team, which
    # DataHub has as the group analytics.
    assert calls == [sorted({UNKNOWN, LEAD, GROUP}), [GROUP]]
    graph = recipes[0]["source"]["config"]["graph"]
    # An email names its owner exactly: it is linked as written, as ingestion sources link theirs, and shows
    # once DataHub has the user.
    assert graph["docs"]["shared/guides/g.md"]["owners"] == [GROUP, UNKNOWN, LEAD]
    assert graph["docs"]["shared/guides/h.md"]["owners"] == [UNKNOWN]
    assert graph["owners_left_out"] == []
    # One line per owner, naming every file that names it.
    line = (
        "owner commerce-analytics@example.com (2 files: shared/guides/g.md, shared/guides/h.md) is not a user "
        "or group in DataHub yet, so it is linked as written"
    )
    assert r.output.count(line) == 1, r.output
    # A placeholder names no DataHub identity, and the GitHub team resolves to a group: nothing is said.
    assert "TODO(owner)" not in r.output and "@example-org" not in r.output
    # Owners that resolved are listed with their page (`owners: ...`), never among the owners not linked.
    assert "shared/guides/g.md  " in r.output
    g_line = next(
        ln for ln in r.output.splitlines() if "shared/guides/g.md  urn:" in ln
    )
    assert g_line.endswith(
        f"owners: {GROUP}, {UNKNOWN}, urn:li:corpuser:lead@example.com"
    )
    block = r.output.split("! owners to check", 1)[1]
    # Entries come from frontmatter or CODEOWNERS: the header says neither file alone.
    assert block.startswith(
        " (1 owner entry; each stays where it is written, in frontmatter or CODEOWNERS):"
    )
    assert "lead@example.com" not in block and GROUP not in block


def test_owners_not_linked_are_in_the_json(monkeypatch, tmp_path):
    r, _, _ = _deploy(
        monkeypatch,
        _owners_repo(tmp_path),
        "--dry-run",
        "--json",
        gql=_owners_gql([]),
    )
    doc = json.loads(r.stdout)
    assert doc["ok"], r.output
    assert [(o["path"], o["owner"]) for o in doc["owners_not_linked"]] == [
        ("shared/guides/g.md", "commerce-analytics@example.com"),
        ("shared/guides/h.md", "commerce-analytics@example.com"),
    ]
    assert doc["owners_not_linked"][0]["why"].startswith(
        "is not a user or group in DataHub"
    )


def test_owners_are_linked_as_written_when_datahub_cannot_be_asked(
    monkeypatch, tmp_path
):
    calls: list = []

    def refused(_q, variables=None):
        calls.append(variables["urns"])
        raise RuntimeError("403 Client Error: Forbidden")

    recipes: list = []
    r, ran, _ = _deploy(
        monkeypatch,
        _owners_repo(tmp_path),
        "--dry-run",
        gql=refused,
        recipes=recipes,
    )
    assert r.exit_code == 0 and ran, r.output
    assert (
        "could not check that the owners exist in DataHub, so they are linked as written"
        in r.output
    )
    graph = recipes[0]["source"]["config"]["graph"]
    assert graph["docs"]["shared/guides/g.md"]["owners"] == [GROUP, UNKNOWN, LEAD]
    assert graph["owners_left_out"] == []  # nothing DataHub said it lacks
    # A refusal is the whole query's: asked once, not again for each owner (and once for the GitHub team).
    assert len(calls) == 2
    assert "could not look up the GitHub owners (CODEOWNERS) in DataHub" in r.output


def test_an_owner_datahub_could_not_look_up_is_linked_as_written():
    flaky, jdoe = "urn:li:corpuser:flaky@example.com", "urn:li:corpuser:jdoe"
    calls: list = []

    def gql(_q, variables=None):
        calls.append(list(variables["urns"]))
        for u in (flaky, jdoe):
            if u in variables["urns"]:
                raise RuntimeError(f"Failed to look up {u}")
        return {
            "entities": [{"urn": u, "exists": u != UNKNOWN} for u in variables["urns"]]
        }

    graph = {
        "docs": {"a.md": {"owners": [flaky, UNKNOWN, LEAD, jdoe]}},
        "owners": {
            "a.md": {
                "named": [
                    ["flaky@example.com", flaky],
                    ["commerce-analytics@example.com", UNKNOWN],
                    ["lead@example.com", LEAD],
                    ["jdoe", jdoe],
                ],
                "unnamed": [],
            }
        },
    }
    out = dp.check_owners(graph, gql)
    # The batch failed naming its URNs, so each was asked alone; the others resolved.
    assert calls[0] == sorted([flaky, UNKNOWN, LEAD, jdoe]) and len(calls) == 5
    # A failed lookup takes no real owner off the page, though a bare id names a user only once DataHub says
    # so; an email DataHub lacks is linked as written.
    assert graph["owners_left_out"] == []
    assert graph["docs"]["a.md"]["owners"] == [flaky, UNKNOWN, LEAD]
    assert [(o.owner, o.why.split(":")[0]) for o in out] == [
        (
            "flaky@example.com",
            "could not be looked up in DataHub, so it is linked as written",
        ),
        (
            "commerce-analytics@example.com",
            "is not a user or group in DataHub yet, so it is linked as written and shows once DataHub has it",
        ),
        ("jdoe", "could not be looked up in DataHub, so it is not linked"),
    ]


def test_an_owner_that_is_no_valid_urn_is_never_sent_or_linked():
    pytest.importorskip("datahub.metadata.urns")
    two = "urn:li:corpuser:a,b@example.com"
    named, _ = dp.owner_entries(["a,b@example.com"])
    assert named == [("a,b@example.com", two)]
    calls: list = []

    def graph_with_two():
        return {
            "docs": {"a.md": {"owners": [two, LEAD]}},
            "owners": {
                "a.md": {
                    "named": [["a,b@example.com", two], ["lead@example.com", LEAD]],
                    "unnamed": [],
                }
            },
        }

    g = graph_with_two()
    out = dp.check_owners(g, _owners_gql(calls))
    assert calls == [[LEAD]]
    assert g["docs"]["a.md"]["owners"] == [LEAD] and g["owners_left_out"] == [two]
    assert out[0].owner == "a,b@example.com"
    assert out[0].why.startswith("names no valid DataHub user or group (")
    assert "write one owner per entry" in out[0].why

    # DataHub answering nothing still never links it, and keeps it from the OKF import.
    def refused(_q, variables=None):
        raise RuntimeError("403 Client Error: Forbidden")

    g = graph_with_two()
    with pytest.raises(RuntimeError):
        dp.check_owners(g, refused)
    assert g["docs"]["a.md"]["owners"] == [LEAD] and g["owners_left_out"] == [two]


def test_a_bare_id_is_linked_only_once_datahub_says_so():
    def refused(_q, variables=None):
        raise RuntimeError("403 Client Error: Forbidden")

    graph = {
        "docs": {"a.md": {"owners": [LEAD, "urn:li:corpuser:jdoe"]}},
        "owners": {
            "a.md": {
                "named": [["lead@example.com", LEAD], ["jdoe", "urn:li:corpuser:jdoe"]],
                "unnamed": [],
            }
        },
    }
    with pytest.raises(RuntimeError):
        dp.check_owners(graph, refused)
    assert graph["docs"]["a.md"]["owners"] == [LEAD]


def test_owner_lines_group_by_owner_and_cap():
    items = [
        dp.OwnerNotLinked(f"p{i}.md", "x@example.com", "is not a user")
        for i in range(7)
    ]
    items += [
        dp.OwnerNotLinked("p.md", f"u{i}@example.com", "is not a user")
        for i in range(25)
    ]
    lines = dp.owner_lines(items)
    assert lines[0] == (
        "owner x@example.com (7 files: p0.md, p1.md, p2.md, p3.md, p4.md and 2 more) is not a user"
    )
    assert len(lines) == 21 and lines[-1] == (
        "and 6 more owners: `ctx deploy --dry-run --json` lists them all"
    )


def test_the_okf_import_gets_the_owners_ctx_publishes():
    from dataclasses import dataclass as dc

    @dc(frozen=True)
    class FM:
        values: dict

    fm = FM({"owners": ["commerce-analytics@example.com", "lead@example.com"]})
    # Nothing left out and no CODEOWNERS lookup: the frontmatter goes through as it is.
    assert dp._okf_owners_for_import(fm, "a.md", None, frozenset()) is fm
    kept = dp._okf_owners_for_import(fm, "a.md", None, frozenset({UNKNOWN}))
    assert kept.values["owners"] == ["lead@example.com"]
    # init's placeholder is not handed to the import, which would log it as an unresolved value.
    placeholder = FM({"owners": ["TODO(owner)"]})
    assert (
        dp._okf_owners_for_import(placeholder, "a.md", None, frozenset()).values[
            "owners"
        ]
        == []
    )
    # A page without owners stays without the key.
    bare = FM({"title": "x"})
    assert dp._okf_owners_for_import(bare, "a.md", None, frozenset({UNKNOWN})) is bare


def test_check_owners_covers_pages_metrics_and_models():
    graph = {
        "docs": {"a.md": {"owners": [UNKNOWN, LEAD]}},
        "metrics": [{"id": "m", "owners": [UNKNOWN]}],
        "models": [{"id": "s", "owners": [LEAD, GROUP]}],
        "owners": {
            "a.md": {
                "named": [
                    ["commerce-analytics@example.com", UNKNOWN],
                    ["lead@example.com", LEAD],
                ],
                "unnamed": ["Jane Doe"],
            },
            "domains/x/models/s.yaml": {
                "named": [["analytics", "urn:li:corpuser:analytics"], [GROUP, GROUP]],
                "unnamed": [],
            },
        },
    }
    out = dp.check_owners(graph, _owners_gql([]))
    assert graph["docs"]["a.md"]["owners"] == [UNKNOWN, LEAD]
    assert graph["metrics"][0]["owners"] == [UNKNOWN]
    assert graph["models"][0]["owners"] == [LEAD, GROUP]
    assert graph["owners_left_out"] == ["urn:li:corpuser:analytics"]
    assert [str(o) for o in out] == [
        "a.md: owner commerce-analytics@example.com is not a user or group in DataHub yet, so it is linked as "
        "written and shows once DataHub has it: if it should be there already, check the owner in the file",
        "a.md: owner Jane Doe names no DataHub user or group, so it is not linked: write an email, a user id, "
        "or a urn:li:corpGroup:<id>",
        "domains/x/models/s.yaml: owner analytics is not a user or group in DataHub, so it is not linked: add it "
        "in DataHub or change the owner in the file (for a group, write urn:li:corpGroup:analytics)",
    ]


def test_one_owner_datahub_cannot_parse_is_that_owners_alone():
    bad = "urn:li:corpuser:a(b"

    def gql(_q, variables=None):
        if bad in variables["urns"]:
            raise RuntimeError(f"Failed to convert urn {bad}")
        return {"entities": [{"urn": u, "exists": True} for u in variables["urns"]]}

    known, failed = dp.known_owners(gql, [LEAD, bad, GROUP])
    assert known == {LEAD, GROUP} and failed == {bad: f"Failed to convert urn {bad}"}
    with pytest.raises(RuntimeError):
        dp.known_owners(gql, [bad])


def test_a_page_owner_is_read_as_an_eval_owner_is():
    named, unnamed = dp.owner_entries(
        [
            " lead@example.com",
            "lead@example.com",
            "jdoe",
            GROUP,
            "TODO(owner)",
            "@example-org/analytics",
            "Jane Doe",
        ]
    )
    assert named == [
        ("lead@example.com", LEAD),
        ("jdoe", "urn:li:corpuser:jdoe"),
        (GROUP, GROUP),
    ]
    assert unnamed == ["Jane Doe"]
    assert dp.owner_entries("lead@example.com") == ([("lead@example.com", LEAD)], [])
    assert dp.without_owners(
        ["commerce-analytics@example.com", "lead@example.com", 7], {UNKNOWN}
    ) == ["lead@example.com", 7]
    assert dp.without_owners("commerce-analytics@example.com", {UNKNOWN}) == []
    assert dp.without_owners(None, {UNKNOWN}) is None
    assert dp.without_owners(["TODO(owner)", "lead@example.com"], set()) == [
        "lead@example.com"
    ]
    assert dp.without_owners("TODO", set()) == []
    # A placeholder-only owners hands the import an empty list: owners an earlier revision linked are removed.
    assert dp.without_owners(["TODO(owner)"], set()) == []
    same = ["lead@example.com", "@example-org/analytics"]
    assert dp.without_owners(same, set()) is same


# ---------------------------------------------------------------- evals


class EvalRecorder(pl.DeployHook):
    """Handles evals: records what it was given."""

    name = "eval-recorder"
    needs_token = True
    handles = frozenset({"evals"})
    seen: list = []
    skip: str | None = None

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        EvalRecorder.seen.append(ctx)
        if EvalRecorder.skip:
            return pl.DeployHookResult(skipped=EvalRecorder.skip)
        return pl.DeployHookResult([f"publish {e.id}" for e in ctx.evals or ()])


def _eval_repo(tmp_path: Path, target: str = "{okf: true}") -> Path:
    root = _repo(tmp_path, target)
    cfg = root / "ctx.yaml"
    cfg.write_text(cfg.read_text() + f"sync:\n  table_dataset_urn: '{TEMPLATE}'\n")
    evals = root / "shared/evals"
    evals.mkdir(parents=True)
    (evals / "active.yaml").write_text(
        "id: eval:active\ntier: locked\ngrading: query\nquestion: How many active accounts?\n"
        "reference_query: active.sql\nowners: [lead@example.com, '@example-org/analytics']\n"
        "criteria: [{uses: table:db.s.accounts}]\n"
        "provenance: {datahub: 'urn:li:eval:abc', name: Active}\n"
    )
    (evals / "active.sql").write_text(
        "SELECT COUNT(*) FROM db.s.accounts WHERE active\n"
    )
    (evals / "unwritten.yaml").write_text(
        "id: eval:unwritten\ntier: candidate\ngrading: answer\n"
    )
    (evals / "z-copy.yaml").write_text(
        "id: eval:active\ntier: candidate\ngrading: answer\nquestion: Q?\n"
    )
    (evals / "not-an-eval.yaml").write_text("id: guide:x\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "evals")
    return root


@pytest.fixture(autouse=True)
def _reset_evals():
    EvalRecorder.seen, EvalRecorder.skip = [], None


def test_the_evals_setting():
    from datahub_context import deploy_evals as de

    assert de.enabled({}) and de.enabled(None) and de.enabled({"evals": True})
    assert not de.enabled({"evals": False})
    assert de.problems({"evals": True}) == [] and de.problems(None) == []
    assert de.problems({"evals": "yes"}) == [
        "publish.targets.datahub.evals: must be true or false, not 'yes'"
    ]
    config = {"publish": {"targets": [{"datahub": {"evals": 1}}]}}
    found = [f for f in lint([], config=config) if f.rule == "DPL002"]
    assert len(found) == 1 and "evals: must be true or false" in found[0].message


@pytest.mark.parametrize(
    "extra, name",
    [
        ("", "Active"),
        ("title: Active accounts\n", "Active accounts"),
        ("provenance: {name: Active}\n", "Active"),
    ],
)
def test_an_eval_is_named_in_datahub_by_its_id_as_words_when_it_has_no_name(
    tmp_path, extra, name
):
    # `ctx new eval` writes no name: DataHub used to list such an eval as `eval:active`.
    from datahub_context import deploy_evals as de
    from datahub_context.pages import Repo

    root = _repo(tmp_path, "{okf: true}")
    evals = root / "shared/evals"
    evals.mkdir(parents=True)
    (evals / "active.yaml").write_text(
        "id: eval:active\ntier: candidate\ngrading: answer\nquestion: How many active accounts?\n"
        "reference_answer: 42\n" + extra
    )
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "evals")
    repo = Repo(root, ref="HEAD")
    (e,), _ = de.collect(repo, repo.config())
    assert e.definition["name"] == name


def test_an_eval_id_reads_as_words():
    from datahub_context import deploy_evals as de

    assert de.display_name("eval:weekly-active-users") == "Weekly active users"
    assert de.display_name("eval:which_agent_categories") == "Which agent categories"


def test_collect_builds_each_eval_as_deploy_publishes_it(tmp_path):
    from datahub_context import deploy_evals as de
    from datahub_context.pages import Repo

    root = _eval_repo(tmp_path)
    repo = Repo(root, ref="HEAD")
    evals, skipped = de.collect(repo, repo.config())
    assert [e.id for e in evals] == ["eval:active"]
    (e,) = evals
    assert e.path == "shared/evals/active.yaml" and e.tier == "locked"
    assert e.datahub_urn == "urn:li:eval:abc"
    assert e.owners == ("urn:li:corpuser:lead@example.com",)
    d = e.definition
    assert d["name"] == "Active" and d["evalType"] == "SQL" and "urn" not in d
    # Published without the .sql file's trailing newline, as DataHub holds an answer.
    assert d["referenceOutputs"] == [
        {"output": "SELECT COUNT(*) FROM db.s.accounts WHERE active"}
    ]
    assert d["conditions"][1] == {
        "type": "ASSET_REFERENCE",
        "assetReference": {
            "mustReference": [TEMPLATE.replace("{fqn}", "db.s.accounts")]
        },
    }
    assert skipped == [
        "shared/evals/unwritten.yaml: eval:unwritten has no question",
        "shared/evals/z-copy.yaml: eval:active is also defined elsewhere (SCH002)",
    ]


def test_an_eval_that_names_no_owner_carries_codeowners_entries(tmp_path):
    """A hook can tell owners that come from CODEOWNERS (the deploy looks them up): it says so when it may not add
    them, and ctx doctor counts them."""
    from datahub_context import deploy_evals as de
    from datahub_context.pages import Repo

    root = _repo(tmp_path, "{okf: true}")
    (root / "CODEOWNERS").write_text(
        "* @context-admins\n/shared/ @example-org/analytics\n"
    )
    evals = root / "shared/evals"
    evals.mkdir(parents=True)
    head = "tier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: 1\n"
    (evals / "a.yaml").write_text("id: eval:a\nowners: [TODO(owner)]\n" + head)
    (evals / "b.yaml").write_text("id: eval:b\nowners: [lead@example.com]\n" + head)
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "evals")
    repo = Repo(root, ref="HEAD")
    a, b = sorted(de.collect(repo, repo.config())[0], key=lambda e: e.id)
    assert a.owners_codeowners == ("@example-org/analytics",)
    assert b.owners_codeowners == ()  # its file names an owner


def test_an_eval_owner_is_a_urn_an_email_or_a_bare_id(tmp_path):
    from datahub_context import deploy_evals as de

    doc = {"id": "eval:x", "question": "Q?", "grading": "answer"}
    owners = [
        "lead@example.com",
        "jdoe",
        "urn:li:corpGroup:analytics",
        "@example-org/analytics",
        "TODO(owner)",
        "Jane Doe",
        "_svc",
        "o'brien",
        "org/team",
    ]
    e = de.build({**doc, "owners": owners}, "x.yaml", "", None)
    # What a hook written before bare ids adds unchecked: URNs as written and emails, never a bare id.
    assert e.owners == (
        "urn:li:corpuser:lead@example.com",
        "urn:li:corpGroup:analytics",
    )
    # Everything an entry names, for a hook that looks each up: an id names a user only if DataHub has one.
    assert e.owners_checked == (
        "urn:li:corpuser:lead@example.com",
        "urn:li:corpuser:jdoe",
        "urn:li:corpGroup:analytics",
    )
    # Named no one: the hook warns about each. A GitHub team and a TODO placeholder are neither.
    assert e.owners_unnamed == ("Jane Doe", "_svc", "o'brien", "org/team")


LEAD = "urn:li:corpuser:lead@example.com"


@pytest.mark.parametrize(
    ("value", "owners", "checked"),
    [
        # `owners` is what ctx sent before (a list, as written); `owners_checked` trims and takes a single string.
        ("lead@example.com", (), (LEAD,)),
        ("jdoe", (), ("urn:li:corpuser:jdoe",)),
        ([" lead@example.com"], (), (LEAD,)),
        (["lead@example.com\t"], ("urn:li:corpuser:lead@example.com\t",), (LEAD,)),
        (
            ["lead@example.com\u00a0"],
            ("urn:li:corpuser:lead@example.com\u00a0",),
            (LEAD,),
        ),
        (["lead@example.com", "lead@example.com "], (LEAD,), (LEAD,)),
        (["lead@example.com"], (LEAD,), (LEAD,)),
    ],
)
def test_a_single_string_or_padded_owner_is_one_entry(value, owners, checked):
    from datahub_context import deploy_evals as de

    e = de.build(
        {"id": "eval:x", "question": "Q?", "grading": "answer", "owners": value},
        "x.yaml",
        "",
        None,
    )
    assert (e.owners, e.owners_checked, e.owners_unnamed) == (owners, checked, ())


@pytest.mark.parametrize(
    ("entry", "placeholder"),
    [
        ("TODO", True),
        ("todo", True),
        ("TODO(owner)", True),
        ("TODO-owner", True),
        ("Todo: find one", True),
        ("TODO.", True),
        ("TODO!", True),
        ("TODO, find one", True),
        ("TODO(jane@example.com)", True),
        ("TODO-jane@example.com", True),
        ("Todor Ivanov", False),
        ("todor", False),
        ("todo@example.com", False),
        ("ToDo@corp.com", False),
        ("todo.bot", False),
    ],
)
def test_a_todo_placeholder_names_no_one_quietly(entry, placeholder):
    from datahub_context import deploy_evals as de

    e = de.build(
        {"id": "eval:x", "question": "Q?", "grading": "answer", "owners": [entry]},
        "x.yaml",
        "",
        None,
    )
    # `owners` stays what ctx sent before, whatever the entry; a checking hook reads the other two.
    named = e.owners_checked + e.owners_unnamed
    assert (named == ()) is placeholder


def test_a_dry_run_says_uncommitted_changes_are_not_included(
    monkeypatch, tmp_path, hooks
):
    root = _repo(tmp_path, "{okf: true}", prefix="context")
    r, _, _ = _deploy(monkeypatch, root, "--dry-run", root_opt="context")
    assert r.exit_code == 0, r.output
    assert "uncommitted" not in r.output
    (root / "context/shared/guides/g.md").write_text(
        "---\nid: guide:g\n---\n\nSay y.\n"
    )
    (root / "context/shared/guides/new.md").write_text("new\n")
    (root / "context/shared/guides/café.md").write_text("new\n")
    (root / "elsewhere.txt").write_text("not the context root\n")
    r, _, _ = _deploy(monkeypatch, root, "--dry-run", root_opt="context")
    sha = _git(root, "rev-parse", "HEAD").strip()
    assert (
        f"note: the dry run plans from the last commit ({sha[:10]}), so uncommitted changes are not included: "
        "context/shared/guides/g.md, context/shared/guides/café.md, context/shared/guides/new.md\n"
    ) in r.output
    # A real deploy runs in CI from a clean checkout; an explicit --ref (HEAD included) is what was asked for.
    r, _, _ = _deploy(monkeypatch, root, "--dry-run", "--ref", sha, root_opt="context")
    assert "uncommitted" not in r.output
    r, _, _ = _deploy(
        monkeypatch, root, "--dry-run", "--ref", "HEAD", root_opt="context"
    )
    assert r.exit_code == 0 and "uncommitted" not in r.output


@pytest.mark.parametrize("staged", [False, True])
def test_the_uncommitted_files_of_a_rename_are_its_destination(tmp_path, staged):
    from datahub_context.cli import _uncommitted
    from datahub_context.pages import Repo

    root = _repo(tmp_path, "{okf: true}")
    old, new = "shared/guides/g.md", "shared/guides/moved.md"
    if staged:  # "R " in git status
        _git(root, "mv", old, new)
    else:  # " R": a rename in the worktree, after `git add -N`
        (root / old).rename(root / new)
        _git(root, "add", "-N", new)
    # -z puts the rename's source after its destination; it is not a file of its own.
    assert _uncommitted(Repo(root)) == [new]


def test_without_an_evals_hook_deploy_skips_evals_in_one_line(
    monkeypatch, tmp_path, hooks
):
    r, ran, _ = _deploy(monkeypatch, _eval_repo(tmp_path))
    assert r.exit_code == 0 and ran, r.output
    assert "evals not published: hosted evals need DataHub Cloud" in r.output
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path / "j"), "--json")
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["evals_skipped"].startswith("evals not published")
    # Explicitly on and no hook: still a note, never an error.
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path / "on", "{evals: true}"))
    assert r.exit_code == 0 and "evals not published" in r.output
    # Off: nothing to say.
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path / "off", "{evals: false}"))
    assert r.exit_code == 0 and "evals not published" not in r.output


def test_an_evals_hook_gets_the_evals_and_max_retire(monkeypatch, tmp_path, hooks):
    hooks.append(EP("eval-recorder", EvalRecorder))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--max-retire", "3")
    assert r.exit_code == 0, r.output
    (ctx,) = EvalRecorder.seen
    assert [e.id for e in ctx.evals] == ["eval:active"]
    assert len(ctx.evals_skipped) == 2 and ctx.max_retire == 3
    assert "deploy hook eval-recorder: publish eval:active" in r.output
    assert "evals not published" not in r.output


class OverwritingEvals(pl.DeployHook):
    """Publishes the evals over one edited in DataHub, as the hosted-evals hook reports it (§5.8)."""

    name = "overwriting-evals"
    needs_token = True
    handles = frozenset({"evals"})

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        return pl.DeployHookResult(
            [
                "update eval:active: referenceOutputs edited in DataHub, replaced with the repo's"
            ],
            edited_in_datahub={"shared/evals/active.yaml": ["referenceOutputs"]},
        )


def test_an_eval_edited_in_datahub_that_a_publish_overwrites_is_counted_and_listed(
    monkeypatch, tmp_path, hooks
):
    """A rehearsal: the repo's version went back over an eval edited in DataHub, and the deploy counted
    `edited_in_datahub_overwritten=0`."""
    hooks.append(EP("overwriting-evals", OverwritingEvals))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["report"]["edited_in_datahub_overwritten"] == 1
    assert doc["edited_in_datahub"]["evals_overwritten"] == {
        "shared/evals/active.yaml": ["referenceOutputs"]
    }
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path / "text"))
    assert "evals changed in DataHub, replaced with the repo's version" in r.output
    assert "shared/evals/active.yaml (eval: referenceOutputs)" in r.output


def test_evals_off_gives_the_hook_none(monkeypatch, tmp_path, hooks):
    hooks.append(EP("eval-recorder", EvalRecorder))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path, "{evals: false}"))
    assert r.exit_code == 0 and EvalRecorder.seen[0].evals is None


def test_a_hook_that_skips_says_why(monkeypatch, tmp_path, hooks):
    EvalRecorder.skip = "this DataHub has no hosted evals"
    hooks.append(EP("eval-recorder", EvalRecorder))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--json")
    doc = json.loads(r.stdout)
    assert r.exit_code == 0 and doc["ok"] and doc["evals_skipped"] is None
    assert doc["hooks"][0]["skipped"] == "this DataHub has no hosted evals"


def test_an_invalid_evals_setting_is_a_usage_error(monkeypatch, tmp_path, hooks):
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path, "{evals: sometimes}"))
    assert r.exit_code == 2 and "evals: must be true or false" in r.output
    assert not ran


def test_failed_pages_say_the_evals_were_not_attempted(monkeypatch, tmp_path, hooks):
    hooks.append(EP("eval-recorder", EvalRecorder))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), failures=True)
    assert r.exit_code == 1 and not EvalRecorder.seen
    assert "evals not attempted: publishing the pages failed" in r.output
    assert "DataHub may hold some of it, not all" in r.output
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path / "j"), "--json", failures=True)
    assert json.loads(r.stdout)["evals_skipped"].startswith("evals not attempted")


def test_a_failed_dry_run_says_nothing_was_written(monkeypatch, tmp_path, hooks):
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path, "{}"), "--dry-run", failures=True)
    assert r.exit_code == 1 and "failed; nothing was written (dry run)" in r.output
    assert "may hold some of it" not in r.output


# ---------------------------------------------------------------- access, checked before anything is written


class NeedsGrants(pl.DeployHook):
    """Says the token lacks something; `blocking` decides whether a deploy stops for it."""

    name = "needs-grants"
    needs_token = True
    handles = frozenset({"write_back"})
    blocking = True

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        return pl.DeployHookResult()

    def access(self, ctx: pl.DeployContext) -> list[pl.AccessCheck]:
        return [
            pl.AccessCheck(
                "write-back: schedule",
                pl.ACCESS_MISSING,
                "",
                "Manage Ingestion",
                self.blocking,
            )
        ]


def _token_gql(denied: bool = False):
    def gql(query, variables=None):
        if "ctxDoctorMe" in query:
            return {
                "me": {
                    "corpUser": {"urn": "urn:li:corpuser:service_1"},
                    "platformPrivileges": {"createDocuments": True},
                }
            }
        if "ctxDoctorDocs" in query:
            return {
                "entities": [
                    {"urn": u, "privileges": {"canManageEntity": not denied}}
                    for u in variables["u"]
                ]
            }
        return {"entities": []}

    return gql


def test_a_missing_privilege_a_hook_needs_stops_the_deploy_before_writing(
    monkeypatch, tmp_path, hooks
):
    hooks.append(EP("needs-grants", NeedsGrants))
    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path), gql=_token_gql())
    assert r.exit_code == 3, r.output
    assert not ran  # no page written
    assert (
        "✗ not deployed: write-back: schedule: missing (grant Manage Ingestion)"
        in r.output
    )
    assert "ctx doctor lists what this token can do" in r.output
    # A dry run writes nothing anyway: it says so and goes on.
    r, ran, _ = _deploy(
        monkeypatch, _repo(tmp_path / "dry"), "--dry-run", gql=_token_gql()
    )
    assert r.exit_code == 0 and ran
    assert (
        "! the token cannot do this: write-back: schedule; grant Manage Ingestion"
        in r.output
    )


def test_missing_page_privileges_warn_and_the_deploy_goes_on(
    monkeypatch, tmp_path, hooks
):
    NeedsGrants.blocking = False
    try:
        hooks.append(EP("needs-grants", NeedsGrants))
        r, ran, _ = _deploy(
            monkeypatch, _repo(tmp_path), "--json", gql=_token_gql(denied=True)
        )
    finally:
        NeedsGrants.blocking = True
    assert r.exit_code == 0, r.output
    assert ran
    doc = json.loads(r.stdout)
    assert {a["name"] for a in doc["access"]} == {
        "documents: edit this repo's pages",
        "write-back: schedule",
    }
    assert (
        "the token cannot do this: documents: edit this repo's pages" in doc["warning"]
    )


def test_a_check_that_breaks_never_stops_the_deploy(monkeypatch, tmp_path, hooks):
    hooks.append(EP("recorder", Recorder))

    def broken(query, variables=None):
        raise RuntimeError("GraphQL is down")

    r, ran, _ = _deploy(monkeypatch, _repo(tmp_path), gql=broken)
    assert r.exit_code == 0 and ran, r.output


def test_a_dry_run_lists_the_pages_and_documents_it_would_publish(
    monkeypatch, tmp_path
):
    r, _, _ = _deploy(monkeypatch, _repo(tmp_path, "{okf: true}"), "--dry-run")
    urn = file_urn("example-org/analytics", "shared/guides/g.md")
    assert r.exit_code == 0, r.output
    assert "  pages (1):\n    shared/guides/g.md  " + urn in r.output
    r, _, _ = _deploy(
        monkeypatch, _repo(tmp_path / "j", "{okf: true}"), "--dry-run", "--json"
    )
    doc = json.loads(r.stdout)
    assert doc["documents"] == [
        {"path": "shared/guides/g.md", "urn": urn, "kind": "page"}
    ]
    assert doc["metrics"] == [] and doc["semantic_models"] == []


def test_published_lines_cap_each_group_and_name_metrics_and_folders():
    from datahub_context.cli import _published_lines

    docs = [{"path": "", "urn": "urn:li:document:root", "kind": "root"}] + [
        {
            "path": f"shared/guides/p{i:02}.md",
            "urn": f"urn:li:document:p{i}",
            "kind": "page",
        }
        for i in range(25)
    ]
    graph = {
        "metrics": [
            {
                "platform": "datahub",
                "path": "sales",
                "id": "revenue",
                "name": "Revenue",
                "semantic_model": "m",
            }
        ],
        "models": [
            {"platform": "datahub", "path": "sales", "id": "sales", "name": "sales"}
        ],
    }
    lines = _published_lines(docs, graph, held={"shared/guides/p00.md": "held"})
    assert lines[0] == "pages (24):"
    assert "  and 4 more (--json lists all)" in lines
    assert "  (repo root)  urn:li:document:root" in lines
    assert "metrics (1):" in lines
    assert (
        "  Revenue  urn:li:metric:(urn:li:dataPlatform:datahub,sales,revenue)" in lines
    )
    assert "semantic models (1):" in lines
    assert not any("p00.md" in x for x in lines)


@pytest.mark.parametrize("okf", ["false", "true"])
def test_every_deploy_with_okf_off_says_the_frontmatter_metadata_does_not_reach_datahub(
    monkeypatch, tmp_path, okf
):
    root = _repo(tmp_path, f"{{okf: {okf}}}")
    page = root / "shared/guides/g.md"
    page.write_text(
        page.read_text().replace("title: G\n", "title: G\ntags:\n- churn\n")
    )
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "tags")
    r, _, _ = _deploy(monkeypatch, root)
    assert r.exit_code == 0, r.output
    said = "OKF import is off: page tags, the page type (DataHub's subtype) and okfProperties do not reach DataHub"
    assert (said in r.output) is (okf == "false")
    if okf == "false":
        assert "(1 page(s) have tags)" in r.output


def test_ci_without_a_token_secret_dry_runs_from_git_alone(monkeypatch, tmp_path):
    """DATAHUB_GMS_URL set but DATAHUB_GMS_TOKEN not, in CI: the setup gap, listed from git, never a 401."""
    root = _repo(tmp_path, "{deploy: dry_run}")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("DATAHUB_GMS_URL", "https://datahub.example.com/gms")
    monkeypatch.delenv("DATAHUB_GMS_TOKEN", raising=False)
    r = CliRunner().invoke(main, ["deploy", "--on-merge", "-C", str(root)])
    assert r.exit_code == 0, r.output
    assert (
        "no DataHub credentials, so the dry run lists the pages from the repo alone"
        in r.output
    )
