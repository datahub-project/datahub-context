# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""DataHub (read-only domain listing, the tenant package index) and GitHub (`gh`) integrations for `ctx init`."""

import json
import os
import re
import subprocess
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
import yaml

from datahub_context.output import Protection, ProtectionPart
from datahub_context.scaffold import Domain, slugify

CHECK_CHECK = "ctx-check"  # the job that runs ctx check
TEST_CHECK = "ctx-test"  # the job that runs ctx test: static tests, then evals
LEGACY_GATE = "eval-gate"  # what an earlier ctx named the evals job; branch protection may still require it
SKIP_LABEL = "ctx:skip-evals"
LEGACY_SKIP_LABEL = "ctx:skip-answer-check"
ALL_EVALS_LABEL = "ctx:all-evals"
# The labels the ctx-test workflow reads, with what each does (its GitHub description, at most 100 characters).
LABELS = {
    SKIP_LABEL: (
        "Skip the evals on this PR (a bulk import, a mass edit); ctx check still runs",
        "e4e669",
    ),
    ALL_EVALS_LABEL: (
        "Run every eval this PR affects, past the cap (ctx.yaml test.max_evals, else 6)",
        "0e8a16",
    ),
}
RENAME_HINT = f"rename the required check {LEGACY_GATE} to {TEST_CHECK} (and, if it is required, {TEST_CHECK} to {CHECK_CHECK})"

CTX_DIST = "datahub-context"
# The harness DataHub Cloud's plugin provides; naming it makes a missing plugin exit 3 instead of skipping.
CLOUD_HARNESS = "curator"
# No PyPI placeholder (0.0.x) satisfies this floor; the tenant's dev builds do.
PLUGIN_FLOOR = ">=0.1.0.dev0"
# The tenant index takes a DataHub token as the password, with any username.
INDEX_USERNAME = "__token__"


NO_CREDENTIALS = (
    "No DataHub connection: set DATAHUB_GMS_URL (and DATAHUB_GMS_TOKEN unless DataHub has auth off), pick a profile "
    "with --profile or DATAHUB_PROFILE, or run `datahub init`."
)


@dataclass(frozen=True)
class Connection:
    """The DataHub a command talks to, found the way the datahub CLI finds it."""

    url: str
    token: str  # "" when none is set: a DataHub with auth off needs none
    source: str  # where it came from, for status and error messages
    profile: str | None = None  # the datahub CLI profile, when one was used


# The --profile of the command running now: a ContextVar, not click's thread-local context, so telemetry's worker
# thread (which runs in a copy of the command's context) reaches the same DataHub. `ctx` clears it when a command ends.
PROFILE: ContextVar[str | None] = ContextVar("ctx_datahub_profile", default=None)
# A profile name, as the datahub CLI accepts it.
PROFILE_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,62}")


def _home() -> Path:
    return Path.home()


def profile_file(name: str) -> Path:
    """Where `datahub init --profile <name>` keeps a profile; `default` is ~/.datahubenv, as for the datahub CLI."""
    if name == "default":
        return _home() / ".datahubenv"
    return _home() / ".datahub" / "profiles" / name / ".datahubenv"


def _from_file(
    path: Path, source: str, profile: str | None = None, refresh: bool = True
) -> Connection:
    try:
        gms = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("gms") or {}
    except OSError as e:
        raise RuntimeError(f"cannot read {path}: {e.strerror or e}") from None
    except (yaml.YAMLError, AttributeError):
        raise RuntimeError(f"{path} is not a datahubenv file.") from None
    server = gms.get("server") if isinstance(gms, dict) else None
    if not isinstance(server, str) or not server.strip():
        raise RuntimeError(f"{path} has no gms.server.")
    token = gms.get("token")
    token = token if isinstance(token, str) else ""
    return Connection(
        server.strip().rstrip("/"),
        (_refreshed(path) if refresh else None) or token,
        source,
        profile,
    )


def _refreshed(path: Path) -> str | None:
    """A fresh token for a `datahub init --oauth` session, when the datahub CLI is installed and the file has one."""
    try:
        # Optional: the datahub CLI comes with ctx's deploy extra, and only it can refresh an OAuth session.
        from datahub.cli.config_utils import refresh_oauth_token_if_needed
    except ImportError:
        return None
    try:
        token = refresh_oauth_token_if_needed(path)
    except Exception:  # noqa: BLE001 - a session that cannot refresh keeps the token the file holds
        return None
    return token if isinstance(token, str) and token else None


def _named_profile(name: str, source: str, refresh: bool = True) -> Connection:
    if not PROFILE_NAME.fullmatch(name):
        raise RuntimeError(
            f"{name!r} ({source}) is not a DataHub profile name: lower-case letters, digits, '.', '_' and '-'"
        )
    path = profile_file(name)
    if not path.is_file():
        found = sorted(
            {
                p.parent.name
                for p in (_home() / ".datahub" / "profiles").glob("*/.datahubenv")
                if PROFILE_NAME.fullmatch(p.parent.name)
            }
            | ({"default"} if (_home() / ".datahubenv").is_file() else set())
        )
        raise RuntimeError(
            f"no DataHub profile named {name!r} ({source}): {path} does not exist. "
            + (
                f"Profiles: {', '.join(found)}."
                if found
                else "Create it with `datahub init --profile <name>`."
            )
        )
    return _from_file(path, f"profile {name} ({source})", name, refresh)


