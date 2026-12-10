# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx import <importer>` commits what the source says to a branch of its own, `ctx-import/<name>`, and git merges
it (SPEC §7.3.5). Only ctx writes that branch, and each snapshot is a child of the last, so git's merge base is the
last snapshot the person's branch merged: git handles edits on both sides, conflicts, deletions and renames.

Everything here is git plumbing on a temporary index and work tree; the person's working tree, index and HEAD are
never touched."""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

PREFIX = "ctx-import/"
LISTING = "index.md"
RECORD_HEAD = (
    "# Written by ctx import {name} on its branch ctx-import/{name}: what the source held at this snapshot. A record,\n"
    "# not merge state: git merges the snapshot. Do not edit it.\n"
)


def record_path(name: str) -> str:
    """The record file, from the context root; hidden, so no command reads it as a page."""
    return f".ctx/imports/{name}.yaml"


def read_record(path: Path) -> dict[str, str]:
    """The record's item id -> page path ({} when there is no record). ValueError when it cannot be read."""
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        paths = {str(k): str(v["path"]) for k, v in (data.get("items") or {}).items()}
    except (
        yaml.YAMLError,
        UnicodeDecodeError,
        AttributeError,
        KeyError,
        TypeError,
    ) as e:
        raise ValueError(
            f"{path.name} cannot be read: {str(e).splitlines()[0] if str(e) else type(e).__name__}"
        ) from e
    # The record comes from a branch anyone with push access writes: a path must stay inside the context root.
    bad = next((p for p in paths.values() if not inside(p)), None)
    if bad is not None:
        raise ValueError(
            f"{path.name} cannot be read: {bad!r} is not a path inside the context root"
        )
    return paths


def inside(rel: str) -> bool:
    """`rel` is a relative path that stays where it is joined (no `..`, not absolute)."""
    p = PurePosixPath(rel)
    return bool(rel) and not p.is_absolute() and ".." not in p.parts and "\\" not in rel


def record(name: str, imported: list[dict], items: dict[str, Any]) -> str:
    """Per imported item: its page's path, its path in the source and its version. Nothing that changes from run to
    run without the source changing, so an unchanged source makes an unchanged snapshot."""
    rows = {}
    for i in imported:
        iid = i["source"].split(":", 1)[1]
        item = items[iid]
        rows[iid] = {
            "path": i["path"],
            "source": str(item.path),
            "version": str(getattr(item, "version", "") or ""),
        }
    body = yaml.safe_dump(
        {"importer": name, "items": rows}, sort_keys=True, allow_unicode=True
    )
    return RECORD_HEAD.format(name=name) + body


class GitError(RuntimeError):
    pass


def git(
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
    stdin: bytes | None = None,
    ok: tuple = (0,),
    config: tuple[str, ...] = (),
) -> str:
    """Run git in `repo`; raise GitError, with git's message, on an exit code not in `ok`. `config`: `key=value`
    settings for this run only (`git -c`)."""
    r = subprocess.run(
        ["git", "-C", str(repo), *(a for c in config for a in ("-c", c)), *args],
        input=stdin,
        capture_output=True,
        env={**os.environ, **env} if env else None,
    )
    if r.returncode not in ok:
        said = (r.stderr or r.stdout).decode(errors="replace").strip()[:300]
        raise GitError(
            f"git {args[0]}: {said or f'exit {r.returncode} (a hook, say), with no message'}"
        )
    return r.stdout.decode(errors="replace")


def exists(repo: Path, rev: str) -> str | None:
    """The commit `rev` names, else None."""
    out = git(
        repo, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}", ok=(0, 1)
    ).strip()
    return out or None


def ancestor(repo: Path, old: str, new: str) -> bool:
    """`old` is an ancestor of `new` (or is `new`)."""
    return (
        subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", old, new],
            capture_output=True,
        ).returncode
        == 0
    )


