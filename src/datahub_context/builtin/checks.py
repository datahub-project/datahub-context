# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Checks ctx ships. `deploy-plan` (in `ctx test`): what `ctx deploy` would leave unlinked in DataHub.

It computes the same plan `ctx deploy` publishes from (offline: frontmatter, the identity map and ctx.yaml) and
reports each reference that names nothing DataHub could link (DPL001, a warning): a table with no dataset URN
template, a domain the identity map does not link, a related asset of a kind a document cannot link.
"""

from __future__ import annotations

import re

from datahub_context.lint import Finding
from datahub_context.plugins import Check, CheckContext, CheckResult

IN_PAGE = re.compile(r" in (\S+?\.md)\b")


def _where(ref: str) -> str:
    """The file a reference belongs to: the page it names, else the file that would resolve it."""
    hit = IN_PAGE.search(ref)
    if hit:
        return hit.group(1)
    if ref.startswith("domain:"):
        return ".ctx/datahub.yaml"
    return "ctx.yaml"


class DeployPlanCheck(Check):
    name = "deploy-plan"
    stages = frozenset({"test"})

    def run(self, ctx: CheckContext) -> CheckResult:
        # Imported here: cli imports this module's registry at startup, and deploy is heavy.
        from datahub_context import deploy as dp
        from datahub_context.cli import _repo_name
        from datahub_context.pages import Repo

        repo = Repo(ctx.repo_path, ref=ctx.head, root=ctx.root)
        cfg = repo.config()
        try:
            target = dp.datahub_target(cfg)
        except ValueError as e:
            return CheckResult(skipped=str(e))
        if target is None:
            return CheckResult(skipped="ctx.yaml publish.targets has no datahub target")
        owner_repo = _repo_name(repo)
        graph = dp.plan(repo, owner_repo, cfg, target)
        unresolved = graph.get("unresolved") or []
        tables = (
            []
            if graph.get("table_template")
            else [r for r in unresolved if r.startswith("table:")]
        )
        findings = [
            Finding(
                _where(ref),
                "warning",
                f"{ref}: ctx deploy would not link it in DataHub",
                rule="DPL001",
            )
            for ref in unresolved
            if ref not in tables
        ]
        if tables:
            # One cause, so one finding: the template is missing, not each table.
            findings.insert(
                0,
                Finding(
                    "ctx.yaml",
                    "warning",
                    f"{len(tables)} table reference(s) ({', '.join(tables[:3])}{', ...' if len(tables) > 3 else ''}) "
                    "will not link to their datasets: set sync.table_dataset_urn, e.g. "
                    f"{dp.TABLE_TEMPLATE_EXAMPLE}",
                    rule="DPL001",
                ),
            )
        return CheckResult(findings=findings)
