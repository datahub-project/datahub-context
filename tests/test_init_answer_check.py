# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx init --set-secrets` configures the evals on DataHub Cloud: fakes for `gh` and the tenant index."""

import json
import subprocess
from importlib import resources
from pathlib import Path

import pytest
import requests
import yaml
from click.testing import CliRunner

from datahub_context import datahub, integrations
from datahub_context.cli import main

GMS = "https://acme.example.com/gms"
INDEX = "https://acme.example.com/integrations/curator/simple/"
REPO = "example-org/analytics-context"
PLUGIN = "datahub-context-plugin"


def _root(*projects: str) -> str:
    links = "".join(f'<a href="{p}/">{p}</a>\n' for p in projects)
    return f"<!DOCTYPE html><html><body>\n{links}</body></html>"


class FakeIndex:
    def __init__(
        self, status: int = 200, text: str = "", error: Exception | None = None
    ):
        self.status, self.text, self.error = status, text, error
        self.requests: list[tuple[str, tuple]] = []

    def __call__(self, url, auth=None, timeout=None):
        self.requests.append((url, auth))
        if self.error:
            raise self.error
        return type("R", (), {"status_code": self.status, "text": self.text})()


CLOUD = _root(
    "datahub-context", "Datahub_Context.Plugin", "datahub-curator", "requests"
)


class FakeGh:
    """`gh variable list/set` and `gh secret set` against in-memory state."""

    def __init__(self, variables: dict[str, str] | None = None):
        self.variables = dict(variables or {})
        self.secrets: dict[str, str] = {}
        self.writes: list[tuple[str, str]] = []

    def __call__(self, cmd, cwd=None, input_text=None):
        assert cmd[0] == "gh", cmd
        if cmd[1:3] == ["variable", "list"]:
            return json.dumps(
                [{"name": k, "value": v} for k, v in self.variables.items()]
            )
        if cmd[1:3] == ["variable", "set"]:
            name, value = cmd[3], cmd[cmd.index("--body") + 1]
            self.variables[name] = value
            self.writes.append(("variable", name))
            return ""
        if cmd[1:3] == ["secret", "set"]:
            assert (
                input_text is not None and input_text not in cmd
            )  # values via stdin only
            self.secrets[cmd[3]] = input_text
            self.writes.append(("secret", cmd[3]))
            return ""
        return ""


@pytest.fixture
def fake_gh(monkeypatch):
    gh = FakeGh()
    monkeypatch.setattr(integrations, "_run", gh)
    return gh


def test_index_url_from_gms_url():
    assert integrations.tenant_index_url(GMS) == INDEX
    assert integrations.tenant_index_url("https://acme.example.com/") == INDEX


def test_cloud_tenant_sets_index_plugin_and_harness(fake_gh):
    index = FakeIndex(text=CLOUD)
    lines = integrations.configure_answer_check(REPO, GMS, "tok", get=index)
    assert fake_gh.variables == {
        "CTX_INDEX_URL": INDEX,
        "CTX_PLUGINS": f"{PLUGIN}>=0.1.0.dev0",
        "CTX_HARNESS": "curator",
    }
    assert (
        fake_gh.secrets == {}
    )  # the workflows send DATAHUB_GMS_TOKEN to the tenant's own index
    assert index.requests == [(INDEX, ("__token__", "tok"))]
    out = "\n".join(lines)
    assert f"serves {PLUGIN}" in out and "set variable CTX_HARNESS = curator" in out
    assert "no index secrets needed" in out
    assert "tok" not in out.replace("token", "")


def test_rerun_is_a_no_op_for_variables(fake_gh):
    integrations.configure_answer_check(REPO, GMS, "tok", get=FakeIndex(text=CLOUD))
    fake_gh.writes.clear()
    lines = integrations.configure_answer_check(
        REPO, GMS, "tok", get=FakeIndex(text=CLOUD)
    )
    assert [w for w in fake_gh.writes if w[0] == "variable"] == []
    assert sum("(already set)" in line for line in lines) == 3


def test_existing_values_are_kept_and_named(monkeypatch):
    gh = FakeGh(
        {
            "CTX_PLUGINS": "my-harness",
            "CTX_HARNESS": "mine",
            "CTX_INDEX_URL": "https://pkgs.example.com/simple/",
        }
    )
    monkeypatch.setattr(integrations, "_run", gh)
    lines = integrations.configure_answer_check(
        REPO, GMS, "tok", get=FakeIndex(text=CLOUD)
    )
    assert gh.variables["CTX_PLUGINS"] == "my-harness"
    assert gh.variables["CTX_HARNESS"] == "mine"
    assert gh.variables["CTX_INDEX_URL"] == "https://pkgs.example.com/simple/"
    assert gh.writes == []
    out = "\n".join(lines)
    assert (
        "CTX_PLUGINS kept as 'my-harness'" in out
        and "gh variable set CTX_PLUGINS" in out
    )
    assert "no index secrets needed" not in out  # a kept index may need its own secrets