def has_file(repo: Path, rev: str, path: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{rev}:{path}"],
            capture_output=True,
        ).returncode
        == 0
    )


@dataclass
class Start:
    """Where the next snapshot starts. `tip`: the last snapshot (None for the first); `parent`: the commit the next
    snapshot is a child of (the tip, else the base); `from_origin`: the tip came from `origin` (a fresh clone, or a
    local branch behind origin's); `local`: what the local branch holds now (None when there is none), which the
    branch's update must still find there; `unreached`: why origin could not be fetched, when the run went on from
    the local branch anyway (it may be behind origin's)."""

    parent: str
    tip: str | None = None
    from_origin: bool = False
    local: str | None = None
    unreached: str | None = None


def start(repo: Path, name: str, base: str | None) -> Start:
    """The last snapshot of `name`: the newer of the local branch and `origin`'s (fetched first, when there is an
    origin), so a snapshot is never a child of a stale one; the two having diverged stops. A fetch that fails for
    another reason than a missing branch goes on from the local branch, saying it may be behind (`unreached`), and
    stops when there is none: a new history must never start silently when one may exist. With no snapshot yet, the
    first is a child of `base` (default HEAD)."""
    branch = PREFIX + name
    local = exists(repo, f"refs/heads/{branch}")
    remote = None
    if "origin" in git(repo, "remote").split():
        r = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "fetch",
                "-q",
                "origin",
                f"+refs/heads/{branch}:refs/remotes/origin/{branch}",
            ],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "LC_ALL": "C",
            },  # git's message, matched below, in English
        )
        if r.returncode != 0 and "couldn't find remote ref" not in r.stderr:
            if local:
                why = (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]
                return Start(local, local, local=local, unreached=why)
            raise GitError(
                f"could not fetch {branch} from origin, so cannot tell whether it exists or moved on: "
                f"{r.stderr.strip()}"
            )
        remote = (
            exists(repo, f"refs/remotes/origin/{branch}") if r.returncode == 0 else None
        )
    if local and remote and local != remote:
        if ancestor(repo, local, remote):
            return Start(remote, remote, from_origin=True, local=local)
        if not ancestor(repo, remote, local):
            raise GitError(
                f"{branch} here ({local[:7]}) and on origin ({remote[:7]}) have diverged, and only one history of "
                f"snapshots can be merged: keep origin's (git branch -f {branch} origin/{branch}) unless this one "
                "is the one merged"
            )
    if local:
        return Start(local, local, local=local)
    if remote:
        return Start(remote, remote, from_origin=True)
    parent = exists(repo, base or "HEAD")
    if not parent:
        raise GitError(
            f"{base or 'HEAD'} is not a commit"
            + ("" if base else ": commit something first")
        )
    return Start(parent)


def texts(repo: Path, rev: str, prefix: str) -> dict[str, str]:
    """The pages and evals (`.md`, `.yaml`, `.yml`) under `prefix` in commit `rev`, path from the context root ->
    text, read in one `git cat-file --batch`; a file that is not UTF-8 is left out."""
    listed = git(repo, "ls-tree", "-r", "-z", rev, "--", prefix or ".").split("\0")
    blobs: list[tuple[str, str]] = []
    for entry in filter(None, listed):
        meta, path = entry.split("\t", 1)
        if meta.split()[1] == "blob" and path.endswith((".md", ".yaml", ".yml")):
            blobs.append((meta.split()[2], path.removeprefix(prefix)))
    if not blobs:
        return {}
    r = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        input="".join(f"{oid}\n" for oid, _ in blobs).encode(),
        capture_output=True,
    )
    if r.returncode != 0:
        raise GitError(
            f"git cat-file: {r.stderr.decode(errors='replace').strip()[:300]}"
        )
    out, at = {}, 0
    for _, path in blobs:
        nl = r.stdout.index(b"\n", at)
        size = int(r.stdout[at:nl].split()[2])
        body = r.stdout[nl + 1 : nl + 1 + size]
        at = nl + 1 + size + 1
        try:
            out[path] = body.decode("utf-8")
        except UnicodeDecodeError:
            continue
    return out


