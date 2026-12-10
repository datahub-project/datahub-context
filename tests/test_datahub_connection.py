# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ctx finds DataHub the way the datahub CLI does: --datahubenv, --profile/DATAHUB_PROFILE, DATAHUB_GMS_URL, the
current profile, then ~/.datahubenv."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from datahub_context import integrations
from datahub_context.cli import main
from datahub_context.datahub import DataHub

ENV = ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN", "DATAHUB_PROFILE", "DATAHUB_SKIP_CONFIG")


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _env(path: Path, server: str, token: str | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"gms:\n  server: {server}\n" + (f"  token: {token}\n" if token else "")
    )
    return path


def _profile(home: Path, name: str, server: str, token: str | None = "t") -> Path:
    return _env(home / ".datahub" / "profiles" / name / ".datahubenv", server, token)


def test_nothing_configured_says_how_to_connect(home):
    with pytest.raises(
        RuntimeError, match="No DataHub connection: set DATAHUB_GMS_URL"
    ):
        integrations.datahub_connection()
    assert integrations.datahub_server() is None


def test_the_legacy_datahubenv_is_the_last_resort(home):
    _env(home / ".datahubenv", "https://legacy.example.com/gms/", "lt")
    c = integrations.datahub_connection()
    assert (c.url, c.token, c.source, c.profile) == (
        "https://legacy.example.com/gms",
        "lt",
        "~/.datahubenv",
        None,
    )


def test_the_current_profile_beats_the_legacy_file(home):
    _env(home / ".datahubenv", "https://legacy.example.com", "lt")
    _profile(home, "staging", "https://staging.example.com", "st")
    (home / ".datahub" / "current-profile").write_text("staging\n")
    c = integrations.datahub_connection()
    assert (c.url, c.token, c.profile) == (
        "https://staging.example.com",
        "st",
        "staging",
    )
    assert c.source == "profile staging (datahub profile use)"


def test_datahub_gms_url_beats_the_current_profile_and_needs_no_token(
    home, monkeypatch
):
    _profile(home, "staging", "https://staging.example.com")
    (home / ".datahub" / "current-profile").write_text("staging")
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080/")
    c = integrations.datahub_connection()
    assert (c.url, c.token, c.source) == (
        "http://localhost:8080",
        "",
        "DATAHUB_GMS_URL",
    )
    assert integrations.datahub_credentials() == ("http://localhost:8080", "")
    assert integrations.datahub_server() == ("http://localhost:8080", None)


def test_a_named_profile_beats_datahub_gms_url(home, monkeypatch):
    _profile(home, "prod", "https://prod.example.com", "pt")
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080")
    monkeypatch.setenv("DATAHUB_PROFILE", "prod")
    c = integrations.datahub_connection()
    assert (c.url, c.token, c.source) == (
        "https://prod.example.com",
        "pt",
        "profile prod (DATAHUB_PROFILE)",
    )
    _profile(home, "staging", "https://staging.example.com", "st")
    c = integrations.datahub_connection(profile="staging")
    assert (c.url, c.source) == (
        "https://staging.example.com",
        "profile staging (--profile)",
    )


def test_datahubenv_beats_everything(home, monkeypatch, tmp_path):
    monkeypatch.setenv("DATAHUB_PROFILE", "prod")
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080")
    f = _env(tmp_path / "ci.env", "https://ci.example.com", "ct")
    c = integrations.datahub_connection(datahubenv=f)
    assert (c.url, c.token, c.source) == ("https://ci.example.com", "ct", str(f))


def test_an_unknown_profile_names_the_ones_there_are(home, monkeypatch):
    _profile(home, "staging", "https://staging.example.com")
    _profile(home, "prod", "https://prod.example.com")
    monkeypatch.setenv("DATAHUB_PROFILE", "stagin")
    with pytest.raises(
        RuntimeError,
        match=r"no DataHub profile named 'stagin' \(DATAHUB_PROFILE\).*Profiles: prod, staging",
    ):
        integrations.datahub_connection()


def test_skip_config_keeps_to_the_environment(home, monkeypatch):
    _env(home / ".datahubenv", "https://legacy.example.com", "lt")
    monkeypatch.setenv("DATAHUB_SKIP_CONFIG", "true")
    monkeypatch.setenv("DATAHUB_PROFILE", "prod")  # ignored, as by the datahub CLI
    with pytest.raises(RuntimeError, match="No DataHub connection"):
        integrations.datahub_connection()
    monkeypatch.setenv("DATAHUB_GMS_URL", "https://env.example.com")
    assert integrations.datahub_connection().url == "https://env.example.com"


@pytest.mark.parametrize("text", ["gms: [a\n", "gms:\n  token: t\n", "just text\n"])
def test_a_broken_file_says_which_file(home, text):
    (home / ".datahubenv").write_text(text)
    with pytest.raises(RuntimeError, match=str(home / ".datahubenv")):
        integrations.datahub_connection()