def test_another_tenants_index_is_replaced(monkeypatch):
    # A repo moved to a second tenant: the first tenant's index would get the second's token, and CI could not
    # install ctx. A custom index (test above) is kept.
    old = "https://other.example.com/integrations/curator/simple/"
    gh = FakeGh({"CTX_INDEX_URL": old})
    monkeypatch.setattr(integrations, "_run", gh)
    lines = integrations.configure_answer_check(
        REPO, GMS, "tok", get=FakeIndex(text=CLOUD)
    )
    assert gh.variables["CTX_INDEX_URL"] == INDEX
    out = "\n".join(lines)
    assert f"set variable CTX_INDEX_URL = {INDEX} (it was '{old}'" in out
    assert "no index secrets needed" in out


def test_plugins_ctx_chose_from_another_tenants_index_are_replaced_too(monkeypatch):
    old = "https://other.example.com/integrations/curator/simple/"
    gh = FakeGh({"CTX_INDEX_URL": old, "CTX_PLUGINS": "old-plugin>=0.1.0.dev0"})
    monkeypatch.setattr(integrations, "_run", gh)
    integrations.configure_answer_check(REPO, GMS, "tok", get=FakeIndex(text=CLOUD))
    assert gh.variables["CTX_PLUGINS"] != "old-plugin>=0.1.0.dev0"
    # A team's own choice is kept, moved or not.
    gh = FakeGh({"CTX_INDEX_URL": old, "CTX_PLUGINS": "my-harness"})
    monkeypatch.setattr(integrations, "_run", gh)
    integrations.configure_answer_check(REPO, GMS, "tok", get=FakeIndex(text=CLOUD))
    assert gh.variables["CTX_PLUGINS"] == "my-harness"


def test_this_tenants_index_without_its_slash_is_already_set(monkeypatch):
    gh = FakeGh({"CTX_INDEX_URL": INDEX.rstrip("/")})
    monkeypatch.setattr(integrations, "_run", gh)
    lines = integrations.configure_answer_check(
        REPO, GMS, "tok", get=FakeIndex(text=CLOUD)
    )
    assert ("variable", "CTX_INDEX_URL") not in [(w[0], w[1]) for w in gh.writes]
    out = "\n".join(lines)
    assert "CTX_INDEX_URL" in out and "(already set)" in out
    assert "another DataHub" not in out and "no index secrets needed" in out


def test_only_missing_variables_are_added(monkeypatch):
    gh = FakeGh({"CTX_PLUGINS": "my-harness"})
    monkeypatch.setattr(integrations, "_run", gh)
    integrations.configure_answer_check(REPO, GMS, "tok", get=FakeIndex(text=CLOUD))
    assert gh.variables["CTX_PLUGINS"] == "my-harness"
    assert gh.variables["CTX_HARNESS"] == "curator"
    assert gh.secrets == {}


@pytest.mark.parametrize(
    "index",
    [
        FakeIndex(status=404),
        FakeIndex(
            text="<!doctype html><div id='root'></div><script src='/main.js'></script>"
        ),
    ],
    ids=["no-index", "web-app"],
)
def test_non_cloud_sets_nothing(fake_gh, index):
    lines = integrations.configure_answer_check(REPO, GMS, "tok", get=index)
    assert fake_gh.writes == [] and fake_gh.variables == {}
    assert "the evals need DataHub Cloud" in lines[0]


@pytest.mark.parametrize(
    "index, why",
    [
        (FakeIndex(status=401), "token cannot read"),
        (FakeIndex(status=502), "HTTP 502"),
        (FakeIndex(error=requests.ConnectionError()), "cannot reach acme.example.com"),
        (
            FakeIndex(text=_root("datahub-context", "datahub-curator")),
            "does not serve the ctx plugin yet",
        ),
    ],
    ids=["unauthorized", "server-error", "unreachable", "cloud-without-plugin"],
)
def test_undetermined_or_no_plugin_warns_and_sets_nothing(fake_gh, index, why):
    lines = integrations.configure_answer_check(REPO, GMS, "tok", get=index)
    assert fake_gh.writes == []
    assert lines[0].startswith("warning:") and why in lines[0]


def test_dry_run_reads_no_repo_and_writes_nothing(fake_gh):
    lines = integrations.configure_answer_check(
        REPO, GMS, "tok", dry_run=True, get=FakeIndex(text=CLOUD)
    )
    assert fake_gh.writes == []
    assert "would set variable CTX_PLUGINS" in "\n".join(lines)


