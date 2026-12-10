# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The evals in ctx test, run locally: the same runner CI runs, on your working tree, before you open a PR.

Your uncommitted changes (untracked files included) are snapshotted into a commit object with a temporary index,
so nothing in your index, branch or stash changes. Results can hold tenant data, so they go to a cache directory
outside the repo. How a question is asked is a plugin (an eval harness); answer/runner.py is the rest.
"""

import os
import subprocess
import tempfile
from pathlib import Path


def cache_dir() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "ctx"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
    ).stdout.strip()


def snapshot(repo: Path) -> str:
    """A commit of the working tree on top of HEAD; HEAD itself when nothing changed."""
    head = _git(repo, "rev-parse", "HEAD")
    if not _git(repo, "status", "--porcelain"):
        return head
    with tempfile.TemporaryDirectory() as d:
        env = {"GIT_INDEX_FILE": str(Path(d) / "index")}
        _git(repo, "read-tree", "HEAD", env=env)
        _git(repo, "add", "-A", env=env)
        tree = _git(repo, "write-tree", env=env)
    return _git(
        repo,
        "-c",
        "user.name=ctx",
        "-c",
        "user.email=ctx@localhost",
        "commit-tree",
        tree,
        "-p",
        head,
        "-m",
        "ctx: working tree",
    )


def default_base(repo: Path) -> str:
    """Where your change started: the merge base with the remote's default branch, else with main."""
    for ref in ("origin/HEAD", "origin/main", "main"):
        try:
            return _git(repo, "merge-base", "HEAD", ref)
        except subprocess.CalledProcessError:
            continue
    raise RuntimeError(
        "no base: pass --base (no origin/HEAD, origin/main or main to compare with)"
    )


def failure_cause(log: Path) -> str:
    """The last error line in the run's log, for a run that stopped before it compared anything."""
    lines = log.read_text(errors="replace").splitlines() if log.exists() else []
    for line in reversed(lines):
        s = line.strip().lstrip("|+ ").strip()
        if s.startswith(("Error:", "RuntimeError:", "error:")) or s.endswith(
            ("Error", "Exception")
        ):
            return s[:300]
    errors = [ln.strip() for ln in lines if "Error" in ln or "error" in ln]
    return errors[-1][:300] if errors else f"see {log}"
