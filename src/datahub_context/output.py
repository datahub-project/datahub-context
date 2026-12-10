# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""How ctx reports: grouped, readable findings for people; one JSON envelope for agents and CI.

Every command's JSON has the same envelope: {schema, command, ok, summary, ..., next}. `next` lists the commands
to run now, in order, so an agent never has to parse prose to know what to do.
"""

import json
import re
from collections.abc import Callable, Sequence
from typing import Any, Literal, NotRequired, TypedDict

import click

from datahub_context.lint import Finding
from datahub_context.rules import RULES, fix_of

SCHEMA = "ctx/v1"
GATE_MARKER = "<!-- ctx-eval-gate -->"  # the PR comment's anchor; not for terminals
EXIT_OK, EXIT_FINDINGS, EXIT_USAGE, EXIT_ENV, EXIT_INCONCLUSIVE = 0, 1, 2, 3, 4
SHOWN = 5  # paths shown per rule before "and N more" (all with --verbose)

KEY = re.compile(r"^([A-Za-z_][\w]*)(?:[:/.]|\s)")


def locate(findings: Sequence[Finding], read: Callable[[str], str | None]) -> None:
    """Fill `line` for findings about a frontmatter key, from the file text."""
    cache: dict[str, list[str]] = {}
    for f in findings:
        if f.line is not None:
            continue
        m = KEY.match(f.message)
        if not m:
            continue
        if f.path not in cache:
            cache[f.path] = (read(f.path) or "").split("\n")
        prefix = m.group(1) + ":"
        f.line = next(
            (i + 1 for i, ln in enumerate(cache[f.path]) if ln.startswith(prefix)),
            None,
        )


def finding_json(f: Finding) -> dict[str, Any]:
    return {
        "rule": f.rule or None,
        "level": f.level,
        "path": f.path,
        "line": f.line,
        "message": f.message,
        "fix": fix_of(f.rule),
        "docs": f"ctx explain {f.rule}" if f.rule in RULES else None,
    }


def next_steps(findings: Sequence[Finding]) -> list[str]:
    """The fix commands for these findings, safe ones first, each once."""
    fixes = [
        fix_of(f.rule) for f in findings if f.level == "error" or f.rule == "PRF003"
    ]
    cmds = sorted(
        {(not fx["safe"], str(fx["cmd"])) for fx in fixes if fx},
    )
    return [c for _, c in cmds]


def envelope(command: str, ok: bool, **body: Any) -> str:
    return json.dumps(
        {"schema": SCHEMA, "command": command, "ok": ok, **body}, indent=1, default=str
    )


# ---------------------------------------------------------------- typed envelopes
# The JSON Schema templates/schemas/ctx-envelope.schema.json says the same: the base every command meets, and
# init's closed body. A key added here goes there too (tests validate every init envelope against it).

TodoKind = Literal["edit", "review", "read", "split", "create"]


class TodoItem(TypedDict):
    """Work that is not a command. `lines`: the text to add to `path`, one line each."""

    kind: TodoKind
    path: str | None
    detail: str
    lines: NotRequired[list[str]]


class Push(TypedDict):
    """What `ctx init --github` did on GitHub. remote_main: GitHub has a main branch now."""

    created: bool
    push: Literal["pushed", "already_pushed", "not_pushed"]
    detail: str | None
    remote_main: bool


class Doctor(TypedDict):
    """ok: true when every check passed, false when one is missing, null when one is unknown or it broke."""

    ok: bool | None
    lines: list[str]
    error: str | None


ProtectionPart = Literal["required_checks", "code_owner_review"]


class Protection(TypedDict):
    """applied: every part is in place. applied_parts: the parts in place now, even when a later one failed."""

    applied: bool
    applied_parts: list[ProtectionPart]
    branch: str
    required_checks: list[str]
    code_owner_review: bool
    existing_rule: bool
    http_status: int | None
    plan_limit: bool | None
    reason: str | None
    manual: str | None


class InitBody(TypedDict):
    dry_run: bool
    path: str
    files: list[str]
    steps: list[str]
    github: str | None
    push: Push | None
    secrets_set: bool
    evals: list[str]
    doctor: Doctor | None
    protection: Protection | None
    warnings: list[str]
    notes: list[str]
    todo: list[TodoItem]


def envelope_schema(command: str | None = None) -> dict[str, Any]:
    """The ctx/v1 JSON Schema: the base envelope, or a command's closed one (only "init" has one so far)."""
    from importlib import resources

    schema = json.loads(
        (
            resources.files("datahub_context")
            / "templates"
            / "schemas"
            / "ctx-envelope.schema.json"
        ).read_text()
    )
    if command is not None:
        schema["$ref"] = f"#/$defs/{command}"
    return dict(schema)


def init_envelope(
    body: InitBody, ok: bool, next_steps: list[str], error: str | None = None
) -> str:
    """ctx init's envelope: the base keys, `error` only when ok is false, then the body."""
    head: dict[str, Any] = {"error": error} if error is not None else {}
    return envelope("init", ok, **head, **body, next=next_steps)


def print_findings(
    findings: Sequence[Finding], verbose: bool = False, quiet: bool = False
) -> None:
    """Group by rule, errors first; each group: title, count, paths, how to fix."""
    groups: dict[tuple[int, str], list[Finding]] = {}
    for f in findings:
        groups.setdefault((f.level != "error", f.rule or f.message), []).append(f)
    for (_, rule), items in sorted(groups.items()):
        r = RULES.get(rule)
        level = items[0].level
        color = "red" if level == "error" else "yellow"
        head = click.style(f"{level} {rule}" if r else level, fg=color, bold=True)
        title = r.title if r else items[0].message
        click.echo(f"{head} {title} ({len(items)})")
        if quiet:
            continue
        shown = items if verbose else items[:SHOWN]
        for f in shown:
            where = f"{f.path}:{f.line}" if f.line else f.path
            msg = "" if not r else f"  {click.style(f.message, dim=True)}"
            click.echo(f"  {where}{msg}")
        if len(items) > len(shown):
            click.echo(f"  ... and {len(items) - len(shown)} more (--verbose)")
        if r and r.fix:
            click.echo(f"  fix: {r.fix}")
        elif r:
            click.echo(f"  why: ctx explain {r.id}")


def print_summary(
    pages: int,
    evals: int,
    errors: int,
    warnings: int,
    steps: list[str],
    ignored: int = 0,
    metrics: int = 0,
    models: int = 0,
    skills: int = 0,
    contracts: int = 0,
) -> None:
    def n(k: int, word: str) -> str:
        return f"{k} {word}" + ("" if k == 1 else "s")

    ok = errors == 0
    mark = click.style("✓" if ok else "✗", fg="green" if ok else "red", bold=True)
    extra = f" ({ignored} ignored by ctx_ignore)" if ignored else ""
    # Metrics, semantic models, skills and data contracts only when the repo has some: most repos are pages alone.
    ossie = "".join(
        f"{n(k, word)}, "
        for k, word in (
            (metrics, "metric"),
            (models, "semantic model"),
            (skills, "skill"),
            (contracts, "data contract"),
        )
        if k
    )
    click.echo(
        f"{mark} {n(pages, 'page')}, {ossie}{n(evals, 'eval')}: {n(errors, 'error')}, "
        f"{n(warnings, 'warning')}{extra}"
    )
    for s in steps:
        click.echo(f"next: {s}")