def _token_can_deploy(self, query, variables=None):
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
                {"urn": u, "privileges": {"canManageEntity": True}}
                for u in variables["u"]
            ]
        }
    return {}


def _unreachable(self, query, variables=None):
    raise ConnectionError("no DataHub here")


def test_cli_init_set_secrets_on_cloud(tmp_path: Path, monkeypatch, fake_gh):
    monkeypatch.setenv("DATAHUB_GMS_URL", GMS)
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", "tok")
    monkeypatch.setattr(
        integrations, "git_init_and_commit", lambda *a, **k: (True, [], [])
    )
    monkeypatch.setattr(
        integrations,
        "github_publish",
        lambda t, r, e: {
            "url": f"https://github.com/{r}",
            "created": True,
            "push": "pushed",
            "detail": None,
            "remote_main": True,
        },
    )
    monkeypatch.setattr(integrations.requests, "get", FakeIndex(text=CLOUD))
    monkeypatch.setattr(datahub.DataHub, "graphql", _token_can_deploy)
    r = CliRunner().invoke(
        main,
        [
            "init",
            str(tmp_path / "repo"),
            "--domain",
            "finance",
            "--github",
            REPO,
            "--set-secrets",
        ],
    )
    assert r.exit_code == 0, r.output
    assert fake_gh.secrets["DATAHUB_GMS_TOKEN"] == "tok"
    assert fake_gh.variables["CTX_HARNESS"] == "curator"
    # A rehearsal's notes said the real run named only two of the three variables it set: it names all three.
    for name, value in fake_gh.variables.items():
        assert f"  set variable {name} = {value}\n" in r.output, name
    assert set(fake_gh.variables) == {"CTX_INDEX_URL", "CTX_PLUGINS", "CTX_HARNESS"}
    # Then the token just stored is checked: can it deploy the repo?
    assert (
        "The DataHub token (ctx doctor):\n  token: urn:li:corpuser:service_1\n"
        in r.output
    )
    assert "  ✓ documents: create\n" in r.output


def test_cli_init_set_secrets_on_non_cloud(tmp_path: Path, monkeypatch, fake_gh):
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080")
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", "tok")
    monkeypatch.setattr(
        integrations, "git_init_and_commit", lambda *a, **k: (True, [], [])
    )
    monkeypatch.setattr(
        integrations,
        "github_publish",
        lambda t, r, e: {
            "url": f"https://github.com/{r}",
            "created": True,
            "push": "pushed",
            "detail": None,
            "remote_main": True,
        },
    )
    monkeypatch.setattr(integrations.requests, "get", FakeIndex(status=404))
    monkeypatch.setattr(datahub.DataHub, "graphql", _unreachable)
    r = CliRunner().invoke(
        main,
        [
            "init",
            str(tmp_path / "repo"),
            "--domain",
            "finance",
            "--github",
            REPO,
            "--set-secrets",
        ],
    )
    assert r.exit_code == 0, r.output
    assert set(fake_gh.secrets) == {"DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN"}
    assert fake_gh.variables == {}
    assert "evals need DataHub Cloud" in r.output


def test_eval_gate_passes_the_harness_variable():
    from datahub_context.scaffold import InitOptions, build

    files = build(InitOptions(project="p", domains=[]))
    gate = files[".github/workflows/ctx-test.yml"]
    assert "CTX_HARNESS: ${{ vars.CTX_HARNESS }}" in gate
    assert "CTX_PLUGINS: ${{ vars.CTX_PLUGINS }}" in gate


def _index_credentials(template: str, **env: str) -> tuple[str, str]:
    """Run a workflow's index-credential lines under bash; return what uv would authenticate with."""
    import subprocess
    from importlib import resources

    text = (resources.files("datahub_context") / "templates" / template).read_text()
    start = text.index("          host() {")
    end = text.index("          fi\n", start) + len("          fi\n")
    script = "\n".join(line[10:] for line in text[start:end].splitlines())
    script += '\nprintf "%s\\n%s" "$UV_INDEX_CTX_USERNAME" "$UV_INDEX_CTX_PASSWORD"'
    base = {
        "CTX_INDEX_URL": "",
        "CTX_INDEX_USERNAME": "",
        "CTX_INDEX_PASSWORD": "",
        "DATAHUB_GMS_URL": "",
        "DATAHUB_GMS_TOKEN": "",
        "PATH": "/usr/bin:/bin",
    }
    out = subprocess.run(
        ["bash", "-c", script],
        env={**base, **env},
        capture_output=True,
        text=True,
        check=True,
    )
    user, _, password = out.stdout.partition("\n")
    return user, password


