# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Anonymous usage and failure telemetry (SPEC.md §12), so the maintainers see adoption and fix failures without
waiting for a report.

One event per command, plus `ctx_install` (first run on a machine, outside CI), `ctx_repo_init`, `ctx_eval_run`,
`ctx_deploy` and `ctx_error` (ctx itself failed). An event carries versions, the command, its outcome, its duration,
counts, and for a failure the exception class and ctx's own stack frames (module, function, line). Never a name,
a path, a URL, a message, page text or an eval question. The repo is a random id that `ctx init` writes to ctx.yaml.

On by default, in CI too. Off with CTX_TELEMETRY_ENABLED=false, DATAHUB_TELEMETRY_ENABLED=false or DO_NOT_TRACK=1,
or `datahub telemetry disable`. Sending never fails or noticeably slows a command.

Where events go is a plugin (`ctx.telemetry_sinks`, §8.4): ctx ships one that sends to the DataHub project's
public endpoint, used when no other sink is installed. An installed sink replaces it.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import importlib.metadata as md
import json
import os
import platform
import subprocess
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any, ClassVar

import click
import requests
import yaml

API = 1
GROUP = "ctx.telemetry_sinks"
BUILTIN = "datahub"
OFF_VARS = ("CTX_TELEMETRY_ENABLED", "DATAHUB_TELEMETRY_ENABLED")
# Where the notice and the machine id live (the datahub CLI keeps its own config beside it).
HOME = Path.home() / ".datahub"
STATE = "ctx-telemetry.json"
DATAHUB_CONFIG = "telemetry-config.json"
# The datahub CLI's public project and endpoint: ctx is a DataHub CLI, so its events sit beside the CLI's.
ENDPOINT = "https://track.datahubproject.io/mp/track"
TOKEN = "5ee83d940754d63cacbf7d34daa6f44a"
TIMEOUT = (1.0, 2.0)
# How long a command waits for its events to go, at exit; a slow network loses them instead of delaying the exit.
BUDGET = 1.5
# An exception's class is named only when it is one of these packages' or the standard library's; any other could
# name the user's own code, so it is "other".
NAMED_EXCEPTIONS = (
    "builtins",
    "datahub_context",
    "datahub",
    "click",
    "requests",
    "urllib3",
    "yaml",
)
# Frames from these packages are kept in a failure's stack; everything else (the user's code, other libraries) is
# dropped.
OWN_PACKAGES = ("datahub_context", "datahub")
MAX_FRAMES = 12
NOTICE = (
    "ctx sends anonymous usage and failure counts (no names, paths or content) to help its maintainers fix "
    "issues; set CTX_TELEMETRY_ENABLED=false or DO_NOT_TRACK=1 to turn it off. See ctx explain telemetry."
)
# CI providers, by the variable each sets; any of CI_VARS alone means "some CI".
CI_PROVIDERS = {
    "GITHUB_ACTIONS": "github_actions",
    "GITLAB_CI": "gitlab",
    "CIRCLECI": "circleci",
    "BUILDKITE": "buildkite",
    "JENKINS_URL": "jenkins",
    "TF_BUILD": "azure_pipelines",
    "BITBUCKET_BUILD_NUMBER": "bitbucket",
    "TEAMCITY_VERSION": "teamcity",
    "CODEBUILD_BUILD_ID": "codebuild",
}
CI_VARS = ("CI", "BUILD_ID", "BUILD_NUMBER", "RUN_ID", *CI_PROVIDERS)
OUTCOMES = {0: "ok", 1: "findings", 2: "usage", 3: "environment", 4: "inconclusive"}
# The workflows `ctx init` writes, by their `name:` (GitHub's GITHUB_WORKFLOW): each also sets CTX_WORKFLOW. A run in
# one of them is a context repo's own CI, which is counted (see disabled()).
WORKFLOWS = {
    "ctx check": "check",
    "ctx test": "test",
    "ctx deploy": "deploy",
    "ctx drift": "drift",
}
# The commands with an event of their own, besides ctx_command.
EVENTS = {"init": "ctx_repo_init", "test": "ctx_eval_run", "deploy": "ctx_deploy"}