def test_an_oauth_session_gets_a_fresh_token(home, monkeypatch):
    pytest.importorskip("datahub.cli.config_utils")
    import datahub.cli.config_utils as cu

    f = _env(home / ".datahubenv", "https://sso.example.com", "expired")
    monkeypatch.setattr(
        cu, "refresh_oauth_token_if_needed", lambda path: "fresh" if path == f else None
    )
    assert integrations.datahub_connection().token == "fresh"


def test_no_token_sends_no_authorization_header():
    assert DataHub("http://localhost:8080", "").headers == {}
    assert DataHub("https://acme.example.com/gms", "t").headers == {
        "Authorization": "Bearer t"
    }


def test_profile_on_a_command_picks_that_profile(home, tmp_path):
    r = CliRunner().invoke(
        main, ["doctor", "--profile", "nope", "--json", "-C", str(tmp_path)]
    )
    assert r.exit_code == 3, r.output
    assert (
        "no DataHub profile named 'nope' (--profile)" in json.loads(r.stdout)["error"]
    )


def test_status_names_the_datahub_and_where_it_came_from(home, tmp_path, monkeypatch):
    _profile(home, "staging", "https://staging.example.com")
    (home / ".datahub" / "current-profile").write_text("staging")
    repo = tmp_path / "repo"
    assert (
        CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"]).exit_code
        == 0
    )
    r = CliRunner().invoke(main, ["status", "-C", str(repo), "--json"])
    access = json.loads(r.stdout)["access"]
    assert access["datahub_url"] == "https://staging.example.com"
    assert access["credentials_from"] == "profile staging (datahub profile use)"
    assert access["datahub_profile"] == "staging"
    r = CliRunner().invoke(main, ["status", "-C", str(repo)])
    assert (
        "DataHub https://staging.example.com from profile staging (datahub profile use)"
        in r.output
    )


def test_set_secrets_refuses_a_connection_without_a_token(home, tmp_path, monkeypatch):
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080")
    r = CliRunner().invoke(
        main,
        [
            "init",
            str(tmp_path / "repo"),
            "--github",
            "acme/context",
            "--set-secrets",
            "--json",
        ],
    )
    assert r.exit_code == 3, r.output
    assert "--set-secrets stores a token for CI" in json.loads(r.stdout)["error"]


def test_the_default_profile_is_the_legacy_file(home, monkeypatch):
    _env(home / ".datahubenv", "https://legacy.example.com", "lt")
    _profile(home, "staging", "https://staging.example.com")
    monkeypatch.setenv(
        "DATAHUB_PROFILE", "default"
    )  # what `datahub profile use --shell default` exports
    c = integrations.datahub_connection()
    assert (c.url, c.profile) == ("https://legacy.example.com", "default")
    monkeypatch.setenv("DATAHUB_PROFILE", "nope")
    with pytest.raises(RuntimeError, match="Profiles: default, staging"):
        integrations.datahub_connection()


@pytest.mark.parametrize("name", ["../..", "Prod", "-x", "a/b"])
def test_a_profile_name_the_datahub_cli_refuses_is_refused(home, name):
    with pytest.raises(RuntimeError, match="is not a DataHub profile name"):
        integrations.datahub_connection(profile=name)


def test_an_explicit_profile_with_skip_config_is_an_error(home, monkeypatch):
    monkeypatch.setenv("DATAHUB_SKIP_CONFIG", "true")
    monkeypatch.setenv("DATAHUB_GMS_URL", "https://env.example.com")
    with pytest.raises(
        RuntimeError, match="cannot be combined with DATAHUB_SKIP_CONFIG"
    ):
        integrations.datahub_connection(profile="prod")


def test_status_reads_an_oauth_file_without_refreshing_it(home, monkeypatch):
    pytest.importorskip("datahub.cli.config_utils")
    import datahub.cli.config_utils as cu

    _env(home / ".datahubenv", "https://sso.example.com", "held")
    _profile(home, "x", "https://sso.example.com", "held")
    refreshed: list = []
    # Recorded, not raised: _refreshed swallows any error from a refresh.
    monkeypatch.setattr(
        cu,
        "refresh_oauth_token_if_needed",
        lambda path: refreshed.append(path) or "fresh",
    )
    assert integrations.datahub_connection(refresh=False).token == "held"
    assert integrations.datahub_connection(profile="x", refresh=False).token == "held"
    assert refreshed == []


def test_a_profile_lasts_one_command_and_reaches_other_threads(home, tmp_path):
    import contextvars
    import threading

    _profile(home, "prod", "https://prod.example.com")
    seen = {}

    def worker():
        seen["url"] = integrations.datahub_connection().url

    token = integrations.PROFILE.set("prod")
    try:
        t = threading.Thread(target=contextvars.copy_context().run, args=(worker,))
        t.start()
        t.join()
    finally:
        integrations.PROFILE.reset(token)
    assert seen["url"] == "https://prod.example.com"
    CliRunner().invoke(
        main, ["doctor", "--profile", "prod", "--json", "-C", str(tmp_path)]
    )
    assert integrations.PROFILE.get() is None  # cleared when the command ended
