# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx deploy` for team skills (SPEC §11.5): each Agent Skills bundle as a DataHub `agentSkill`.

What a skill publishes is prose and a pointer: its name, description and instructions (the SKILL.md body), where
it lives in git (the repository and the bundle's path), its owners from CODEOWNERS and its domain. The bundle's
other files stay in git: DataHub holds no script bytes, manifest or commit (a later phase).

The `agentSkill` entity is newer than many DataHub servers. `support` asks the server before anything is written:
a server without it publishes no skill, and the deploy says so and goes on. The skills are written after the
pipeline, one record at a time, so a refused write is a warning and never fails the deploy. Their URNs join the
pipeline's state, so a skill removed from the repo is soft-deleted by the same stale removal that takes down a
removed page.

Needs `acryl-datahub` for `support` and `proposals`; `collect` and `urn_of` do not.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from datahub_context import agent_skills, codeowners
from datahub_context.pages import Repo

ENTITY = "agentSkill"
SUPPORTED = "supported"
UNSUPPORTED = "unsupported"
UNKNOWN = "unknown"
# What a URN's id may hold unescaped: a skill name never needs more.
_URN_UNSAFE = re.compile(r"[^\w.\-]")
# Said after why the server could not be asked: nothing was written, nothing was taken down.
KEPT_WHEN_UNKNOWN = "so no skill was written this run, and the skills DataHub already has stay as they are"
NOT_SERVED = (
    "this DataHub has no agentSkill entity (it came with DataHub's agent registry), so no skill was published; "
    "pages and evals were. Upgrade DataHub, then deploy again"
)


def urn_of(
    owner_repo: str, name: str, identity: dict[str, Any] | None = None, skill: str = ""
) -> str:
    """The skill's URN: its identity-map entry (`skills.<skill:name>.urn`), else
    `urn:li:agentSkill:{repo_owner}.{repo_name}.{name}`."""
    entry = ((identity or {}).get("skills") or {}).get(skill or f"skill:{name}") or {}
    pinned = entry.get("urn") if isinstance(entry, dict) else None
    # Only an agentSkill URN: a mistyped pin must never get skill writes, nor be soft-deleted with the bundle.
    if pinned and str(pinned).startswith(f"urn:li:{ENTITY}:"):
        return str(pinned)
    owner, _, repo_name = owner_repo.partition("/")
    key = ".".join(_URN_UNSAFE.sub("-", p) for p in (owner, repo_name, name))
    return f"urn:li:{ENTITY}:{key}"


def collect(
    repo: Repo,
    owner_repo: str,
    identity: dict[str, Any],
    domain_urn: Callable[[str | None], str | None],
    unresolved: Callable[[str], None],
    kept: Callable[[str], None] | None = None,
) -> list[dict[str, Any]]:
    """Each skill `ctx deploy` publishes, JSON-safe for the plan. A bundle whose SKILL.md has no readable name and
    description (SKL001) is left out, named in `unresolved`, and its URN passed to `kept`: a broken SKILL.md leaves
    the skill DataHub already has as it is, never soft-deleted."""
    publish = identity.get("publish") or {}
    repository_urn = (
        publish.get("repository_urn") if isinstance(publish, dict) else None
    )
    _, rules = codeowners.load(repo)
    out: list[dict[str, Any]] = []
    for s in agent_skills.skills(repo):
        if any(o["id"] == s.id for o in out):
            # Two bundles with one folder name (SKL002): publishing both would overwrite one with the other.
            unresolved(f"{s.id} ({s.path}: another bundle has this id, SKL002)")
            continue
        if not (s.name and s.description):
            unresolved(
                f"{s.id} ({s.path}: SKILL.md needs a name and description, SKL001)"
            )
            if kept:
                kept(urn_of(owner_repo, s.dir_name, identity, s.id))
            continue
        path = repo.prefix + s.root
        out.append(
            {
                "id": s.id,
                # From the folder, as the id is: SKL002 keeps it unique, and renaming `name:` does not move the URN.
                "urn": urn_of(owner_repo, s.dir_name, identity, s.id),
                "name": s.name.strip(),
                "description": s.description.strip(),
                "instructions": s.body.strip("\n"),
                "path": path,
                "url": f"https://github.com/{owner_repo}",
                "repository_urn": str(repository_urn) if repository_urn else None,
                "domain": domain_urn(s.domain),
                # CODEOWNERS for the bundle, from the git root, as a page's are; looked up by `owners`.
                "owner_entries": codeowners.owners_for(rules, f"{path}/SKILL.md"),
                "owners": [],
            }
        )
    return out


def owners(
    skills: list[dict[str, Any]],
    run_gql: Callable[[str, dict[str, Any]], Any],
    explicit: dict[str, str] | None = None,
    cache: codeowners.Cache | None = None,
) -> list[tuple[str, str, str]]:
    """Look up each skill's CODEOWNERS entries as DataHub users and groups (`codeowners.resolve`, as for pages) and
    set its `owners`. Returns (SKILL.md path, entry, why) for each entry that names no one."""
    found, why, _ = codeowners.resolve(
        {e for s in skills for e in s["owner_entries"]}, run_gql, explicit, cache
    )
    out = []
    for s in skills:
        s["owners"] = sorted({found[e] for e in s["owner_entries"] if e in found})
        out += [
            (f"{s['path']}/SKILL.md", e, why[e]) for e in s["owner_entries"] if e in why
        ]
    return out


def support(graph: Any) -> tuple[str, str | None]:
    """Whether the server has the agentSkill entity: (SUPPORTED, None), (UNSUPPORTED, why) or (UNKNOWN, why).

    It asks OpenAPI v3 for one skill that does not exist. A server with the entity answers 404 (no such skill); one
    without it answers 400 ("Failed to find entity ... in EntityRegistry"). Rest.li's /aspects cannot tell them
    apart: it answers 404 for both. Anything else (unreachable, refused) leaves it unknown.
    """

    probe = f"urn:li:{ENTITY}:ctx-deploy-probe"
    url = f"{graph.config.server.rstrip('/')}/openapi/v3/entity/{ENTITY.lower()}/{quote(probe, safe='')}"
    try:
        response = graph._session.get(url, params={"systemMetadata": "false"})
    except Exception as e:  # noqa: BLE001 - any refusal is classified below, never raised
        return (
            UNKNOWN,
            f"could not ask DataHub whether it has agentSkill: {str(e)[:200]}",
        )
    status, text = response.status_code, response.text or ""
    if status in (200, 404):
        return SUPPORTED, None
    if status == 400 and "Failed to find entity" in text:
        return UNSUPPORTED, NOT_SERVED
    return (
        UNKNOWN,
        f"could not ask DataHub whether it has agentSkill: HTTP {status} {text[:200]}",
    )


def proposals(skill: dict[str, Any], codeowners_url: str | None = None) -> list[Any]:
    """The records one skill writes: its info, not removed, its domain, and its CODEOWNERS owners as an add-only
    patch (an owner added in DataHub stays, as on a page)."""
    from datahub.emitter.mcp import MetadataChangeProposalWrapper
    from datahub.emitter.mcp_patch_builder import MetadataPatchProposal
    from datahub.metadata.schema_classes import (
        AgentSkillInfoClass,
        DomainsClass,
        OwnerClass,
        OwnershipSourceClass,
        OwnershipSourceTypeClass,
        OwnershipTypeClass,
        SkillSourceRepositoryClass,
        StatusClass,
    )
    from datahub.specific.aspect_helpers.ownership import HasOwnershipPatch

    urn = skill["urn"]
    out: list[Any] = [
        MetadataChangeProposalWrapper(
            entityUrn=urn,
            aspect=AgentSkillInfoClass(
                name=skill["name"],
                description=skill["description"],
                instructions=skill["instructions"] or None,
                sourceRepository=SkillSourceRepositoryClass(
                    repositoryUrn=skill.get("repository_urn"),
                    url=skill["url"],
                    path=f"{skill['path']}/SKILL.md",
                ),
            ),
        ),
        MetadataChangeProposalWrapper(entityUrn=urn, aspect=StatusClass(removed=False)),
    ]
    if skill.get("domain"):
        out.append(
            MetadataChangeProposalWrapper(
                entityUrn=urn, aspect=DomainsClass(domains=[skill["domain"]])
            )
        )
    if skill.get("owners"):

        class _Patch(HasOwnershipPatch, MetadataPatchProposal):
            pass

        patch = _Patch(urn)
        marked = OwnershipSourceClass(
            type=OwnershipSourceTypeClass.SOURCE_CONTROL,
            url=codeowners_url or "CODEOWNERS",
        )
        for o in skill["owners"]:
            patch.add_owner(
                OwnerClass(
                    owner=o, type=OwnershipTypeClass.TECHNICAL_OWNER, source=marked
                )
            )
        out += list(patch.build())
    return out


def write(
    skills: list[dict[str, Any]],
    emit: Callable[[Any], None] | None,
    codeowners_url: str | None = None,
) -> tuple[list[Any], dict[str, str]]:
    """Write each skill's records (`emit`; None for a dry run, which only builds them). Returns (every record,
    {skill id: why it was not written}). A refused record is that skill's warning: the rest are still written."""
    built: list[Any] = []
    failed: dict[str, str] = {}
    for s in skills:
        records = proposals(s, codeowners_url)
        built += records
        if emit is None:
            continue
        for r in records:
            try:
                emit(r)
            except Exception as e:  # noqa: BLE001 - one refused write never fails the deploy
                failed[s["id"]] = str(e)[:300]
                break
    return built, failed
