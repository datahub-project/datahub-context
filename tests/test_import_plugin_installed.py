# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An importer plugin installed as a package, as a team installs one: its entry point in a venv with this checkout
of ctx, and that venv's `ctx` run as a process (`ctx plugins`, then `ctx import <name>` twice and a real merge).

Offline on a laptop: uv installs from its cache only, which `uv sync` (or any install of this package) fills, and the
test is skipped when uv is not installed or its cache lacks a package. In CI (GITHUB_ACTIONS) uv may use the index,
and the test is never skipped: it runs there or fails."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import git

OSS = Path(__file__).resolve().parents[1]
UV = shutil.which("uv")
CI = os.environ.get("GITHUB_ACTIONS") == "true"
OFFLINE = () if CI else ("--offline",)
PAGE = "domains/sales/guides/orders.md"

PLUGIN = """
import json
import os

from datahub_context.plugins import Importer, SourceItem


class JsonNotes(Importer):
    summary = "Notes from a JSON file (CTX_JSON_NOTES)."

    def available(self, ctx):
        return None if os.environ.get("CTX_JSON_NOTES") else "set CTX_JSON_NOTES to the JSON file"

    def items(self, ctx):
        with open(os.environ["CTX_JSON_NOTES"], encoding="utf-8") as f:
            return [SourceItem(**d) for d in json.load(f)]
"""

PYPROJECT = """[build-system]
requires = ["setuptools>=69"]
build-backend = "setuptools.build_meta"

[project]
name = "ctx-json-notes"
version = "0.1.0"
requires-python = ">=3.11"

[tool.setuptools]
py-modules = ["ctx_json_notes"]

[project.entry-points."ctx.importers"]
jsonnotes = "ctx_json_notes:JsonNotes"
"""

BODY = "one\ntwo\nthree\nfour\nfive\nsix\n"


@pytest.fixture(scope="module")
def ctx_bin(tmp_path_factory) -> Path:
    """A venv with this checkout of ctx and the plugin, installed by uv from its cache."""
    if not UV:
        if CI:
            raise AssertionError("uv is not installed, and CI must run this test")
        pytest.skip("uv is not installed")
    root = tmp_path_factory.mktemp("plugin")
    pkg = root / "pkg"
    pkg.mkdir()
    (pkg / "pyproject.toml").write_text(PYPROJECT)
    (pkg / "ctx_json_notes.py").write_text(PLUGIN)
    venv = root / "venv"
    steps = (
        [UV, "venv", *OFFLINE, "-q", "--python", sys.executable, str(venv)],
        [
            UV,
            "pip",
            "install",
            *OFFLINE,
            "-q",
            "--python",
            str(venv / "bin/python"),
            "-e",
            str(OSS),
            str(pkg),
        ],
    )
    for cmd in steps:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            if not CI and (
                "offline" in r.stderr.lower() or "network" in r.stderr.lower()
            ):
                pytest.skip(
                    f"uv's cache lacks a package for an offline install: {r.stderr.strip()[-300:]}"
                )
            raise AssertionError(f"{' '.join(cmd[:3])}: {r.stderr}")
    return venv / "bin/ctx"


def ctx(
    bin_: Path, repo: Path, source: Path, *args: str
) -> subprocess.CompletedProcess:
    env = {**os.environ, "CTX_JSON_NOTES": str(source), "HOME": str(repo.parent)}
    return subprocess.run(
        [str(bin_), *args], cwd=repo, env=env, capture_output=True, text=True
    )


def notes(path: Path, *items: dict) -> None:
    path.write_text(json.dumps([{"title": i["id"].title(), **i} for i in items]))


def test_an_installed_importer_runs_twice_and_git_merges_the_source_s_change(
    ctx_bin: Path, make_repo, tmp_path: Path
) -> None:
    repo = make_repo({"ctx.yaml": "domains:\n  sales: {}\n"}, "ctx")
    source = tmp_path / "source.json"
    assert ctx(ctx_bin, repo, source, "check", "--fix").returncode == 0
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "listings")

    r = ctx(ctx_bin, repo, source, "plugins")
    assert r.returncode == 0 and "jsonnotes" in r.stdout, r.stdout + r.stderr

    notes(
        source,
        {"id": "orders", "path": "sales/orders.md", "body": BODY, "version": "v1"},
    )
    r = ctx(ctx_bin, repo, source, "import", "jsonnotes", "--json")
    snap = json.loads(r.stdout)["snapshot"]
    assert r.returncode == 0 and snap["changes"]["added"] == [PAGE], r.stdout + r.stderr
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "ctx-import/jsonnotes")
    page = repo / PAGE
    page.write_text(page.read_text().replace("one\n", "one, the team's note\n"))
    git(repo, "commit", "-qam", "team edit")

    notes(
        source,
        {
            "id": "orders",
            "path": "sales/orders.md",
            "body": BODY.replace("six", "SIX"),
            "version": "v2",
        },
    )
    r = ctx(ctx_bin, repo, source, "import", "jsonnotes", "--json")
    snap = json.loads(r.stdout)["snapshot"]
    assert (
        r.returncode == 0
        and snap["changes"]["changed"] == [PAGE]
        and snap["conflicts"] == []
    )
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "ctx-import/jsonnotes")
    text = page.read_text()
    assert "one, the team's note" in text and "SIX" in text
    assert not git(repo, "status", "--porcelain").strip()
    r = ctx(ctx_bin, repo, source, "check")
    assert r.returncode == 0, r.stdout + r.stderr
