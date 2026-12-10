# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`write_back` on the datahub target (SPEC §7.7): edits made in DataHub come back to the repo on a schedule.

ctx only reads and validates the setting. A deploy hook (`ctx.deploy_hooks`, §8.4) that declares it handles
`write_back` provisions it on the server; without one, `ctx deploy` refuses a target that sets it.

    publish:
      targets:
      - datahub: {okf: true, write_back: {mode: pull_request, schedule: "0 * * * *"}}
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KEY = "write_back"
# pull_request and direct_commit bring back edits made in DataHub: in one shared pull request, or as commits to the
# branch ctx deploys. proposals brings back DataHub proposals instead, one pull request per page and author, and
# brings back no edit made directly in DataHub: the next deploy replaces it with the repo's version. That is why it
# is not the default while DataHub still accepts direct edits to the pages a repo publishes.
PROPOSALS_MODE = "proposals"
MODES = ("pull_request", "direct_commit", PROPOSALS_MODE)
DEFAULT_MODE = "pull_request"
DEFAULT_SCHEDULE = "0 * * * *"  # hourly, UTC
CONNECTION_PREFIX = "urn:li:dataHubConnection:"
KNOWN = {"mode", "schedule", "connection", "app"}
# The GitHub App whose pull requests are write-back's (`write_back.app`, its slug): DataHub Cloud's.
DEFAULT_APP = "datahub-cloud-app"
# A GitHub App's slug: lowercase letters, digits and hyphens.
_APP_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
# The branch DataHub's sync-back opens its one shared pull request from (the connector's default).
SYNC_BRANCH = "datahub-sync-back"
# Write-back in proposals mode opens one pull request per page and author, each from a branch with this prefix.
PROPOSAL_BRANCH_PREFIX = "datahub/proposal/"
# Open pull requests read when looking for write-back ones, 100 a page.
_MAX_PULL_PAGES = 10
# GitHub lists at most 3000 files of a pull request, 100 a page.
_MAX_FILE_PAGES = 30
# One cron field: numbers, names (MON, JAN), ranges, steps, lists, and the Quartz extras ? L W #.
_CRON_FIELD = re.compile(r"^[0-9A-Za-z*/,\-?#]+$")


def settings(target: dict[str, Any] | None) -> dict[str, Any] | None:
    """The write_back settings with defaults filled in, or None when the target does not set it (or sets it
    off). `true` means every default. Assumes `problems(target)` is empty."""
    raw = (target or {}).get(KEY)
    if raw is None or raw is False:
        return None
    spec = raw if isinstance(raw, dict) else {}
    out = {
        "mode": str(spec.get("mode") or DEFAULT_MODE),
        "schedule": " ".join(str(spec.get("schedule") or DEFAULT_SCHEDULE).split()),
        "timezone": "UTC",
        "app": str(spec.get("app") or DEFAULT_APP),
    }
    if spec.get("connection"):
        out["connection"] = str(spec["connection"])
    return out


