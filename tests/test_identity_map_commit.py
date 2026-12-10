# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Deploy reads the identity map from git: when the working tree's copy differs, it says so."""

import subprocess
from pathlib import Path

from datahub_context.cli import _uncommitted_map_note


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _repo(tmp_path: Path, root: str = "") -> Path:
    path = tmp_path / "repo"
    (path / root / ".ctx").mkdir(parents=True)
    _git(path, "init", "-q")
    _git(
        path,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "start",
    )
    return path


def _commit(path: Path) -> None:
    _git(path, "add", "-A")
    _git(
        path,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "-m",
        "map",
    )


def test_an_uncommitted_identity_map_is_noted_until_it_is_committed(tmp_path):
    path = _repo(tmp_path)
    assert _uncommitted_map_note(path, "", None) is None
    (path / ".ctx/datahub.yaml").write_text("version: 1\n")
    note = _uncommitted_map_note(path, "", None)
    assert note and ".ctx/datahub.yaml" in note and "commit" in note
    _commit(path)
    assert _uncommitted_map_note(path, "", None) is None
    (path / ".ctx/datahub.yaml").write_text("version: 1\ndomains: {}\n")
    assert _uncommitted_map_note(path, "", "HEAD")


def test_the_map_is_looked_for_under_the_context_root(tmp_path):
    path = _repo(tmp_path, "context")
    (path / "context/.ctx/datahub.yaml").write_text("version: 1\n")
    assert _uncommitted_map_note(path, "context", None)
    assert _uncommitted_map_note(path, "", None) is None


def test_a_deploy_of_another_ref_says_nothing_about_the_working_tree(tmp_path):
    path = _repo(tmp_path)
    (path / ".ctx/datahub.yaml").write_text("version: 1\n")
    assert _uncommitted_map_note(path, "", "main") is None


def test_outside_git_there_is_no_note(tmp_path):
    assert _uncommitted_map_note(tmp_path, "", None) is None
