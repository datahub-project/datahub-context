# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Choosing plugins for a command and running the checks and reporters (SPEC §8.4). The CLI prints; this decides."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from datahub_context import plugins as pl
from datahub_context.drift_diff import code, html_line
from datahub_context.lint import Finding

NOT_INSTALLED = "you need a compatible ctx eval harness; DataHub Cloud provides one"


@dataclass
class Picked:
    """A chosen plugin, or why none was: `code` is the exit code to stop with (2 usage, 3 environment)."""

    found: pl.Loaded | None = None
    error: str | None = None
    code: int = 0

    @property
    def obj(self) -> Any:
        return self.found.obj if self.found else None


def _names(found: list[pl.Loaded]) -> str:
    return ", ".join(f.name for f in found) or "none"


def pick_harness(
    found: list[pl.Loaded], wanted: str | None, url: str | None, token: str | None
) -> Picked:
    """The harness to run: the one asked for, else the only one installed. None installed and none asked for is
    not an error: the evals are not run (§8.4)."""
    if wanted:
        hit = next((f for f in found if f.name == wanted), None)
        if hit is None:
            return Picked(
                error=f"the {wanted} harness is not installed (installed: {_names(found)})",
                code=3,
            )
        if not hit.ok:
            return Picked(error=f"harness {pl.describe(hit)}", code=3)
    else:
        ok = [f for f in found if f.ok]
        if not ok:
            return Picked()
        if len(ok) > 1:
            return Picked(
                error=f"several ctx eval harnesses are installed ({_names(ok)}): choose one with "
                "--harness or CTX_HARNESS",
                code=2,
            )
        hit = ok[0]
    reason = hit.obj.available(pl.target_for(hit.obj, url, token))
    if reason:
        return Picked(error=f"the {hit.name} harness cannot run: {reason}", code=3)
    return Picked(hit)


def pick_judge(
    found: list[pl.Loaded],
    wanted: str | None,
    harness: Any,
    url: str | None,
    token: str | None,
) -> Picked:
    """The judge for answers the harness does not grade: the one asked for, else the harness's default, else the
    only one installed. A harness that grades its own answers needs none."""
    if not wanted and harness.grades:
        return Picked()
    name = wanted or getattr(harness, "default_judge", "")
    ok = [f for f in found if f.ok]
    if name:
        hit = next((f for f in found if f.name == name), None)
        if hit is None or not hit.ok:
            return Picked(
                error=f"judge {pl.describe(hit) if hit else name + ' is not installed'}",
                code=3,
            )
    elif len(ok) == 1:
        hit = ok[0]
    else:
        return Picked(
            error=f"the {harness.name} harness does not grade its answers: choose a judge with --judge "
            f"(installed: {_names(ok)})",
            code=2 if ok else 3,
        )
    reason = hit.obj.available(pl.target_for(hit.obj, url, token))
    if reason:
        return Picked(error=f"the {hit.name} judge cannot run: {reason}", code=3)
    return Picked(hit)


@dataclass
class CheckRun:
    name: str
    findings: list[Finding] = field(default_factory=list)
    skipped: str | None = None

    def as_json(self) -> dict[str, Any]:
        from datahub_context.output import finding_json

        return {
            "name": self.name,
            "status": "not checked" if self.skipped else "checked",
            "skipped": self.skipped,
            "findings": [finding_json(f) for f in self.findings],
        }


def run_checks(
    stage: str,
    repo_path: Path,
    root: str,
    head: str | None = None,
    base: str | None = None,
    url: str | None = None,
    token: str | None = None,
    warn: Callable[[str], None] = print,
) -> list[CheckRun]:
    """Every installed check for this stage. A check that fails to load or raises is reported as not checked
    (with why), never as passed, and never stops the command."""
    runs = []
    for f in pl.discover("check"):
        if not f.ok:
            warn(f"warning: check {pl.describe(f)}")
            runs.append(CheckRun(f.name, skipped=f.error))
            continue
        if stage not in getattr(f.obj, "stages", ()):
            continue
        ctx = pl.CheckContext(
            repo_path=repo_path,
            root=root,
            stage=stage,
            head=head,
            base=base,
            target=pl.target_for(f.obj, url, token),
        )
        try:
            r = f.obj.run(ctx)
            runs.append(CheckRun(f.name, list(r.findings), r.skipped))
        except Exception as e:  # noqa: BLE001 - a broken check is not checked, never passed
            runs.append(CheckRun(f.name, skipped=f"failed: {type(e).__name__}: {e}"))
    return runs


def report(
    names: tuple[str, ...], rep: pl.TestReport, echo: Callable[[str], None]
) -> list[dict[str, Any]]:
    """Send the result to each reporter asked for. A reporter that is missing, unavailable or fails is a warning:
    where results go never changes what the check decided."""
    found = {f.name: f for f in pl.discover("reporter")}
    done = []
    for name in names:
        f = found.get(name)
        if f is None or not f.ok:
            msg = pl.describe(f) if f else f"{name} is not installed"
            echo(f"warning: reporter {msg}")
            done.append({"name": name, "ok": False, "detail": msg})
            continue
        why = f.obj.available()
        if why:
            echo(f"warning: reporter {name}: {why}")
            done.append({"name": name, "ok": False, "detail": why})
            continue
        try:
            where = f.obj.report(rep)
            echo(f"reported to {name}: {where}")
            done.append({"name": name, "ok": True, "detail": where})
        except Exception as e:  # noqa: BLE001 - reporting never changes the outcome
            echo(f"warning: reporter {name} failed: {type(e).__name__}: {e}")
            done.append({"name": name, "ok": False, "detail": str(e)})
    return done


# Most warnings and check errors the PR comment lists (the rest are counted), and most characters of each part.
MAX_WARNINGS = 10
MAX_ERRORS = 30
FINDING_CHARS = 300


def finding_line(f: Finding, rule: str | None = None, level: bool = False) -> str:
    """One finding for the PR comment: `rule` path: message on one line, each part cut, mentioning nobody."""

    def cut(text: str) -> str:
        return text if len(text) <= FINDING_CHARS else text[: FINDING_CHARS - 1] + "…"

    rule = f.rule or rule
    return (
        "- "
        + (f"{f.level} " if level else "")
        + (f"{code(cut(rule))} " if rule else "")
        + f"{code(cut(str(f.path)))}: {html_line(cut(f.message))}"
    )


def finding_lines(found: list[Finding], most: int) -> list[str]:
    """The first `most` findings as `finding_line`s, and how many more."""
    lines = [finding_line(f) for f in found[:most]]
    if len(found) > most:
        lines.append(
            f"- and {len(found) - most} more: `ctx test --static` lists them all"
        )
    return lines


def not_run_summary(reason: str, checks: list[CheckRun]) -> str:
    """The PR comment when no harness ran: says so plainly, with what the deterministic checks found."""
    from datahub_context.answer.report import MARKER, TITLE

    lines = [MARKER, f"{TITLE} · ⏭️ Skipped", "", f"The evals did not run: {reason}."]
    findings = [(c.name, f) for c in checks for f in c.findings]
    if findings:
        lines += ["", "Deterministic checks:", ""]
        lines += [finding_line(f, c, level=True) for c, f in findings[:MAX_ERRORS]]
        if len(findings) > MAX_ERRORS:
            lines.append(
                f"- and {len(findings) - MAX_ERRORS} more: `ctx test --static` lists them all"
            )
    return "\n".join(lines) + "\n"
