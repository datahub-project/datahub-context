# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The installer's lifecycle policy (`lifecycle:` in ctx.yaml): what a page with no `status` means, which pages
`ctx deploy` publishes, and when a page is certified in DataHub.

Three vocabularies meet here. `status` (draft, stable, deprecated) and `verified` (who reviewed it, when) are OKF.
Certification is DataHub's. A human `verified` stamp merged with the content it covers is the review the repo
already enforces; when `certification.requires` lists `human_verified` (and every other condition it lists holds)
it certifies the document, and a change to the content after the stamp ends that. Without `requires`, ctx
certifies nothing.

Pure: no acryl-datahub. `ctx deploy` applies the decisions (deploy.py).
"""

import datetime as dt
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

STATUSES = ("draft", "stable", "deprecated")
MIN_STATUSES = ("draft", "stable")
ON_CONTENT_CHANGE = ("keep", "flag", "revoke")
# What `certification.requires` can list: a person's stamp covers the current text; the page's status is stable.
HUMAN_VERIFIED = "human_verified"
CONDITIONS = (HUMAN_VERIFIED, "stable")
DEFAULTS: dict[str, Any] = {
    "default_status": "stable",
    "publish": {"min_status": "draft", "require_verified": False},
    "certification": {"requires": [], "on_content_change": "flag"},
}
# What ctx writes in the note of a certification it granted; a certification without it is someone else's.
NOTE_PREFIX = "ctx: "


def _merge(base: dict[str, Any], over: Any) -> dict[str, Any]:
    out = dict(base)
    for key, value in (over if isinstance(over, dict) else {}).items():
        out[key] = (
            _merge(out[key], value)
            if isinstance(out.get(key), dict) and isinstance(value, dict)
            else value
        )
    return out


def _renamed(block: Any) -> Any:
    """A `lifecycle` block with the deprecated `certification.from_verified` read as `requires`: true is
    [human_verified], false is []. A block that sets `requires` too keeps it; from_verified is then ignored."""
    cert = block.get("certification") if isinstance(block, dict) else None
    if not isinstance(cert, dict) or "from_verified" not in cert:
        return block
    cert = dict(cert)
    old = cert.pop("from_verified")
    if "requires" not in cert and old in (True, False):
        cert["requires"] = [HUMAN_VERIFIED] if old else []
    return {**block, "certification": cert}


def settings(
    config: dict[str, Any] | None, domain: str | None = None
) -> dict[str, Any]:
    """The lifecycle settings for a page in `domain`: the defaults, then ctx.yaml's `lifecycle`, then each enclosing
    domain's `lifecycle` from the outermost in, so a child overrides only the keys it sets (a list, such as
    `certification.requires`, as a whole)."""
    config = config or {}
    out = _merge(DEFAULTS, _renamed(config.get("lifecycle")))
    specs = config.get("domains") or {}
    chain: list[str] = []
    d = domain or ""
    while d:
        chain.append(d)
        d = d.rpartition(".")[0]
    for d in reversed(chain):
        spec = specs.get(d)
        if isinstance(spec, dict):
            out = _merge(out, _renamed(spec.get("lifecycle")))
    cert = out["certification"]
    out["certification"] = {**cert, "requires": list(cert.get("requires") or [])}
    return out


def certifies(policy: dict[str, Any]) -> bool:
    """Whether ctx certifies under these settings (a page's lifecycle, or its `certification` block) at all."""
    cert = policy.get("certification", policy)
    return HUMAN_VERIFIED in (cert.get("requires") or [])


def unmet(policy: dict[str, Any]) -> str | None:
    """Why a page does not meet a condition of `certification.requires` other than the stamp (which deploy checks
    against git history), or None. `policy` is the page's lifecycle in the plan: its status and certification."""
    if "stable" in (policy.get("requires") or []) and policy.get("status") != "stable":
        return f"status is {policy.get('status')}; certification requires stable"
    return None


def problems(config: dict[str, Any] | None) -> list[str]:
    """Invalid lifecycle settings in ctx.yaml, each as `<where>: <what>`."""
    config = config or {}
    blocks = [("lifecycle", config.get("lifecycle"))] + [
        (f"domains.{d}.lifecycle", spec.get("lifecycle"))
        for d, spec in (config.get("domains") or {}).items()
        if isinstance(spec, dict) and "lifecycle" in spec
    ]
    out = []
    for where, block in blocks:
        if block is None:
            continue
        if not isinstance(block, dict):
            out.append(f"{where}: must be a mapping")
            continue
        publish = block.get("publish") or {}
        cert = block.get("certification") or {}
        checks = [
            ("default_status", block.get("default_status"), MIN_STATUSES),
            ("publish.min_status", publish.get("min_status"), MIN_STATUSES),
            (
                "publish.require_verified",
                publish.get("require_verified"),
                (True, False),
            ),
            ("certification.from_verified", cert.get("from_verified"), (True, False)),
            (
                "certification.on_content_change",
                cert.get("on_content_change"),
                ON_CONTENT_CHANGE,
            ),
        ]
        for key, value, allowed in checks:
            if value is not None and value not in allowed:
                shown = ", ".join(str(a).lower() for a in allowed)
                out.append(f"{where}.{key}: {value!r} is not one of {shown}")
        requires = cert.get("requires") if isinstance(cert, dict) else None
        if requires is not None:
            if not isinstance(requires, list):
                out.append(
                    f"{where}.certification.requires: must be a list of {', '.join(CONDITIONS)}"
                )
            else:
                out += [
                    f"{where}.certification.requires: {name!r} is not one of {', '.join(CONDITIONS)}"
                    for name in requires
                    if name not in CONDITIONS
                ]
                if requires and HUMAN_VERIFIED not in requires:
                    out.append(
                        f"{where}.certification.requires: ctx certifies only from a person's verified stamp for "
                        f"now; list {HUMAN_VERIFIED} too, or remove requires to certify nothing"
                    )
        known = {"default_status", "publish", "certification"}
        out += [f"{where}.{k}: unknown setting" for k in block if k not in known]
    return out


def notes(config: dict[str, Any] | None) -> list[str]:
    """Deprecated lifecycle settings in ctx.yaml that still work, each with its replacement."""
    config = config or {}
    blocks = [("lifecycle", config.get("lifecycle"))] + [
        (f"domains.{d}.lifecycle", spec.get("lifecycle"))
        for d, spec in (config.get("domains") or {}).items()
        if isinstance(spec, dict)
    ]
    out = []
    for where, block in blocks:
        cert = block.get("certification") if isinstance(block, dict) else None
        if not isinstance(cert, dict) or cert.get("from_verified") not in (True, False):
            continue
        key = f"{where}.certification"
        if "requires" in cert:
            out.append(
                f"{key}.from_verified is ignored: requires is set; remove from_verified"
            )
        else:
            new = f"[{HUMAN_VERIFIED}]" if cert["from_verified"] else "[]"
            out.append(
                f"{key}.from_verified is deprecated: write requires: {new} instead (ctx upgrade rewrites it)"
            )
    return out


# What follows `human:` in a stamp that certifies: the person's DataHub user id, their email, or their user URN.
IDENTITY_FORMS = "human:<DataHub user id> (the <id> in urn:li:corpuser:<id>), human:<email> or human:urn:li:corpuser:<id>"


@dataclass(frozen=True)
class Stamp:
    """One `verified` event by a person."""

    actor: str  # what follows `human:`
    at: dt.datetime | None

    @property
    def millis(self) -> int | None:
        return int(self.at.timestamp() * 1000) if self.at else None

    @property
    def day(self) -> str | None:
        """The stamp's date as written, in its own time zone: `2026-11-22` for `2026-11-22T20:30-08:00`."""
        return self.at.date().isoformat() if self.at else None


def _at(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.timezone.utc)
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def human_stamps(fm: dict[str, Any] | None) -> list[Stamp]:
    """The `verified` events made by a `human:` actor (OKF §5.2; a process or producer is not a review)."""
    raw = (fm or {}).get("verified")
    events = raw if isinstance(raw, list) else [raw] if raw else []
    out = []
    for ev in events:
        if isinstance(ev, dict) and str(ev.get("by") or "").startswith("human:"):
            out.append(Stamp(str(ev["by"]).removeprefix("human:"), _at(ev.get("at"))))
    return out


def latest_stamp(fm: dict[str, Any] | None) -> Stamp | None:
    stamps = human_stamps(fm)
    if not stamps:
        return None
    epoch = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    return max(stamps, key=lambda s: s.at or epoch)


@dataclass(frozen=True)
class Change:
    """The newest commit that changed what a page publishes (its title or text)."""

    commit: str
    epoch_seconds: int
    before: (
        str | None
    )  # the file in that commit's parent; None when the commit added it
    moved_from: str | None = (
        None  # the page's path in that commit's parent, when the commit moved it
    )


_ID_LINE = re.compile(r"^id:[ \t]*['\"]?(?P<id>[^'\"\n]+?)['\"]?[ \t]*$", re.M)


def _page_id(text: str | None) -> str | None:
    if not text or not text.startswith("---"):
        return None
    head = text.split("\n---", 1)[0]
    m = _ID_LINE.search(head)
    return m.group("id").strip() if m else None


def _moved_from(
    git: Callable[..., str],
    show: Callable[[str, str], str | None],
    commit: str,
    path: str,
    now: str,
) -> tuple[str, str] | None:
    """(old path, old text) of the page this commit moved to `path`: the parent's page with the same `id` that the
    commit removed. For a move that also rewrote the text past what git's rename detection matches."""
    page_id = _page_id(now)
    if not page_id:
        return None
    try:
        hits = git("grep", "-l", "-F", "-e", page_id, f"{commit}^", "--", "*.md")
    except Exception:  # noqa: BLE001 - git grep exits 1 when nothing matches
        return None
    for line in filter(None, hits.split("\n")):
        old = line.split(":", 1)[1] if ":" in line else line
        if old == path or show(commit, old) is not None:
            continue  # still there: not moved by this commit
        text = show(f"{commit}^", old)
        if _page_id(text) == page_id and text is not None:
            return old, text
    return None


def last_change(
    git: Callable[..., str],
    show: Callable[[str, str], str | None],
    ref: str,
    path: str,
    view: Callable[[str, str], tuple[str, str]],
) -> Change | None:
    """The newest commit at or before `ref` that changed the page's title or text. None when the clone's history
    does not reach it (a shallow clone).

    Commits that only touch frontmatter (a new `verified` stamp, owners, tags) are not content changes, so a stamp
    added after the text still covers it. History follows a move (git's rename detection, else a removed page with
    the same `id`), so a move that also edits the text is a change, compared with the text at the old path.
    """
    shallow: bool | None = None
    out = git(
        "log", "-M", "--follow", "--name-status", "--format=@@%H %ct", ref, "--", path
    )
    current = path
    for chunk in out.split("@@")[1:]:
        lines = [ln for ln in chunk.split("\n") if ln.strip()]
        commit, seconds = lines[0].split()
        here, old = current, current
        for status in lines[1:]:
            parts = status.split("\t")
            if parts[0].startswith(("R", "C")) and len(parts) == 3:
                old, here = parts[1], parts[2]
            elif len(parts) == 2:
                here = old = parts[1]
        current = old  # older commits know the page by its old path
        now = show(commit, here)
        if now is None:
            continue  # the commit deleted the file
        before = show(f"{commit}^", old)
        moved = old if old != here else None
        if before is None:
            found = _moved_from(git, show, commit, here, now)
            if found:
                moved, before = found
                if view(here, before) != view(here, now):
                    return Change(commit, int(seconds), before, moved)
                current = moved
                continue
            # Added in this commit, unless the clone is shallow and its history stops here.
            if shallow is None:
                shallow = git("rev-parse", "--is-shallow-repository").strip() == "true"
            if (
                shallow
                and not git("rev-list", "--parents", "-n", "1", commit).split()[1:]
            ):
                return None
            return Change(commit, int(seconds), None)
        if view(here, before) != view(here, now):
            return Change(commit, int(seconds), before, moved)
    return None


def what_changed(
    change: Change,
    before: tuple[str, str] | None,
    now: tuple[str, str],
    what: str = "page",
    parts: tuple[str, str] = ("title", "text"),
) -> str:
    """Why a stamp does not cover the page (or metric): the commit that changed it after the stamp, and what it
    changed (`parts` names the two halves of its view: a page's title and text, a metric's display name and
    definition)."""
    changed = []
    if before is not None and before[0] != now[0]:
        changed.append(parts[0])
    if before is None or before[1] != now[1]:
        changed.append(parts[1])
    when = (
        dt.datetime.fromtimestamp(change.epoch_seconds, dt.timezone.utc)
        .date()
        .isoformat()
    )
    moved = f"moved it from {change.moved_from} and " if change.moved_from else ""
    return (
        f"the human verified stamp predates the {what}'s last change: commit {change.commit[:10]} ({when}) "
        f"{moved}changed its {' and '.join(changed)}; a person verifies the {what} again to certify it"
    )


def stamp_covers(
    stamp: Stamp | None, change: Change | None, split: Callable[[str], Any]
) -> bool | None:
    """Whether the stamp was merged with or after the page's last content change. None when history is missing."""
    if stamp is None:
        return False
    if change is None:
        return None
    if change.before is None:
        return True  # the page was added in that commit, stamp and all, or the stamp came later
    return stamp not in human_stamps(split(change.before)[0])


@dataclass
class Decision:
    """What `ctx deploy` does with one page."""

    status: str
    held: str | None = None  # why the page publishes as UNPUBLISHED
    stamp: Stamp | None = (
        None  # the human stamp on the current content, when there is one
    )
    stamp_covers: bool | None = None
    stamped: bool = False  # the page has a human stamp, covering or not

    def as_json(self) -> dict[str, Any]:
        stamp = self.stamp
        return {
            "status": self.status,
            "held": self.held,
            "stamp": {"actor": stamp.actor, "at": stamp.millis, "day": stamp.day}
            if stamp and self.stamp_covers
            else None,
            "stamp_covers": self.stamp_covers,
            "stamped": self.stamped,
        }


def decide(
    fm: dict[str, Any], policy: dict[str, Any], covers: Callable[[], bool | None]
) -> Decision:
    """A page's effective status and whether it is held back. `covers()` says whether its latest human stamp covers
    the current content; it reads git history, so it runs only for a page with a human stamp."""
    status = str(fm.get("status") or policy["default_status"])
    stamp = latest_stamp(fm)
    publish = policy["publish"]
    current = covers() if stamp is not None else False
    held = None
    if publish["min_status"] == "stable" and status == "draft":
        held = "status is draft; lifecycle.publish.min_status is stable"
    elif publish["require_verified"] and current is not True:
        held = (
            "no human verified stamp"
            if stamp is None
            else "the git history does not reach the page's last change"
            if current is None
            else "the human verified stamp predates the page's last change"
        )
    return Decision(
        status, held, stamp if current else None, current, stamp is not None
    )


@dataclass
class Report:
    """What `ctx deploy` did under the lifecycle policy."""

    held: dict[str, str] = field(default_factory=dict)  # path -> why
    certified: list[str] = field(
        default_factory=list
    )  # ctx granted or renewed a certification
    outdated: list[str] = field(
        default_factory=list
    )  # certified, then the content changed; flagged
    revoked: list[str] = field(
        default_factory=list
    )  # certified, then the content changed; cleared
    cleared: list[str] = field(
        default_factory=list
    )  # cleared in DataHub after the latest stamp; not certified again until a newer one
    kept_certified: list[str] = field(
        default_factory=list
    )  # held back by policy but certified, so published
    unsupported: str | None = (
        None  # why certification was skipped (e.g. the server has none)
    )
    cleared_held: list[str] = field(
        default_factory=list
    )  # ctx's certification cleared because the page is held back (not a content change)
    revoke_failed: dict[str, str] = field(
        default_factory=dict
    )  # on_content_change: revoke, but the certification could not be cleared -> why
    not_certified: dict[str, str] = field(
        default_factory=dict
    )  # a page with a human stamp that this run did not certify, and DataHub does not show certified -> why
    self_stamp_note: str | None = (
        None  # a stamp named the deploy token's own user: what to do, said once (deploy_token.self_stamp_note)
    )
