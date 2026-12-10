# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx doctor` (SPEC §7.10): can this DataHub token do what this repo's deploy will do? Asked of DataHub, nothing
written.

DataHub answers "could the caller do X to Y" without doing it: `me.platformPrivileges` for platform privileges, and
an entity's `privileges` (or `getGrantedPrivileges`, for CERTIFY_ENTITY) for metadata privileges. ctx checks what
publishing the pages needs, writing the deploy's checkpoint, and certifying them when the lifecycle policy would; each deploy hook
(ctx plugins) checks what it needs (`DeployHook.access`). A check DataHub cannot answer is unknown, never ok.

What DataHub answers comes from its policies. A self-hosted DataHub can be set up not to apply policies to
ingestion, which is how pages are written; there a page check can say missing for a write that would work, so
`ctx deploy` warns about the pages instead of stopping. A hook's checks stop the deploy where the hook would fail
(`blocking`), and the report says so under what to grant: on DataHub Cloud, Edit Owners on evals whenever the deploy
would add owners to an eval.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from datahub_context import codeowners
from datahub_context import deploy_token as dt
from datahub_context.deploy import (
    CERT_TYPE_QUERY,
    Ownerless,
    certify_fix,
    codeowners_ownerless,
    granted_many,
    kind_of,
)
from datahub_context.pages import Repo
from datahub_context.plugins import (
    ACCESS_MISSING,
    ACCESS_OK,
    ACCESS_PENDING,
    ACCESS_UNKNOWN,
    AccessCheck,
)

GraphQL = Callable[[str, dict[str, Any]], dict[str, Any]]
BATCH = 100

_ME = "query ctxDoctorMe { me { corpUser { urn username } platformPrivileges { createDocuments manageDocuments } } }"
_ME_OLD = "query ctxDoctorMe { me { corpUser { urn username } platformPrivileges { manageDocuments } } }"
_DOCS = """query ctxDoctorDocs($u: [String!]!) {
  entities(urns: $u) { urn ... on Document { privileges { canManageEntity } } } }"""
EDIT_DOCUMENTS = "Edit Entity on documents (or the Manage Documents platform privilege)"
CREATE_DOCUMENTS = (
    "the Manage Documents platform privilege (or Create Entity on documents)"
)


@dataclass
class Report:
    """Who the token is, whether DataHub marks it a service account (deploy_token.account), and each check with the
    plugin that made it ("" for ctx)."""

    server: str
    actor: str | None = None
    checks: list[tuple[str, AccessCheck]] = field(default_factory=list)
    account: str | None = None
    account_asked: bool = False  # whether `account` was asked (check's want_account); unasked, nothing is said

    @property
    def personal(self) -> bool | None:
        """Not marked as a service account by DataHub (None: DataHub did not say). Likely a person's token, though a
        service account made before DataHub had the marker lacks it too."""
        if not self.actor or self.account is None:
            return None
        return self.account != dt.SERVICE_ACCOUNT

    @property
    def missing(self) -> list[tuple[str, AccessCheck]]:
        return [(s, c) for s, c in self.checks if c.status == ACCESS_MISSING]

    @property
    def ok(self) -> bool:
        return not self.missing

    @property
    def unknown(self) -> list[tuple[str, AccessCheck]]:
        return [(s, c) for s, c in self.checks if c.status == ACCESS_UNKNOWN]

    @property
    def confirmed(self) -> bool:
        """Nothing missing and nothing unknown: what `ctx doctor` calls ok (§7.10: unknown is never ok)."""
        return not self.missing and not self.unknown

    def verdict(self, ok_line: str, missing_line: str) -> tuple[str, str]:
        """(the last line `ctx doctor` prints, its colour): missing first, then what could not be checked."""
        if self.missing:
            return f"✗ {missing_line}", "red"
        if self.unknown:
            names = "; ".join(
                f"{c.name}: {c.detail}" if c.detail else c.name for _, c in self.unknown
            )
            return (
                f"? could not check everything, so this is not a pass ({names})",
                "yellow",
            )
        return f"✓ {ok_line}", "green"

    def as_json(self) -> dict[str, Any]:
        return {
            "server": self.server,
            "actor": self.actor,
            "personal_token": self.personal,
            "account": self.account,
            "checks": [{**c.as_json(), "source": s or "ctx"} for s, c in self.checks],
        }


