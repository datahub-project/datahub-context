# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ODCS, the first opt-in standard: it reads `contracts/` only in a repo whose profile names it, and reads a
contract as DataHub's `odcs` source does. The lock fixture `contracts` holds the findings for each rule."""

import json
import sys
from pathlib import Path

import pytest

from datahub_context import contract_envs, ir, ruleset, standard, standards
from datahub_context import deploy as dp
from datahub_context.builtin.standards.odcs import model
from datahub_context.builtin.standards.okf.listing import TOP_INDEXED
from datahub_context.pages import Repo

sys.path.insert(0, str(Path(__file__).parent / "lock"))
import collect  # noqa: E402 - the lock's helpers, as test_behavior_lock imports them

FIXTURE = Path(__file__).parent / "fixtures" / "lock" / "repos" / "contracts"
CONTRACT = """\
apiVersion: v3.1.0
kind: DataContract
id: orders
version: 1.0.0
status: active
"""


def _repo(tmp_path: Path, profile: str) -> Repo:
    (tmp_path / "ctx.yaml").write_text(f"profile:\n  okf: '0.2'\n{profile}")
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts" / "orders.yaml").write_text("- not a contract\n")
    return Repo(tmp_path)


def _odc(repo: Repo) -> list[tuple[str, str]]:
    return [
        (f.path, f.rule) for f in standard.findings(repo) if f.rule.startswith("ODC")
    ]


def test_a_repo_that_does_not_name_odcs_reads_no_contracts(tmp_path):
    repo = _repo(tmp_path, "")
    assert _odc(repo) == []
    assert "contracts" not in standard.folders()
    assert "contracts" not in TOP_INDEXED
    assert "odcs" not in standard.pins()  # ctx init does not add it unless asked
    rules = ruleset.resolve(repo.config())
    assert not {r for r in rules.active if r.startswith("ODC")}
    assert (
        ruleset.describe(rules).split(" (")[0]
        == ruleset.describe(ruleset.resolve({"profile": {"okf": "0.2"}})).split(" (")[0]
    )


def test_a_repo_that_names_odcs_checks_its_contracts(tmp_path):
    repo = _repo(tmp_path, "  odcs: 3.1.0\n")
    assert _odc(repo) == [("contracts/orders.yaml", "ODC001")]
    assert {"ODC001", "ODC002", "ODC003", "ODC004"} <= ruleset.resolve(
        repo.config()
    ).active
    (tmp_path / "contracts" / "orders.yaml").write_text(CONTRACT)
    assert _odc(Repo(tmp_path)) == []


