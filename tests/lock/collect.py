# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What ctx does to a context repo, as text files that can be compared: the behavior lock.

    python tests/lock/collect.py <repo> <out-dir> [--owner-repo example-org/context]

It runs the installed ctx (whichever environment runs this script) on copies of `<repo>`, a git clone, and
writes one file per surface into `<out-dir>`:

- `check.json`: `ctx check --json` with the repo's own rules; `check-all.json`: with every rule selected.
- `fix.txt`: the files `ctx check --fix` writes (listings, domain keys), as full contents.
- `upgrade.txt`: the files `ctx upgrade` writes.
- `new.txt`: the files `ctx new` writes, for each kind.
- `explain.txt`: `ctx explain` (the index and its JSON, with the rules in order) and `ctx explain <ID>` for every
  rule.
- `status.txt`: `ctx status`, as text and JSON.
- `deploy-plan.json` and `deploy-mcps.json`: what `ctx deploy` would publish, offline (needs the `deploy` extra).

tests/test_behavior_lock.py compares these with tests/fixtures/lock/snapshots/; diff_builds.sh compares two ctx
builds on any repo. Only public entry points are used (the CLI, `deploy.plan`, `deploy.recipe`, `pages.Repo`),
so the same script runs against an older build.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml
from click.testing import CliRunner

from datahub_context.cli import main

# Tooling ctx writes into every repo (skills, workflows, agent instructions). It changes with every release and
# is not what the lock is about, so file listings leave it out.
TOOLING = (
    ".claude/",
    ".github/",
    "AGENTS.md",
    "CLAUDE.md",
    ".pre-commit-config.yaml",
    ".ctx/imports/",
)
TODAY = dt.date.today().isoformat()
DOMAINLESS = "<none>"


def _git(root: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        "GIT_AUTHOR_NAME": "lock",
        "GIT_AUTHOR_EMAIL": "lock@example.com",
        "GIT_COMMITTER_NAME": "lock",
        "GIT_COMMITTER_EMAIL": "lock@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout


def git_repo(src: Path, dst: Path) -> Path:
    """`src` (a folder of files) as a git repo with one commit at a fixed date, so its ids and stamps are stable."""
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(".git"))
    _git(dst, "init", "-q", "-b", "main")
    _git(dst, "add", "-A")
    _git(dst, "commit", "-qm", "fixture")
    return dst


def _copy(repo: Path, tmp: Path, name: str) -> Path:
    """A working copy with git history (some commands read HEAD)."""
    dst = tmp / name
    shutil.copytree(repo, dst, symlinks=True)
    return dst


def _normal(text: str, repo: Path) -> str:
    text = text.replace(str(repo.resolve()), "<REPO>").replace(str(repo), "<REPO>")
    return text.replace(TODAY, "<TODAY>")


def _ctx(
    repo: Path, *args: str, env: dict[str, str | None] | None = None
) -> tuple[int, str]:
    r = CliRunner().invoke(
        main, [*args, "-C", str(repo)], catch_exceptions=False, env=env
    )
    return r.exit_code, _normal(r.output, repo)