def _denied(e: Exception) -> bool:
    text = str(e).lower()
    return any(w in text for w in ("401", "403", "unauthorized", "forbidden"))


def _undefined(e: Exception) -> bool:
    return "undefined" in str(e).lower()


def me(gql: GraphQL) -> tuple[str | None, dict[str, Any] | None, AccessCheck | None]:
    """(the token's user URN, its platform privileges, a failed check when DataHub would not say)."""
    try:
        got = gql(_ME, {})
    except Exception as e:  # noqa: BLE001 - classified below
        if _denied(e):
            return (
                None,
                None,
                AccessCheck(
                    "token",
                    ACCESS_MISSING,
                    f"DataHub refused the token: {str(e)[:200]}",
                    "a valid token",
                    True,
                ),
            )
        if not _undefined(e):
            return (
                None,
                None,
                AccessCheck(
                    "token", ACCESS_UNKNOWN, f"could not ask DataHub: {str(e)[:200]}"
                ),
            )
        try:
            got = gql(_ME_OLD, {})  # a DataHub without createDocuments
        except Exception as e2:  # noqa: BLE001 - nothing more to try
            return (
                None,
                None,
                AccessCheck(
                    "token", ACCESS_UNKNOWN, f"could not ask DataHub: {str(e2)[:200]}"
                ),
            )
    m = (got or {}).get("me") or {}
    return (m.get("corpUser") or {}).get("urn"), m.get("platformPrivileges") or {}, None


def _editable(gql: GraphQL, urns: list[str]) -> tuple[list[str], list[str]]:
    """(denied, unanswered) among document URNs."""
    denied, unanswered = [], []
    for i in range(0, len(urns), BATCH):
        chunk = urns[i : i + BATCH]
        rows = {
            r["urn"]: r for r in (gql(_DOCS, {"u": chunk}).get("entities") or []) if r
        }
        for u in chunk:
            can = ((rows.get(u) or {}).get("privileges") or {}).get("canManageEntity")
            if can is None:
                unanswered.append(u)
            elif not can:
                denied.append(u)
    return denied, unanswered


def _documents(gql: GraphQL, name: str, urns: list[str], what: str) -> AccessCheck:
    try:
        denied, unanswered = _editable(gql, urns)
    except Exception as e:  # noqa: BLE001 - unknown, never ok
        return AccessCheck(
            name, ACCESS_UNKNOWN, f"could not ask DataHub: {str(e)[:200]}"
        )
    if denied:
        shown = ", ".join(denied[:3]) + (", ..." if len(denied) > 3 else "")
        return AccessCheck(
            name,
            ACCESS_MISSING,
            f"{len(denied)} of {len(urns)} {what}: {shown}",
            EDIT_DOCUMENTS,
        )
    if unanswered:
        return AccessCheck(
            name,
            ACCESS_UNKNOWN,
            f"DataHub did not answer for {len(unanswered)} of {len(urns)} {what}",
        )
    return AccessCheck(name, ACCESS_OK, f"{len(urns)} {what}")


def pages(
    gql: GraphQL,
    privileges: dict[str, Any] | None,
    page_urns: Iterable[str],
    copy_urns: Iterable[str],
) -> list[AccessCheck]:
    """What publishing the pages needs: create documents, edit (and so remove) each page's document, and unpublish
    the superseded copies."""
    out = []
    create = (privileges or {}).get("createDocuments")
    if create is None:
        create = (privileges or {}).get("manageDocuments") or None
    if privileges is not None:
        out.append(
            AccessCheck("documents: create", ACCESS_OK, "")
            if create
            else AccessCheck(
                "documents: create",
                ACCESS_UNKNOWN if create is None else ACCESS_MISSING,
                ""
                if create is False
                else "this DataHub does not say whether the token can create documents",
                CREATE_DOCUMENTS,
            )
        )
    urns = list(dict.fromkeys(page_urns))
    if urns:
        out.append(_documents(gql, "documents: edit this repo's pages", urns, "pages"))
    copies = list(dict.fromkeys(copy_urns))
    if copies:
        out.append(
            _documents(gql, "documents: unpublish superseded copies", copies, "copies")
        )
    return out