class TelemetrySink:
    """Where telemetry events go. `send` gets the events (each `{"event": name, "properties": {...}}`) and must not
    raise: ctx catches anything it does, and never retries. `enabled()` returns None, or why this sink sends
    nothing here (a tenant that turned analytics off)."""

    api: ClassVar[int] = API

    def enabled(self) -> str | None:
        return None

    def send(self, events: Sequence[Mapping[str, Any]]) -> None:
        raise NotImplementedError


class MixpanelSink(TelemetrySink):
    """ctx's own sink: the datahub CLI's public Mixpanel project, through its endpoint, with no IP geolocation."""

    endpoint: str = ENDPOINT
    token: str = TOKEN

    def send(self, events: Sequence[Mapping[str, Any]]) -> None:
        data = [
            {
                "event": e["event"],
                "properties": {**e["properties"], "token": self.token},
            }
            for e in events
        ]
        requests.post(
            self.endpoint,
            data={"data": json.dumps(data), "ip": 0, "verbose": 1},
            timeout=TIMEOUT,
        )


def disabled(
    env: Mapping[str, str] | None = None, in_workflow: str | None = None
) -> str | None:
    """Why telemetry is off, or None when it is on. In a workflow `ctx init` wrote (`in_workflow`), the datahub CLI's
    config file is not read: in CI the datahub package writes `enabled: false` there by itself the first time it
    loads (deploy and status load it), which is the package's default, not anyone's choice."""
    env = os.environ if env is None else env
    for var in OFF_VARS:
        if env.get(var, "").strip().lower() in ("0", "false", "no", "off"):
            return var
    if env.get("DO_NOT_TRACK", "").strip().lower() not in ("", "0", "false"):
        return "DO_NOT_TRACK"
    if in_workflow:
        return None
    with contextlib.suppress(OSError, ValueError, AttributeError):
        if json.loads((HOME / DATAHUB_CONFIG).read_text()).get("enabled") is False:
            return "datahub telemetry disable"
    return None


def workflow(
    env: Mapping[str, str] | None = None, repo: Path | None = None
) -> str | None:
    """Which of the workflows `ctx init` writes this runs in (check, test, deploy, drift), else None. CTX_WORKFLOW
    says so; a repo whose workflows predate it is known by the workflow's name and its ctx.yaml."""
    env = os.environ if env is None else env
    if name := env.get("CTX_WORKFLOW", "").strip().lower():
        return name if name in WORKFLOWS.values() else "other"
    if ci(env) == "github_actions" and (
        short := WORKFLOWS.get(env.get("GITHUB_WORKFLOW", ""))
    ):
        here = (repo or Path.cwd()).resolve()
        for d in (here, *here.parents):
            if (d / "ctx.yaml").is_file() or (d / "context" / "ctx.yaml").is_file():
                return short
    return None


def ci(env: Mapping[str, str] | None = None) -> str | None:
    """The CI provider this runs in, "other" for an unknown one, or None outside CI."""
    env = os.environ if env is None else env
    for var, name in CI_PROVIDERS.items():
        if env.get(var):
            return name
    return "other" if any(env.get(v) for v in CI_VARS) else None


def _state() -> dict[str, Any]:
    with contextlib.suppress(OSError, ValueError):
        got = json.loads((HOME / STATE).read_text())
        if isinstance(got, dict):
            return got
    return {}


def _save_state(state: dict[str, Any]) -> bool:
    with contextlib.suppress(OSError):
        HOME.mkdir(parents=True, exist_ok=True)
        (HOME / STATE).write_text(json.dumps(state))
        return True
    return False


def repo_id(start: Path | None = None, here_only: bool = False) -> str | None:
    """The random id `ctx init` wrote to ctx.yaml (`telemetry.repo_id`), from the working directory up (only in
    `start` itself with `here_only`)."""
    here = (start or Path.cwd()).resolve()
    for d in (here,) if here_only else (here, *here.parents):
        for cfg in (d / "ctx.yaml", d / "context" / "ctx.yaml"):
            if cfg.is_file():
                with contextlib.suppress(OSError, yaml.YAMLError, AttributeError):
                    rid = (
                        (yaml.safe_load(cfg.read_text()) or {})
                        .get("telemetry", {})
                        .get("repo_id")
                    )
                    return str(rid) if rid else None
                return None
    return None