def squashed(repo: Path, tip: str, record: str) -> bool:
    """HEAD has the record file, so a snapshot was merged, yet no snapshot is an ancestor of HEAD: the import pull
    request was squashed or rebased. The merge base of HEAD and the tip is a snapshot exactly when it has the
    record (the commits below the first snapshot never do)."""
    if not has_file(repo, "HEAD", record):
        return False
    base = git(repo, "merge-base", "HEAD", tip, ok=(0, 1)).strip()
    return not (base and has_file(repo, base, record))


class Tree:
    """The parent commit's files under `prefix` checked out into a temporary work tree, with a temporary index: change
    files there, then `commit` the paths changed."""

    # Blobs go in and out as they are: the person's core.autocrlf (with core.safecrlf) would refuse or rewrite them.
    CONFIG = ("core.autocrlf=false", "core.safecrlf=false")

    def __init__(self, repo: Path, parent: str, prefix: str) -> None:
        self.repo, self.parent, self.prefix = repo, parent, prefix
        self._tmp = tempfile.TemporaryDirectory(prefix="ctx-import-")
        self.work = Path(self._tmp.name) / "tree"
        self.work.mkdir()
        gitdir = git(repo, "rev-parse", "--absolute-git-dir").strip()
        self.env = {
            "GIT_INDEX_FILE": str(Path(self._tmp.name) / "index"),
            "GIT_DIR": gitdir,
            "GIT_WORK_TREE": str(self.work),
        }
        self.root = self.work / prefix

    def __enter__(self) -> Tree:
        self._git("read-tree", self.parent)
        listed = self._git("ls-files", "-z", "--", self.prefix or ".").encode()
        self._git("checkout-index", "-f", "-z", "--stdin", stdin=listed)
        return self

    def __exit__(self, *exc: object) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str, stdin: bytes | None = None) -> str:
        return git(self.work, *args, env=self.env, stdin=stdin, config=self.CONFIG)

    def file(self, rel: str) -> Path:
        """The file at `rel` from the context root, in the temporary tree; GitError when it would land outside it (a
        `..`, or a folder in the parent that is a symbolic link out)."""
        path = self.root / rel
        if not inside(rel) or not path.resolve().is_relative_to(self.work.resolve()):
            raise GitError(f"{rel} is not a path inside the context root")
        return path

    def commit(self, paths: set[str], message: str) -> str | None:
        """Stage `paths` (from the context root; a missing file is removed) and commit the tree as a child of the
        parent. None when the tree is the parent's: nothing changed."""
        listed = "".join(f"{self.prefix}{p}\0" for p in sorted(paths)).encode()
        self._git("update-index", "--add", "--remove", "-z", "--stdin", stdin=listed)
        tree = self._git("write-tree").strip()
        if tree == self._git("rev-parse", f"{self.parent}^{{tree}}").strip():
            return None
        return self._git("commit-tree", tree, "-p", self.parent, "-m", message).strip()


@dataclass
class Changes:
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    moved: list[dict] = field(default_factory=list)

    def count(self) -> str:
        return (
            f"{len(self.added)} added, {len(self.changed)} changed, {len(self.removed)} removed, "
            f"{len(self.moved)} moved"
        )

    def as_json(self) -> dict:
        return {
            "added": self.added,
            "changed": self.changed,
            "removed": self.removed,
            "moved": self.moved,
        }


