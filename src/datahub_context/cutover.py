# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Cutover plan: what changes in DataHub when the context repo becomes the source of truth.

Nothing here writes to DataHub. `plan()` returns the steps for an admin to review:
1. disable the old GitHub sources (otherwise their stale-entity removal deletes the documents this repo now owns);
2. rebind: stamp each kept URN with this repo's import_source_id, so the connector reuses it instead of minting one;
3. publish: the connector recipe for this repo, with sync-back so DataHub edits come back as PRs;
4. unpublish the copies in the identity map (reversible, with a reason); conflicts stay until their owner decides.
"""

from dataclasses import dataclass, field

import yaml

from datahub_context.identity import file_source_id


@dataclass
class Plan:
    disable_sources: list[str] = field(default_factory=list)
    rebind: list[dict[str, str]] = field(default_factory=list)
    unpublish: list[dict[str, str]] = field(default_factory=list)
    blocked_by_review: list[str] = field(default_factory=list)
    recipe: str = ""


def recipe(repo: str, branch: str, root: str, connection: str) -> str:
    # The connector takes one path prefix; README.md and AGENTS.md at the root are imported too (they describe the
    # repo to readers and agents). Evals (.yaml) and schemas (.json) are not documents and are left out by extension.
    cfg = {
        "source": {
            "type": "github-documents-cloud",
            "config": {
                "connection": connection,
                "repository": repo,
                "branch": branch,
                "path_prefix": root.strip("/. "),
                "file_extensions": [".md"],
                "max_files": 2000,
                "stateful_ingestion": {"enabled": True, "remove_stale_metadata": True},
                "sync_back": {"enabled": True, "mode": "pull_request"},
            },
        }
    }
    return yaml.safe_dump(cfg, sort_keys=False)


def plan(
    identity_map: dict,
    old_repos: list[str],
    branch: str = "main",
    root: str = "",
    connection: str = "urn:li:dataHubConnection:__system_github-0",
) -> Plan:
    repo = identity_map["publish"]["repo"]
    prefix = root.strip("/") + "/" if root.strip("/. ") else ""
    out = Plan(
        disable_sources=[f"GitHub documents source for {r}" for r in old_repos],
        recipe=recipe(repo, branch, root, connection),
    )
    for path, entry in (identity_map.get("pages") or {}).items():
        if entry.get("identity") in ("backlink", "adopted"):
            out.rebind.append(
                {
                    "urn": entry["urn"],
                    "import_source_id": file_source_id(repo, prefix + path),
                    "github_repo": repo,
                    "github_file_path": prefix + path,
                }
            )
        for c in entry.get("supersedes") or []:
            out.unpublish.append(
                {
                    "urn": c["urn"],
                    "page": path,
                    "reason": f"copy of {path}, now governed in {repo}",
                }
            )
        if entry.get("review"):
            out.blocked_by_review.append(path)
    return out


def render(p: Plan) -> str:
    lines = [
        "# Cutover plan",
        "",
        "Nothing has been changed. Review, then apply each step in order.",
        "",
        "## 1. Disable the old sources",
        "",
    ]
    lines += [f"- {s}" for s in p.disable_sources] or ["- (none)"]
    lines += [
        "",
        f"## 2. Keep {len(p.rebind)} existing URNs",
        "",
        (
            "Stamp each document with this repo's `import_source_id`, `github_repo` and `github_file_path`. The "
            "connector then reuses the URN, with its history and inbound links, instead of minting a new one."
        ),
        "",
    ]
    lines += [f"- `{r['urn']}` → `{r['github_file_path']}`" for r in p.rebind[:20]]
    if len(p.rebind) > 20:
        lines.append(f"- … and {len(p.rebind) - 20} more")
    lines += [
        "",
        "## 3. Publish from the context repo",
        "",
        "```yaml",
        p.recipe.rstrip(),
        "```",
        "",
        f"## 4. Unpublish {len(p.unpublish)} copies",
        "",
        "Lifecycle UNPUBLISHED with the reason below; reversible. Nothing is deleted.",
        "",
    ]
    lines += [f"- `{u['urn']}`: {u['reason']}" for u in p.unpublish[:20]]
    if len(p.unpublish) > 20:
        lines.append(f"- … and {len(p.unpublish) - 20} more")
    if p.blocked_by_review:
        lines += [
            "",
            f"## Waiting on owners ({len(p.blocked_by_review)} pages)",
            "",
            (
                "These pages have possible copies under `review:` in the identity map. Their copies stay published "
                "until the owner moves each entry to `supersedes` or deletes it."
            ),
            "",
        ]
        lines += [f"- `{x}`" for x in p.blocked_by_review]
    return "\n".join(lines) + "\n"