def _snapshot(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_file() and not rel.startswith(".git/") and not rel.startswith(TOOLING):
            out[rel] = p.read_text(encoding="utf-8", errors="replace")
    return out


def _changes(before: dict[str, str], after: dict[str, str], repo: Path) -> str:
    """Each file the command added, changed or removed, with its new content in full."""
    parts = []
    for path in sorted(set(before) | set(after)):
        if path not in after:
            parts.append(f"=== removed {path}\n")
        elif path not in before:
            parts.append(f"=== added {path}\n{_normal(after[path], repo)}")
        elif before[path] != after[path]:
            parts.append(f"=== changed {path}\n{_normal(after[path], repo)}")
    return "\n".join(parts) if parts else "(no change)\n"


def _run_changing(repo: Path, tmp: Path, name: str, *args: str) -> str:
    work = _copy(repo, tmp, name)
    before = _snapshot(work)
    code, output = _ctx(work, *args)
    return f"$ ctx {' '.join(args)}\nexit {code}\n{output}\n{_changes(before, _snapshot(work), work)}"


def _json(text: str) -> str:
    try:
        return json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
    except ValueError:
        return text


def check(repo: Path, tmp: Path) -> dict[str, str]:
    out = {}
    code, text = _ctx(repo, "check", "--json")
    out["check.json"] = f"exit {code}\n{_json(text)}"
    work = _copy(repo, tmp, "check-all")
    cfg_path = work / "ctx.yaml"
    cfg = yaml.safe_load(cfg_path.read_text()) if cfg_path.exists() else {}
    cfg = cfg if isinstance(cfg, dict) else {}
    cfg["rules"] = {"extends": ["all"]}
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False))
    code, text = _ctx(work, "check", "--json")
    out["check-all.json"] = f"exit {code}\n{_json(text)}"
    return out


def fix(repo: Path, tmp: Path) -> dict[str, str]:
    return {"fix.txt": _run_changing(repo, tmp, "fix", "check", "--fix")}


def upgrade(repo: Path, tmp: Path) -> dict[str, str]:
    return {"upgrade.txt": _run_changing(repo, tmp, "upgrade", "upgrade")}