CERTIFY = "documents: certify verified pages"


def certify(gql: GraphQL, actor: str | None, urns: Iterable[str]) -> AccessCheck | None:
    """What certifying verified pages and metrics needs: CERTIFY_ENTITY on each page's document and each Metric
    (editing it is not enough). None on a DataHub without certification: there `ctx deploy` certifies nothing and
    says so for each page and metric."""
    todo = list(dict.fromkeys(urns))
    try:
        if not (gql(CERT_TYPE_QUERY, {}) or {}).get("__type"):
            return None
        if not actor:
            return AccessCheck(
                CERTIFY, ACCESS_UNKNOWN, "DataHub did not say who the token is"
            )
        got = granted_many(gql, actor, todo)
    except Exception as e:  # noqa: BLE001 - unknown, never ok
        return AccessCheck(
            CERTIFY, ACCESS_UNKNOWN, f"could not ask DataHub: {str(e)[:200]}"
        )
    denied = [u for u in todo if got.get(u) is False]
    unanswered = [u for u in todo if got.get(u) is None]
    if denied:
        shown = ", ".join(denied[:3]) + (", ..." if len(denied) > 3 else "")
        # Name the privilege each denied kind lacks: documents, metrics, or both.
        fixes = list(dict.fromkeys(certify_fix(u) for u in denied))
        return AccessCheck(
            CERTIFY,
            ACCESS_MISSING,
            f"{len(denied)} of {len(todo)} {_what(todo)}: {shown}",
            "; ".join(fixes),
        )
    if unanswered:
        return AccessCheck(
            CERTIFY,
            ACCESS_UNKNOWN,
            f"DataHub did not answer for {len(unanswered)} of {len(todo)} {_what(todo)}",
        )
    return AccessCheck(CERTIFY, ACCESS_OK, f"{len(todo)} {_what(todo)}")


def _what(urns: list[str]) -> str:
    return (
        "pages and metrics"
        if any(kind_of(u).resource_type == "METRIC" for u in urns)
        else "pages"
    )


CHECKPOINT = "deploy: write its checkpoint"
CHECKPOINT_FIX = "Edit Entity on data jobs (each deploy's stale-page checkpoint is one)"
_GRANTED = """query ctxCheckpoint($i: GetGrantedPrivilegesInput!) {
  getGrantedPrivileges(input: $i) { privileges } }"""


def checkpoint(gql: GraphQL, actor: str | None, urn: str) -> AccessCheck:
    """What ending a deploy needs: writing its stale-page removal checkpoint, a dataJob. The first write creates it
    (Create Entity or Edit Entity), each later one edits it, so Edit Entity."""
    if not actor:
        return AccessCheck(
            CHECKPOINT, ACCESS_UNKNOWN, "DataHub did not say who the token is"
        )
    spec = {"resourceType": "DATA_JOB", "resourceUrn": urn}
    try:
        got = gql(_GRANTED, {"i": {"actorUrn": actor, "resourceSpec": spec}}) or {}
    except Exception as e:  # noqa: BLE001 - unknown, never ok
        return AccessCheck(
            CHECKPOINT, ACCESS_UNKNOWN, f"could not ask DataHub: {str(e)[:200]}"
        )
    names = (got.get("getGrantedPrivileges") or {}).get("privileges")
    if names is None:
        return AccessCheck(
            CHECKPOINT, ACCESS_UNKNOWN, f"DataHub did not answer for {urn}"
        )
    if "EDIT_ENTITY" in names:
        return AccessCheck(CHECKPOINT, ACCESS_OK, "")
    return AccessCheck(CHECKPOINT, ACCESS_MISSING, urn, CHECKPOINT_FIX)


