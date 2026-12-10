# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import os
import subprocess
from pathlib import Path

import pytest

# Every process the tests start (ctx in a subprocess, a plugin's own venv) inherits this: tests never send telemetry.
os.environ["CTX_TELEMETRY_ENABLED"] = "false"


def git(cwd: Path, *a: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch) -> None:
    """ctx commits with git (init, deploy, the test repos), and CI runners have no git identity."""
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@t")


@pytest.fixture(autouse=True)
def _no_telemetry(monkeypatch, tmp_path_factory) -> None:
    """Tests never send telemetry or touch ~/.datahub; test_telemetry.py turns it on against a fake sink."""
    from datahub_context import telemetry

    monkeypatch.setenv("CTX_TELEMETRY_ENABLED", "false")
    monkeypatch.setattr(telemetry, "HOME", tmp_path_factory.mktemp("home") / ".datahub")


@pytest.fixture(autouse=True)
def _no_okf_probe(monkeypatch) -> None:
    """ctx init never asks a developer's own DataHub (~/.datahubenv) whether it has okfProperties."""
    from datahub_context import integrations

    monkeypatch.setattr(integrations, "okf_supported", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_developer_datahub(monkeypatch, tmp_path_factory) -> None:
    """ctx never finds the developer's own DataHub (~/.datahub profiles, ~/.datahubenv) unless a test sets HOME."""
    from datahub_context import integrations

    real, empty = Path.home(), tmp_path_factory.mktemp("datahub-home")
    monkeypatch.setattr(
        integrations, "_home", lambda: empty if Path.home() == real else Path.home()
    )
    for k in ("DATAHUB_PROFILE", "DATAHUB_SKIP_CONFIG"):
        monkeypatch.delenv(k, raising=False)
    integrations.PROFILE.set(None)


@pytest.fixture
def make_repo(tmp_path: Path):
    """A git repo with the given files committed on main."""

    def make(files: dict, name: str = "repo") -> Path:
        root = tmp_path / name
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        git(root, "init", "-q", "-b", "main")
        git(root, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
        git(
            root,
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "-m",
            "init",
        )
        return root

    return make
