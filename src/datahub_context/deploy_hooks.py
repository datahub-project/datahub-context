# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Running the deploy hooks (`ctx.deploy_hooks`, SPEC §8.4) around `ctx deploy`: refuse a target that sets what
no installed hook provisions (an optional setting, `evals`, is skipped with a note instead), then, once the pages
are published, run every hook and collect what each did."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any

from datahub_context import deploy_evals
from datahub_context import plugins as pl

NO_HOOK = (
    "{key} needs DataHub Cloud: install DataHub Cloud's plugin for ctx next to ctx (no installed deploy hook "
    "handles {key}; ctx plugins lists them)"
)


@dataclass
class Outcome:
    name: str
    dist: str = ""
    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    environment: bool = False
    skipped: str | None = None
    # What a hook that handles evals found edited in DataHub, and not deployed yet (§5.8; read by --check).
    edited_in_datahub: dict[str, list[str]] = field(default_factory=dict)
    not_deployed: list[str] = field(default_factory=list)
    edited_values: dict[str, dict[str, Any]] = field(default_factory=dict)
    no_baseline: list[str] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "dist": self.dist,
            "ok": self.error is None,
            "changed": bool(self.actions),
            "actions": self.actions,
            "warnings": self.warnings,
            "error": self.error,
            "skipped": self.skipped,
        }


def unhandled(
    target: dict[str, Any], found: list[pl.Loaded], url: str | None, token: str | None
) -> str | None:
    """Why the deploy must stop before writing: the target sets a hook setting no available hook handles."""
    for key in sorted(pl.HOOK_SETTINGS):
        if target.get(key) in (None, False):
            continue
        handlers = [f for f in found if key in getattr(f.obj, "handles", ())]
        if not handlers:
            broken = [pl.describe(f) for f in found if not f.ok]
            return NO_HOOK.format(key=key) + (
                f"; failed to load: {'; '.join(broken)}" if broken else ""
            )
        reasons = [
            f"{f.name}: {why}"
            for f in handlers
            if (why := f.obj.available(pl.target_for(f.obj, url, token)))
        ]
        if len(reasons) == len(handlers):
            return f"{key}: no deploy hook that handles it can run here ({'; '.join(reasons)})"
    return None


def run(
    found: list[pl.Loaded],
    base: pl.DeployContext,
    url: str | None,
    token: str | None,
    graph: Any,
) -> list[Outcome]:
    """Every loaded hook, by name; one that failed to load or is unavailable is reported and skipped."""
    out = []
    for f in found:
        got = Outcome(f.name, f.dist)
        out.append(got)
        if not f.ok:
            got.skipped = f"failed to load: {f.error}"
            continue
        target = pl.target_for(f.obj, url, token)
        why = f.obj.available(target)
        if why:
            got.skipped = why
            continue
        needs = getattr(f.obj, "needs_token", False)
        ctx = dataclasses.replace(base, datahub=target, graph=graph if needs else None)
        try:
            result = f.obj.run(ctx)
        except pl.DeployHookError as e:
            got.error, got.environment = str(e), e.environment
            continue
        except Exception as e:  # noqa: BLE001 - a hook's failure fails the deploy with its message
            got.error = f"{type(e).__name__}: {e}"
            continue
        if result is not None:
            got.actions = list(result.actions)
            got.warnings = list(result.warnings)
            got.skipped = getattr(result, "skipped", None)
            # A hook built before §5.8 has none of these.
            got.edited_in_datahub = {
                str(p): [str(f) for f in fields]
                for p, fields in (
                    getattr(result, "edited_in_datahub", None) or {}
                ).items()
            }
            got.not_deployed = [
                str(p) for p in getattr(result, "not_deployed", None) or ()
            ]
            got.edited_values = dict(getattr(result, "edited_values", None) or {})
            got.no_baseline = [
                str(p) for p in getattr(result, "no_baseline", None) or ()
            ]
    return out


def handlers(found: list[pl.Loaded], key: str) -> list[pl.Loaded]:
    """The hooks that loaded and declare they handle `key`."""
    return [f for f in found if f.ok and key in getattr(f.obj, "handles", ())]


def handle(found: list[pl.Loaded], key: str) -> bool:
    """Whether some hook that loaded declares it handles `key`."""
    return any(f.ok and key in getattr(f.obj, "handles", ()) for f in found)


def evals_note(
    target: dict[str, Any], found: list[pl.Loaded], check: bool = False
) -> str | None:
    """One line when the repo's evals are on but nothing installed publishes them (SPEC §7.7), or, for `--check`,
    compares them (§5.8). A hook that handles them but is unavailable or skips says so itself."""
    if not deploy_evals.enabled(target) or handle(found, deploy_evals.KEY):
        return None
    broken = [pl.describe(f) for f in found if not f.ok]
    if broken:
        # A hook that failed to load may be the one that publishes evals: say why it did not load.
        lead = deploy_evals.NOT_LOADED_CHECK if check else deploy_evals.NOT_LOADED
        return f"{lead}: {'; '.join(broken)}"
    return deploy_evals.NO_HOOK_CHECK if check else deploy_evals.NO_HOOK


def access(
    found: list[pl.Loaded],
    base: pl.DeployContext,
    url: str | None,
    token: str | None,
    graph: Any,
) -> list[tuple[str, pl.AccessCheck]]:
    """What each loaded, available hook says it needs the token to do, checked without writing. A hook that
    provisions a setting the target turns on but does not say what it needs is listed as unknown."""
    out: list[tuple[str, pl.AccessCheck]] = []
    for f in found:
        if not f.ok:
            continue
        target = pl.target_for(f.obj, url, token)
        if f.obj.available(target):
            continue
        check = getattr(f.obj, "access", None)
        got = None
        if callable(check):
            needs = getattr(f.obj, "needs_token", False)
            ctx = dataclasses.replace(
                base, datahub=target, graph=graph if needs else None, dry_run=True
            )
            try:
                got = check(ctx)
            except Exception as e:  # noqa: BLE001 - a hook that cannot check is unknown, never ok
                got = [
                    pl.AccessCheck(
                        f.name, pl.ACCESS_UNKNOWN, f"could not check: {str(e)[:200]}"
                    )
                ]
        if got is None:
            enabled = sorted(
                k
                for k in getattr(f.obj, "handles", ())
                if (
                    deploy_evals.enabled(base.target)
                    if k == deploy_evals.KEY
                    else base.target.get(k) not in (None, False)
                )
            )
            if enabled:
                got = [
                    pl.AccessCheck(
                        f"{', '.join(enabled)} ({f.name})",
                        pl.ACCESS_UNKNOWN,
                        "this deploy hook does not say what it needs the token to do",
                    )
                ]
        out += [(f.name, c) for c in got or ()]
    return out