SKILLS = "skills: publish the repo's skills"
# What `ctx deploy` does to a skill (SPEC §11.5): write its info (and its status, to soft-delete it), add owners,
# set its domain. Each with the privileges DataHub accepts for it, and the name its policy editor shows.
SKILL_PRIVILEGES = {
    "Edit Entity": ("EDIT_ENTITY",),
    "Edit Owners": ("EDIT_ENTITY_OWNERS", "MANAGE_ENTITY_OWNERS"),
    "Edit Domains": ("EDIT_DOMAINS_PRIVILEGE", "MANAGE_ENTITY_DOMAINS"),
}
_SKILLS = """query ctxSkills($i: GetGrantedPrivilegesInput!) {
  getGrantedPrivileges(input: $i) { privileges } }"""
SKILLS_FIX = "on agent skills (a policy made with datahub graphql: ctx explain deploy)"


def skills(gql: GraphQL, actor: str | None, urns: list[str]) -> AccessCheck | None:
    """What publishing the repo's skills needs (SPEC §11.5), asked for the first skill: policies name the type, so one
    answers for all. None when the repo has no skill. Never blocking: a refused skill is a warning in the deploy. A
    DataHub without the agentSkill entity publishes no skill, which no grant changes: a note."""
    if not urns:
        return None
    if not actor:
        return AccessCheck(
            SKILLS, ACCESS_UNKNOWN, "DataHub did not say who the token is"
        )
    spec = {"resourceType": "AGENT_SKILL", "resourceUrn": urns[0]}
    try:
        got = gql(_SKILLS, {"i": {"actorUrn": actor, "resourceSpec": spec}}) or {}
    except Exception as e:  # noqa: BLE001 - unknown, never ok
        text = str(e)
        # The server rejects the enum value: it has no agentSkill entity. Any other error is unknown.
        if (
            "AGENT_SKILL" in text and ("EntityType" in text or "enum" in text.lower())
        ) or _undefined(e):
            return AccessCheck(
                SKILLS,
                ACCESS_PENDING,
                "this DataHub has no agentSkill entity, so ctx deploy publishes no skill (pages and evals publish); "
                "upgrade DataHub to publish them",
            )
        return AccessCheck(
            SKILLS, ACCESS_UNKNOWN, f"could not ask DataHub: {text[:200]}"
        )
    names = (got.get("getGrantedPrivileges") or {}).get("privileges")
    if names is None:
        return AccessCheck(
            SKILLS, ACCESS_UNKNOWN, f"DataHub did not answer for {urns[0]}"
        )
    missing = [
        label
        for label, any_of in SKILL_PRIVILEGES.items()
        if not set(any_of) & set(names)
    ]
    if not missing:
        return AccessCheck(SKILLS, ACCESS_OK, "")
    return AccessCheck(
        SKILLS,
        ACCESS_MISSING,
        f"{len(urns)} skill(s); without it each is listed under skills_not_written and not published",
        f"{', '.join(missing)} {SKILLS_FIX}",
    )


# The actor DataHub reports when it runs with metadata-service auth off (the OSS quickstart), or for a system token.
SYSTEM_ACTOR = "urn:li:corpuser:__datahub_system"
SYSTEM_GRANTED = "DataHub's system user, which every privilege is granted to"
SYSTEM_SUFFIX = (
    " (DataHub's system user: auth is off on this DataHub, so it may do everything)"
)


