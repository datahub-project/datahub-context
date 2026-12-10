# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`deploy` on the datahub target in ctx.yaml: what a merge to main does (SPEC.md 7.5).

- `dry_run`: the deploy workflow runs a dry run on each merge; nothing is published. Its job summary lists what
  would be. `ctx init` writes it, so a new repo publishes nothing until the team has seen the dry run and said go.
- `merge`: each merge to main publishes. Absent means `merge`, so a repo from before the setting keeps publishing.
- `release` (publish on a release) is specified, not built: `ctx check` rejects it.

The deploy workflow passes `--on-merge`, so ctx (not the workflow's shell) reads the setting. A person running
`ctx deploy` by hand publishes whatever it says.
"""

import re
from typing import Any

from datahub_context import starters
from datahub_context.codeowners import placeholder_entry

KEY = "deploy"
DRY_RUN = "dry_run"
MERGE = "merge"
RELEASE = "release"
MODES = (DRY_RUN, MERGE)

# What ctx init writes next to `deploy: dry_run`, and ctx upgrade next to the `deploy: merge` it makes visible.
INIT_COMMENT = (
    "merges to main only dry-run (see the run's summary); set merge to publish"
)
UPGRADE_COMMENT = "merges to main publish; dry_run makes them only preview"
NOT_PUBLISHED = "Not published: `deploy` is `dry_run`. When this looks right, set `deploy: merge` in ctx.yaml."
EXPLICIT_DRY_RUN = "Not published: this was a dry run (`ctx deploy --dry-run`)."
PUBLISHED = "Published: DataHub now has the pages and evals listed above."
# ctx doctor and ctx status, for a repo in dry_run.
STATUS_NOTE = "merges dry-run; set deploy: merge to publish"
NOTHING_TO_COMPARE = "deploy is dry_run: nothing is published, nothing to compare"
HAND_RUN_NOTE = "ctx.yaml says deploy: dry_run, so merges to main only dry-run; this run was asked to publish, so it does"
NOT_A_MAPPING = (
    "publish.targets.datahub: its settings must be a mapping (key: value), or nothing"
)
# Most rows the job summary lists; the rest are counted.
MAX_ROWS = 200


def mode(target: dict[str, Any] | None) -> str:
    """What a merge to main does: `dry_run` or `merge` (absent is `merge`). An invalid value comes back as written
    (`valid` says so; `problems` says why, and stops a deploy before it reads the mode)."""
    if not target or KEY not in target:
        return MERGE
    value = target[KEY]
    return value if value in MODES else str(value)


def valid(value: str) -> bool:
    return value in MODES


def describe(value: str) -> str:
    """One line for ctx doctor and ctx status: what a merge to main does under `value` (from `mode`)."""
    if value == DRY_RUN:
        return f"dry_run: {STATUS_NOTE}"
    if value == MERGE:
        return "merge: merges to main publish"
    return f"invalid: deploy: {value} in ctx.yaml is not dry_run or merge; ctx deploy refuses it (ctx check: DPL002)"


def problems(target: dict[str, Any] | None) -> list[str]:
    """An invalid `deploy` setting on the datahub target, as `<where>: <what>`."""
    if not target or KEY not in target or target[KEY] in MODES:
        return []
    if target[KEY] == RELEASE:
        return [
            f"publish.targets.datahub.{KEY}: release is not supported yet; use dry_run or merge"
        ]
    return [
        f"publish.targets.datahub.{KEY}: must be dry_run or merge, not {target[KEY]!r}"
    ]


def cell(text: str) -> str:
    """`text` as one Markdown table cell or list item."""
    return text.replace("|", "\\|").replace("\n", " ")


def _todo_owner(owner: str) -> bool:
    return "TODO" in owner


def _entries(n: int) -> str:
    return f"{n} owner entr{'y' if n == 1 else 'ies'}"


def _owners_cell(p: dict[str, Any]) -> str:
    """A page's Owners cell: what DataHub resolved its owners to when it was asked (`linked`,
    `linked_codeowners`), else the entries as the file and CODEOWNERS write them; CODEOWNERS' marked so."""

    def names(items: list[str]) -> str:
        return ", ".join(f"`{cell(o)}`" for o in items)

    if "linked" in p:
        own, inherited = list(p["linked"]), list(p.get("linked_codeowners") or [])
        if own or inherited:
            return ", ".join(
                x
                for x in (
                    names(own),
                    f"{names(inherited)} (CODEOWNERS)" if inherited else "",
                )
                if x
            )
    # Placeholders name no one: a page whose own owners are only placeholders shows CODEOWNERS' entries.
    own = [o for o in p["owners"] if not placeholder_entry(o)]
    if own:
        return names(own) + (" (not linked)" if "linked" in p else "")
    if p.get("codeowners"):
        return (
            names(p["codeowners"])
            + " (CODEOWNERS"
            + (", not linked)" if "linked" in p else ")")
        )
    return "none"


# An eval's id in a hook's line (`create eval:x`, `add owners to eval:x: ...`), not the tail of a URN (urn:li:eval:).
_EVAL_ID = re.compile(r"(?<![\w:])eval:[\w.-]+")


def eval_count(lines: list[str]) -> int:
    """How many evals the hook's lines are about: one eval is often created and given owners, two lines. A line
    that names no eval id counts as one."""
    ids: set[str] = set()
    other = 0
    for line in lines:
        found = _EVAL_ID.findall(line)
        if found:
            ids.add(found[0])
        else:
            other += 1
    return len(ids) + other