def datahub_connection(
    datahubenv: Path | None = None, profile: str | None = None, refresh: bool = True
) -> Connection:
    """The DataHub to talk to, in the datahub CLI's order; raises RuntimeError when none is configured.

    1. --datahubenv FILE; 2. --profile NAME, else DATAHUB_PROFILE; 3. DATAHUB_GMS_URL with DATAHUB_GMS_TOKEN (the
    token is optional); 4. the current profile `datahub profile use` set; 5. ~/.datahubenv. DATAHUB_SKIP_CONFIG=true
    keeps it to the environment, as for the datahub CLI, and refuses an explicit --profile. `refresh=False` reads
    an OAuth session's token as the file holds it instead of refreshing it (no network, no write).
    """
    if datahubenv is not None:
        return _from_file(datahubenv, str(datahubenv), refresh=refresh)
    profile = profile or PROFILE.get()
    skip_config = os.environ.get("DATAHUB_SKIP_CONFIG", "").lower() == "true"
    if profile and skip_config:
        raise RuntimeError(
            f"--profile {profile} cannot be combined with DATAHUB_SKIP_CONFIG=true"
        )
    named = profile or os.environ.get("DATAHUB_PROFILE", "").strip() or None
    if named and not skip_config:
        return _named_profile(
            named, "--profile" if profile else "DATAHUB_PROFILE", refresh
        )
    url = os.environ.get("DATAHUB_GMS_URL", "").strip()
    if url:
        return Connection(
            url.rstrip("/"), os.environ.get("DATAHUB_GMS_TOKEN", ""), "DATAHUB_GMS_URL"
        )
    if skip_config:
        raise RuntimeError(NO_CREDENTIALS)
    pointer = _home() / ".datahub" / "current-profile"
    try:
        current = (
            pointer.read_text(encoding="utf-8").strip() if pointer.is_file() else ""
        )
    except OSError:
        current = ""
    if current:
        return _named_profile(current, "datahub profile use", refresh)
    legacy = _home() / ".datahubenv"
    if legacy.is_file():
        return _from_file(legacy, "~/.datahubenv", refresh=refresh)
    raise RuntimeError(NO_CREDENTIALS)


def datahub_credentials(
    datahubenv: Path | None = None, profile: str | None = None
) -> tuple[str, str]:
    """GMS URL and token (empty when none is set) of the DataHub `datahub_connection` finds."""
    c = datahub_connection(datahubenv, profile)
    return c.url, c.token


def datahub_server(datahubenv: Path | None = None) -> tuple[str, str | None] | None:
    """The DataHub ctx would talk to, with its token when one is set, or None when none is configured."""
    try:
        c = datahub_connection(datahubenv)
    except RuntimeError:
        return None
    return c.url, c.token or None


# The aspects a server's entity registry has for documents, on DataHub and DataHub Cloud alike.
DOCUMENT_ASPECTS = "/openapi/v1/registry/models/entity/specifications/document/aspects"


def okf_supported(url: str, token: str | None, timeout: float = 5) -> bool | None:
    """Whether the server has the okfProperties aspect OKF publishing writes; None when it can't tell.

    Only a registry that answers and lacks the aspect gives False, so an unreachable or refusing server never turns
    OKF publishing off.
    """
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        r = requests.get(url + DOCUMENT_ASPECTS, headers=headers, timeout=timeout)
        aspects = r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(aspects, dict) or "documentInfo" not in aspects:
        return None
    return "okfProperties" in aspects


def datahub_domains(url: str, token: str) -> list[Domain]:
    """Top-level domains of the tenant, with owner usernames, through a read-only GraphQL query."""
    query = """query($s:Int!){ listDomains(input:{start:$s, count:100}){ total domains { urn
      properties { name } parentDomains { count } ownership { owners { owner {
        ... on CorpUser { username } ... on CorpGroup { name } } } } } } }"""
    endpoint = (
        url[: -len("/gms")] + "/api/graphql"
        if url.endswith("/gms")
        else url + "/api/graphql"
    )
    out: list[Domain] = []
    start = 0
    while True:
        r = requests.post(
            endpoint,
            json={"query": query, "variables": {"s": start}},
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=60,
        )
        r.raise_for_status()
        body = r.json()
        if body.get("errors"):
            raise RuntimeError(
                f"listDomains failed: {body['errors'][0].get('message')}"
            )
        page = body["data"]["listDomains"]
        for d in page["domains"]:
            if (d.get("parentDomains") or {}).get("count"):
                continue  # nested domains live inside their parent's folder
            name = (d.get("properties") or {}).get("name") or d["urn"].rsplit(":", 1)[
                -1
            ]
            owners = [
                o["owner"].get("username") or o["owner"].get("name")
                for o in ((d.get("ownership") or {}).get("owners") or [])
                if o.get("owner")
            ]
            out.append(
                Domain(
                    slug=slugify(name),
                    name=name,
                    owners=[o for o in owners if o],
                    urn=d["urn"],
                )
            )
        start += 100
        if start >= page["total"]:
            break
    return sorted({d.slug: d for d in out}.values(), key=lambda d: d.slug)