def check(
    gql: GraphQL,
    server: str,
    page_urns: Iterable[str],
    copy_urns: Iterable[str] = (),
    hooks: Callable[[], list[tuple[str, AccessCheck]]] | None = None,
    certify_urns: Iterable[str] = (),
    want_account: bool = False,
    checkpoint_urn: str | None = None,
    skill_urns: Iterable[str] = (),
) -> Report:
    """Every check, ctx's and the hooks'. Stops after the first if DataHub refuses the token. `certify_urns`: the
    documents of pages the lifecycle policy would certify; empty when it certifies none. `want_account`: also ask
    whether DataHub marks the token's user a service account (one more read; a deploy does not need it).
    `checkpoint_urn`: the dataJob the deploy writes its checkpoint to (deploy.checkpoint_urn); None outside a repo.
    `skill_urns`: the agentSkills the deploy would write; empty for a repo without skills, which checks nothing more."""
    actor, privileges, failed = me(gql)
    # The system user is not a service account and is never refused: nothing to ask about it.
    asked = bool(actor) and want_account and actor != SYSTEM_ACTOR
    rep = Report(
        server, actor, account=dt.account(gql) if asked else None, account_asked=asked
    )
    if failed:
        rep.checks.append(("", failed))
        if failed.status == ACCESS_MISSING:
            return rep
    rep.checks += [("", c) for c in pages(gql, privileges, page_urns, copy_urns)]
    if checkpoint_urn:
        rep.checks.append(("", checkpoint(gql, actor, checkpoint_urn)))
    skill_check = skills(gql, actor, list(skill_urns))
    if skill_check is not None:
        rep.checks.append(("", skill_check))
    to_certify = list(certify_urns)
    if to_certify:
        cert = certify(gql, actor, to_certify)
        if cert is not None:
            rep.checks.append(("", cert))
    if actor == SYSTEM_ACTOR:
        # DataHub skips authorization for its system user, but its policy answers (getGrantedPrivileges) name no
        # privilege for it: a missing privilege among ctx's own checks (all privilege questions) is a false alarm.
        # Hooks' checks are added after and left as they are: some are about setup, not privileges (a write_back
        # target with no hook to handle it), and those must still stop the deploy.
        rep.checks = [
            (
                s,
                replace(
                    c, status=ACCESS_OK, detail=SYSTEM_GRANTED, fix="", blocking=False
                ),
            )
            if c.status == ACCESS_MISSING
            else (s, c)
            for s, c in rep.checks
        ]
    if hooks:
        rep.checks += hooks()
    return rep


MARK = {
    ACCESS_OK: "✓",
    ACCESS_MISSING: "✗",
    ACCESS_UNKNOWN: "?",
    ACCESS_PENDING: "note:",
}


ACCOUNT_SUFFIX = {
    dt.SERVICE_ACCOUNT: " (a DataHub service account)",
    dt.NOT_MARKED: " (not marked as a DataHub service account)",
}


def token_note(rep: Report, repo: str | None, ci: bool) -> str | None:
    """What deploying with this token means for certification, when it is not a service account's. `ci`: the token
    is CI's own (in CI, or just stored as its secret); else doctor knows only the local one, and says so."""
    if not rep.actor or not rep.account_asked:
        return None
    note = dt.ci_note(rep.actor, rep.account, repo)
    if note is None or ci:
        return note
    return f"if this token is also CI's {dt.SECRET}: {note}"


def lines(
    rep: Report, repo: str | None = None, ci: bool = False, note: bool = True
) -> list[str]:
    """The report as text: who the token is, one line per check, then what to grant. `note`: also what the token
    means for certification (token_note)."""
    out = []
    if rep.actor:
        suffix = (
            SYSTEM_SUFFIX
            if rep.actor == SYSTEM_ACTOR
            else ACCOUNT_SUFFIX.get(rep.account or "", "")
        )
        out.append(f"token: {rep.actor}{suffix}")
        said = token_note(rep, repo, ci) if note else None
        if said:
            out.append(f"note: {said}")
    for source, c in rep.checks:
        where = f" [{source}]" if source else ""
        detail = f": {c.detail}" if c.detail else ""
        out.append(f"{MARK.get(c.status, '?')} {c.name}{where}{detail}")
    missing = rep.missing
    if missing:
        who = rep.actor or "the token's user"
        out.append(f"grant {who}:")
        out += [
            f"  - {fix}" for fix in dict.fromkeys(c.fix for _, c in missing if c.fix)
        ]
        stops = list(dict.fromkeys(c.name for _, c in missing if c.blocking))
        if stops:
            # Said here, as the deploy will say it: a missing privilege a hook needs is no warning.
            out.append(
                f"until then ctx deploy stops before writing anything ({', '.join(stops)})"
            )
    return out


