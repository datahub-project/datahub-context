# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The ODCS check, in a repo whose `profile` names `odcs`. Every YAML file under `contracts/` or
`domains/<d>/contracts/` is one ODCS v3 contract (ODC001) in a version DataHub reads (ODC002) that validates against
that version's schema (ODC003), and no two contracts share an id (ODC004). A YAML file in any other `contracts/`
folder is reported rather than skipped (ODC005). Where ctx.yaml sets `contract_envs`, each server's environment is
one it maps (ODC006)."""

from collections.abc import Mapping
from typing import Any

import yaml

from datahub_context import contract_envs
from datahub_context.builtin.standards.odcs import model
from datahub_context.builtin.standards.odcs import nodes as odcs_nodes
from datahub_context.ir import Node, Resolve
from datahub_context.lint import Finding
from datahub_context.pages import Layout, Repo
from datahub_context.standard import ODCS, Standard, applies, bundle_files


class Odcs(Standard):
    manifest = ODCS

    def check(
        self, repo: Repo, files: Mapping[str, str] | None = None
    ) -> list[Finding]:
        return [f for _, _, found in self.contracts(repo) for f in found] + self.unread(
            repo
        )

    def files(self, repo: Repo) -> list[str]:
        """As `Standard.files`, but a domain whose own folder has a `contracts` segment (`domains/contracts/`)
        still has its `contracts/` folder read: every `contracts` segment of the path is tried, not the first."""
        if not applies(self.manifest, repo):
            return []
        layout = repo.layout()
        return [
            p
            for p in bundle_files(repo)
            if p.endswith(self.manifest.suffixes)
            and any(_is_read_folder(layout, h) for h in _contract_heads(p))
        ]

    def unread(self, repo: Repo) -> list[Finding]:
        """A YAML file in a `contracts/` folder ctx does not read (ODC005): without the finding it would be neither
        checked nor published, and nothing would say so."""
        if not applies(self.manifest, repo):
            return []
        read = set(self.files(repo))
        candidates = [
            p
            for p in bundle_files(repo)
            if p.endswith(self.manifest.suffixes)
            and _contract_heads(p)
            and p not in read
        ]
        if not candidates:
            return []
        # A file ctx reads as something else (an eval under a `contracts/` folder) is not a stray contract.
        kind = repo.change_kind()
        layout = repo.layout()
        out = []
        for p in candidates:
            if kind(p) is not None:
                continue
            domain = layout.domain_at(p)
            home = layout.path_of(domain) if domain else ""
            # The `contracts/` folder's parent inside the domain's folder: the folder to move from or declare.
            folder = next(
                (h for h in _contract_heads(p) if home and h.startswith(home + "/")),
                None,
            )
            fix = (
                f"{folder} is not a domain in ctx.yaml. Move the file to {home}/contracts/, "
                f"or declare {folder} as a domain"
                if folder
                else "Move the file to contracts/ or a domain's contracts/ folder"
            )
            out.append(
                Finding(
                    p,
                    "error",
                    f"not read as a contract: ctx reads contracts/ and each domain's contracts/ folder. {fix}",
                    rule="ODC005",
                )
            )
        return out

    def nodes(self, repo: Repo, at: Resolve) -> list[Node]:
        return odcs_nodes.nodes(repo, at, self.contracts(repo))

    def contracts(
        self, repo: Repo
    ) -> list[tuple[str, dict[str, Any] | None, list[Finding]]]:
        """Each contract file: (path, the contract, or None when it does not parse, its findings)."""
        out: list[tuple[str, dict[str, Any] | None, list[Finding]]] = []
        homes: dict[str, str] = {}
        envs = contract_envs.mapping(contract_envs.datahub_target(repo.config()))
        for path in self.files(repo):
            found: list[Finding] = []
            out.append((path, None, found))
            try:
                doc = model.load(repo.read(path) or "")
            except yaml.YAMLError as e:
                found.append(
                    Finding(path, "error", f"not valid YAML: {e}", rule="ODC001")
                )
                continue
            if not isinstance(doc, dict):
                found.append(
                    Finding(
                        path,
                        "error",
                        "not an ODCS contract: the file is not a YAML mapping",
                        rule="ODC001",
                    )
                )
                continue
            out[-1] = (path, doc, found)
            version = model.api_version(doc)
            if version and version not in ODCS.supported:
                found.append(
                    Finding(
                        path,
                        "error",
                        f"apiVersion {doc.get('apiVersion')}: ctx and DataHub read ODCS "
                        f"{', '.join('v' + v for v in ODCS.supported)}",
                        rule="ODC002",
                    )
                )
                continue
            checked = version or ODCS.version
            for err in sorted(
                model.validator(version).iter_errors(doc),
                key=lambda x: [str(p) for p in x.absolute_path],
            ):
                where = "/".join(str(x) for x in err.absolute_path)
                found.append(
                    Finding(
                        path,
                        "error",
                        f"ODCS v{checked}: {where + ': ' if where else ''}{err.message}",
                        rule="ODC003",
                    )
                )
            cid = str(doc.get("id") or "")
            if cid and cid in homes:
                found.append(
                    Finding(
                        path,
                        "error",
                        f"contract id {cid} is also {homes[cid]}'s; each contract needs its own",
                        rule="ODC004",
                    )
                )
            elif cid:
                homes[cid] = path
            if envs is not None:
                for server, environment in contract_envs.unmapped(doc, envs):
                    found.append(
                        Finding(
                            path,
                            "error",
                            f"server {server}: environment {environment} is not in contract_envs in ctx.yaml, so "
                            f"DataHub would link its table under PROD; add `{environment}: <DataHub env>` there",
                            rule="ODC006",
                        )
                    )
        return out


def _contract_heads(path: str) -> list[str]:
    """The folder above each `contracts` folder in `path`, outermost first ("" for the context root's)."""
    parts = path.split("/")[:-1]
    return ["/".join(parts[:i]) for i, part in enumerate(parts) if part == "contracts"]


def _is_read_folder(layout: Layout, head: str) -> bool:
    """Whether `<head>/contracts/` is a folder ctx reads contracts from: the context root's, or a domain's (one
    ctx.yaml declares, or `domains/<d>`, as `Layout.under` reads it)."""
    return (
        head == ""
        or head in layout.domains.values()
        or (head.startswith("domains/") and head.count("/") == 1)
    )
