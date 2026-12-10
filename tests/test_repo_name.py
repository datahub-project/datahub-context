# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A repo not yet on GitHub still publishes: its documents are named after its folder (local/<folder>), and once it
has a GitHub origin remote they are named after that, even when the identity map recorded the folder name."""

import subprocess
from pathlib import Path

from datahub_context.cli import _github_repo, _local_note, _repo_name
from datahub_context.pages import Repo
from datahub_context.reconcile import MAP_PATH


def _repo(tmp_path: Path, name: str = "acme-context") -> Path:
    root = tmp_path / name
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def test_a_repo_without_a_remote_is_named_after_its_folder(tmp_path):
    root = _repo(tmp_path)
    repo = Repo(root)
    assert _github_repo(repo) is None
    assert _repo_name(repo) == "local/acme-context"
    note = _local_note("local/acme-context")
    assert note and "local/acme-context" in note and "GitHub" in note


def test_a_folder_name_that_is_not_a_repo_name_is_made_one(tmp_path):
    assert _repo_name(Repo(_repo(tmp_path, "my context"))) == "local/my-context"


def test_a_github_remote_names_the_repo(tmp_path):
    root = _repo(tmp_path)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "git@github.com:example-org/analytics.git",
        ],
        check=True,
    )
    assert _repo_name(Repo(root)) == "example-org/analytics"
    assert _local_note("example-org/analytics") is None


def test_a_folder_name_in_the_identity_map_gives_way_to_the_remote(tmp_path):
    root = _repo(tmp_path)
    (root / ".ctx").mkdir()
    (root / MAP_PATH).write_text("version: 1\npublish:\n  repo: local/acme-context\n")
    assert _repo_name(Repo(root)) == "local/acme-context"
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "https://github.com/example-org/analytics",
        ],
        check=True,
    )
    assert _repo_name(Repo(root)) == "example-org/analytics"


def test_a_github_name_in_the_identity_map_wins_over_the_remote(tmp_path):
    root = _repo(tmp_path)
    (root / ".ctx").mkdir()
    (root / MAP_PATH).write_text("version: 1\npublish:\n  repo: example-org/context\n")
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "remote",
            "add",
            "origin",
            "https://github.com/example-org/analytics",
        ],
        check=True,
    )
    assert _repo_name(Repo(root)) == "example-org/context"