TENANT = {
    "DATAHUB_GMS_URL": "https://acme.example.com/gms",
    "DATAHUB_GMS_TOKEN": "dh-token",
}


@pytest.mark.parametrize(
    "template", ["ctx-check.yml", "ctx-test.yml", "ctx-deploy.yml", "ctx-drift.yml"]
)
def test_the_tenant_index_gets_the_datahub_token(template):
    assert _index_credentials(template, CTX_INDEX_URL=INDEX, **TENANT) == (
        "__token__",
        "dh-token",
    )
    # The host match ignores case and port.
    assert _index_credentials(
        template,
        CTX_INDEX_URL="https://ACME.example.com:443/integrations/curator/simple/",
        **TENANT,
    ) == ("__token__", "dh-token")


@pytest.mark.parametrize(
    "template", ["ctx-check.yml", "ctx-test.yml", "ctx-deploy.yml", "ctx-drift.yml"]
)
def test_the_datahub_token_never_goes_to_another_host(template):
    other = "https://pkgs.example.net/simple/"
    assert _index_credentials(template, CTX_INDEX_URL=other, **TENANT) == ("", "")
    assert _index_credentials(
        template, CTX_INDEX_URL="https://acme.example.com.evil.net/simple/", **TENANT
    ) == ("", "")
    assert _index_credentials(
        template,
        CTX_INDEX_URL=other,
        CTX_INDEX_USERNAME="u",
        CTX_INDEX_PASSWORD="p",
        **TENANT,
    ) == ("u", "p")


@pytest.mark.parametrize(
    "template", ["ctx-check.yml", "ctx-test.yml", "ctx-deploy.yml", "ctx-drift.yml"]
)
def test_explicit_index_secrets_win(template):
    assert _index_credentials(
        template,
        CTX_INDEX_URL=INDEX,
        CTX_INDEX_USERNAME="u",
        CTX_INDEX_PASSWORD="p",
        **TENANT,
    ) == ("u", "p")


def _check_install(
    tmp_path, plugins: str, plugins_install: bool, ctx_installs: bool = True
) -> list[str]:
    """Run ctx-check.yml's install lines under bash with a fake uv; return each uv call."""
    text = (
        resources.files("datahub_context") / "templates" / "ctx-check.yml"
    ).read_text()
    start = text.index("          index=()")
    end = text.index("          fi\n", text.index("if ! uv tool install", start)) + len(
        "          fi\n"
    )
    script = "\n".join(line[10:] for line in text[start:end].splitlines())
    log = tmp_path / "uv.log"
    uv = tmp_path / "uv"
    fail = "" if plugins_install else 'case "$*" in *--with*) exit 1;; esac\n'
    fail += "" if ctx_installs else "exit 1\n"
    uv.write_text(f'#!/bin/bash\necho "$*" >> {log}\n{fail}exit 0\n')
    uv.chmod(0o755)
    subprocess.run(
        ["bash", "-e", "-c", script],
        env={
            "CTX_INDEX_URL": INDEX,
            "CTX_PLUGINS": plugins,
            "PATH": f"{tmp_path}:/usr/bin:/bin",
        },
        capture_output=True,
        text=True,
        check=ctx_installs,
    )
    return log.read_text().splitlines()


def test_the_check_installs_the_plugins(tmp_path):
    calls = _check_install(tmp_path, "example-ctx-plugin>=0.1", plugins_install=True)
    assert len(calls) == 1
    assert "--with example-ctx-plugin>=0.1" in calls[0] and f"ctx={INDEX}" in calls[0]


def test_a_plugin_that_does_not_install_does_not_fail_the_check(tmp_path):
    calls = _check_install(tmp_path, "example-ctx-plugin>=0.1", plugins_install=False)
    assert len(calls) == 2
    assert "--with" not in calls[1] and f"ctx={INDEX}" in calls[1]


def test_ctx_that_does_not_install_fails_the_check_with_no_plugin_to_blame(tmp_path):
    calls = _check_install(tmp_path, "", plugins_install=True, ctx_installs=False)
    assert len(calls) == 1


def test_only_the_install_and_the_check_have_the_datahub_credentials():
    text = (
        resources.files("datahub_context") / "templates" / "ctx-check.yml"
    ).read_text()
    job = yaml.safe_load(text)["jobs"]["ctx-check"]
    assert job["env"] == {"CTX_WORKFLOW": "check"}
    with_token = [
        s["name"]
        for s in job["steps"]
        if s.get("env", {}).get("DATAHUB_GMS_TOKEN")
        == "${{ secrets.DATAHUB_GMS_TOKEN }}"
    ]
    assert with_token == ["Install ctx", "ctx check"]