def test_a_contract_in_a_folder_ctx_does_not_read_is_reported(tmp_path):
    """A team folder inside a domain ctx.yaml does not declare: the contract is neither checked nor published, so
    ctx says so instead of skipping it."""
    repo = _repo(
        tmp_path, "  odcs: 3.1.0\ndomains:\n  ads: {name: Ads, path: domains/ads}\n"
    )
    (tmp_path / "contracts" / "orders.yaml").write_text(CONTRACT)
    for path in (
        "domains/ads/teamx/contracts/clicks.yaml",
        "guides/contracts/notes.yml",
        "domains/ads/contracts/hourly/views.yaml",  # read: a subfolder of a domain's contracts/
        "domains/ads/teamx/contracts/README.md",  # not YAML
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(
            CONTRACT.replace("id: orders", f"id: {Path(path).stem}")
        )
    found = {
        f.path: f.message
        for f in standard.findings(Repo(tmp_path))
        if f.rule == "ODC005"
    }
    assert set(found) == {
        "domains/ads/teamx/contracts/clicks.yaml",
        "guides/contracts/notes.yml",
    }
    assert found["domains/ads/teamx/contracts/clicks.yaml"].endswith(
        "domains/ads/teamx is not a domain in ctx.yaml. Move the file to domains/ads/contracts/, "
        "or declare domains/ads/teamx as a domain"
    )
    assert found["guides/contracts/notes.yml"].endswith(
        "Move the file to contracts/ or a domain's contracts/ folder"
    )
    assert "ODC005" in ruleset.resolve(repo.config()).active


def test_a_domain_folder_named_contracts_has_its_contracts_read(tmp_path):
    """A domain at `domains/contracts`: its own `contracts/` folder is read, and a stray file names the folder under
    the domain, not the `contracts` segment of the domain's path."""
    _repo(
        tmp_path,
        "  odcs: 3.1.0\ndomains:\n  contracts: {name: Contracts, path: domains/contracts}\n"
        "  ads: {name: Ads, path: teams/ads}\n",
    )
    (tmp_path / "contracts" / "orders.yaml").write_text(CONTRACT)
    for path in (
        "domains/contracts/contracts/legal.yaml",
        "domains/contracts/teamx/contracts/nda.yaml",
        "teams/ads/sub/contracts/clicks.yaml",
    ):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(
            CONTRACT.replace("id: orders", f"id: {Path(path).stem}")
        )
    repo = Repo(tmp_path)
    assert "domains/contracts/contracts/legal.yaml" in standard.implementation(
        "odcs"
    ).files(repo)
    found = {f.path: f.message for f in standard.findings(repo) if f.rule == "ODC005"}
    assert set(found) == {
        "domains/contracts/teamx/contracts/nda.yaml",
        "teams/ads/sub/contracts/clicks.yaml",
    }
    assert found["domains/contracts/teamx/contracts/nda.yaml"].endswith(
        "domains/contracts/teamx is not a domain in ctx.yaml. Move the file to domains/contracts/contracts/, "
        "or declare domains/contracts/teamx as a domain"
    )
    assert found["teams/ads/sub/contracts/clicks.yaml"].endswith(
        "teams/ads/sub is not a domain in ctx.yaml. Move the file to teams/ads/contracts/, "
        "or declare teams/ads/sub as a domain"
    )


def test_a_stray_contract_with_no_domain_folder_to_name_gets_the_general_fix(
    tmp_path,
):
    """`domains/contracts/x.yaml` with no domain declared there: Layout reads `contracts` as the domain, but there
    is no folder under it to name, so the message does not tell the author to move the file where it is."""
    _repo(tmp_path, "  odcs: 3.1.0\n")
    (tmp_path / "contracts" / "orders.yaml").write_text(CONTRACT)
    (tmp_path / "domains" / "contracts").mkdir(parents=True)
    (tmp_path / "domains" / "contracts" / "x.yaml").write_text(
        CONTRACT.replace("id: orders", "id: x")
    )
    (found,) = [f for f in standard.findings(Repo(tmp_path)) if f.rule == "ODC005"]
    assert found.path == "domains/contracts/x.yaml"
    assert found.message.endswith(
        "Move the file to contracts/ or a domain's contracts/ folder"
    )


def test_an_eval_in_a_contracts_folder_ctx_does_not_read_is_not_a_stray_contract(
    tmp_path,
):
    _repo(tmp_path, "  odcs: 3.1.0\n")
    (tmp_path / "contracts" / "orders.yaml").write_text(CONTRACT)
    (tmp_path / "guides" / "contracts").mkdir(parents=True)
    (tmp_path / "guides" / "contracts" / "q.yaml").write_text(
        "id: eval:orders-count\nquestion: How many orders?\n"
    )
    assert not [f for f in standard.findings(Repo(tmp_path)) if f.rule == "ODC005"]


def test_a_repo_that_does_not_name_odcs_reports_no_stray_contract(tmp_path):
    repo = _repo(tmp_path, "")
    (tmp_path / "guides" / "contracts").mkdir(parents=True)
    (tmp_path / "guides" / "contracts" / "notes.yaml").write_text(CONTRACT)
    assert _odc(repo) == []


@pytest.mark.parametrize(
    ("pin", "warned"), [("3.0.2", False), ("3.2.0", False), ("4.0.0", True)]
)
def test_a_profile_pin_names_a_version_datahub_reads(tmp_path, pin, warned):
    repo = _repo(tmp_path, f"  odcs: {pin}\n")
    got = [f for f in standards.profile_findings(repo) if "odcs" in f.message]
    assert bool(got) == warned
    if warned:
        assert got[0].rule == "PRF002"
        assert "3.0.0, 3.0.1, 3.0.2, 3.1.0, 3.2.0" in got[0].message


def test_dates_and_leading_zeros_stay_as_written():
    doc = model.load("id: 0777\nversion: 2026-01-01\ncount: 12\n")
    assert doc == {"id": "0777", "version": "2026-01-01", "count": 12}


def _contracts() -> list[Path]:
    return sorted(FIXTURE.rglob("contracts/*.yaml"))


@pytest.mark.parametrize("path", _contracts(), ids=lambda p: p.name)
def test_ctx_reads_a_contract_as_datahubs_odcs_source_does(path):
    """What ctx reports against a contract's version and schema is what DataHub's source refuses."""
    source = pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    config = pytest.importorskip("datahub.ingestion.source.odcs.odcs_config")
    from datahub.ingestion.api.common import PipelineContext

    text = path.read_text()
    assert model.load(text) == source._load_contract_yaml(text)
    doc = model.load(text)
    if not isinstance(doc, dict):
        return  # ODC001: DataHub's source skips it too
    dh = source.ODCSSource(
        config.ODCSSourceConfig(path=str(path), strict_validation=True),
        PipelineContext(run_id="odcs-equivalence"),
    )
    repo = Repo(FIXTURE)
    ours = [
        f
        for f in standard.implementation("odcs").check(repo)
        if f.path == path.relative_to(FIXTURE).as_posix()
        and f.rule in ("ODC002", "ODC003")
    ]
    assert dh._validate(doc, str(path)) == (not ours)


def test_odcs_rules_are_in_no_preset_and_run_where_it_applies_unless_ignored():
    from datahub_context.ruleset import PRESETS

    assert not any(r.startswith("ODC") for p in PRESETS.values() for r in p)
    cfg = {
        "profile": {"odcs": "3.2.0"},
        "rules": {"extends": "recommended-2026.11", "ignore": ["ODC003"]},
    }
    active = ruleset.resolve(cfg).active
    assert {"ODC001", "ODC002", "ODC004"} <= active and "ODC003" not in active


@pytest.mark.parametrize(
    "rules",
    [{}, {"extends": []}, {"select": ["WRD001"]}],
    ids=["empty", "no-preset", "select-only"],
)
def test_a_rules_block_that_starts_from_no_preset_runs_no_odcs_rule(rules):
    active = ruleset.resolve({"profile": {"odcs": "3.2.0"}, "rules": rules}).active
    assert not {r for r in active if r.startswith("ODC")}
    picked = ruleset.resolve(
        {"profile": {"odcs": "3.2.0"}, "rules": {"select": ["ODC001"]}}
    )
    assert {r for r in picked.active if r.startswith("ODC")} == {"ODC001"}


@pytest.mark.parametrize(("pin", "said"), [("", "empty"), ("false", "false")])
def test_an_empty_or_false_pin_is_off_and_said(tmp_path, pin, said):
    repo = _repo(tmp_path, f"  odcs: {pin}\n")
    assert _odc(repo) == []
    assert not standard.applies(standard.ODCS, repo)
    assert not {r for r in ruleset.resolve(repo.config()).active if r.startswith("ODC")}
    (got,) = [f for f in standards.profile_findings(repo) if "odcs" in f.message]
    assert (
        got.rule == "PRF002"
        and f"profile.odcs: {said}, so odcs does not apply" in got.message
    )


def test_each_supported_version_has_its_schema():
    assert set(model.SCHEMA_OF) == set(standard.ODCS.supported)
    with pytest.raises(KeyError):
        model.validator("3.3.0")


def test_a_contract_is_context_where_odcs_applies(tmp_path):
    assert (
        _repo(tmp_path, "  odcs: 3.2.0\n").change_kind()("contracts/orders.yaml")
        == "context"
    )
    assert "contracts" in standard.folders(Repo(tmp_path))
    assert "contracts" not in standard.folders()


def test_contracts_is_never_a_nested_domain_slug():
    from datahub_context.lint import RESERVED_SLUGS

    assert "contracts" in RESERVED_SLUGS


def test_upgrade_keeps_an_opt_in_pin_where_it_is_written():
    from datahub_context.migrate import _profile

    text = "profile:\n  odcs: 3.2.0\n  version: '0.1'\n  okf: '0.1'\nrules: {}\n"
    lines = _profile(text).split("\n")
    assert lines[1] == "  odcs: 3.2.0"
    assert lines.index("  odcs: 3.2.0") < next(
        i for i, ln in enumerate(lines) if ln.startswith("  okf:")
    )


def test_each_schema_entry_of_a_contract_is_a_logical_dataset_node():
    unresolved: list[str] = []
    at = ir.Resolve(
        platform="datahub",
        owner_repo="example-org/analytics",
        domains={},
        link=lambda p: [],
        domain=lambda d: None,
        table=lambda fqn: None,
        owners=lambda v: [],
        terms=lambda v: [],
        page_tables=lambda fm: [],
        pages=lambda: [],
        document=lambda page: "",
        owners_written=lambda path, v: None,
        unresolved=unresolved.append,
    )
    repo = Repo(FIXTURE)
    got = standard.implementation("odcs").nodes(repo, at)
    assert [(n.kind, n.urn, n.id, n.origin) for n in got] == [
        (
            "dataset",
            "urn:li:dataset:(urn:li:dataPlatform:odcs,product-events.events,PROD)",
            "contract:product-events",
            ir.Origin("odcs", "contracts/events.yaml", None),
        ),
        (
            "dataset",
            "urn:li:dataset:(urn:li:dataPlatform:odcs,sales-accounts.accounts,PROD)",
            "contract:sales-accounts",
            ir.Origin("odcs", "domains/sales/contracts/accounts.yaml", "sales"),
        ),
    ]
    assert got[1].fields == {
        "path": "domains/sales/contracts/accounts.yaml",
        "schema": "accounts",
    }
    # A contract ctx check reports an error on is not published, and says why.
    assert sorted(unresolved) == [
        "contract in domains/engagement/contracts/notes.yaml (ctx check: ODC001)",
        "contract in domains/sales/contracts/broken.yaml (ctx check: ODC003)",
        "contract in domains/sales/contracts/copy-of-accounts.yaml (ctx check: ODC004)",
        "contract in domains/sales/contracts/future.yaml (ctx check: ODC002)",
    ]


ORDERS = (
    CONTRACT
    + "authoritativeDefinitions:\n  - type: businessDefinition\n    url: not a url\n"
    + "schema:\n  - name: orders\n    properties:\n      - name: id\n        logicalType: string\n"
)


def _deploy(tmp_path: Path, contracts: dict[str, str], target: dict | None = None):
    """ctx deploy's pipeline on a repo of these contracts, into a file: (the source, the MCPs written)."""
    # acryl-datahub is the optional deploy extra.
    from datahub.ingestion.run.pipeline import Pipeline

    src = tmp_path / "src"
    src.mkdir()
    (src / "ctx.yaml").write_text("profile:\n  okf: '0.2'\n  odcs: 3.1.0\n")
    for path, text in contracts.items():
        (src / path).parent.mkdir(parents=True, exist_ok=True)
        (src / path).write_text(text)
    root = collect.git_repo(src, tmp_path / "repo")
    repo = Repo(root, ref="HEAD")
    graph = dp.plan(repo, "example-org/analytics", repo.config(), {})
    rec = dp.recipe(
        repo_path=root,
        prefix="",
        owner_repo="example-org/analytics",
        branch="main",
        ref="HEAD",
        target=target or {},
        sink={"type": "file", "config": {"filename": str(tmp_path / "mcps.json")}},
        graph=graph,
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    pipeline = Pipeline.create(rec)
    pipeline.run()
    return pipeline.source, (tmp_path / "mcps.json").read_text()


def _failures(source) -> dict[str, list[str]]:
    return {f.title: list(f.context) for f in source.report.failures}


def test_what_datahubs_odcs_source_leaves_out_is_listed_with_the_contract(tmp_path):
    """The deploy runs DataHub's own source on each contract; what it cannot store is listed for the file."""
    pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    source, mcps = _deploy(tmp_path, {"contracts/orders.yaml": ORDERS})
    assert "urn:li:dataset:(urn:li:dataPlatform:odcs,orders.orders,PROD)" in mcps
    left_out = source.links_not_written["contracts/orders.yaml"]
    assert any("not a url" in why for why in left_out), left_out
    assert not _failures(source)


def test_a_contract_datahub_fails_on_is_a_failure_and_the_others_publish(
    tmp_path, monkeypatch
):
    """A failure, so stale removal keeps what an earlier deploy published for it; one contract never stops the rest."""
    odcs_source = pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    real = odcs_source.ODCSSource._process_document

    def process(self, doc, *, source_uri, source_file):
        if source_uri == "domains/sales/contracts/orders.yaml":
            raise RuntimeError("boom")
        yield from real(self, doc, source_uri=source_uri, source_file=source_file)

    monkeypatch.setattr(odcs_source.ODCSSource, "_process_document", process)
    other = ORDERS.replace("id: orders", "id: sales-orders")
    source, mcps = _deploy(
        tmp_path,
        {"contracts/orders.yaml": ORDERS, "domains/sales/contracts/orders.yaml": other},
    )
    assert "urn:li:dataset:(urn:li:dataPlatform:odcs,orders.orders,PROD)" in mcps
    assert "sales-orders.orders" not in mcps
    assert _failures(source)["Data contract not published"] == [
        "domains/sales/contracts/orders.yaml"
    ]
    # Its warnings are not listed as links left out of a contract that was not published.
    assert "domains/sales/contracts/orders.yaml" not in source.links_not_written


def test_without_datahubs_odcs_source_the_deploy_fails_rather_than_remove_contracts(
    tmp_path, monkeypatch
):
    pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    monkeypatch.setitem(sys.modules, "datahub.ingestion.source.odcs.odcs_source", None)
    source, _ = _deploy(tmp_path, {"contracts/orders.yaml": ORDERS})
    assert "Data contracts not published" in _failures(source)


@pytest.mark.parametrize(
    ("where", "about"),
    [
        ("contracts/orders.yaml: not a url", ("contracts/orders.yaml", "not a url")),
        (
            "domains/sales/contracts/orders.yaml: not a url",
            ("domains/sales/contracts/orders.yaml", "not a url"),
        ),
        (
            "file=contracts/orders.yaml urn=urn:li:corpuser:x",
            ("contracts/orders.yaml", "urn=urn:li:corpuser:x"),
        ),
        ("somewhere/else.yaml: nope", None),
    ],
)
def test_a_report_entry_is_listed_with_the_whole_path_it_names(where, about):
    paths = ["domains/sales/contracts/orders.yaml", "contracts/orders.yaml"]
    assert dp._contract_of(where, paths) == about


def _on_glue(contract: str, *servers: tuple[str, str, str]) -> str:
    """The contract with these (server, environment, database) Glue servers."""
    lines = ["servers:"]
    for server, environment, database in servers:
        lines += [
            f"  - server: {server}",
            "    type: glue",
            f"    environment: {environment}",
            '    account: "123456789012"',
            f"    database: {database}",
        ]
    return contract + "\n".join(lines) + "\n"


def _linked(mcps: str) -> list[str]:
    return sorted(
        m["entityUrn"]
        for m in json.loads(mcps)
        if m.get("aspectName") == "logicalParent"
    )


@pytest.mark.parametrize(
    ("target", "env"),
    [({}, "PROD"), ({"contract_envs": {"dev": "DEV", "prod": "PROD"}}, "DEV")],
    ids=["unset", "mapped"],
)
def test_contract_envs_links_a_server_under_the_env_its_environment_maps_to(
    tmp_path, target, env
):
    """DataHub's source names the table under PROD; contract_envs says the env each environment is ingested under."""
    pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    dev = _on_glue(ORDERS, ("glue", "dev", "sales_dev"))
    prod = _on_glue(
        ORDERS.replace("id: orders", "id: orders-prod"), ("glue", "prod", "sales")
    )
    source, mcps = _deploy(
        tmp_path,
        {"contracts/orders.yaml": dev, "contracts/orders-prod.yaml": prod},
        target,
    )
    assert not _failures(source)
    # One server name, dev in one contract and prod in the other: each is linked under its own env.
    assert _linked(mcps) == sorted(
        [
            f"urn:li:dataset:(urn:li:dataPlatform:glue,sales_dev.orders,{env})",
            "urn:li:dataset:(urn:li:dataPlatform:glue,sales.orders,PROD)",
        ]
    )


def test_a_server_whose_environment_contract_envs_leaves_out_is_reported(tmp_path):
    repo = _repo(
        tmp_path,
        "  odcs: 3.1.0\npublish:\n  targets:\n    - datahub:\n        contract_envs: {Dev: DEV}\n",
    )
    (tmp_path / "contracts" / "orders.yaml").write_text(
        _on_glue(CONTRACT, ("glue-dev", "dev", "a"), ("glue-uat", "uat", "b"))
    )
    (found,) = [f for f in standard.findings(Repo(tmp_path)) if f.rule == "ODC006"]
    assert found.path == "contracts/orders.yaml" and found.message.startswith(
        "server glue-uat: environment uat is not in contract_envs"
    )
    # Without the setting, ctx reads no env from servers[].environment and reports none.
    (tmp_path / "plain").mkdir()
    _repo(tmp_path / "plain", "  odcs: 3.1.0\n")
    (tmp_path / "plain" / "contracts" / "orders.yaml").write_text(
        _on_glue(CONTRACT, ("glue-uat", "uat", "b"))
    )
    assert not [
        f for f in standard.findings(Repo(tmp_path / "plain")) if f.rule == "ODC006"
    ]
    assert "ODC006" in ruleset.resolve(repo.config()).active


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ({"dev": "DEV", "prod": "prod"}, None),
        (["dev"], "must map each servers[].environment"),
        ({}, "must map each servers[].environment"),
        ({"dev": 1}, "contract_envs.dev: must be a DataHub env"),
        (
            {"dev": "DEVELOPMENT"},
            "contract_envs.dev: 'DEVELOPMENT' is not an env DataHub has",
        ),
    ],
)
def test_contract_envs_is_checked(value, problem):
    if problem and "DataHub has" in problem:
        pytest.importorskip("datahub.emitter.mce_builder")
    got = contract_envs.problems({"contract_envs": value})
    if problem is None:
        assert got == []
    else:
        assert len(got) == 1 and problem in got[0]


