# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Who the deploy token is, and what that means for certification.

`ctx deploy` certifies a page as the token's user, and never from a stamp that names that same user: a verified
stamp is a person's review, and the token that certifies cannot vouch for itself. So when CI deploys with a person's
token, that person's own stamps are never certified. CI should use a service account's token from the start.

DataHub marks a service account with the `SERVICE_ACCOUNT` sub-type on its CorpUser (the `subTypes` aspect), on
servers that have service accounts (the GraphQL type `ServiceAccount`). ctx reads that marker and never guesses from
a user's name. A server without service accounts has no marker, so there ctx says only what it knows.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

SERVICE_ACCOUNT = "service_account"  # DataHub marks the user as a service account
# DataHub has service accounts and does not mark this user one. Not proof of a person: a service account made
# before DataHub had the marker lacks it.
NOT_MARKED = "not_marked"
SUB_TYPE = "SERVICE_ACCOUNT"
SECRET = "DATAHUB_GMS_TOKEN"
SELF_STAMP = "the stamp names the deploy token's own user"

# Separate queries: a server with introspection off still answers the marker.
MARKER_QUERY = """query ctxTokenAccount {
  me { corpUser { urn aspects(input: {aspectNames: ["subTypes"]}) { aspectName payload } } } }"""
TYPE_QUERY = 'query ctxServiceAccountType { __type(name: "ServiceAccount") { name } }'


def _marked(data: Any) -> bool | None:
    """Whether the `me` answer carries the SERVICE_ACCOUNT sub-type (None: it could not be read)."""
    me = (data or {}).get("me") if isinstance(data, dict) else None
    user = (me or {}).get("corpUser") if isinstance(me, dict) else None
    aspects = (user or {}).get("aspects") if isinstance(user, dict) else None
    if not isinstance(aspects, list):
        return None
    for a in aspects:
        if not isinstance(a, dict) or a.get("aspectName") != "subTypes":
            continue
        try:
            payload = json.loads(a.get("payload") or "{}")
        except (TypeError, ValueError):
            return None
        names = payload.get("typeNames") if isinstance(payload, dict) else None
        if not isinstance(names, list):
            return None
        return SUB_TYPE in names
    return False


def account(gql: Callable[[str, dict[str, Any]], Any]) -> str | None:
    """SERVICE_ACCOUNT, NOT_MARKED, or None when DataHub cannot say (no service accounts on this server, an older
    server, a failed read). A readable marker decides on its own; its absence counts only on a server that has
    service accounts."""
    try:
        marked = _marked(gql(MARKER_QUERY, {}))
    except Exception:  # noqa: BLE001 - unknown, never a guess
        return None
    if marked is None:
        return None
    if marked:
        return SERVICE_ACCOUNT
    try:
        has_type = bool((gql(TYPE_QUERY, {}) or {}).get("__type"))
    except Exception:  # noqa: BLE001 - introspection off, or anything else: the absence proves nothing
        return None
    return NOT_MARKED if has_type else None


def secret_command(repo: str | None) -> str:
    """How to replace CI's token: gh reads the value from stdin, so it never lands in argv or shell history."""
    return (
        f"gh secret set {SECRET} --repo {repo or '<owner/name>'} "
        "(it reads the token from stdin: paste it at the prompt, or pipe it in)"
    )


def _fix(repo: str | None) -> str:
    return (
        "create a service account in DataHub, give it a token, and replace the secret: "
        + secret_command(repo)
    )


def ci_note(actor: str | None, kind: str | None, repo: str | None) -> str | None:
    """What CI deploying as `actor` means for certification; None for a service account."""
    if not actor:
        return (
            "ctx could not tell which DataHub user the token is. CI deploys as that user, and a page that user "
            "stamps as verified is never certified, so CI should use a service account's token; to replace it: "
            + secret_command(repo)
        )
    if kind == SERVICE_ACCOUNT:
        return None
    lead = (
        f"CI will deploy as {actor}, which DataHub does not mark as a service account"
        if kind == NOT_MARKED
        else f"CI will deploy as {actor}, and DataHub did not say whether it is a service account"
    )
    return (
        f"{lead}: pages {actor} stamps as verified will not be certified (a stamp by the deploy token's own user "
        f"never is). If {actor} is a person's account, use a service account's token instead, so that person's "
        f"stamps certify and deploys keep working when they leave: {_fix(repo)}"
    )


def self_stamp_note(writer: str, kind: str | None, repo: str | None) -> str:
    """Said once per deploy when a page's stamp names the deploy token's own user."""
    if kind == SERVICE_ACCOUNT:
        return (
            f"{SELF_STAMP} ({writer}), a service account: a verified stamp is a person's review, so a person "
            "reviews the page and stamps it with their own DataHub user"
        )
    return (
        f"{SELF_STAMP} ({writer}): the token that certifies cannot vouch for itself. If CI deploys with a "
        f"person's token, that person's stamps never certify: deploy with a service account's token: {_fix(repo)}"
    )