def _domain(repo: Path) -> str | None:
    try:
        cfg = yaml.safe_load((repo / "ctx.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError):
        return None
    domains = cfg.get("domains") if isinstance(cfg, dict) else None
    return next(iter(domains), None) if isinstance(domains, dict) and domains else None


def new(repo: Path, tmp: Path) -> dict[str, str]:
    d = _domain(repo)
    dom = ["--domain", d] if d else []
    table = "table:db.s.lock_probe"
    kinds = [
        ("guide", ["lock-probe-guide", *dom, "--covers", table]),
        ("table", ["db.s.lock_probe", *dom, "--grain", "one row per probe"]),
        (
            "eval",
            [
                "lock-probe-eval",
                *dom,
                "--covers",
                table,
                "--question",
                "How many probes ran?",
            ],
        ),
        (
            "eval",
            [
                "lock-probe-answer",
                *dom,
                "--covers",
                table,
                "--grading",
                "answer",
                "--question",
                "Who owns it?",
            ],
        ),
        ("decision", ["lock-probe-decision", *dom]),
        ("runbook", ["lock-probe-runbook"]),
        ("routing", ["lock-probe-routing"]),
        ("policy", ["lock-probe-policy", "--covers", table]),
        ("metric", ["lock_probe_metric", *dom, "--title", "Lock probe metric"]),
        ("metric", ["lock_probe_inline", *dom, "--inline", "--covers", table]),
        (
            "semantic-model",
            [
                "lock_probe_model",
                *dom,
                "--metric",
                "lock_probe_first",
                "--covers",
                table,
            ],
        ),
        ("skill", ["lock-probe-skill", *dom]),
    ]
    parts = [
        _run_changing(repo, tmp, f"new-{i}", "new", kind, *args)
        for i, (kind, args) in enumerate(kinds)
    ]
    return {"new.txt": "\n".join(parts)}


def explain(repo: Path, tmp: Path) -> dict[str, str]:
    code, text = _ctx(repo, "explain", "--json")
    # Every rule id the envelope names, however it nests them.
    ids = sorted(set(re.findall(r'"([A-Z]{3}\d{3})"', text))) if code == 0 else []
    code0, index = _ctx(repo, "explain")
    parts = [
        f"=== ctx explain (exit {code0})\n{index}",
        f"=== ctx explain --json (exit {code})\n{_json(text)}",
    ]
    for rid in ids:
        code, body = _ctx(repo, "explain", rid)
        parts.append(f"=== {rid} (exit {code})\n{body}")
    return {"explain.txt": "\n".join(parts)}


def status(repo: Path, tmp: Path) -> dict[str, str]:
    """`ctx status` without what depends on the machine: no DataHub credentials, and no `access` (credentials,
    gh on PATH)."""
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env: dict[str, str | None] = {
        "HOME": str(home),
        "DATAHUB_GMS_URL": None,
        "DATAHUB_GMS_TOKEN": None,
    }
    code, text = _ctx(repo, "status", env=env)
    text = "".join(ln for ln in text.splitlines(True) if not ln.startswith("  access"))
    jcode, jtext = _ctx(repo, "status", "--json", env=env)
    try:
        data = json.loads(jtext)
        data.pop("access", None)
        jtext = json.dumps(data)
    except ValueError:
        pass
    return {
        "status.txt": f"exit {code}\n{text}\n=== --json (exit {jcode})\n{_json(jtext)}"
    }


NOW_MS = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)


def _scrub(value: Any) -> Any:
    """MCPs without what changes run to run: system metadata (run id, last observed) and stamps taken at run
    time. Stamps from the repo's history (its commits are at fixed dates) are kept."""
    if isinstance(value, dict):
        return {
            k: "<NOW>"
            if k == "time" and isinstance(v, int) and abs(v - NOW_MS) < 86_400_000
            else _scrub(v)
            for k, v in value.items()
            if k != "systemMetadata"
        }
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def deploy(repo: Path, tmp: Path, owner_repo: str) -> dict[str, str]:
    from datahub_context import deploy as dp
    from datahub_context.pages import Repo

    r = Repo(repo, ref="HEAD")
    cfg = r.config()
    target = dp.datahub_target(cfg) or {}
    graph = dp.plan(r, owner_repo, cfg, target)
    out = {
        "deploy-plan.json": _normal(
            json.dumps(graph, indent=2, sort_keys=True, default=str), repo
        )
        + "\n"
    }
    try:
        from datahub.ingestion.run.pipeline import Pipeline
    except ImportError:
        out["deploy-mcps.json"] = "(skipped: the deploy extra is not installed)\n"
        return out
    sink = tmp / "mcps.json"
    rec = dp.recipe(
        repo_path=repo,
        prefix=r.prefix,
        owner_repo=owner_repo,
        branch="main",
        ref="HEAD",
        target=target,
        sink={"type": "file", "config": {"filename": str(sink)}},
        graph=graph,
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    from datahub.emitter.serialization_helper import pre_json_transform

    from datahub_context import deploy_skills as ds

    # Skills are written after the pipeline (SPEC §11.5): their records, as a dry run lists them.
    skill_mcps = ds.write(graph.get("skills") or [], None, graph.get("codeowners_url"))[
        0
    ]
    mcps = _scrub(
        json.loads(sink.read_text())
        + [pre_json_transform(m.to_obj()) for m in skill_mcps]
    )
    mcps.sort(
        key=lambda m: (
            m.get("entityUrn", ""),
            m.get("aspectName", ""),
            json.dumps(m, sort_keys=True),
        )
    )
    out["deploy-mcps.json"] = (
        _normal(json.dumps(mcps, indent=2, sort_keys=True), repo) + "\n"
    )
    return out


def collect(repo: Path, owner_repo: str = "example-org/context") -> dict[str, str]:
    """Every surface, as {file name: text}."""
    steps: list[Callable[[Path, Path], dict[str, str]]] = [
        check,
        fix,
        upgrade,
        new,
        explain,
        status,
    ]
    out: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        for step in steps:
            out.update(step(repo, tmp))
        out.update(deploy(repo, tmp, owner_repo))
    return out


def main_(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("repo", type=Path)
    ap.add_argument("out", type=Path)
    ap.add_argument("--owner-repo", default="example-org/context")
    a = ap.parse_args(argv)
    a.out.mkdir(parents=True, exist_ok=True)
    for name, text in collect(a.repo, a.owner_repo).items():
        (a.out / name).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main_())
