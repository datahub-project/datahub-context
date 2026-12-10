# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The standards contract (`datahub_context.standard`): what every built-in standard must satisfy, and that a
manifest plus a class is all a new one needs."""

import sys
import types

import pytest

from datahub_context import lint, rules, standard, standards
from datahub_context.lint import Finding
from datahub_context.pages import Repo


@pytest.mark.parametrize("m", standard.manifests(), ids=lambda m: m.name)
def test_a_builtin_standard_loads_and_names_its_manifest(m):
    impl = standard.implementation(m.name)
    assert isinstance(impl, standard.Standard)
    assert type(impl).manifest is m


@pytest.mark.parametrize("m", standard.manifests(), ids=lambda m: m.name)
def test_its_catalog_is_well_formed_and_reaches_the_rules(m):
    entries = standard.catalog(m)
    assert entries, f"{m.name} has no rules"
    for e in entries:
        assert e["id"].startswith(m.rule_prefix)
        assert e["title"] and e["why"]
        assert set(e) <= {"id", "title", "why", "fix", "safe", "bad", "good"}
        assert rules.RULES[e["id"]].title == e["title"]


def test_names_prefixes_and_rule_ids_are_unique():
    ms = standard.manifests()
    assert len({m.name for m in ms}) == len(ms)
    assert len({m.rule_prefix for m in ms}) == len(ms)
    ids = [r.id for r in rules._RULES]
    assert len(ids) == len(set(ids)), "a catalog reuses a rule id"


def test_the_profile_folders_and_listings_come_from_the_manifests():
    names = [m.name for m in standard.manifests()]
    assert list(standard.pins(names)) == names  # the profile lists them in run order
    assert list(standard.pins()) == ["okf"]  # ctx init alone: OKF
    for f in standard.folders():
        assert f in standards.TOP_INDEXED
        assert f in lint.RESERVED_SLUGS


class _Csv(standard.Standard):
    """A made-up standard: every .csv under tables-data/ must have a header line."""

    manifest = standard.Manifest(
        name="csv",
        version="1",
        rule_prefix="CSV",
        folders=("tables-data",),
        suffixes=(".csv",),
        implementation="ctx_test_csv:_Csv",
    )

    def check(self, repo, files=None):
        return [
            Finding(p, "error", "no header line", rule="CSV001")
            for p in self.files(repo)
            if not (repo.read(p) or "").strip()
        ]


def test_a_new_standard_is_a_manifest_and_a_class(tmp_path, monkeypatch):
    module = types.ModuleType("ctx_test_csv")
    module._Csv = _Csv  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ctx_test_csv", module)
    monkeypatch.setattr(standard, "BUILTIN", (*standard.BUILTIN, _Csv.manifest))
    standard.implementation.cache_clear()
    try:
        (tmp_path / "tables-data").mkdir()
        (tmp_path / "tables-data" / "empty.csv").write_text("")
        (tmp_path / "domains/sales/tables-data").mkdir(parents=True)
        (tmp_path / "domains/sales/tables-data" / "ok.csv").write_text("a,b\n1,2\n")
        (tmp_path / "notes.csv").write_text("")  # not under its folder: not its file
        (tmp_path / "ctx.yaml").write_text(
            "domains:\n  sales: {name: Sales, path: domains/sales}\n"
        )
        repo = Repo(tmp_path)
        # Only its own findings: OKF, also a standard, reports the repo's missing listings.
        assert [
            (f.path, f.rule)
            for f in standard.findings(repo)
            if f.rule.startswith("CSV")
        ] == [("tables-data/empty.csv", "CSV001")]
        assert "tables-data" in standard.folders()
        assert standard.pins(["csv"])["csv"] == "1"
    finally:
        standard.implementation.cache_clear()


def test_the_old_ossie_import_path_is_the_ossie_standards_model():
    from datahub_context import ossie
    from datahub_context.builtin.standards.ossie import model

    public = [n for n in vars(model) if not n.startswith("_") and n.isidentifier()]
    for name in public:
        if name in vars(ossie):
            assert getattr(ossie, name) is getattr(model, name), name
    for name in ("models", "metric_id", "extension", "OSSIE_VERSION", "schema"):
        assert getattr(ossie, name) is getattr(model, name)