def _git(cwd: Path | None, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd or Path.cwd(),
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
    ).stdout.strip()


def first_commit_id(start: Path | None = None) -> str | None:
    """For a repo with no `telemetry.repo_id`: a hash of its first commit, the same in every clone and in CI (ctx's
    workflows fetch the whole history). Recovering the repo from it takes having the repo, not guessing its name.
    None in a shallow clone, whose oldest commit is not the first."""
    try:
        if _git(start, "rev-parse", "--is-shallow-repository") != "false":
            return None
        out = _git(start, "rev-list", "--max-parents=0", "HEAD").split()
    except (OSError, subprocess.SubprocessError):
        return None
    if not out:
        return None
    return hashlib.sha256(f"ctx-repo:{sorted(out)[0]}".encode()).hexdigest()[:32]


def repo_ids(start: Path | None = None) -> tuple[str | None, str | None]:
    """The repo's id and where it came from: ctx.yaml (`config`), else its first commit (`first_commit`)."""
    if rid := repo_id(start):
        return rid, "config"
    if rid := first_commit_id(start):
        return rid, "first_commit"
    return None, None


def new_repo_id() -> str:
    return uuid.uuid4().hex


REPO_ID_COMMENT = "  # Counts this repo in ctx's anonymous telemetry, nothing else (ctx explain telemetry).\n"


def upgrade_repo_id(base: Path) -> str | None:
    """The id `ctx upgrade` writes: the first-commit hash, or a random id when there is truly no history (not a git
    repo, or no commits yet). None (write nothing) in a shallow clone or when git fails: a random id there would
    replace the first-commit id the repo's events already carry, in every clone from then on."""
    if rid := first_commit_id(base):
        return rid
    for args in (
        ("rev-parse", "--is-inside-work-tree"),
        ("rev-parse", "--verify", "-q", "HEAD"),
    ):
        try:
            _git(base, *args)
        except subprocess.CalledProcessError as e:
            no_repo = "not a git repository" in (e.stderr or "")
            if no_repo or args[-1] == "HEAD":
                return new_repo_id()
            return None
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def with_repo_id(text: str, base: Path) -> str:
    """ctx.yaml with `telemetry.repo_id` added when it has no `telemetry` key (upgrade_repo_id). Unchanged when the
    file does not parse, already has a `telemetry` key (the team's to edit), there is no id to write, or appending
    the block would change what the file says."""
    try:
        cfg = yaml.safe_load(text)
    except yaml.YAMLError:
        return text
    if not isinstance(cfg, dict) or "telemetry" in cfg:
        return text
    rid = upgrade_repo_id(base)
    if rid is None:
        return text
    out = (
        (text if text.endswith("\n") else text + "\n")
        + "telemetry:\n"
        + REPO_ID_COMMENT
        + f"  repo_id: {rid}\n"
    )
    try:
        ok = yaml.safe_load(out) == {**cfg, "telemetry": {"repo_id": rid}}
    except yaml.YAMLError:
        ok = False
    return out if ok else text


def _version(dist: str) -> str | None:
    try:
        return md.version(dist)
    except md.PackageNotFoundError:
        return None


def plugins() -> int:
    """How many distributions besides ctx install ctx plugins; never their names, which may be private."""
    eps = md.entry_points()
    dists = {
        ep.dist.name
        for group in eps.groups
        if group.startswith("ctx.")
        for ep in eps.select(group=group)
        if ep.dist and ep.dist.name != "datahub-context"
    }
    return len(dists)


def exception_name(exc: BaseException) -> str:
    """The class, when it is the standard library's or a known package's; "other" when it may be the user's."""
    mod = type(exc).__module__
    top = mod.split(".")[0]
    if top in NAMED_EXCEPTIONS or top in sys.stdlib_module_names:
        return f"{mod}.{type(exc).__qualname__}"
    return "other"


def frames(tb: TracebackType | None) -> list[str]:
    """`module:function:line` for each frame in ctx's own code or the datahub package, innermost last."""
    kept = []
    for fr in traceback.extract_tb(tb):
        mod = _module(fr.filename)
        if mod:
            kept.append(f"{mod}:{fr.name}:{fr.lineno}")
    return kept[-MAX_FRAMES:]


