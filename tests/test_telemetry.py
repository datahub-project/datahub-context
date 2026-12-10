# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Telemetry (SPEC.md §12): what is sent, what never is, the switches, and that it never changes a command."""

import json
import subprocess
import threading
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import telemetry
from datahub_context.cli import _Command, main

CI_VARS = (
    "CI",
    "BUILD_ID",
    "BUILD_NUMBER",
    "RUN_ID",
    "GITHUB_EVENT_NAME",
    "GITHUB_WORKFLOW",
    "CTX_WORKFLOW",
    *telemetry.CI_PROVIDERS,
)


class FakeSink(telemetry.TelemetrySink):
    def __init__(self, off: str | None = None, boom: bool = False) -> None:
        self.sent: list = []
        self.off = off
        self.boom = boom

    def enabled(self) -> str | None:
        return self.off

    def send(self, events) -> None:
        if self.boom:
            raise RuntimeError("network down")
        self.sent.extend(events)


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSink:
    """Telemetry on, outside CI, sending to a fake sink, with a fresh ~/.datahub."""
    for var in (*CI_VARS, "DO_NOT_TRACK", *telemetry.OFF_VARS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(telemetry, "HOME", tmp_path / "home" / ".datahub")
    fake = FakeSink()
    monkeypatch.setattr(telemetry, "_sinks", lambda: [fake])
    monkeypatch.chdir(tmp_path)
    return fake


def run(*args: str):
    return CliRunner().invoke(main, list(args))


def events(fake: FakeSink) -> dict[str, dict]:
    return {e["event"]: e["properties"] for e in fake.sent}


def test_command_event_and_first_run(sink: FakeSink) -> None:
    res = run("explain", "telemetry")
    assert res.exit_code == 0
    got = events(sink)
    assert set(got) == {"ctx_command", "ctx_install"}
    cmd = got["ctx_command"]
    assert cmd["command"] == "explain"
    assert cmd["outcome"] == "ok" and cmd["exit_code"] == 0
    assert cmd["ci"] is False and "ci_provider" not in cmd
    assert cmd["distinct_id"] == cmd["machine_id"]
    assert "repo_id" not in cmd  # not a git repo, no ctx.yaml
    assert telemetry.NOTICE.split(";")[0] in res.output
    # The second run: no install event, no notice.
    sink.sent.clear()
    res = run("explain", "telemetry")
    assert set(events(sink)) == {"ctx_command"}
    assert telemetry.NOTICE.split(";")[0] not in res.output


@pytest.mark.parametrize(
    "var,value",
    [
        ("CTX_TELEMETRY_ENABLED", "false"),
        ("DATAHUB_TELEMETRY_ENABLED", "0"),
        ("DO_NOT_TRACK", "1"),
    ],
)
def test_switches_turn_it_off(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch, var: str, value: str
) -> None:
    monkeypatch.setenv(var, value)
    res = run("explain", "telemetry")
    assert res.exit_code == 0 and sink.sent == []
    assert telemetry.NOTICE.split(";")[0] not in res.output


def test_datahub_cli_switch_turns_it_off(sink: FakeSink) -> None:
    telemetry.HOME.mkdir(parents=True)
    (telemetry.HOME / telemetry.DATAHUB_CONFIG).write_text(
        json.dumps({"client_id": "x", "enabled": False})
    )
    run("explain", "telemetry")
    assert sink.sent == []


def _datahub_wrote_off() -> None:
    """What the datahub package writes the first time it loads in CI (deploy and status load it)."""
    telemetry.HOME.mkdir(parents=True, exist_ok=True)
    (telemetry.HOME / telemetry.DATAHUB_CONFIG).write_text(
        json.dumps({"client_id": "x", "enabled": False})
    )


def test_a_ctx_workflow_is_counted_although_datahub_turned_itself_off(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CTX_WORKFLOW", "deploy")
    _datahub_wrote_off()
    run("explain", "telemetry")
    assert events(sink)["ctx_command"]["workflow"] == "deploy"


def test_other_ci_still_reads_the_datahub_switch(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    _datahub_wrote_off()
    run("explain", "telemetry")
    assert sink.sent == []


def test_ctx_switches_still_turn_a_ctx_workflow_off(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CTX_WORKFLOW", "deploy")
    monkeypatch.setenv("CTX_TELEMETRY_ENABLED", "false")
    run("explain", "telemetry")
    assert sink.sent == []


@pytest.mark.parametrize("has_ctx_yaml", [True, False])
def test_a_workflow_from_before_ctx_workflow_is_known_by_its_name(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_ctx_yaml: bool
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKFLOW", "ctx drift")
    if has_ctx_yaml:
        (tmp_path / "ctx.yaml").write_text("profile: {}\n")
    _datahub_wrote_off()
    run("explain", "telemetry")
    if has_ctx_yaml:
        assert events(sink)["ctx_command"]["workflow"] == "drift"
    else:
        assert sink.sent == []


def test_every_template_names_its_workflow() -> None:
    from importlib.resources import files

    templates = files("datahub_context") / "templates"
    for name, short in telemetry.WORKFLOWS.items():
        wf = yaml.safe_load((templates / f"ctx-{short}.yml").read_text())
        assert wf["name"] == name
        (job,) = wf["jobs"].values()
        assert job["env"]["CTX_WORKFLOW"] == short


def test_ci_sends_no_machine_id_and_no_install(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    run("explain", "telemetry")
    got = events(sink)
    assert set(got) == {"ctx_command"}
    cmd = got["ctx_command"]
    assert cmd["ci"] is True and cmd["ci_provider"] == "github_actions"
    assert cmd["trigger"] == "push"
    assert "machine_id" not in cmd


def test_repo_id_from_ctx_yaml(sink: FakeSink, tmp_path: Path) -> None:
    (tmp_path / "ctx.yaml").write_text("telemetry:\n  repo_id: abc123\n")
    (tmp_path / "sub").mkdir()
    assert telemetry.repo_id(tmp_path / "sub") == "abc123"
    run("explain", "telemetry")
    cmd = events(sink)["ctx_command"]
    assert cmd["repo_id"] == "abc123" and cmd["distinct_id"] == "abc123"


def test_exit_codes_become_outcomes(sink: FakeSink) -> None:
    res = run("explain", "no-such-topic")
    cmd = events(sink)["ctx_command"]
    assert cmd["exit_code"] == res.exit_code != 0
    assert cmd["outcome"] == telemetry.OUTCOMES.get(res.exit_code, "error")
    assert "ctx_error" not in events(sink)


def test_crash_sends_own_frames_never_the_message(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "s3cr3t-table analytics.core.users at /home/someone/repo"

    @main.command(name="boom-for-test", hidden=True)
    def boom() -> None:
        raise ValueError(secret)

    try:
        res = run("boom-for-test")
    finally:
        main.commands.pop("boom-for-test")
    assert isinstance(res.exception, ValueError)
    got = events(sink)
    assert got["ctx_command"]["outcome"] == "crash"
    err = got["ctx_error"]
    assert err["exception"] == "builtins.ValueError"
    assert err["frames"] and all(
        f.startswith("datahub_context.") for f in err["frames"]
    )
    assert len(err["fingerprint"]) == 12
    assert secret not in json.dumps(sink.sent)
    assert "/home/" not in json.dumps(sink.sent)


def test_a_failing_sink_changes_nothing(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = FakeSink(boom=True)
    monkeypatch.setattr(telemetry, "_sinks", lambda: [bad])
    res = run("explain", "telemetry")
    assert res.exit_code == 0


def test_notes_add_counts(sink: FakeSink) -> None:
    @main.command(name="note-for-test", hidden=True)
    def noted() -> None:
        telemetry.note(evals_ran=3, error_code="auth_401", skipped=None)
        raise SystemExit(3)

    try:
        run("note-for-test")
    finally:
        main.commands.pop("note-for-test")
    got = events(sink)
    assert got["ctx_command"]["evals_ran"] == 3
    assert "skipped" not in got["ctx_command"]
    assert got["ctx_command"]["outcome"] == "environment"
    assert got["ctx_error"]["error_code"] == "auth_401"
    assert "frames" not in got["ctx_error"]


def test_named_events_for_init_test_deploy() -> None:
    assert telemetry.EVENTS == {
        "init": "ctx_repo_init",
        "test": "ctx_eval_run",
        "deploy": "ctx_deploy",
    }


def test_frames_keep_only_own_packages() -> None:
    assert (
        telemetry._module("/x/site-packages/datahub_context/cli.py")
        == "datahub_context.cli"
    )
    assert (
        telemetry._module("/x/src/datahub_context/answer/run.py")
        == "datahub_context.answer.run"
    )
    assert (
        telemetry._module("/x/site-packages/datahub/emitter/rest.py")
        == "datahub.emitter.rest"
    )
    assert telemetry._module("/x/site-packages/requests/api.py") is None
    assert telemetry._module("/home/me/my_plugin/datahub_context_x.py") is None


def test_sinks_replace_the_builtin(monkeypatch: pytest.MonkeyPatch) -> None:
    class EP:
        def __init__(self, name: str, obj: object, dist: str) -> None:
            self.name, self._obj = name, obj
            self.dist = type("D", (), {"name": dist})()

        def load(self) -> object:
            return self._obj

    own = telemetry.MixpanelSink()
    other = FakeSink()
    off = FakeSink(off="tenant turned analytics off")
    eps = {
        "only": [EP("datahub", own, "datahub-context")],
        "both": [EP("datahub", own, "datahub-context"), EP("cloud", other, "x")],
        "off": [EP("datahub", own, "datahub-context"), EP("cloud", off, "x")],
    }
    for case, want in (("only", [own]), ("both", [other]), ("off", [])):
        monkeypatch.setattr(telemetry.md, "entry_points", lambda group, c=case: eps[c])
        assert telemetry._sinks() == want, case


def test_init_writes_a_random_repo_id(tmp_path: Path) -> None:
    from datahub_context.scaffold import InitOptions, ctx_yaml, parse_domain

    text = ctx_yaml(
        InitOptions(project="p", domains=[parse_domain("sales")], repo_id="r1")
    )
    assert yaml.safe_load(text)["telemetry"] == {"repo_id": "r1"}
    assert "ctx explain telemetry" in text
    bare = ctx_yaml(InitOptions(project="p", domains=[parse_domain("sales")]))
    assert "telemetry" not in yaml.safe_load(bare)


def test_a_repo_without_an_id_is_counted_by_its_first_commit(
    sink: FakeSink, tmp_path: Path, make_repo
) -> None:
    repo = make_repo({"README.md": "x\n"})
    root = git(repo, "rev-list", "--max-parents=0", "HEAD").strip()
    (repo / "more.md").write_text("y\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "more")
    rid = telemetry.first_commit_id(repo)
    assert rid and len(rid) == 32 and root not in rid
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(repo), str(clone))
    assert telemetry.first_commit_id(clone) == rid
    assert telemetry.repo_ids(clone) == (rid, "first_commit")
    (clone / "ctx.yaml").write_text("telemetry:\n  repo_id: abc\n")
    assert telemetry.repo_ids(clone) == ("abc", "config")
    assert telemetry.repo_ids(tmp_path / "nowhere") == (None, None)


def test_help_and_usage_errors_are_not_eval_runs_or_deploys(sink: FakeSink) -> None:
    for args in (
        ["test", "--help"],
        ["deploy", "--help"],
        ["init", "--help"],
        ["test", "--no-such-flag"],
    ):
        sink.sent.clear()
        run(*args)
        got = events(sink)
        assert "ctx_command" in got, args
        assert not set(got) & set(telemetry.EVENTS.values()), args


def test_a_users_exception_class_is_not_named() -> None:
    class PrivateError(Exception):
        pass

    PrivateError.__module__ = "acme_private_plugin.errors"
    assert telemetry.exception_name(PrivateError()) == "other"
    assert telemetry.exception_name(ValueError()) == "builtins.ValueError"
    assert telemetry.exception_name(TimeoutError()) == "builtins.TimeoutError"
    import json as j

    assert (
        telemetry.exception_name(j.JSONDecodeError("m", "d", 0))
        == "json.decoder.JSONDecodeError"
    )


def test_plugins_are_counted_never_named(sink: FakeSink) -> None:
    run("explain", "telemetry")
    cmd = events(sink)["ctx_command"]
    assert isinstance(cmd.get("plugins_installed", 0), int)
    assert "plugins" not in cmd


def test_a_shallow_clone_has_no_first_commit_id(tmp_path: Path, make_repo) -> None:
    repo = make_repo({"a.md": "x\n"})
    (repo / "b.md").write_text("y\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "b")
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow))
    assert telemetry.first_commit_id(shallow) is None


def test_the_repo_named_by_repo_option_gives_the_id(
    sink: FakeSink, tmp_path: Path
) -> None:
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "ctx.yaml").write_text("telemetry:\n  repo_id: there\n")
    run("status", "--repo", str(other))
    assert events(sink)["ctx_command"]["repo_id"] == "there"


def test_a_hanging_sink_delays_the_exit_by_at_most_the_budget(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time as t

    class Slow(FakeSink):
        def send(self, events) -> None:
            t.sleep(30)

    monkeypatch.setattr(telemetry, "_sinks", lambda: [Slow()])
    monkeypatch.setattr(telemetry, "BUDGET", 0.2)
    began = t.monotonic()
    res = run("explain", "telemetry")
    assert res.exit_code == 0
    assert t.monotonic() - began < 5


def test_init_reports_the_id_it_wrote(
    sink: FakeSink, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATAHUB_GMS_URL", "")
    res = run("init", str(tmp_path / "new-repo"), "--domain", "sales")
    written = yaml.safe_load((tmp_path / "new-repo" / "ctx.yaml").read_text())[
        "telemetry"
    ]["repo_id"]
    got = events(sink)
    assert got["ctx_repo_init"]["repo_id"] == written, res.output
    assert got["ctx_repo_init"]["repo_id_source"] == "config"
    assert got["ctx_command"]["distinct_id"] == written


def test_upgrade_writes_the_first_commit_id_once(tmp_path: Path, make_repo) -> None:
    from datahub_context.migrate import okf

    repo = make_repo({"ctx.yaml": "project: p\nroot: .\n"})
    want = telemetry.first_commit_id(repo)
    okf(repo)
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    assert cfg["telemetry"] == {"repo_id": want}
    assert "ctx explain telemetry" in (repo / "ctx.yaml").read_text()
    before = (repo / "ctx.yaml").read_text()
    okf(repo)
    assert (repo / "ctx.yaml").read_text() == before


def test_upgrade_leaves_a_telemetry_key_alone(tmp_path: Path) -> None:
    for text in ("telemetry:\n  repo_id: mine\n", "telemetry: {}\n", "a: [\n"):
        assert telemetry.with_repo_id(text, tmp_path) == text


def test_upgrade_without_history_writes_a_random_id(tmp_path: Path) -> None:
    out = yaml.safe_load(telemetry.with_repo_id("project: p\n", tmp_path))
    assert len(out["telemetry"]["repo_id"]) == 32


def test_upgrade_with_no_commits_yet_writes_a_random_id(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    out = yaml.safe_load(telemetry.with_repo_id("project: p\n", tmp_path))
    assert len(out["telemetry"]["repo_id"]) == 32


def test_upgrade_in_a_shallow_clone_writes_nothing(tmp_path: Path, make_repo) -> None:
    repo = make_repo({"ctx.yaml": "project: p\n", "a.md": "a\n"})
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "two"],
        check=True,
    )
    clone = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True
    )
    assert telemetry.with_repo_id("project: p\n", clone) == "project: p\n"


def test_upgrade_leaves_a_file_it_cannot_append_to_alone(tmp_path: Path) -> None:
    for text in ("{project: p}\n", "project: p\n...\n"):
        assert telemetry.with_repo_id(text, tmp_path) == text
    kept = "project: p\nnote: |+\n  kept\n\n"
    assert yaml.safe_load(telemetry.with_repo_id(kept, tmp_path))["note"] == "kept\n\n"


def test_upgrade_dry_run_shows_the_id_it_will_write(tmp_path: Path, make_repo) -> None:
    repo = make_repo({"ctx.yaml": "project: p\nroot: .\n"})
    want = telemetry.first_commit_id(repo)
    res = run("upgrade", "--repo", str(repo), "--dry-run")
    assert f"repo_id: {want}" in res.output, res.output


def test_sinks_are_found_while_the_command_runs(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sink asking its tenant is asked while the command runs, so the exit's budget is left for sending."""
    order: list = []
    looked_up = threading.Event()

    def lookup() -> list:
        order.append("lookup")
        looked_up.set()
        return [sink]

    real_finish = telemetry.finish

    def a_command_that_ends_after_the_lookup(*a, **kw):
        looked_up.wait(5)
        order.append("exit")
        return real_finish(*a, **kw)

    monkeypatch.setattr(telemetry, "_sinks", lookup)
    monkeypatch.setattr(telemetry, "finish", a_command_that_ends_after_the_lookup)
    assert run("explain", "telemetry").exit_code == 0
    assert "ctx_command" in events(sink)
    assert order == ["lookup", "exit"]  # looked up once, during the command


def test_nothing_is_looked_up_when_telemetry_is_off(
    sink: FakeSink, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list = []
    monkeypatch.setattr(telemetry, "_look_up", lambda run: started.append(run))
    monkeypatch.setenv("CTX_TELEMETRY_ENABLED", "false")
    assert run("explain", "telemetry").exit_code == 0
    assert started == []


def test_every_command_finds_its_sinks_while_it_runs() -> None:
    """Commands of ctx's subgroups (ctx import, ctx cutover) start the lookup too, not only top-level ones."""

    def commands(group: click.Group, path: str):
        for name, cmd in group.commands.items():
            if isinstance(cmd, click.Group):
                yield from commands(cmd, f"{path} {name}")
            else:
                yield f"{path} {name}", cmd

    found = dict(commands(main, "ctx"))
    assert "ctx cutover plan" in found or any(
        k.startswith("ctx cutover ") for k in found
    )
    assert any(k.startswith("ctx import ") for k in found)
    assert [k for k, c in found.items() if not isinstance(c, _Command)] == []
