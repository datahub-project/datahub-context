# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Where a context page lives in DataHub.

The GitHub documents connector names each imported file `github.<owner>.<repo>.<path without extension>` (its
`import_source_id`) and derives the document URN from that id. A document created in DataHub and synced back keeps
its own URN; the connector finds it by the `import_source_id` stamped on it. So identity is: look up by the stamped
properties first, and compute the URN only for files the connector has not seen.
"""

import hashlib
import re
from dataclasses import dataclass

DOCUMENT_URN_PREFIX = "urn:li:document:"
PROP_IMPORT_SOURCE_ID = "import_source_id"
PROP_REPO = "github_repo"
PROP_FILE_PATH = "github_file_path"


def normalize_document_id(source_id: str) -> str:
    """Same rule as the connector's `normalize_document_id` (github_api.py)."""
    suffix = hashlib.sha256(source_id.encode("utf-8")).hexdigest()[:16]
    safe = re.sub(r"[^a-zA-Z0-9_.\-]", "-", source_id)
    safe = re.sub(r"-{2,}", "-", safe).strip("-").lower()
    return f"{safe[: 200 - len(suffix) - 1]}-{suffix}"


def document_urn_prefix(owner_repo: str) -> str:
    """What every document the connector mints for this repo starts with (folders and the repo root included).

    A repo `a` with a file `b/x.md` and a repo `a.b` with `x.md` mint the same id, so a prefix alone cannot
    always tell two repos apart: check `github_repo` too where the document records one."""
    safe = re.sub(r"[^a-zA-Z0-9_.\-]", "-", f"github.{owner_repo.replace('/', '.')}.")
    return DOCUMENT_URN_PREFIX + re.sub(r"-{2,}", "-", safe).lower()


def file_source_id(owner_repo: str, file_path: str) -> str:
    dot = file_path.rfind(".")
    stem = file_path[:dot] if dot > 0 else file_path
    return f"github.{owner_repo.replace('/', '.')}.{stem.replace('/', '.')}"


def file_urn(owner_repo: str, file_path: str) -> str:
    return DOCUMENT_URN_PREFIX + normalize_document_id(
        file_source_id(owner_repo, file_path)
    )


@dataclass(frozen=True)
class Backlink:
    repo: str
    path: str
    source_id: str | None


def backlink(custom_properties: list[dict[str, str]]) -> Backlink | None:
    """The git file a DataHub document was imported from (or synced back to), if it records one."""
    props = {p["key"]: p["value"] for p in custom_properties or []}
    if props.get(PROP_REPO) and props.get(PROP_FILE_PATH):
        return Backlink(
            props[PROP_REPO], props[PROP_FILE_PATH], props.get(PROP_IMPORT_SOURCE_ID)
        )
    return None


def unparseable_urn(urn: str) -> str | None:
    """Why DataHub cannot take `urn` as a URN (a reserved character, as in `a,b@example.com`; a dataset URN that is
    not `(platform,name,env)`), or None. Offline: acryl-datahub parses it, else only its shape is checked."""
    try:
        # acryl-datahub is the deploy extra; without it the shape is all that can be checked here.
        from datahub.metadata.urns import Urn
    except ImportError:
        return _urn_shape(urn)
    try:
        Urn.from_string(urn)
    except Exception as e:  # noqa: BLE001 - acryl-datahub's InvalidUrnError, and anything else it rejects
        return str(e)[:200]
    return None


_DATASET_URN = re.compile(
    r"urn:li:dataset:\(urn:li:dataPlatform:[^,()]+,[^,]+,[^,()]+\)"
)


def _urn_shape(urn: str) -> str | None:
    """What acryl-datahub would reject in `urn`, for the common cases, without it."""
    if not re.fullmatch(r"urn:li:[A-Za-z]+:\S.*", urn):
        return "not urn:li:<type>:<id>"
    depth = 0
    for ch in urn:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth < 0:
            break
    if depth:
        return "unbalanced parentheses"
    if urn.startswith("urn:li:dataset:") and not _DATASET_URN.fullmatch(urn):
        return "a dataset URN is urn:li:dataset:(urn:li:dataPlatform:<platform>,<name>,<env>)"
    return None