def test_contract_envs_keys_that_differ_only_in_case_are_reported():
    """Environments match without regard to case, so `Dev: DEV` and `dev: PROD` would map one environment two ways."""
    got = contract_envs.problems({"contract_envs": {"Dev": "DEV", "dev": "PROD"}})
    assert got == [
        "publish.targets.datahub.contract_envs.dev: the same environment as Dev (case is ignored); keep one"
    ]


@pytest.mark.parametrize("servers", ["5", "true", "{glue: {environment: dev}}"])
def test_servers_that_are_not_a_list_are_odc003_not_a_crash(tmp_path, servers):
    """With contract_envs set, ODC006 reads each contract's servers; a contract whose servers are not a list is
    reported by its schema (ODC003), not a crash of ctx check."""
    _repo(
        tmp_path,
        "  odcs: 3.1.0\npublish:\n  targets:\n    - datahub:\n        contract_envs: {dev: DEV}\n",
    )
    (tmp_path / "contracts" / "orders.yaml").write_text(
        CONTRACT + f"servers: {servers}\n"
    )
    rules = {r for _, r in _odc(Repo(tmp_path))}
    assert "ODC003" in rules and "ODC006" not in rules


def test_an_env_datahub_does_not_have_fails_the_contract_at_deploy(tmp_path):
    """ctx check names it (DPL002) only where acryl-datahub is installed; the deploy, which needs it, refuses the
    contract rather than linking its table under PROD."""
    pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    source, _ = _deploy(
        tmp_path,
        {"contracts/orders.yaml": _on_glue(ORDERS, ("glue", "dev", "sales_dev"))},
        {"contract_envs": {"dev": "DEVELOPMENT"}},
    )
    assert _failures(source)["Data contract not published"] == ["contracts/orders.yaml"]