def job_summary(
    repo: str,
    commit: str,
    pages: list[dict[str, Any]],
    *,
    no_identity: list[str],
    held: dict[str, str],
    unresolved: list[str],
    warnings: list[str],
    closing: str,
    evals: list[str] | None = None,
    published: bool = False,
    owners_not_linked: list[str] | None = None,
    owner_entries: int | None = None,
    no_owners: str | None = None,
) -> str:
    """The GitHub job summary of a deploy: each page that would publish (or, `published`, did) with its owners,
    each eval and what the deploy does to it (`evals`: one line each, from the deploy hook that publishes them;
    None: no evals), what needs a person's attention, and `closing` last. `pages`: `path`, `title`, `owners` (as
    the file writes them) and, for a page that names no owner, `codeowners` (the entries CODEOWNERS gives it).
    `no_identity`: the owners that are neither a DataHub URN nor an email (resolved only if DataHub has a user by
    that id). A page looked up in DataHub also has `linked` (the users and groups its own `owners` resolved to) and
    `linked_codeowners` (those CODEOWNERS' entries resolved to): the Owners column shows those. `owners_not_linked`:
    one line per owner entry DataHub has no user or group for, listed in their own section after the evals;
    `owner_entries`: how many distinct entries those are (an entry listed for two reasons is one). `no_owners`: one
    line, first under what needs a look: how many pages and evals publish with no owners because no CODEOWNERS
    entry of theirs names a DataHub user or group, and those entries."""
    lines = [
        f"## ctx deploy: {'published' if published else 'dry run of'} {repo}@{commit[:10]}",
        "",
        f"{'Published' if published else 'Would publish'} {len(pages)} page(s) to DataHub.",
        "",
    ]
    if pages:
        lines += ["| Page | Title | Owners |", "|---|---|---|"]
        for p in pages[:MAX_ROWS]:
            owners = _owners_cell(p)
            lines.append(f"| `{cell(p['path'])}` | {cell(p['title'])} | {owners} |")
        if len(pages) > MAX_ROWS:
            lines.append(f"| and {len(pages) - MAX_ROWS} more | | |")
        lines.append("")
    if evals is not None:
        lines += [
            f"### Evals ({eval_count(evals)})",
            "",
            *[f"- {cell(e)}" for e in evals[:MAX_ROWS]],
            *([f"- and {len(evals) - MAX_ROWS} more"] if len(evals) > MAX_ROWS else []),
            "",
        ]
    if owners_not_linked:
        lines += [
            f"### Owners not linked ({_entries(owner_entries if owner_entries is not None else len(owners_not_linked))})",
            "",
            *[f"- {cell(o)}" for o in owners_not_linked],
            "",
        ]
    todo = sorted(p["path"] for p in pages if any(_todo_owner(o) for o in p["owners"]))
    ownerless = sorted(
        p["path"]
        for p in pages
        # A page that names a TODO owner is in `todo` instead.
        if p["path"] not in todo
        and not any(
            not placeholder_entry(o)
            for o in [*p["owners"], *(p.get("codeowners") or [])]
        )
    )
    notes: list[str] = [no_owners] if no_owners else []
    if todo:
        notes.append(
            f"{len(todo)} page(s) still name a TODO owner: put a DataHub user or group URN, or an email, in "
            f"`owners`: {', '.join(f'`{p}`' for p in todo[:20])}"
            + (f" and {len(todo) - 20} more" if len(todo) > 20 else "")
        )
    if ownerless:
        notes.append(
            f"{len(ownerless)} page(s) have no owners: {', '.join(f'`{p}`' for p in ownerless[:20])}"
            + (f" and {len(ownerless) - 20} more" if len(ownerless) > 20 else "")
        )
    if no_identity:
        notes.append(
            "owners that are neither a DataHub URN nor an email, linked only if DataHub has a user by that id: "
            + ", ".join(f"`{o}`" for o in no_identity[:20])
        )
    stubs = sorted(p for p, why in held.items() if why == starters.HELD)
    if stubs:
        notes.append(
            f"{len(stubs)} page(s) held back, published as UNPUBLISHED until written ({starters.HELD}): "
            + ", ".join(f"`{p}`" for p in stubs[:20])
            + (f" and {len(stubs) - 20} more" if len(stubs) > 20 else "")
        )
    notes += [
        f"held back, published as UNPUBLISHED: `{p}` ({why})"
        for p, why in sorted(held.items())
        if why != starters.HELD
    ]
    if unresolved:
        notes.append(
            "not linked (names nothing DataHub has): "
            + ", ".join(f"`{u}`" for u in unresolved[:20])
        )
    notes += warnings
    if notes:
        lines += ["### Needs a look", ""] + [f"- {cell(n)}" for n in notes] + [""]
    lines.append(closing)
    return "\n".join(lines) + "\n"


def no_identity_owners(pages: list[dict[str, Any]], owner_urn: Any) -> list[str]:
    """The owners, across `pages`, with no DataHub identity of their own (not TODO placeholders)."""
    return sorted(
        {
            o
            for p in pages
            for o in p["owners"]
            if not _todo_owner(o) and owner_urn(o) is None
        }
    )