def changes(repo: Path, old: str, new: str, prefix: str) -> Changes:
    """The pages that changed between two commits, under the context root, outside `.ctx/` and other than the
    index.md listings (git diff -M)."""
    out = git(
        repo,
        "diff",
        "--no-ext-diff",
        "--no-color",
        "-M",
        "--name-status",
        "-z",
        old,
        new,
        "--",
        prefix or ".",
        f":(exclude){prefix}.ctx/",
    ).split("\0")
    res = Changes()
    i = 0
    while i < len(out) - 1:
        status, path = out[i], out[i + 1].removeprefix(prefix)
        if path.rsplit("/", 1)[-1] == LISTING:  # a listing ctx writes, not a page
            i += 3 if status.startswith(("R", "C")) else 2
            continue
        if status.startswith(("R", "C")):
            # R100 is a move alone; a lower score is a move with its text changed too.
            res.moved.append(
                {
                    "from": path,
                    "path": out[i + 2].removeprefix(prefix),
                    "changed": status[1:] != "100",
                }
            )
            i += 3
            continue
        {"A": res.added, "D": res.removed}.get(status[:1], res.changed).append(path)
        i += 2
    return res


def conflicts(repo: Path, into: str, commit: str, prefix: str) -> list[str] | None:
    """The files that conflict when `commit` is merged into `into` (git merge-tree, which writes no ref, index or
    work tree). None when this git cannot say (merge-tree --write-tree needs git 2.38)."""
    r = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            "-z",
            into,
            commit,
        ],
        capture_output=True,
        text=True,
    )
    if r.returncode not in (0, 1):
        return None
    names = [n.removeprefix(prefix) for n in r.stdout.split("\0")[1:] if n]
    return list(dict.fromkeys(names))


def report(
    name: str,
    branch: str,
    commit: str,
    parent: str,
    changes: Changes,
    clash: list[str] | None,
    skipped: list[dict],
    head: str,
    warning: str | None = None,
) -> str:
    """A pull request's body for one snapshot, in Markdown."""
    out = [
        f"## ctx import {name}: what the source changed",
        "",
        f"Snapshot `{commit[:7]}` on `{branch}`, after `{parent[:7]}`: {changes.count()}.",
    ]
    if warning:
        out += ["", f"**Warning:** {warning}."]
    for title, paths in (
        ("Added", changes.added),
        ("Changed", changes.changed),
        ("Removed", changes.removed),
    ):
        if paths:
            out += ["", f"### {title}", "", *(f"- `{p}`" for p in paths)]
    if changes.moved:
        out += [
            "",
            "### Moved",
            "",
            *(
                f"- `{m['from']}` -> `{m['path']}`"
                + (" (and changed)" if m["changed"] else "")
                for m in changes.moved
            ),
        ]
    out += ["", f"### Conflicts with `{head}`", ""]
    if clash is None:
        out.append(
            "Not checked: that needs git 2.38 or later (`git merge-tree --write-tree`)."
        )
    elif not clash:
        out.append("None: this merges cleanly.")
    else:
        out += [
            *(f"- `{p}`" for p in clash),
            "",
            "Resolve each on this pull request's branch (GitHub's \"Resolve conflicts\" is fine): keep the edit, take "
            "the source's version, or combine them.",
        ]
    if skipped:
        out += [
            "",
            "### Not imported",
            "",
            *(f"- `{s['path']}`: {s['reason']}" for s in skipped),
        ]
    out += [
        "",
        "Merge with a merge commit, not squash or rebase: the next import's merge base is this snapshot, so an edit "
        "or a resolved conflict is not offered again.",
        "",
    ]
    return "\n".join(out)


def adopt(repo: Path, commit: str, record: str, message: str) -> None:
    """Record the first snapshot as merged into the current branch without taking its pages (`git merge -s ours`):
    the branch already has them, edited or not. The record file comes along, so later merges and the squash check
    see the snapshot as merged. On a failure (a hook that refuses the commit, say) the merge is undone, so the
    branch and the working tree are as they were."""
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "-s", "ours", commit)
    try:
        git(repo, "checkout", commit, "--", record)
        git(repo, "commit", "-q", "--no-edit", "-m", message)
    except GitError:
        git(repo, "merge", "--abort", ok=(0, 1, 128))
        raise