def _run(cmd: list[str], cwd: Path | None = None, input_text: str | None = None) -> str:
    r = subprocess.run(
        cmd, cwd=cwd, input=input_text, capture_output=True, text=True, check=False
    )
    if r.returncode:
        raise RuntimeError(f"`{' '.join(cmd[:3])} …` failed: {r.stderr.strip()[:400]}")
    return r.stdout


CTX_COMMIT = "(ctx init)"  # the end of every commit subject init writes; how ctx knows a commit is its own


def _git(target: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """git without raising: for questions whose answer is the exit code."""
    return subprocess.run(
        ["git", *args], cwd=target, capture_output=True, text=True, check=False
    )


def git_init_and_commit(
    target: Path, message: str, paths: list[str]
) -> tuple[bool, list[str], list[str]]:
    """Commit the files ctx wrote (`paths`), and nothing else.

    Returns (committed, other changes, ignored): committed is False when ctx's files did not change (a --force
    rerun over the same files); other changes are the working tree's other entries (`git status --porcelain`),
    which stay uncommitted; ignored are ctx's paths the repo's .gitignore matches, committed anyway (`git add
    -f`: they are ctx's own output, and a repo without its workflows runs none of its checks).
    """
    if not (target / ".git").exists():
        _run(["git", "init", "-q", "-b", "main"], target)
    ignored = set(
        _git(target, "check-ignore", "--no-index", "--", *paths).stdout.splitlines()
    )
    _run(["git", "add", "-f", "--", *paths], target)
    staged = _git(target, "diff", "--cached", "--quiet", "--", *paths)
    # Only what this run adds: a file committed on an earlier run is not news.
    added = _git(target, "diff", "--cached", "--name-only", "--relative", "--", *paths)
    ignored &= set(added.stdout.splitlines())
    committed = False
    if staged.returncode != 0 or not _has_commit(target):
        _run(["git", "commit", "-q", "-m", message, "--", *paths], target)
        committed = True
    return committed, _other_changes(target, set(paths)), sorted(ignored)


def _other_changes(target: Path, mine: set[str]) -> list[str]:
    out = _git(target, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    entries = out.split("\0")
    other: list[str] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if status[0] in "RC":
            i += 1  # -z puts a rename's source in the next entry
        if path not in mine:
            other.append(f"{status} {path}")
    return other


def _has_commit(target: Path) -> bool:
    return _git(target, "rev-parse", "-q", "--verify", "HEAD").returncode == 0


def deleted_in_git(target: Path, missing: list[str], ours: list[str]) -> dict[str, str]:
    """Of ctx's files missing from the working tree (`missing`), those git says were there once, each with a
    note saying so and how to restore it. ctx recreates only a file that never existed in this repo.

    Left out: a file HEAD tracks (an uncommitted deletion); a file some commit touched though HEAD lacks it (a
    committed deletion, or a move); in a shallow clone whose HEAD already has any of ctx's files (`ours`), any
    missing file, since there is no history to tell. No git or no commits: nothing is left out.
    """
    if not missing or not target.is_dir() or not _has_commit(target):
        return {}
    shallow = (
        _git(target, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    )
    in_head = set(
        _git(
            target, "ls-tree", "-r", "--name-only", "--full-tree", "HEAD"
        ).stdout.splitlines()
    )
    prefix = _git(target, "rev-parse", "--show-prefix").stdout.strip()
    has_ctx = any(prefix + rel in in_head for rel in ours)
    out: dict[str, str] = {}
    for rel in missing:
        if prefix + rel in in_head:
            out[rel] = (
                f"{rel} is deleted in the working tree (not committed), so ctx left it out; to restore it: "
                f"git checkout HEAD -- {rel}"
            )
            continue
        sha = _git(target, "log", "-1", "--format=%h", "--", rel).stdout.strip()
        if sha:
            out[rel] = (
                f"{rel} was deleted or moved in {sha}, so ctx left it out; to restore it: "
                f"git checkout {sha}^ -- {rel}"
            )
        elif shallow and has_ctx:
            out[rel] = (
                f"{rel} is not in this shallow clone, and ctx cannot see the history that would say whether it "
                "was deleted, so it left it out (it was never committed here); to add it, run git fetch "
                "--unshallow and then ctx init again"
            )
    return out


def current_branch(target: Path) -> str | None:
    """The branch checked out in `target`, or None (a detached HEAD, or not a git repo)."""
    r = _git(target, "symbolic-ref", "--quiet", "--short", "HEAD")
    return r.stdout.strip() or None if r.returncode == 0 else None


def tracked_clean(target: Path, rel: str) -> bool:
    """`rel` is tracked and unchanged against HEAD (staged or not)."""
    return (
        _git(target, "ls-files", "--error-unmatch", "--", rel).returncode == 0
        and _git(target, "diff", "--quiet", "HEAD", "--", rel).returncode == 0
    )


USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/@\s]+@", re.IGNORECASE)


def redact(text: str) -> str:
    """Drop the user:token@ part of every URL in `text` (an origin can carry a token)."""
    return USERINFO.sub(r"\1", text)


def ctx_committed(target: Path, rel: str) -> bool:
    """`rel` is tracked, unchanged since HEAD, and the last commit to touch it is one ctx init made."""
    if _git(target, "ls-files", "--error-unmatch", "--", rel).returncode != 0:
        return False
    if _git(target, "diff", "--quiet", "HEAD", "--", rel).returncode != 0:
        return False
    subject = _git(target, "log", "-1", "--format=%s", "--", rel).stdout.strip()
    return subject.endswith(CTX_COMMIT)


def only_ctx_history(target: Path) -> bool:
    """HEAD and everything before it are commits ctx init made: pushing it publishes nothing else."""
    r = _git(target, "log", "--format=%s", "HEAD")
    subjects = r.stdout.splitlines()
    return (
        r.returncode == 0
        and bool(subjects)
        and all(s.endswith(CTX_COMMIT) for s in subjects)
    )


SCHEME_URL = re.compile(
    r"^[a-z][a-z0-9+.-]*://(?:[^@/]+@)?([^/:]+)(?::\d+)?/(.*)$", re.IGNORECASE
)
SCP_URL = re.compile(r"^(?:[^@/]+@)?([^/:]+):(?!/)(.*)$")


def parse_remote(url: str | None) -> tuple[str, str] | None:
    """(host, owner/name) of a git remote URL (https, ssh:// or scp-style), or None when it names no such repo.

    Case, a trailing /, and .git are ignored; the host is compared whole, so notgithub.com is not github.com."""
    text = (url or "").strip()
    hit = SCHEME_URL.match(text) or SCP_URL.match(text)
    if not hit:
        return None
    path = hit.group(2).rstrip("/").removesuffix(".git").rstrip("/")
    if path.count("/") != 1 or not all(path.split("/")):
        return None
    return hit.group(1).lower(), path


def remote_names(url: str | None, repo: str) -> bool:
    """Does this remote URL name owner/name on github.com?"""
    parsed = parse_remote(url)
    return (
        parsed is not None
        and parsed[0] == "github.com"
        and parsed[1].lower() == repo.lower()
    )


@dataclass
class Origin:
    configured: list[
        str
    ]  # remote.origin.url and every remote.origin.pushurl, as written
    fetch: str  # where git fetches from (insteadOf applied)
    push: list[
        str
    ]  # where `git push origin` goes (pushurl, insteadOf and pushInsteadOf applied)


def origin(target: Path) -> Origin | None:
    if not (target / ".git").exists():
        return None
    url = _git(target, "config", "--get", "remote.origin.url")
    if url.returncode != 0 or not url.stdout.strip():
        return None
    pushurls = _git(
        target, "config", "--get-all", "remote.origin.pushurl"
    ).stdout.split()
    fetch = _git(target, "remote", "get-url", "origin").stdout.strip()
    push = _git(target, "remote", "get-url", "--push", "--all", "origin").stdout.split()
    return Origin([url.stdout.strip(), *pushurls], fetch, push or [fetch])


def remote_has_main(target: Path) -> bool:
    """Whether origin has a main branch (git ls-remote); False when git cannot tell."""
    r = _git(target, "ls-remote", "origin", "refs/heads/main")
    return r.returncode == 0 and bool(r.stdout.strip())


def origin_problem(o: Origin, repo: str) -> str | None:
    """Why `git push origin` might not reach owner/name on github.com, or None when every URL does."""
    for url in o.configured:
        if remote_names(url, repo):
            continue
        parsed = parse_remote(url)
        if parsed and parsed[0] != "github.com":
            return f"origin {redact(url)} is on {parsed[0]}: ctx init --github supports github.com only"
        return f"origin is {redact(url)}, not {repo}: ctx init --github pushes only to that repo"
    for url in o.push:
        # A push URL is the repo's when it names it, or when it is where fetch goes (insteadOf, not
        # pushInsteadOf): `git push` must land where ls-remote looked.
        if url != o.fetch and not remote_names(url, repo):
            return (
                f"origin pushes to {redact(url)}, not {repo} (a pushurl or url.pushInsteadOf): ctx init --github "
                "pushes only to that repo"
            )
    return None


def push_plan(target: Path, repo: str, embedded: bool) -> tuple[str, str | None]:
    """What `--github` will do, said before it runs (for `steps`), and the problem that stops it, if any."""
    o = origin(target)
    if o is None:
        if embedded:
            return (
                f"create private GitHub repo {repo} as origin; push nothing (--embedded commits nothing)",
                None,
            )
        return (
            f"create private GitHub repo {repo}, then push to its main only if the local history is ctx's "
            "own commits",
            None,
        )
    problem = origin_problem(o, repo)
    if problem:
        return f"stop: {problem}", problem
    if embedded:
        return f"skip push to existing origin {repo}: --embedded commits nothing", None
    return (
        f"push to existing origin {repo} only if it has no commits and the local history is ctx's own; skip "
        "the push if its main already is this commit; otherwise push nothing and say what to push",
        None,
    )


def github_publish(
    target: Path, repo: str, embedded: bool, private: bool = True
) -> dict[str, Any]:
    """Put the repo on GitHub, pushing only what init itself committed (SPEC: ctx init).

    No origin: create the repo (never with gh's --push, which pushes the current branch under its own name).
    Then push to main only when the remote is empty and HEAD's whole history is ctx's commits; when the
    remote's main already is HEAD, it is already pushed; anything else (an --embedded run, other commits, a
    remote that moved on) pushes nothing. Returns {url, created, push, detail, remote_main}.
    Raises RuntimeError when origin, or any URL `git push origin` would use, is not that repo.
    """
    url = f"https://github.com/{repo}"
    o = origin(target)
    created = False
    if o is None:
        _run(
            ["gh", "repo", "create", repo, "--private" if private else "--public"]
            + ["--source", str(target), "--remote", "origin"],
            target,
        )
        created = True
        o = origin(target)
        if o is None:
            raise RuntimeError(
                f"gh repo create made {repo} but set no origin remote in {target}"
            )
    problem = origin_problem(o, repo)
    if problem:
        raise RuntimeError(problem)
    refs = [
        ln.split("\t")
        for ln in _run(["git", "ls-remote", o.push[0]], target).splitlines()
        if "\t" in ln
    ]
    main = next((sha for sha, ref in refs if ref == "refs/heads/main"), None)

    def result(push: str, detail: str | None, remote_main: bool) -> dict[str, Any]:
        return {
            "url": url,
            "created": created,
            "push": push,
            "detail": detail,
            "remote_main": remote_main,
        }

    if embedded:
        return result(
            "not_pushed",
            "--embedded commits nothing, so ctx has nothing of its own to push",
            bool(main),
        )
    head = _run(["git", "rev-parse", "HEAD"], target).strip()
    if main == head:
        return result("already_pushed", f"origin's main is {head[:7]}", True)
    if refs:
        return result(
            "not_pushed",
            f"origin's main is {main[:7] if main else 'missing'}, the local HEAD is {head[:7]}",
            bool(main),
        )
    if not only_ctx_history(target):
        return result(
            "not_pushed",
            f"the local history before HEAD ({head[:7]}) has commits ctx init did not make",
            False,
        )
    _run(["git", "push", "-q", "-u", "origin", "HEAD:refs/heads/main"], target)
    return result("pushed", "origin had no commits" if not created else None, True)


def github_set_secrets(repo: str, url: str, token: str) -> None:
    # Values go through stdin, never argv or logs.
    _run(["gh", "secret", "set", "DATAHUB_GMS_URL", "--repo", repo], input_text=url)
    _run(["gh", "secret", "set", "DATAHUB_GMS_TOKEN", "--repo", repo], input_text=token)


def github_protect_main(repo: str) -> None:
    """Require ctx check, ctx test and one code-owner review on main."""
    payload = json.dumps(
        {
            "required_status_checks": {
                "strict": False,
                "contexts": [CHECK_CHECK, TEST_CHECK],
            },
            "enforce_admins": False,
            "required_pull_request_reviews": {
                "required_approving_review_count": 1,
                "require_code_owner_reviews": True,
            },
            "restrictions": None,
        }
    )
    _run(
        [
            "gh",
            "api",
            "-X",
            "PUT",
            f"repos/{repo}/branches/main/protection",
            "--input",
            "-",
        ],
        input_text=payload,
    )


PROTECT_BY_HAND = (
    f"in the repo's Settings > Branches, protect main: require the status checks {CHECK_CHECK} and {TEST_CHECK} "
    "and a pull request review from code owners"
)
PLAN_LIMIT = re.compile(
    r"upgrade to github pro|make this repository public", re.IGNORECASE
)


PARTS: dict[str, str] = {
    "required_checks": f"require the status checks {CHECK_CHECK} and {TEST_CHECK}",
    "code_owner_review": "require a pull request review from code owners",
}


def _reason(e: Exception) -> str:
    text = str(e)
    return (text.split("failed: ", 1)[-1].removeprefix("gh: ").strip() or text)[:400]


def _protection(
    parts: list[ProtectionPart],
    *,
    existing_rule: bool = False,
    error: Exception | None = None,
    reason: str | None = None,
    manual: str | None = None,
) -> Protection:
    """The `protection` object: every key, null when it does not apply."""
    missing = [p for p in PARTS if p not in parts]
    out: Protection = {
        "applied": not missing,
        "applied_parts": parts,
        "branch": "main",
        "required_checks": [CHECK_CHECK, TEST_CHECK],
        "code_owner_review": True,
        "existing_rule": existing_rule,
        "http_status": None,
        "plan_limit": None,
        "reason": reason,
        "manual": manual,
    }
    if error is not None:
        out["reason"] = reason or _reason(error)
        out["http_status"] = (
            _http_status(error) if isinstance(error, RuntimeError) else None
        )
        out["plan_limit"] = bool(PLAN_LIMIT.search(out["reason"] or ""))
    if missing and out["manual"] is None:
        todo = "; ".join(PARTS[p] for p in missing)
        if out["plan_limit"]:
            out["manual"] = (
                "branch protection on a private repo needs a paid GitHub plan (Pro, Team or Enterprise): upgrade "
                f"the plan or make the repo public, then {PROTECT_BY_HAND}"
            )
        elif existing_rule:
            out["manual"] = (
                f"in the repo's Settings > Branches, edit main's existing rule: {todo}"
            )
        else:
            out["manual"] = PROTECT_BY_HAND + (
                " (it needs repo admin)" if error is not None else ""
            )
    return out


def protect_main(repo: str, created: bool, remote_main: bool) -> Protection:
    """Require ctx-check, ctx-test and a code-owner review on main; never fatal.

    Only when GitHub has a main branch: protecting one that does not exist fails or protects nothing. A repo init
    just created gets the whole rule (PUT); so does a main with no rule (GitHub's 404 "Branch not protected").
    Any other rule is the team's: ctx adds its two checks to the required ones (keeping each check's app) and
    turns on code-owner review, and never removes or lowers anything. `applied_parts` says what is in place even
    when a later step failed. GitHub's free plan has no branch protection on private repos (HTTP 403, "Upgrade
    to GitHub Pro or make this repository public"): like any refusal, `applied` false and what to set by hand.
    """
    if not remote_main:
        return _protection(
            [],
            reason="main is not on GitHub yet",
            manual=f"push main to {repo} first (see the push todo), then run the same ctx init again with "
            "--force --protect",
        )
    parts: list[ProtectionPart] = []
    existing = False
    try:
        rule: dict[str, Any] | None = None
        if not created:
            try:
                rule = _gh_api(f"repos/{repo}/branches/main/protection")
            except RuntimeError as e:
                if _http_status(e) != 404:
                    raise
                if (
                    "branch not protected" not in str(e).lower()
                ):  # "Branch not found": there is no main
                    return _protection(
                        [],
                        error=e,
                        reason=f"main is not on GitHub ({_reason(e)})",
                        manual=f"push main to {repo} first, then run the same ctx init again with --force --protect",
                    )
        if not rule:
            github_protect_main(repo)
            return _protection(["required_checks", "code_owner_review"])
        existing = True
        checks = rule.get("required_status_checks")
        if checks:
            pinned = checks.get("checks") or []
            have = [str(c.get("context")) for c in pinned] or [
                str(c) for c in checks.get("contexts") or []
            ]
            add = [c for c in (CHECK_CHECK, TEST_CHECK) if c not in have]
            if add and pinned:
                # A check pinned to an app keeps its app_id. GitHub's GET says null for "any app", which the
                # PATCH does not take: -1 is any app. ctx's own checks omit app_id (any app).
                body = [
                    {
                        "context": c["context"],
                        "app_id": c["app_id"]
                        if isinstance(c.get("app_id"), int)
                        else -1,
                    }
                    for c in pinned
                ]
                _gh_api(
                    f"repos/{repo}/branches/main/protection/required_status_checks",
                    "-X",
                    "PATCH",
                    "--input",
                    "-",
                    input_text=json.dumps(
                        {"checks": body + [{"context": c} for c in add]}
                    ),
                )
            elif add:
                set_required_checks(repo, "main", have + add)
            parts.append("required_checks")
        reviews = rule.get("required_pull_request_reviews")
        if reviews:
            if not reviews.get("require_code_owner_reviews"):
                _gh_api(
                    f"repos/{repo}/branches/main/protection/required_pull_request_reviews",
                    "-X",
                    "PATCH",
                    "--input",
                    "-",
                    input_text=json.dumps({"require_code_owner_reviews": True}),
                )
            parts.append("code_owner_review")
        reason = (
            None
            if len(parts) == 2
            else "main has a rule ctx only adds to, and it has no "
            + " or ".join(
                {
                    "required_checks": "required status checks",
                    "code_owner_review": "review requirement",
                }[p]
                for p in PARTS
                if p not in parts
            )
            + " to add to"
        )
        return _protection(parts, existing_rule=True, reason=reason)
    except (RuntimeError, OSError) as e:
        return _protection(parts, existing_rule=existing, error=e)


def _gh_api(path: str, *args: str, input_text: str | None = None) -> Any:
    out = _run(["gh", "api", path, *args], input_text=input_text)
    return json.loads(out) if out.strip() else None


def _http_status(e: RuntimeError) -> int | None:
    hit = re.search(r"HTTP (\d{3})", str(e))
    return int(hit.group(1)) if hit else None


def required_checks(repo: str, branch: str) -> list[str] | None:
    """The status checks branch protection requires on `branch`: [] when none, None when it cannot be read."""
    try:
        data = _gh_api(
            f"repos/{repo}/branches/{branch}/protection/required_status_checks"
        )
    except RuntimeError as e:
        return [] if _http_status(e) == 404 else None
    return [str(c) for c in (data or {}).get("contexts") or []]


def set_required_checks(repo: str, branch: str, contexts: list[str]) -> None:
    _gh_api(
        f"repos/{repo}/branches/{branch}/protection/required_status_checks",
        "-X",
        "PATCH",
        "--input",
        "-",
        input_text=json.dumps({"contexts": contexts}),
    )


def default_branch(repo: str) -> str:
    return str((_gh_api(f"repos/{repo}") or {}).get("default_branch") or "main")


def branch_has_file(repo: str, branch: str, path: str) -> bool:
    try:
        _gh_api(f"repos/{repo}/contents/{path}?ref={branch}")
    except RuntimeError:
        return False
    return True


def label_names(repo: str) -> set[str]:
    out = _run(
        ["gh", "label", "list", "--repo", repo, "--json", "name", "--limit", "500"]
    )
    return {str(x["name"]) for x in json.loads(out or "[]")}


def rename_label(repo: str, old: str, new: str) -> None:
    _run(["gh", "label", "edit", old, "--name", new, "--repo", repo])


def ensure_labels(
    repo: str, dry_run: bool = False, have: set[str] | None = None
) -> tuple[list[str], list[str]]:
    """Create the labels the ctx-test workflow reads (LABELS) that the repo lacks, so a reviewer can add them to a
    PR. A label the repo already has is left as the team set it. Each label is tried on its own; never fatal:
    (actions, notes)."""
    actions: list[str] = []
    notes: list[str] = []
    try:
        have = label_names(repo) if have is None else have
    except RuntimeError as e:
        return [], [
            f"could not list the repo's labels to create {', '.join(LABELS)}: {str(e)[:160]}"
        ]
    for name, (description, color) in LABELS.items():
        if name in have:
            continue
        try:
            if not dry_run:
                _run(
                    [
                        "gh",
                        "label",
                        "create",
                        name,
                        "--repo",
                        repo,
                        "--description",
                        description,
                        "--color",
                        color,
                    ]
                )
            actions.append(f"label {name} created: {description}")
        except RuntimeError as e:
            notes.append(f"could not create the {name} label: {str(e)[:160]}")
    return actions, notes


def migrate_github(repo: str, dry_run: bool) -> dict[str, Any]:
    """Move a repo's GitHub settings to the current job and label names (ctx upgrade --github).

    Branch protection: once the default branch runs ctx-check.yml, the required checks are renamed (eval-gate is
    now ctx-test, and the old ctx-test is now ctx-check), and nothing is added.
    The skip label is renamed in place, so open PRs keep it. `gate_retired`: nothing requires eval-gate any more,
    so the temporary job can go. Nothing here is fatal: what it cannot do is said in `notes`.
    """
    actions: list[str] = []
    notes: list[str] = []
    retired = False
    branch = default_branch(repo)
    contexts = required_checks(repo, branch)
    if contexts is None:
        notes.append(
            f"could not read branch protection on {branch} (it needs repo admin): in the repo's branch settings, "
            f"{RENAME_HINT}, then run ctx upgrade --github again"
        )
    elif LEGACY_GATE not in contexts:
        retired = True
    elif not branch_has_file(repo, branch, ".github/workflows/ctx-check.yml"):
        notes.append(
            f"{branch} still runs the old workflows: merge the ctx upgrade PR first, then run ctx upgrade --github"
        )
    else:
        # The same requirements under the new names: in the old layout ctx-test ran ctx check and eval-gate ran the
        # evals. Nothing is added: a repo that required only eval-gate requires only ctx-test.
        renamed = {LEGACY_GATE: TEST_CHECK, TEST_CHECK: CHECK_CHECK}
        new = list(dict.fromkeys(renamed.get(c, c) for c in contexts))
        try:
            if not dry_run:
                set_required_checks(repo, branch, new)
            actions.append(
                f"branch protection on {branch}: requires {', '.join(new)} (was {', '.join(contexts)})"
            )
            retired = True
        except RuntimeError as e:
            notes.append(
                f"could not change branch protection on {branch} ({str(e)[:160]}): in the repo's branch settings, "
                f"{RENAME_HINT}"
            )
    try:
        labels = label_names(repo)
        if LEGACY_SKIP_LABEL in labels and SKIP_LABEL not in labels:
            if not dry_run:
                rename_label(repo, LEGACY_SKIP_LABEL, SKIP_LABEL)
            actions.append(f"label {LEGACY_SKIP_LABEL} renamed {SKIP_LABEL}")
            labels.add(SKIP_LABEL)
        made, missed = ensure_labels(repo, dry_run, labels)
        actions += made
        notes += missed
    except RuntimeError as e:
        notes.append(f"could not rename the {LEGACY_SKIP_LABEL} label: {str(e)[:160]}")
    return {
        "repo": repo,
        "branch": branch,
        "actions": actions,
        "notes": notes,
        "gate_retired": retired,
    }


# ---------------------------------------------------------------- the evals on DataHub Cloud


def tenant_index_url(gms_url: str) -> str:
    """The package index a DataHub Cloud tenant serves ctx and its plugins from (PEP 503)."""
    base = gms_url.rstrip("/").removesuffix("/gms").removesuffix("/api")
    return f"{base}/integrations/curator/simple/"


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _is_ctx_plugin(project: str) -> bool:
    # The plugin's name is learned from the index, not fixed here: any project but ctx itself whose name has
    # a `ctx` or `context` part (the index's other projects are the curator and its dependencies).
    return project != CTX_DIST and bool(re.search(r"(^|-)(ctx|context)(-|$)", project))


@dataclass
class TenantIndex:
    """What a DataHub's package index says about running evals. `cloud`: True when it lists the curator or
    a ctx plugin, False when it is no DataHub Cloud index, None when that could not be told."""

    url: str
    cloud: bool | None
    plugins: list[str] = field(default_factory=list)
    reason: str = ""


def tenant_index(
    gms_url: str, token: str, get: Callable[..., Any] | None = None
) -> TenantIndex:
    """Read the index root, which lists the projects it serves. The token goes as the password, never in the
    URL."""
    url = tenant_index_url(gms_url)
    host = urlparse(gms_url).netloc or gms_url
    try:
        r = (get or requests.get)(url, auth=(INDEX_USERNAME, token), timeout=15)
    except requests.RequestException as e:
        return TenantIndex(
            url, None, reason=f"cannot reach {host} ({type(e).__name__})"
        )
    if r.status_code in (401, 403):
        return TenantIndex(url, None, reason="the token cannot read its package index")
    if r.status_code == 404:
        return TenantIndex(url, False, reason=f"{host} serves no ctx package index")
    if r.status_code != 200:
        return TenantIndex(
            url, None, reason=f"its package index answered HTTP {r.status_code}"
        )
    names = re.findall(r"<a\b[^>]*>\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*</a>", r.text)
    projects = sorted({_normalize(n) for n in names})
    plugins = [p for p in projects if _is_ctx_plugin(p)]
    if plugins:
        return TenantIndex(url, True, plugins)
    if any(p.startswith("datahub-curator") for p in projects):
        return TenantIndex(
            url, True, reason="its package index does not serve the ctx plugin yet"
        )
    # A DataHub that is not Cloud answers this path with its web app (HTML, no projects) or not at all.
    return TenantIndex(url, False, reason=f"{host} serves no ctx package index")


def github_variables(repo: str) -> dict[str, str]:
    """The repository's own Actions variables (not its organization's)."""
    out = _run(["gh", "variable", "list", "--repo", repo, "--json", "name,value"])
    return {v["name"]: v["value"] for v in json.loads(out or "[]") if v.get("value")}


def _is_tenant_index(url: str) -> bool:
    """Whether `url` is a DataHub Cloud tenant's package index (`tenant_index_url`), not one a team runs itself."""
    return url.rstrip("/").endswith("/integrations/curator/simple")


def _same_url(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def _ctx_plugins(value: str) -> bool:
    """Whether CTX_PLUGINS is as ctx writes it (each plugin with PLUGIN_FLOOR), not a team's own choice."""
    return bool(value.split()) and all(p.endswith(PLUGIN_FLOOR) for p in value.split())


def configure_answer_check(
    repo: str,
    gms_url: str,
    token: str,
    *,
    dry_run: bool = False,
    get: Callable[..., Any] | None = None,
) -> list[str]:
    """On DataHub Cloud, point the evals at the tenant's index and plugin: variables CTX_INDEX_URL,
    CTX_PLUGINS (each plugin with PLUGIN_FLOOR) and CTX_HARNESS. No index secret: the workflows send
    DATAHUB_GMS_TOKEN to the tenant's own index. A variable already set to another value is kept and named, except
    CTX_INDEX_URL left at another tenant's index (a repo moved to this tenant), which is replaced.
    Returns what it did, one line each."""
    idx = tenant_index(gms_url, token, get)
    if not idx.plugins:
        if idx.cloud is False:
            return [
                f"evals: not configured: the evals need DataHub Cloud ({idx.reason})."
            ]
        what = (
            "DataHub Cloud, but"
            if idx.cloud
            else "cannot tell if this is DataHub Cloud:"
        )
        return [
            f"warning: evals not configured: {what} {idx.reason}. Until CTX_PLUGINS and "
            "CTX_HARNESS are set, it is not run (ctx explain plugins)."
        ]
    want = {
        "CTX_INDEX_URL": idx.url,
        "CTX_PLUGINS": " ".join(p + PLUGIN_FLOOR for p in idx.plugins),
        "CTX_HARNESS": CLOUD_HARNESS,
    }
    have = {} if dry_run else github_variables(repo)
    verb = "would set" if dry_run else "set"
    lines = [
        f"evals: DataHub Cloud (its package index serves {', '.join(idx.plugins)})"
    ]
    # A repo moved here from another tenant: that tenant's index would get this tenant's token, and CI could not
    # install ctx. Its index, and plugins ctx chose from that index, are replaced; a team's own values are kept.
    moved = _is_tenant_index(have.get("CTX_INDEX_URL", "")) and not _same_url(
        have.get("CTX_INDEX_URL", ""), idx.url
    )
    for name, value in want.items():
        cur = have.get(name)
        if cur == value or (name == "CTX_INDEX_URL" and cur and _same_url(cur, value)):
            lines.append(f"  {name} = {cur} (already set)")
        elif (
            cur
            and moved
            and (
                name == "CTX_INDEX_URL" or (name == "CTX_PLUGINS" and _ctx_plugins(cur))
            )
        ):
            if not dry_run:
                _run(["gh", "variable", "set", name, "--repo", repo, "--body", value])
            lines.append(
                f"  {verb} variable {name} = {value} (it was '{cur}', set for another DataHub's package index)"
            )
            have[name] = value
        elif cur:
            lines.append(
                f"  {name} kept as '{cur}', not '{value}' "
                f"(to change it: gh variable set {name} --repo {repo} --body '{value}')"
            )
        else:
            if not dry_run:
                _run(["gh", "variable", "set", name, "--repo", repo, "--body", value])
            lines.append(f"  {verb} variable {name} = {value}")
    if _same_url(have.get("CTX_INDEX_URL", idx.url), idx.url):
        # The workflows send DATAHUB_GMS_TOKEN to the tenant's own index (same host), so no index secret.
        lines.append(
            "  the tenant index takes DATAHUB_GMS_TOKEN; no index secrets needed"
        )
    return lines