OWNERS = "owners: CODEOWNERS entries"


def owners(
    gql: GraphQL,
    repo: Repo,
    evals: Iterable[Any],
    cache: codeowners.Cache | None = None,
) -> tuple[Ownerless | None, str | None]:
    """Whether each CODEOWNERS entry that gives a page or eval (deploy_evals.DeployEval: the evals the deploy
    publishes) its owners names a DataHub user or group, looked up as `ctx deploy` looks them up
    (`deploy.codeowners_ownerless`). An entry that names no one is a warning, not a failure: the deploy publishes
    the page without that owner, and says so. A lookup that fails is a warning too (the second value), never why
    doctor fails: no deploy privilege depends on it, and the deploy publishes the page without those owners."""
    try:
        found = codeowners_ownerless(
            repo, evals, gql, codeowners.mapping(repo.config() or {}), cache
        )
    except Exception as e:  # noqa: BLE001 - a warning: the deploy does not need these lookups
        return None, (
            "! owners: could not look up the CODEOWNERS entries in DataHub, so this check is skipped "
            f"(the deploy publishes without the owners it cannot look up; a warning): {str(e)[:200]}"
        )
    if found.errored:
        return found, (
            f"! owners: could not look up {len(found.errored)} CODEOWNERS "
            f"entr{'y' if len(found.errored) == 1 else 'ies'} in DataHub "
            f"({', '.join(found.errored[:5])}), so the deploy publishes without "
            f"{'it' if len(found.errored) == 1 else 'them'} (a warning)"
        )
    return found, None


def _kinds(paths: list[str], evals: set[str]) -> str:
    n_evals = sum(1 for p in paths if p in evals)
    n_pages = len(paths) - n_evals
    return " and ".join(
        x
        for x in (
            f"{n_pages} page{'' if n_pages == 1 else 's'}" if n_pages else "",
            f"{n_evals} eval{'' if n_evals == 1 else 's'}" if n_evals else "",
        )
        if x
    )


def owner_lines(found: Ownerless, eval_paths: Iterable[str] = ()) -> list[str]:
    """`owners` for a person: one line when every entry names a DataHub user or group; else a warning, how many
    pages and evals publish with no owners, each entry with the pages and evals that get no owner from it and why,
    and the `owners.map` lines to fill in ctx.yaml. Nothing when no page or eval takes its owners from CODEOWNERS."""
    n = len(found.looked_up)
    if not n:
        return []
    entries = f"{n} CODEOWNERS entr{'y' if n == 1 else 'ies'}"
    if not found.unresolved:
        return [
            f"✓ owners: {entries}, each a DataHub user or group"
            if n > 1
            else f"✓ owners: {entries}, a DataHub user or group"
        ]
    evals = set(eval_paths)
    bad = len(found.unresolved)
    out = [
        f"! owners: {bad} of {entries} name{'s' if bad == 1 else ''} no DataHub user or group, so ctx deploy "
        "publishes without " + ("it" if bad == 1 else "them") + " (a warning)"
    ]
    line = found.line()
    if line:
        out.append(f"  {line}")
    for entry, why in sorted(found.unresolved.items()):
        governs = found.governs.get(entry) or []
        out.append(
            f"  {entry}: {_kinds(governs, evals) or 'nothing'} get{'s' if len(governs) == 1 else ''} no owner "
            f"from it; it {why}"
        )
    out.append(
        "  add to ctx.yaml, each <?> the DataHub user's or group's id (Settings > Users & Groups; a GitHub handle "
        "is not a DataHub user id):"
    )
    out += [f"    {x}" for x in codeowners.map_lines(found.unresolved)]
    return out