def test_the_contracts_source_runs_beside_the_pipelines_checkpoint():
    """A deploy to a DataHub (not a file) has a graph and a pipeline name, so DataHub's odcs source would turn on
    its own stateful ingestion and register a second checkpointer, which fails the whole deploy."""
    pytest.importorskip("datahub.ingestion.source.odcs.odcs_source")
    from unittest.mock import MagicMock

    from datahub.ingestion.api.common import PipelineContext
    from datahub.ingestion.graph.client import DataHubGraph
    from datahub.ingestion.source.odcs.odcs_config import ODCSSourceConfig
    from datahub.ingestion.source.odcs.odcs_source import ODCSSource
    from datahub.ingestion.source.state_provider.datahub_ingestion_checkpointing_provider import (
        DatahubIngestionCheckpointingProvider,
    )

    ctx = PipelineContext(
        run_id="deploy",
        pipeline_name="ctx-example-org-analytics",
        graph=MagicMock(spec=DataHubGraph),
    )
    ctx.register_checkpointer(DatahubIngestionCheckpointingProvider.create({}, ctx))
    source = dp.odcs_source(ODCSSource, ODCSSourceConfig, ".", ctx)
    assert getattr(source, "ingestion_checkpointing_state_provider", None) is None


def test_ctx_checks_summary_counts_the_contracts_it_read(tmp_path):
    """A repo of contracts alone does not read as empty: the summary counts them as it counts metrics and skills."""
    from click.testing import CliRunner

    from datahub_context.cli import main

    _repo(tmp_path, "  odcs: 3.1.0\n")
    (tmp_path / "contracts" / "orders.yaml").write_text(CONTRACT)
    text = CliRunner().invoke(main, ["check", "-C", str(tmp_path)]).output
    assert "1 data contract," in text
    data = json.loads(
        CliRunner().invoke(main, ["check", "-C", str(tmp_path), "--json"]).output
    )
    assert data["summary"]["contracts"] == 1
    # A run scoped to other files counts none: it checked none.
    (tmp_path / "guide.md").write_text("# Guide\n")
    scoped = (
        CliRunner()
        .invoke(main, ["check", "-C", str(tmp_path), "guide.md", "--json"])
        .output
    )
    assert json.loads(scoped)["summary"]["contracts"] == 0
    scoped = (
        CliRunner()
        .invoke(main, ["check", "-C", str(tmp_path), "contracts/orders.yaml", "--json"])
        .output
    )
    assert json.loads(scoped)["summary"]["contracts"] == 1
    (tmp_path / "ctx.yaml").write_text("profile:\n  okf: '0.2'\n")
    assert (
        "data contract"
        not in CliRunner().invoke(main, ["check", "-C", str(tmp_path)]).output
    )
