# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The behavior lock: what ctx does to the repos under tests/fixtures/lock/repos/ must not change unnoticed.

Context repos install the newest ctx build within minutes of a merge, so a refactor must not change what they
see: `ctx check` findings and messages, the files `--fix`, `upgrade` and `new` write, rule explanations, and what
`ctx deploy` would publish (URNs and aspects). tests/lock/collect.py captures those; this test compares them
with tests/fixtures/lock/snapshots/.

A change that means to alter behavior updates the snapshots and shows the diff in its pull request:

    CTX_LOCK_UPDATE=1 pytest tests/test_behavior_lock.py
"""

import difflib
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / "lock"))
import collect  # noqa: E402

LOCK = Path(__file__).parent / "fixtures" / "lock"
REPOS = sorted(p.name for p in (LOCK / "repos").iterdir() if p.is_dir())
UPDATE = os.environ.get("CTX_LOCK_UPDATE") == "1"


def _diff(name: str, want: str, got: str, limit: int = 60) -> str:
    lines = list(
        difflib.unified_diff(
            want.splitlines(),
            got.splitlines(),
            f"snapshot/{name}",
            f"now/{name}",
            lineterm="",
            n=2,
        )
    )
    more = f"\n... {len(lines) - limit} more lines" if len(lines) > limit else ""
    return "\n".join(lines[:limit]) + more


@pytest.mark.parametrize("name", REPOS)
def test_behavior_is_unchanged(name, tmp_path):
    repo = collect.git_repo(LOCK / "repos" / name, tmp_path / "repo")
    got = collect.collect(repo)
    snaps = LOCK / "snapshots" / name
    if UPDATE:
        snaps.mkdir(parents=True, exist_ok=True)
        for old in snaps.iterdir():
            if old.name not in got:
                old.unlink()
        for file, text in got.items():
            (snaps / file).write_text(text, encoding="utf-8")
        return
    assert snaps.is_dir(), f"no snapshots for {name}: run with CTX_LOCK_UPDATE=1"
    want = {p.name: p.read_text(encoding="utf-8") for p in snaps.iterdir()}
    problems = [f"missing from the run: {f}" for f in sorted(set(want) - set(got))]
    problems += [f"not in the snapshots: {f}" for f in sorted(set(got) - set(want))]
    problems += [
        _diff(f, want[f], got[f])
        for f in sorted(set(want) & set(got))
        if want[f] != got[f]
    ]
    assert not problems, (
        f"ctx behaves differently on the {name} repo. If that is intended, update the snapshots "
        "(CTX_LOCK_UPDATE=1) and say why in the PR.\n\n" + "\n\n".join(problems)
    )


def test_every_fixture_repo_has_snapshots():
    assert sorted(p.name for p in (LOCK / "snapshots").iterdir() if p.is_dir()) == REPOS
