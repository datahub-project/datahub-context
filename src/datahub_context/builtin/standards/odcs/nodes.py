# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ODCS contracts as nodes: each `schema[]` entry of a contract is a logical Dataset on DataHub's `odcs` platform,
named `<contract id>.<schema name>` (the name DataHub's `odcs` source gives it). Its fields are the contract's file:
the DataHub target hands each contract to that source, which builds the logical dataset, its schema, assertions and
data contract, so DataHub keeps the one ODCS mapping. A contract `ctx check` reports an error on is not published."""

from typing import Any

from datahub_context.ir import Node, Origin, Resolve
from datahub_context.lint import Finding
from datahub_context.pages import Repo
from datahub_context.standard import ODCS

PLATFORM = "odcs"


def dataset_urn(contract_id: str, schema: str) -> str:
    """As DataHub's `odcs` source names it with its default template and env."""
    return (
        f"urn:li:dataset:(urn:li:dataPlatform:{PLATFORM},{contract_id}.{schema},PROD)"
    )


def nodes(
    repo: Repo,
    at: Resolve,
    contracts: list[tuple[str, dict[str, Any] | None, list[Finding]]],
) -> list[Node]:
    out = []
    layout = repo.layout()
    for path, doc, found in contracts:
        errors = sorted({f.rule for f in found if f.level == "error"})
        if doc is None or errors:
            at.unresolved(
                f"contract in {path} (ctx check: {', '.join(errors) or 'ODC001'})"
            )
            continue
        cid = str(doc.get("id") or "")
        domain = layout.domain_at(path)
        for entry in doc.get("schema") or []:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            out.append(
                Node(
                    "dataset",
                    dataset_urn(cid, str(entry["name"])),
                    f"contract:{cid}",
                    # The file, from the git repo root, and the schema entry this dataset is.
                    {"path": repo.prefix + path, "schema": str(entry["name"])},
                    Origin(ODCS.name, path, domain),
                )
            )
    return out
