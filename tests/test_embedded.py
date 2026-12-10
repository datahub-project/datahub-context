# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Embedded mode end to end: `ctx init . --embedded` in an existing dbt project, authoring from anywhere in it,
the dbt project's own files left alone, and what `ctx deploy` would write to DataHub (golden MCPs).

The fixture is a minimal dbt project (tests/fixtures/embedded_dbt/repo) with the files a data repo already has:
CLAUDE.md, .github/CODEOWNERS, a dbt CI workflow and a pre-commit config. Set CTX_UPDATE_GOLDEN=1 to rewrite the
golden file after an intended change to what deploy writes.
"""

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from conftest import git

from datahub_context import deploy as dp
from datahub_context import reconcile as rc
from datahub_context import scaffold
from datahub_context.cli import _locate, _write_files, main
from datahub_context.pages import Repo

FIXTURE = Path(__file__).parent / "fixtures" / "embedded_dbt"
GOLDEN = FIXTURE / "golden_mcps.json"
OWNER_REPO = "example-org/jaffle-shop"
SALES = "urn:li:domain:sales"
CUSTOMERS = "urn:li:domain:customers"
TEAM_FILES = (
    "CLAUDE.md",
    ".github/CODEOWNERS",
    ".github/workflows/dbt.yml",
    ".pre-commit-config.yaml",
    "dbt_project.yml",
    "models/orders.sql",
)


def ctx(*args: str):
    return CliRunner().invoke(main, list(args))


def commit_all(repo: Path, msg: str) -> None:
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)


@pytest.fixture
def dbt(tmp_path: Path) -> Path:
    """The dbt project, committed, with an origin on GitHub (never pushed to)."""
    root = tmp_path / "jaffle-shop"
    shutil.copytree(FIXTURE / "repo", root)
    # dbt's own ignore file; kept out of the fixture so it does not hide target/ in this repo.
    (root / ".gitignore").write_text("target/\nlogs/\n*.duckdb\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "remote", "add", "origin", f"https://github.com/{OWNER_REPO}.git")
    commit_all(root, "dbt project")
    return root


@pytest.fixture
def embedded(dbt: Path) -> Path:
    """`ctx init . --embedded` in the dbt project, then a table page per model, a guide and an eval, written
    with `ctx new` from three different directories."""
    before = {p: (dbt / p).read_text() for p in TEAM_FILES}
    run = ctx(
        "init",
        str(dbt),
        "--embedded",
        "--domain",
        "sales:Sales",
        "--domain",
        "customers:Customers",
        "--table-platform",
        "duckdb",
    )
    assert run.exit_code == 0, run.output
    # The data repo's own files are untouched; ctx says what to add to them.
    assert {p: (dbt / p).read_text() for p in TEAM_FILES} == before
    assert "todo: add this line to CLAUDE.md" in run.output
    assert "@context/AGENTS.md" in run.output
    assert "todo: add these lines to .github/CODEOWNERS" in run.output
    assert "  /context/domains/sales/ @TODO/sales-owners" in run.output
    assert "todo: add this hook under repos: in .pre-commit-config.yaml" in run.output
    assert not (dbt / "CODEOWNERS").exists()
    with (dbt / "CLAUDE.md").open("a") as f:
        f.write("\n@context/AGENTS.md\n")
    commit_all(dbt, "ctx init --embedded")

    for cwd, args in (
        (dbt, ["table", "jaffle_shop.main.orders", "--domain", "sales"]),
        (
            dbt / "models",
            ["table", "jaffle_shop.main.customers", "--domain", "customers"],
        ),
        (
            dbt / "context",
            ["guide", "customer-lifetime-value", "--domain", "sales"]
            + ["--covers", "table:jaffle_shop.main.orders"]
            + ["--covers", "table:jaffle_shop.main.customers"],
        ),
        (
            dbt / "context/domains/sales",
            ["eval", "completed-order-revenue", "--domain", "sales"]
            + ["--covers", "table:jaffle_shop.main.orders", "--question", "Revenue?"],
        ),
    ):
        run = ctx("new", *args, "-C", str(cwd))
        assert run.exit_code == 0, run.output
    pages = FIXTURE / "pages"
    for src in sorted(p for p in pages.rglob("*") if p.is_file()):
        rel = src.relative_to(pages).as_posix()
        assert (dbt / "context" / rel).exists(), f"ctx new did not write {rel}"
        (dbt / "context" / rel).write_text(src.read_text())
    assert ctx("check", "--fix", "-q", "-C", str(dbt / "models")).exit_code == 0
    commit_all(dbt, "context for orders and customers")
    return dbt


def test_the_embedded_flow_works_from_anywhere_in_the_dbt_repo(embedded):
    for cwd in (
        embedded,
        embedded / "context",
        embedded / "models",
        embedded / "target",
    ):
        status = json.loads(ctx("status", "--json", "-C", str(cwd)).output)
        assert status["root"] == "context", cwd
        assert status["pages"] == {"guide": 1, "table": 2}, cwd
        run = ctx("check", "-C", str(cwd))
        assert run.exit_code == 0 and "0 errors" in run.output, (cwd, run.output)
        run = ctx("test", "--static", "-C", str(cwd))
        assert run.exit_code == 0, (cwd, run.output)
    run = ctx("explain", "SCH001", "-C", str(embedded / "models"))
    assert run.exit_code == 0 and run.output.strip()
    # Nothing ctx wrote is outside context/ but the agent files and the workflows.
    tracked = git(embedded, "ls-files").split()
    assert {p for p in tracked if not p.startswith("context/")} - set(
        git(embedded, "ls-tree", "-r", "--name-only", "HEAD~2").split()
    ) == {
        ".github/workflows/ctx-check.yml",
        ".github/workflows/ctx-test.yml",
        ".github/workflows/ctx-deploy.yml",
        ".github/workflows/ctx-drift.yml",
        *(f".claude/skills/{s}/SKILL.md" for s in scaffold.SKILLS),
    }


def test_the_tables_pages_name_are_the_dbt_models(embedded):
    """A page's table id is the model's relation, so it links to the dataset dbt ingestion makes."""
    manifest = json.loads((embedded / "target/manifest.json").read_text())
    relations = {
        f"table:{n['database']}.{n['schema']}.{n['alias']}"
        for n in manifest["nodes"].values()
        if n["resource_type"] == "model"
    }
    repo = Repo(embedded, root="context")
    graph = dp.plan(repo, OWNER_REPO, repo.config(), {"okf": True})
    assert set(graph["table_links"]) == relations
    assert set(graph["table_links"].values()) == {
        f"urn:li:dataset:(urn:li:dataPlatform:duckdb,{t.removeprefix('table:')},PROD)"
        for t in relations
    }


def test_upgrade_leaves_an_embedded_repo_as_init_wrote_it(embedded):
    for cwd in (embedded, embedded / "models"):
        doc = json.loads(ctx("upgrade", "--json", "-C", str(cwd)).output)
        assert doc["changed"] == [], doc
    assert git(embedded, "status", "--porcelain") == ""


def test_the_identity_map_lives_in_context(embedded):
    built = scaffold.build(
        scaffold.InitOptions(
            project="p",
            domains=[scaffold.Domain("sales", "Sales", urn=SALES)],
            embedded=True,
        )
    )
    assert "context/.ctx/datahub.yaml" in built and ".ctx/datahub.yaml" not in built
    _link_domains(embedded)
    assert (embedded / "context/.ctx/datahub.yaml").exists()
    assert not (embedded / ".ctx").exists()


def _link_domains(repo: Path) -> None:
    """What `ctx reconcile --write` (or `ctx init --from-datahub`) leaves: the domains linked."""
    repo_path, root = _locate(repo / "models", "")
    doc = {
        "version": 1,
        "domains": {
            "sales": {"urn": SALES, "match": "name"},
            "customers": {"urn": CUSTOMERS, "match": "name"},
        },
    }
    _write_files(repo_path, root, {rc.MAP_PATH: rc.dump_map(doc)}, force=True)
    commit_all(repo, "link domains")


# ------------------------------------------------------------------ deploy


def _pipeline(repo: Path, cwd: Path, sink: dict[str, Any], graph_client: Any = None):
    """`ctx deploy` as `_deploy` builds it, from `cwd`, without DataHub (a file sink, or a fake graph)."""
    from datahub.ingestion.api.common import PipelineContext

    repo_path, root = _locate(cwd, "")
    at_ref = Repo(repo_path, ref="HEAD", root=root)
    target = dp.datahub_target(at_ref.config())
    assert target is not None
    graph = dp.plan(at_ref, OWNER_REPO, at_ref.config(), target, "main")
    rec = dp.recipe(
        repo_path=repo_path,
        prefix=at_ref.prefix,
        owner_repo=OWNER_REPO,
        branch="main",
        ref=git(repo, "rev-parse", "HEAD").strip(),
        target=target,
        sink=sink,
        graph=graph,
    )
    config = rec["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    pctx = PipelineContext(run_id="ctx-deploy")
    pctx.graph = graph_client
    source = dp.LocalGitHubDocumentsSource.create(config, pctx)
    return [wu.metadata for wu in source.get_workunits_internal()]


def _as_json(mcps: list[Any]) -> list[dict[str, Any]]:
    from datahub.emitter.mcp import MetadataChangeProposalWrapper

    out = []
    for m in mcps:
        obj = (
            m.to_obj(simplified_structure=True)
            if isinstance(m, MetadataChangeProposalWrapper)
            else m.to_obj()
        )
        out.append(obj)
    return out


VOLATILE = (
    (re.compile(r'"(time|lastObserved)": \d+'), r'"\1": 0'),
    (re.compile(r"[0-9a-f]{40}"), "<sha>"),
    (
        re.compile(r"urn:li:dataHubIngestionSource:cli-[0-9a-f]+"),
        "urn:li:dataHubIngestionSource:<run>",
    ),
)


def _patch_ops(value: str) -> list[dict[str, Any]]:
    """A patch aspect's operations (DataHub's JSON patch, with or without its array keys)."""
    doc = json.loads(value)
    return doc["patch"] if isinstance(doc, dict) else doc


def _normalized(mcps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for m in mcps:
        aspect = m.get("aspect")
        if isinstance(aspect, dict) and isinstance(aspect.get("value"), str):
            aspect["value"] = json.loads(aspect["value"])
    text = json.dumps(mcps, indent=1, sort_keys=True)
    for pattern, repl in VOLATILE:
        text = pattern.sub(repl, text)
    rows = json.loads(text)
    return sorted(
        rows,
        key=lambda r: (r["entityUrn"], r["aspectName"], json.dumps(r, sort_keys=True)),
    )


def _by_urn(mcps: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for m in mcps:
        aspect = m.get("aspect")
        if isinstance(aspect, dict) and "json" in aspect:
            aspect = aspect["json"]
        elif isinstance(aspect, dict) and isinstance(aspect.get("value"), str):
            aspect = _patch_ops(aspect["value"])
        out.setdefault(m["entityUrn"], {})[m["aspectName"]] = aspect
    return out


@pytest.fixture
def deployed(embedded):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    _link_domains(embedded)
    return embedded, _as_json(_pipeline(embedded, embedded / "models", sink={}))


def test_deploy_writes_the_embedded_pages_as_golden(deployed):
    _, mcps = deployed
    got = _normalized(mcps)
    if os.environ.get("CTX_UPDATE_GOLDEN"):
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
    assert got == json.loads(GOLDEN.read_text())


def test_deployed_documents_point_into_context(deployed):
    from datahub_context.identity import file_urn

    repo, mcps = deployed
    docs = _by_urn(mcps)
    path = "context/domains/sales/tables/jaffle_shop.main.orders.md"
    orders = docs[file_urn(OWNER_REPO, path)]
    info = orders["documentInfo"]
    assert info["title"] == "orders"
    assert (
        info["source"]["externalUrl"]
        == f"https://github.com/{OWNER_REPO}/blob/main/{path}"
    )
    assert info["source"]["externalId"] == path
    assert info["customProperties"]["github_file_path"] == path
    assert info["contents"]["text"].lstrip().startswith("# orders")
    assert "---" not in info["contents"]["text"]
    assert info["customProperties"]["fm.grain"] == "one row per order"
    assert [a["asset"] for a in info["relatedAssets"]] == [
        "urn:li:dataset:(urn:li:dataPlatform:duckdb,jaffle_shop.main.orders,PROD)"
    ]
    okf = orders["okfProperties"]
    assert okf["bundle"] == {
        "location": f"https://github.com/{OWNER_REPO}",
        "rootPath": "context",
        "okfVersion": "0.2",
    }
    assert okf["conceptId"] == "domains/sales/tables/jaffle_shop.main.orders"
    assert okf["declaredId"] == "table:jaffle_shop.main.orders"
    assert okf["raw"] == (repo / path).read_text().split("\n---\n", 1)[0] + "\n---\n"
    assert orders["domains"] == {"domains": [SALES]}
    assert [op["value"]["owner"] for op in orders["ownership"]] == [
        "urn:li:corpuser:analytics@example.com"
    ]

    guide = docs[
        file_urn(OWNER_REPO, "context/domains/sales/guides/customer-lifetime-value.md")
    ]
    assert sorted(a["asset"] for a in guide["documentInfo"]["relatedAssets"]) == [
        "urn:li:dataset:(urn:li:dataPlatform:duckdb,jaffle_shop.main.customers,PROD)",
        "urn:li:dataset:(urn:li:dataPlatform:duckdb,jaffle_shop.main.orders,PROD)",
    ]
    assert sorted(
        d["document"] for d in guide["documentInfo"]["relatedDocuments"]
    ) == sorted(
        file_urn(OWNER_REPO, p)
        for p in (
            path,
            "context/domains/customers/tables/jaffle_shop.main.customers.md",
        )
    )
    assert guide["domains"] == {"domains": [SALES]}

    # Only the context is published: no dbt file, tooling, listing or agent file becomes a document.
    paths = {
        d["documentInfo"]["customProperties"].get("github_file_path")
        for d in docs.values()
        if "documentInfo" in d
    }
    files = {p for p in paths if p and p.endswith(".md")}
    assert files == {
        path,
        "context/domains/customers/tables/jaffle_shop.main.customers.md",
        "context/domains/sales/guides/customer-lifetime-value.md",
        "context/domains/sales/domain.md",
        "context/domains/sales/gotchas.md",
        "context/domains/customers/domain.md",
        "context/domains/customers/gotchas.md",
    }


class _Published:
    """A DataHub that holds what the first deploy wrote: aspects read back from its MCPs."""

    def __init__(self, mcps: list[Any]):
        from datahub.emitter.mcp import MetadataChangeProposalWrapper

        self.aspects: dict[tuple[str, str], Any] = {}
        self.patches: dict[tuple[str, str], list[Any]] = {}
        for m in mcps:
            if isinstance(m, MetadataChangeProposalWrapper):
                self.aspects[(m.entityUrn, type(m.aspect).__name__)] = m.aspect
            else:  # a patch: owners or tags the OKF import adds, attributed to the file
                ops = _patch_ops(m.aspect.value)
                self.patches.setdefault((m.entityUrn, m.aspectName), []).extend(ops)

    def get_aspect(self, urn: str, aspect_class: Any) -> Any:
        if (urn, aspect_class.__name__) in self.aspects:
            return self.aspects[(urn, aspect_class.__name__)]
        name = {"OwnershipClass": "ownership", "GlobalTagsClass": "globalTags"}.get(
            aspect_class.__name__
        )
        ops = self.patches.get((urn, name or ""))
        if not ops:
            return None
        key = "owners" if name == "ownership" else "tags"
        return aspect_class.from_obj(
            {key: [op["value"] for op in ops if op["op"] == "add"]}
        )

    def exists(self, urn: str) -> bool:
        return any(u == urn for u, _ in self.aspects)

    def __getattr__(self, name: str) -> Any:
        raise AttributeError(name)


def test_a_second_deploy_rewrites_no_page(deployed):
    repo, _ = deployed
    first = _pipeline(repo, repo, sink={})
    second = _pipeline(repo, repo / "context", sink={}, graph_client=_Published(first))
    pages = {m.entityUrn for m in first if m.aspectName == "okfProperties"}
    assert len(pages) == 7
    rewritten = {
        m.entityUrn for m in second if m.aspectName in ("documentInfo", "okfProperties")
    }
    # The connector rewrites only its repo-level root document on every run, embedded or not.
    assert all("._repo-" in u for u in rewritten), rewritten
    # What a deploy writes on every run for a page (its domain) is what it wrote the first time.
    first_domains = {
        (m.entityUrn, json.dumps(m.aspect.to_obj()))
        for m in first
        if m.aspectName == "domains"
    }
    again = {(m.entityUrn, m.aspectName) for m in second if m.entityUrn in pages}
    assert again <= {(u, "domains") for u in pages}
    assert {
        (m.entityUrn, json.dumps(m.aspect.to_obj()))
        for m in second
        if m.aspectName == "domains"
    } <= first_domains


def test_write_back_finds_the_documents_deploy_published(embedded):
    """A deploy hook (write-back) gets the connector identity deploy used: the same repo, branch and context/
    prefix, so sync-back walks to the same documents."""
    from datahub_context.plugins import DeployContext

    repo_path, root = _locate(embedded / "models", "")
    repo = Repo(repo_path, root=root)
    target = dp.datahub_target(repo.config()) or {}
    hook = DeployContext(
        repo_path=repo_path,
        owner_repo=OWNER_REPO,
        branch="main",
        commit="HEAD",
        path_prefix=repo.prefix,
        target=target,
        dry_run=True,
    )
    config = dp.recipe(
        repo_path=repo_path,
        prefix=repo.prefix,
        owner_repo=OWNER_REPO,
        branch="main",
        ref="HEAD",
        target=target,
        sink={},
    )["source"]["config"]
    assert hook.source_identity["path_prefix"] == "context"
    assert {k: config[k] for k in hook.source_identity} == hook.source_identity
    assert config["okf_bundle_roots"] == ["context"]