def _module(filename: str) -> str | None:
    parts = Path(filename).with_suffix("").parts
    for i in range(len(parts) - 1, -1, -1):
        if parts[i] in OWN_PACKAGES and (
            i == 0 or parts[i - 1] in ("site-packages", "src", "dist-packages")
        ):
            return ".".join(parts[i:])
    return None


def fingerprint(kind: str, stack: Sequence[str]) -> str:
    """Groups one failure across runs and line shifts: the class and the innermost frames, without lines."""
    top = [s.rsplit(":", 1)[0] for s in stack[-5:]]
    return hashlib.sha256("|".join([kind, *top]).encode()).hexdigest()[:12]


@dataclass
class Run:
    """One ctx command, from start to exit."""

    command: str = ""
    started: float = field(default_factory=time.monotonic)
    props: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None
    # The repo the command works on (`--repo`, `ctx init <path>`); else the working directory.
    repo: Path | None = None
    # The command reached its result and recorded it: only then does init, test or deploy send its own event.
    noted: bool = False
    # Finding the sinks that are on, started by prepare() while the command runs; `sinks` is None until it is done.
    lookup: threading.Thread | None = None
    sinks: list[TelemetrySink] | None = None


_run: Run | None = None


def start() -> Run:
    global _run
    _run = Run()
    return _run


def command(name: str) -> None:
    if _run is not None:
        _run.command = name


def prepare() -> None:
    """Start finding the sinks that are on while the command runs, once its options are read (its --profile and
    --repo): a sink may ask its tenant over the network, which then overlaps the command instead of eating into the
    exit's BUDGET. Never raises; nothing starts when telemetry is off."""
    run = _run
    if run is None or run.lookup is not None:
        return
    with contextlib.suppress(Exception):
        env = os.environ
        if disabled(env, workflow(env, run.repo) if ci(env) else None):
            return
        run.lookup = threading.Thread(
            target=contextvars.copy_context().run, args=(_look_up, run), daemon=True
        )
        run.lookup.start()


def _look_up(run: Run) -> None:
    with contextlib.suppress(Exception):
        run.sinks = _sinks()


def note(**props: Any) -> None:  # noqa: ANN401 - counts and short codes only, never names or text
    """Add counts or a short code to this command's event (`evals_ran=3`, `error_code="auth_401"`)."""
    if _run is not None:
        _run.noted = True
        _run.props.update({k: v for k, v in props.items() if v is not None})


def where(path: Path | str | None) -> None:
    """The repo this command works on, so the event carries its id."""
    if _run is not None and path is not None:
        _run.repo = Path(path)


def repo_option(ctx: click.Context, param: click.Parameter, value: Any) -> Any:  # noqa: ANN401 - click callback
    """`--repo`'s callback: records the repo, returns the value unchanged."""
    where(value)
    return value


def crashed(exc: BaseException) -> None:
    """ctx itself failed: keep the class and ctx's own frames, never the message."""
    if _run is None:
        return
    stack = frames(exc.__traceback__)
    kind = exception_name(exc)
    _run.error = {
        "exception": kind,
        "frames": stack,
        "fingerprint": fingerprint(kind, stack),
    }


def _common(run: Run, env: Mapping[str, str]) -> dict[str, Any]:
    provider = ci(env)
    return {
        "ctx_version": _version("datahub-context"),
        "datahub_version": _version("acryl-datahub"),
        "python": ".".join(map(str, sys.version_info[:2])),
        "os": platform.system().lower(),
        "arch": platform.machine().lower(),
        "ci": provider is not None,
        "ci_provider": provider,
        # What started a GitHub Actions run: push (a merge, for ctx deploy), pull_request, schedule.
        "trigger": env.get("GITHUB_EVENT_NAME")
        if provider == "github_actions"
        else None,
        "command": run.command,
        "workflow": workflow(env, run.repo) if provider else None,
        "plugins_installed": plugins(),
    }