def cron_problem(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return "must be a cron expression (5 fields, UTC), e.g. '0 * * * *'"
    fields = value.split()
    if len(fields) != 5:
        return f"{value!r} is not a cron expression: it has {len(fields)} fields, not 5 (minute hour day month weekday)"
    bad = [f for f in fields if not _CRON_FIELD.match(f)]
    if bad:
        return f"{value!r} is not a cron expression: {bad[0]!r} is not a cron field"
    return None


def problems(target: dict[str, Any] | None) -> list[str]:
    """Invalid write_back settings on the datahub target, each as `<where>: <what>`."""
    if not target or KEY not in target:
        return []
    raw = target[KEY]
    where = f"publish.targets.datahub.{KEY}"
    if raw is None or isinstance(raw, bool):
        spec: dict[str, Any] = {}
    elif isinstance(raw, dict):
        spec = raw
    else:
        return [
            f"{where}: must be a mapping (mode, schedule, connection, app), true or false"
        ]
    out = [
        f"{where}.{k}: unknown setting (one of {', '.join(sorted(KNOWN))})"
        for k in spec
        if k not in KNOWN
    ]
    mode = spec.get("mode")
    if mode is not None and mode not in MODES:
        out.append(f"{where}.mode: {mode!r} is not one of {', '.join(MODES)}")
    if "schedule" in spec:
        why = cron_problem(spec["schedule"])
        if why:
            out.append(f"{where}.schedule: {why}")
    conn = spec.get("connection")
    if conn is not None and (
        not isinstance(conn, str) or not conn.startswith(CONNECTION_PREFIX)
    ):
        out.append(
            f"{where}.connection: {conn!r} is not a connection URN ({CONNECTION_PREFIX}...)"
        )
    app = spec.get("app")
    if app is not None and not (isinstance(app, str) and _APP_SLUG.match(app)):
        out.append(
            f"{where}.app: {app!r} is not a GitHub App's slug (as in github.com/apps/<slug>, e.g. {DEFAULT_APP})"
        )
    if raw is not False and raw is not None and target.get("okf") is False:
        # Without okfProperties.raw, sync-back writes a page back as its body alone: the frontmatter would go.
        out.append(
            f"{where}: needs OKF on (remove okf: false from the datahub target), or write-back drops each page's "
            "frontmatter"
        )
    return out


class CannotCheck(Exception):
    """Whether a write-back pull request is open could not be told."""


@dataclass(frozen=True)
class OpenProposal:
    """An open write-back pull request: its number, its link, and the repo paths it changes."""

    number: int
    url: str
    paths: frozenset[str]


Fetch = Callable[[str, Mapping[str, str]], Any]


def is_write_back_branch(name: str) -> bool:
    """A branch DataHub's write-back opens pull requests from: the shared sync-back branch, or one per proposal."""
    return name == SYNC_BRANCH or name.startswith(PROPOSAL_BRANCH_PREFIX)


def is_write_back_pull(
    pr: Mapping[str, Any], owner_repo: str, app: str = DEFAULT_APP
) -> bool:
    """A pull request as GitHub's REST API lists it: from a write-back branch of this repo (not a fork), opened by
    the GitHub App `app` (its slug), whose pull requests GitHub shows as `<app>[bot]`."""
    head = pr.get("head") or {}
    user = pr.get("user") or {}
    return (
        is_write_back_branch(str(head.get("ref") or ""))
        and str((head.get("repo") or {}).get("full_name") or "").lower()
        == owner_repo.lower()
        and user.get("type") == "Bot"
        and str(user.get("login") or "").lower() == f"{app}[bot]".lower()
    )


def proposed_paths(proposals: Sequence[OpenProposal]) -> frozenset[str]:
    """Every repo path the open write-back pull requests change."""
    return frozenset().union(*(p.paths for p in proposals))


def _fetch(url: str, headers: Mapping[str, str]) -> Any:
    req = urllib.request.Request(url, headers=dict(headers))
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - the GitHub API URL only
        return json.loads(resp.read())


def _paths(files: Iterable[Mapping[str, Any]]) -> frozenset[str]:
    """The repo paths a pull request's files change, old names of renamed files included."""
    out: set[str] = set()
    for f in files:
        out.add(str(f["filename"]))
        if f.get("previous_filename"):
            out.add(str(f["previous_filename"]))
    return frozenset(out)


def _proposal(pr: Mapping[str, Any], paths: frozenset[str]) -> OpenProposal:
    return OpenProposal(int(pr["number"]), str(pr.get("html_url") or ""), paths)


def open_proposals(
    owner_repo: str,
    app: str = DEFAULT_APP,
    env: Mapping[str, str] | None = None,
    fetch: Fetch = _fetch,
) -> tuple[OpenProposal, ...]:
    """The write-back pull requests the GitHub App `app` has open on `owner_repo` (`is_write_back_pull`), oldest
    first; empty when none is.

    Their pages' DataHub edits are proposed, not drift: the deploy keeps them until the pull request is merged or
    closed (SPEC §7.7). In CI, ctx's workflows ask GitHub themselves, so the job's token never reaches ctx or its
    plugins: they save the open pull requests from write-back branches, and each one's files, in
    CTX_WRITE_BACK_DIR (`_from_dir`), or GitHub's error in CTX_WRITE_BACK_PR_ERROR. Otherwise ctx asks the GitHub
    API (GITHUB_API_URL, else api.github.com) with GITHUB_TOKEN or GH_TOKEN, or without a token, which reads a
    public repo. Raises CannotCheck when GitHub does not answer, or not in full."""
    env = os.environ if env is None else env
    if env.get("CTX_WRITE_BACK_PR_ERROR"):
        raise CannotCheck(env["CTX_WRITE_BACK_PR_ERROR"].strip()[:200])
    if env.get("CTX_WRITE_BACK_DIR"):
        return _from_dir(Path(env["CTX_WRITE_BACK_DIR"]), owner_repo, app)
    if "CTX_WRITE_BACK_PR" in env:
        return _from_old_workflow(env["CTX_WRITE_BACK_PR"])
    api = (env.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "datahub-context",
    }
    token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = f"{api}/repos/{owner_repo}/pulls"
    try:
        found = []
        # GitHub cannot filter pull requests by a branch prefix: list the open ones and pick. Oldest first, so a
        # pull request opened while the pages are read does not shift one off a page.
        for page in range(1, _MAX_PULL_PAGES + 2):
            if page > _MAX_PULL_PAGES:
                raise CannotCheck(
                    f"more than {_MAX_PULL_PAGES * 100} open pull requests; not all could be read"
                )
            pulls = fetch(
                f"{base}?state=open&sort=created&direction=asc&per_page=100&page={page}",
                headers,
            )
            if not isinstance(pulls, list):
                raise CannotCheck(
                    f"GitHub answered with something other than a list: {str(pulls)[:120]}"
                )
            found += [pr for pr in pulls if is_write_back_pull(pr, owner_repo, app)]
            if len(pulls) < 100:
                break
        out = []
        for pr in found:
            files: list[Any] = []
            for page in range(1, _MAX_FILE_PAGES + 1):
                batch = fetch(
                    f"{base}/{pr['number']}/files?per_page=100&page={page}", headers
                )
                files += batch
                if len(batch) < 100:
                    break
            out.append(_proposal(pr, _paths(files)))
    except urllib.error.HTTPError as e:
        hint = (
            ": set GITHUB_TOKEN or GH_TOKEN to a token that can read the repo's pull requests"
            if e.code in (401, 403, 404)
            else ""
        )
        raise CannotCheck(f"GitHub answered {e.code}{hint}") from None
    except (
        urllib.error.URLError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as e:
        raise CannotCheck(f"GitHub did not answer: {e}") from None
    return tuple(sorted(out, key=lambda p: p.number))


def _jsonl(path: Path) -> list[Any]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _from_dir(where: Path, owner_repo: str, app: str) -> tuple[OpenProposal, ...]:
    """What ctx's workflows saved: `pulls.jsonl`, one open pull request from a write-back branch a line, as
    GitHub's REST API lists it, and `<number>.files.jsonl`, that pull request's files, one a line."""
    try:
        out = [
            _proposal(pr, _paths(_jsonl(where / f"{int(pr['number'])}.files.jsonl")))
            for pr in _jsonl(where / "pulls.jsonl")
            if is_write_back_pull(pr, owner_repo, app)
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise CannotCheck(f"could not read CTX_WRITE_BACK_DIR: {e}") from None
    return tuple(sorted(out, key=lambda p: p.number))


def _from_old_workflow(answer: str) -> tuple[OpenProposal, ...]:
    """CTX_WRITE_BACK_PR, from a workflow written before ctx looked for more than one write-back pull request:
    `gh pr list --head datahub-sync-back --json number,url,files --jq '.[0] // {}'`. The workflow picked it by
    branch; it has no author to check. `ctx upgrade` writes the current workflow."""
    try:
        pr = json.loads(answer or "{}")
        if not pr:
            return ()
        paths = frozenset(str(f["path"]) for f in pr.get("files") or [])
        return (OpenProposal(int(pr["number"]), str(pr.get("url") or ""), paths),)
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise CannotCheck(f"could not read CTX_WRITE_BACK_PR: {e}") from None