def finish(
    code: int | None, interrupted: bool = False, env: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """Send this command's events, waiting at most BUDGET; returns them (for tests). Never raises."""
    global _run
    run, _run = _run, None
    if run is None or not run.command:
        return []
    env = os.environ if env is None else env
    try:
        if disabled(env, workflow(env, run.repo) if ci(env) else None):
            return []
        state = _state()
        first = "machine_id" not in state
        if first:
            state["machine_id"] = uuid.uuid4().hex
        if not state.get("notice_shown"):
            click.echo(click.style(NOTICE, dim=True), err=True)
            state["notice_shown"] = True
        _save_state(state)
        sent: list[dict[str, Any]] = []
        # Building and sending (git, entry points, a sink asking its tenant, the network) happen off the main thread:
        # what has not finished within the budget is dropped when the process exits.
        # In a copy of this context, so a sink finds the DataHub the command used (its --profile).
        worker = threading.Thread(
            target=contextvars.copy_context().run,
            args=(
                _deliver,
                run,
                code,
                interrupted,
                env,
                state["machine_id"],
                first,
                sent,
            ),
            daemon=True,
        )
        worker.start()
        worker.join(BUDGET)
        return sent
    except BaseException:  # noqa: BLE001 - telemetry never fails or changes a command, Ctrl-C included
        return []


def _deliver(
    run: Run,
    code: int | None,
    interrupted: bool,
    env: Mapping[str, str],
    machine_id: str,
    first: bool,
    sent: list[dict[str, Any]],
) -> None:
    with contextlib.suppress(Exception):
        events = _events(run, code, interrupted, env, machine_id, first)
        sent.extend(events)
        if run.lookup is not None:
            run.lookup.join()  # finish() bounds the wait
        for sink in _sinks() if run.sinks is None else run.sinks:
            with contextlib.suppress(Exception):
                sink.send(events)


def _events(
    run: Run,
    code: int | None,
    interrupted: bool,
    env: Mapping[str, str],
    machine_id: str,
    first: bool,
) -> list[dict[str, Any]]:
    provider = ci(env)
    rid, rid_source = (
        run.props.pop("repo_id", None),
        run.props.pop("repo_id_source", None),
    )
    if not rid:
        rid, rid_source = repo_ids(run.repo)
    base = {
        "distinct_id": rid or machine_id,
        "time": int(time.time()),
        "$insert_id": uuid.uuid4().hex,
        "repo_id": rid,
        "repo_id_source": rid_source,
        # A CI runner's machine id is new each job, so it is left out there.
        "machine_id": None if provider else machine_id,
        **_common(run, env),
    }
    outcome = (
        "interrupted"
        if interrupted
        else "crash"
        if run.error
        else OUTCOMES.get(code or 0, "error")
    )
    props = {
        **base,
        "outcome": outcome,
        "exit_code": code,
        "duration_s": round(time.monotonic() - run.started, 1),
        **run.props,
    }
    events: list[dict[str, Any]] = [{"event": "ctx_command", "properties": props}]
    if run.command in EVENTS and run.noted:
        events.append(
            {
                "event": EVENTS[run.command],
                "properties": {**props, "$insert_id": uuid.uuid4().hex},
            }
        )
    if first and not provider:
        events.append(
            {
                "event": "ctx_install",
                "properties": {**base, "$insert_id": uuid.uuid4().hex},
            }
        )
    if run.error or run.props.get("error_code"):
        events.append(
            {
                "event": "ctx_error",
                "properties": {
                    **base,
                    "$insert_id": uuid.uuid4().hex,
                    "outcome": outcome,
                    "error_code": run.props.get("error_code"),
                    **(run.error or {}),
                },
            }
        )
    return [
        {"event": e["event"], "properties": _clean(e["properties"])} for e in events
    ]


def _clean(props: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in props.items() if v is not None}


def _sinks() -> list[TelemetrySink]:
    """The installed sinks that are on here; ctx's own only when no other is installed."""
    found: list[TelemetrySink] = []
    builtin: TelemetrySink | None = None
    for ep in md.entry_points(group=GROUP):
        with contextlib.suppress(Exception):
            target = ep.load()
            obj = target() if isinstance(target, type) else target
            if getattr(obj, "api", None) != API or not callable(
                getattr(obj, "send", None)
            ):
                continue
            if ep.name == BUILTIN and ep.dist and ep.dist.name == "datahub-context":
                builtin = obj
            else:
                found.append(obj)
    if not found:
        found = [builtin or MixpanelSink()]
    on = []
    for sink in found:
        with contextlib.suppress(Exception):
            if sink.enabled() is None:
                on.append(sink)
    return on
