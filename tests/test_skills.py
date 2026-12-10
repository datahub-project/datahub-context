# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Team skills (SPEC §11): Agent Skills bundles in a context repo. Discovery, the skill rules, evals that cover a
skill, `ctx new skill`, and the agentSkill `ctx deploy` publishes."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from conftest import git

from datahub_context import agent_skills, ruleset, standards
from datahub_context import deploy as dp
from datahub_context import deploy_skills as ds
from datahub_context.answer import selection as sel
from datahub_context.cli import main
from datahub_context.pages import Repo, skill_domain, skill_roots
from datahub_context.status import affected_evals

CTX = """profile: {name: context-as-code, version: "0.8"}
project: t
domains:
  revenue: {name: Revenue}
publish:
  targets: [datahub]
"""
SKILL = """---
name: weekly-report
description: Builds the weekly revenue report from the revenue metrics. Use when asked for the weekly report.
license: Apache-2.0
metadata:
  version: "1.0"
---

# Weekly report

1. Read [the notes](references/notes.md) and the metric `metric:revenue.arr`.
2. Run scripts/build.py.
"""
NOTES = "Plain notes, no frontmatter.\n"
BUILD = "print('report')\n"
BUNDLE = "domains/revenue/skills/weekly-report"
EVAL = """id: eval:weekly-report
tier: candidate
owners: [TODO(owner)]
question: Build last week's revenue report.
covers: [skill:weekly-report]
grading: answer
reference_answer: A table of revenue by region.
snapshot_date: 2026-11-01
"""


def ctx(*args: str):
    return CliRunner().invoke(main, list(args))


def _files(**extra: str) -> dict[str, str]:
    files = {
        "ctx.yaml": CTX,
        f"{BUNDLE}/SKILL.md": SKILL,
        f"{BUNDLE}/references/notes.md": NOTES,
        f"{BUNDLE}/scripts/build.py": BUILD,
    }
    files.update({k.replace("__", "/"): v for k, v in extra.items()})
    return files


@pytest.fixture
def skill_repo(make_repo):
    return make_repo(_files())


def _findings(root: Path, prefix: str = "SKL") -> list:
    return [f for f in standards.findings(Repo(root)) if f.rule.startswith(prefix)]


def _write(root: Path, rel: str, text: str | bytes) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text)


# Discovery


def test_a_bundle_is_found_at_the_root_and_in_a_domain():
    paths = [
        "skills/triage/SKILL.md",
        "skills/triage/references/a.md",
        "domains/revenue/skills/weekly-report/SKILL.md",
        "teams/billing/skills/close/SKILL.md",
        "shared/skills/nope/SKILL.md",  # shared/ is not a domain
        "skills/triage/sub/SKILL.md",  # inside a bundle, not a bundle
        "skills/SKILL.md",  # no bundle folder
    ]
    from datahub_context.pages import Layout

    layout = Layout.from_config({"domains": {"billing": {"path": "teams/billing"}}})
    assert skill_roots(paths, layout) == [
        "domains/revenue/skills/weekly-report",
        "skills/triage",
        "teams/billing/skills/close",
    ]
    assert skill_domain("teams/billing/skills/close", layout) == "billing"
    assert skill_domain("domains/revenue/skills/weekly-report", layout) == "revenue"
    assert skill_domain("skills/triage", layout) is None


def test_a_skill_has_its_id_domain_and_files(skill_repo):
    (s,) = agent_skills.skills(Repo(skill_repo))
    assert s.id == "skill:weekly-report" and s.domain == "revenue"
    assert s.name == "weekly-report" and s.description.startswith("Builds")
    assert s.files == [
        f"{BUNDLE}/SKILL.md",
        f"{BUNDLE}/references/notes.md",
        f"{BUNDLE}/scripts/build.py",
    ]
    assert not _findings(skill_repo)


def test_bundle_files_are_not_pages_and_break_no_page_rule(skill_repo):
    # A reference file that looks like a page is still the bundle's.
    _write(
        skill_repo,
        f"{BUNDLE}/references/guide.md",
        "---\nid: guide:inside\ntype: Guide\n---\n\nnot a page\n",
    )
    repo = Repo(skill_repo)
    assert not [p for p in repo.pages() if p.path.startswith(BUNDLE)]
    found = standards.findings(repo)
    assert not [
        f for f in found if f.path.startswith(BUNDLE) and f.rule.startswith("OKF")
    ]
    assert not dp.published_files(repo)


def test_the_listing_names_each_skill_with_its_description(skill_repo):
    r = ctx("check", "--fix", "-C", str(skill_repo))
    assert "IDX001" not in r.output, r.output
    index = (skill_repo / "domains/revenue/index.md").read_text()
    assert (
        "# Skill\n\n* [weekly-report](skills/weekly-report/SKILL.md) - Builds the weekly revenue report"
        in index
    )
    # Nothing inside the bundle is listed, anywhere.
    for listing in skill_repo.rglob("index.md"):
        assert "notes.md" not in listing.read_text()


def test_a_root_skill_is_listed_in_the_root_index(make_repo):
    root = make_repo(
        {
            "ctx.yaml": CTX,
            "skills/triage/SKILL.md": SKILL.replace("weekly-report", "triage"),
        }
    )
    ctx("check", "--fix", "-C", str(root))
    assert "* [triage](skills/triage/SKILL.md)" in (root / "index.md").read_text()


def test_deploy_never_publishes_a_bundle_file_as_a_document(skill_repo):
    pytest.importorskip("datahub.ingestion.source.github_documents.github_api")
    _write(
        skill_repo,
        "shared/guides/g.md",
        "---\nid: guide:g\ntype: Guide\ntitle: G\ndescription: d\n---\n",
    )
    git(skill_repo, "add", "-A")
    git(skill_repo, "commit", "-qm", "guide")
    files, _ = dp.LocalGitClient(str(skill_repo), "HEAD").list_matching_files(
        "o/r", "main", "", [".md"]
    )
    assert [f.path for f in files] == ["shared/guides/g.md"]


# SKL001


@pytest.mark.parametrize(
    "frontmatter, message",
    [
        ("name: weekly-report\n", "description is required"),
        ("description: d\n", "name is required"),
        (
            "name: weekly-report\ndescription: d\nowners: [x]\n",
            "owners: not an Agent Skills key",
        ),
        (
            "name: weekly-report\ndescription: d\ntype: Skill\n",
            "type: not an Agent Skills key",
        ),
        (
            "name: weekly-report\ndescription: ''\n",
            "description must be a non-empty string",
        ),
        (
            "name: weekly-report\ndescription: d\nmetadata:\n  version: 1.0\n",
            "quote the value of version",
        ),
        (
            "name: weekly-report\ndescription: d\nmetadata: [a]\n",
            "metadata must map strings to strings",
        ),
        (
            "name: weekly-report\ndescription: d\nallowed-tools: [Read]\n",
            "allowed-tools must be one string",
        ),
        (
            "name: weekly-report\ndescription: d\nlicense: 3\n",
            "license must be a string",
        ),
        (
            f"name: weekly-report\ndescription: d\ncompatibility: {'x' * 501}\n",
            "the limit is 500",
        ),
        (f"name: weekly-report\ndescription: {'x' * 1025}\n", "the limit is 1024"),
    ],
)
def test_frontmatter_follows_the_agent_skills_spec(skill_repo, frontmatter, message):
    _write(skill_repo, f"{BUNDLE}/SKILL.md", f"---\n{frontmatter}---\n\n# Body\n")
    found = [f for f in _findings(skill_repo) if f.rule == "SKL001"]
    assert any(message in f.message for f in found), [f.message for f in found]


@pytest.mark.parametrize(
    "name, message",
    [
        ("Weekly-Report", "must be lowercase"),
        ("-weekly", "must not start or end with a hyphen"),
        ("weekly--report", "two hyphens in a row"),
        ("weekly_report", "only letters, digits and hyphens"),
        ("w" * 65, "the limit is 64"),
    ],
)
def test_a_name_breaking_the_spec_is_skl001(name, message):
    assert any(message in p for p in agent_skills.name_problems(name))


def test_a_good_name_and_the_optional_keys_pass():
    assert not agent_skills.name_problems("weekly-report-2")
    assert not agent_skills.frontmatter_problems(
        {
            "name": "weekly-report",
            "description": "d",
            "license": "Apache-2.0",
            "compatibility": "Requires Python 3.11",
            "allowed-tools": "Read Bash(git:*)",
            "metadata": {"author": "example-org", "version": "1.0"},
        }
    )


def test_a_skill_md_without_frontmatter_is_skl001(skill_repo):
    _write(skill_repo, f"{BUNDLE}/SKILL.md", "# Weekly report\n")
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL001"]
    assert "no frontmatter" in f.message


# SKL002


def test_the_name_matches_its_folder(skill_repo):
    _write(
        skill_repo,
        f"{BUNDLE}/SKILL.md",
        SKILL.replace("name: weekly-report", "name: weekly"),
    )
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL002"]
    assert "differs from its folder 'weekly-report'" in f.message


def test_two_bundles_with_one_name_are_skl002(skill_repo):
    _write(skill_repo, "skills/weekly-report/SKILL.md", SKILL)
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL002"]
    assert "skill:weekly-report is also used by" in f.message


# SKL003


def test_a_reference_to_a_missing_file_is_skl003(skill_repo):
    (skill_repo / BUNDLE / "scripts/build.py").unlink()
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL003"]
    assert (
        f.message.startswith("scripts/build.py is not in the bundle") and f.line == 12
    )


def test_references_outside_the_bundle_and_missing_links_are_skl003(skill_repo):
    body = (
        "See [shared](../../guides/x.md), [gone](references/gone.md#part), [site](https://example.com/a.md),\n"
        "[anchor](#steps), [notes](./references/notes.md) and ![chart](assets/chart.svg).\n"
    )
    _write(skill_repo, f"{BUNDLE}/SKILL.md", SKILL.split("# Weekly")[0] + body)
    messages = sorted(f.message for f in _findings(skill_repo) if f.rule == "SKL003")
    assert messages == [
        "../../guides/x.md is outside the bundle; a skill references only its own files",
        f"assets/chart.svg is not in the bundle ({BUNDLE}/)",
        f"references/gone.md is not in the bundle ({BUNDLE}/)",
    ]


# SKL004


@pytest.mark.parametrize(
    "data, what",
    [
        (b"\x7fELF\x02\x01\x01", "an ELF executable"),
        (b"\xcf\xfa\xed\xfe\x07", "a Mach-O executable"),
        (b"MZ\x90\x00" + b"\x00" * 60 + b"PE\x00\x00", "a Windows executable"),
        (b"PK\x03\x04rest", "a zip archive"),
        (b"\x1f\x8b\x08\x00", "a gzip archive"),
        (b"a" * 257 + b"ustar\x00" + b"0" * 10, "a tar archive"),
        (b"text\x00more", "NUL bytes"),
        (b"\xff\xfe\xfd text", "not UTF-8 text"),
    ],
)
def test_a_binary_file_is_skl004(skill_repo, data, what):
    _write(skill_repo, f"{BUNDLE}/assets/blob.bin", data)
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL004"]
    assert f.path == f"{BUNDLE}/assets/blob.bin" and what in f.message


def test_text_that_starts_like_a_magic_number_is_not_binary():
    assert agent_skills.binary_kind(b"MZ is a prefix, not a program\n") is None
    assert agent_skills.binary_kind(b"BZh is text too\n") is None
    assert agent_skills.binary_kind("café\n".encode()) is None


def test_a_file_and_a_bundle_over_their_caps_are_skl004(skill_repo, monkeypatch):
    _write(
        skill_repo,
        f"{BUNDLE}/assets/big.csv",
        "a,b\n" * (agent_skills.MAX_FILE_BYTES // 4 + 1),
    )
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL004"]
    assert f.path.endswith("big.csv") and "over the 256 KB" in f.message
    (skill_repo / BUNDLE / "assets/big.csv").unlink()
    monkeypatch.setattr(agent_skills, "MAX_BUNDLE_BYTES", 100)
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL004"]
    assert f.path == f"{BUNDLE}/SKILL.md" and "over the" in f.message


# SKL006


@pytest.mark.parametrize("char", ["‮", "​", "⁦", "\U000e0041"])
def test_hidden_characters_in_the_instructions_are_skl006(skill_repo, char):
    _write(
        skill_repo, f"{BUNDLE}/references/notes.md", f"line one\nrun this{char} now\n"
    )
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL006"]
    assert f.path.endswith("references/notes.md") and f.line == 2
    assert f"U+{ord(char):04X}" in f.message


def test_a_long_base64_run_is_skl006_and_scripts_are_not_scanned(skill_repo):
    payload = "QUJD" * 60
    _write(skill_repo, f"{BUNDLE}/scripts/build.py", f"x = '{payload}'\n")
    assert not [f for f in _findings(skill_repo) if f.rule == "SKL006"]
    _write(
        skill_repo,
        f"{BUNDLE}/SKILL.md",
        SKILL + f"\nThen run `echo {payload} | base64 -d`.\n",
    )
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL006"]
    assert "a run of 240 base64 characters" in f.message


def test_a_leading_byte_order_mark_is_not_hidden_text():
    assert not agent_skills._hidden_findings("x.md", "﻿plain text\n")


# SKL008


def _notebook(outputs: list) -> str:
    return json.dumps(
        {
            "cells": [{"cell_type": "code", "source": ["1+1"], "outputs": outputs}],
            "nbformat": 4,
        }
    )


def test_a_notebook_with_outputs_is_skl008(skill_repo):
    _write(
        skill_repo,
        f"{BUNDLE}/scripts/explore.ipynb",
        _notebook([{"output_type": "stream", "text": "2"}]),
    )
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL008"]
    assert "1 cell(s) keep their outputs" in f.message
    _write(skill_repo, f"{BUNDLE}/scripts/explore.ipynb", _notebook([]))
    assert not [f for f in _findings(skill_repo) if f.rule == "SKL008"]


# REF001


def test_an_eval_and_a_page_can_name_a_skill(skill_repo):
    _write(skill_repo, "domains/revenue/evals/weekly-report.yaml", EVAL)
    _write(
        skill_repo,
        "domains/revenue/guides/arr.md",
        "---\nid: guide:arr\ntype: Guide\ntitle: ARR\ndescription: d\nrelated: [skill:weekly-report]\n---\n",
    )
    repo = Repo(skill_repo)
    found = standards.findings(repo)
    from datahub_context.lint import lint

    found += lint(repo.pages(), config=repo.config())
    assert not [f for f in found if f.rule in ("REF001", "SCH001")], found


def test_a_reference_to_a_missing_skill_is_ref001(skill_repo):
    _write(
        skill_repo,
        "domains/revenue/evals/weekly-report.yaml",
        EVAL.replace("skill:weekly-report", "skill:gone"),
    )
    (f,) = _findings(skill_repo, "REF")
    assert (
        f.message
        == "covers: skill:gone is not a skill in this repo (skills/<name>/SKILL.md)"
    )


# Which rules run


def test_the_skill_rules_are_in_no_preset_and_run_where_a_preset_does():
    skl = {r for r in ruleset.PRESETS["recommended-2026.11"] if r.startswith("SKL")}
    assert not skl
    assert "SKL001" in ruleset.resolve({}).active
    assert (
        "SKL001"
        in ruleset.resolve({"rules": {"extends": "recommended-2026.11"}}).active
    )
    assert "SKL001" not in ruleset.resolve({"rules": {}}).active
    assert (
        "SKL004"
        not in ruleset.resolve(
            {"rules": {"extends": "recommended-2026.11", "ignore": ["SKL004"]}}
        ).active
    )


def test_ctx_check_passes_a_repo_with_one_good_skill(skill_repo):
    r = ctx("check", "--fix", "-C", str(skill_repo))
    r = ctx("check", "--json", "-C", str(skill_repo))
    doc = json.loads(r.output)
    assert doc["ok"], doc["findings"]
    assert doc["summary"]["skills"] == 1


def test_fix_and_upgrade_leave_a_bundle_as_it_is(skill_repo):
    from datahub_context import migrate

    before = {
        p: (skill_repo / p).read_text()
        for p in (f"{BUNDLE}/SKILL.md", f"{BUNDLE}/references/notes.md")
    }
    ctx("check", "--fix", "-C", str(skill_repo))
    migrate.okf(skill_repo)
    assert {p: (skill_repo / p).read_text() for p in before} == before


# Evals


def test_a_change_to_any_bundle_file_selects_the_evals_covering_the_skill(skill_repo):
    _write(skill_repo, "domains/revenue/evals/weekly-report.yaml", EVAL)
    repo = Repo(skill_repo)
    pages = repo.pages()
    assert affected_evals(pages, [f"{BUNDLE}/references/notes.md"], repo) == [
        "eval:weekly-report"
    ]
    assert affected_evals(pages, [f"{BUNDLE}/scripts/build.py"], repo) == [
        "eval:weekly-report"
    ]
    assert affected_evals(pages, ["ctx.yaml"], repo) == []


def test_ctx_test_selects_the_evals_of_a_changed_bundle(skill_repo):
    _write(skill_repo, "domains/revenue/evals/weekly-report.yaml", EVAL)
    git(skill_repo, "add", "-A")
    git(skill_repo, "commit", "-qm", "eval")
    base = git(skill_repo, "rev-parse", "HEAD").strip()
    git(skill_repo, "switch", "-qc", "change")
    _write(skill_repo, f"{BUNDLE}/scripts/build.py", "print('better report')\n")
    git(skill_repo, "commit", "-qam", "change the script")
    g = sel.Git(skill_repo)
    assert sel.touched_skills(g, base, "HEAD") == {"skill:weekly-report"}
    evals, _ = sel.affected_evals(
        g, base, "HEAD", {"skill:weekly-report"}, evals_from="repo"
    )
    assert [e["id"] for e in evals] == ["eval:weekly-report"]
    # A deleted bundle still counts: the base has it.
    git(skill_repo, "rm", "-rqf", BUNDLE)
    git(skill_repo, "commit", "-qm", "remove the skill")
    assert sel.touched_skills(g, base, "HEAD") == {"skill:weekly-report"}


def test_ctx_test_dry_run_runs_the_skills_evals_not_a_baseline(skill_repo):
    _write(skill_repo, "domains/revenue/evals/weekly-report.yaml", EVAL)
    git(skill_repo, "add", "-A")
    git(skill_repo, "commit", "-qm", "eval")
    base = git(skill_repo, "rev-parse", "HEAD").strip()
    _write(skill_repo, f"{BUNDLE}/references/notes.md", "Changed notes.\n")
    git(skill_repo, "commit", "-qam", "notes")
    r = ctx(
        "test",
        "--dry-run",
        "--json",
        "--base",
        base,
        "--head",
        "HEAD",
        "--repo",
        str(skill_repo),
    )
    plan = json.loads(r.output)["plan"]
    assert plan["evals"] == ["eval:weekly-report"] and not plan["baseline"]


def test_a_skill_change_is_context_for_chg001(skill_repo):
    repo = Repo(skill_repo)
    assert repo.change_kind()(f"{BUNDLE}/scripts/build.py") == "context"
    assert repo.change_scope()(f"{BUNDLE}/scripts/build.py")[1] == {
        "skill:weekly-report"
    }


# ctx new skill


def test_ctx_new_skill_writes_a_skill_md_that_passes_skl001(make_repo):
    root = make_repo({"ctx.yaml": CTX})
    r = ctx(
        "new",
        "skill",
        "Weekly Report",
        "--domain",
        "revenue",
        "--json",
        "-C",
        str(root),
    )
    doc = json.loads(r.output)
    assert doc["ok"] and doc["id"] == "skill:weekly-report", doc
    assert doc["path"] == "domains/revenue/skills/weekly-report/SKILL.md"
    assert not doc["findings"]
    text = (root / doc["path"]).read_text()
    assert text.startswith("---\nname: weekly-report\ndescription:")
    assert not agent_skills.frontmatter_problems(agent_skills.skills(Repo(root))[0].fm)
    r = ctx("new", "skill", "triage", "-C", str(root))
    assert r.exit_code == 0 and "created skills/triage/SKILL.md" in r.output
    assert not _findings(root)


def test_ctx_new_skill_refuses_covers_and_a_long_name(make_repo):
    root = make_repo({"ctx.yaml": CTX})
    r = ctx("new", "skill", "x", "--covers", "table:a.b.c", "-C", str(root))
    assert r.exit_code == 2 and "--covers skill:<name>" in r.output
    r = ctx("new", "skill", "w" * 65, "-C", str(root))
    assert r.exit_code == 2 and "at most 64 characters" in r.output


# Deploy


IDENTITY = """version: 1
publish: {repo: example-org/analytics, repository_urn: "urn:li:repository:example-org-analytics"}
domains:
  revenue: {urn: "urn:li:domain:revenue"}
pages: {}
"""


def _deploy_repo(make_repo, **extra: str) -> Path:
    return make_repo(
        _files(
            **{
                ".ctx__datahub.yaml": IDENTITY,
                ".github__CODEOWNERS": "/domains/revenue/ @example-org/revenue\n",
                **extra,
            }
        )
    )


def test_plan_maps_each_skill_to_an_agentskill(make_repo):
    root = _deploy_repo(make_repo)
    repo = Repo(root, ref="HEAD")
    graph = dp.plan(repo, "example-org/analytics", repo.config(), {})
    (s,) = graph["skills"]
    assert s == {
        "id": "skill:weekly-report",
        "urn": "urn:li:agentSkill:example-org.analytics.weekly-report",
        "name": "weekly-report",
        "description": SKILL.split("description: ")[1].split("\n")[0],
        "instructions": SKILL.split("---\n", 2)[2].strip("\n"),
        "path": BUNDLE,
        "url": "https://github.com/example-org/analytics",
        "repository_urn": "urn:li:repository:example-org-analytics",
        "domain": "urn:li:domain:revenue",
        "owner_entries": ["@example-org/revenue"],
        "owners": [],
    }
    # Never a document.
    assert not [p for p in graph["docs"] if p.startswith(BUNDLE)]


def test_the_identity_map_pins_a_skills_urn_and_an_embedded_path_is_from_the_git_root():
    identity = {"skills": {"skill:weekly-report": {"urn": "urn:li:agentSkill:pinned"}}}
    assert (
        ds.urn_of("example-org/analytics", "weekly-report", identity)
        == "urn:li:agentSkill:pinned"
    )
    assert (
        ds.urn_of("example-org/analytics", "triage")
        == "urn:li:agentSkill:example-org.analytics.triage"
    )


def test_a_repo_without_skills_plans_no_skills(make_repo):
    root = make_repo({"ctx.yaml": CTX})
    repo = Repo(root, ref="HEAD")
    assert "skills" not in dp.plan(repo, "example-org/analytics", repo.config(), {})


def test_a_skill_without_a_name_is_not_published(make_repo):
    root = _deploy_repo(
        make_repo, **{f"{BUNDLE.replace('/', '__')}__SKILL.md": "# no frontmatter\n"}
    )
    repo = Repo(root, ref="HEAD")
    graph = dp.plan(repo, "example-org/analytics", repo.config(), {})
    assert "skills" not in graph
    assert any(u.startswith("skill:weekly-report (") for u in graph["unresolved"])


def test_owners_come_from_codeowners_as_for_pages(make_repo):
    root = _deploy_repo(make_repo)
    repo = Repo(root, ref="HEAD")
    skills = dp.plan(repo, "example-org/analytics", repo.config(), {})["skills"]
    problems = ds.owners(
        skills, lambda *_: {}, {"@example-org/revenue": "urn:li:corpGroup:revenue"}
    )
    assert skills[0]["owners"] == ["urn:li:corpGroup:revenue"] and not problems


def _skill(**over):
    return {
        "id": "skill:weekly-report",
        "urn": "urn:li:agentSkill:example-org.analytics.weekly-report",
        "name": "weekly-report",
        "description": "Builds the report.",
        "instructions": "# Weekly report\n",
        "path": BUNDLE,
        "url": "https://github.com/example-org/analytics",
        "repository_urn": None,
        "domain": "urn:li:domain:revenue",
        "owner_entries": ["@example-org/revenue"],
        "owners": ["urn:li:corpGroup:revenue"],
        **over,
    }


def test_a_skill_writes_its_info_status_domain_and_owners():
    pytest.importorskip("datahub.metadata.schema_classes")
    records = ds.proposals(
        _skill(),
        "https://github.com/example-org/analytics/blob/main/.github/CODEOWNERS",
    )
    by_aspect = {r.aspectName: r for r in records}
    info = by_aspect["agentSkillInfo"].aspect
    assert (info.name, info.description, info.instructions) == (
        "weekly-report",
        "Builds the report.",
        "# Weekly report\n",
    )
    assert info.sourceRepository.url == "https://github.com/example-org/analytics"
    assert (
        info.sourceRepository.path == f"{BUNDLE}/SKILL.md"
        and info.sourceRepository.repositoryUrn is None
    )
    assert by_aspect["status"].aspect.removed is False
    assert by_aspect["domains"].aspect.domains == ["urn:li:domain:revenue"]
    # Owners as an add-only patch, marked as CODEOWNERS', as a page's are.
    patch = by_aspect["ownership"]
    assert patch.changeType == "PATCH"
    ops = json.loads(patch.aspect.value)["patch"]
    assert ops[0]["op"] == "add" and "urn:li:corpGroup:revenue" in ops[0]["path"]
    assert ops[0]["value"]["source"]["type"] == "SOURCE_CONTROL"
    assert {r.entityUrn for r in records} == {_skill()["urn"]}


def test_a_refused_skill_write_is_that_skills_warning():
    pytest.importorskip("datahub.metadata.schema_classes")
    written = []

    def emit(record):
        if record.entityUrn.endswith("refused"):
            raise RuntimeError("Unauthorized")
        written.append(record.entityUrn)

    two = [_skill(), _skill(id="skill:refused", urn="urn:li:agentSkill:refused")]
    built, failed = ds.write(two, emit)
    assert failed == {"skill:refused": "Unauthorized"}
    assert set(written) == {_skill()["urn"]} and len(built) == 8


class _Response:
    def __init__(self, status: int, text: str = ""):
        self.status_code, self.text = status, text


class _Graph:
    """A DataHubGraph as `support` uses it: its server and its authenticated session."""

    def __init__(self, answer):
        self.config = type("Config", (), {"server": "http://gms:8080/"})()
        self.answer, self.asked = answer, []
        self._session = self

    def get(self, url, params=None):
        self.asked.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_support_tells_a_datahub_without_agentskill_from_one_that_cannot_be_asked():
    # What a real GMS answers OpenAPI v3: 404 for a skill it lacks, 400 for an entity type it lacks.
    graph = _Graph(_Response(404, '{"error":"not found"}'))
    assert ds.support(graph) == (ds.SUPPORTED, None)
    assert graph.asked == [
        "http://gms:8080/openapi/v3/entity/agentskill/urn%3Ali%3AagentSkill%3Actx-deploy-probe"
    ]
    state, why = ds.support(
        _Graph(
            _Response(
                400,
                '{"error":"Failed to find entity with name agentSkill in EntityRegistry"}',
            )
        )
    )
    assert state == ds.UNSUPPORTED and "no agentSkill entity" in why
    state, why = ds.support(_Graph(_Response(401, "Unauthorized")))
    assert state == ds.UNKNOWN and "401" in why
    state, why = ds.support(_Graph(ConnectionError("unreachable")))
    assert state == ds.UNKNOWN and "unreachable" in why


def test_the_source_keeps_the_skills_in_its_state_for_stale_removal(
    make_repo, tmp_path
):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    root = _deploy_repo(make_repo)
    rec = dp.recipe(
        repo_path=root,
        prefix="",
        owner_repo="example-org/analytics",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={"type": "file", "config": {"filename": str(tmp_path / "mcps.json")}},
        graph={
            "skill_state_urns": [
                "urn:li:agentSkill:example-org.analytics.weekly-report"
            ]
        },
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    pipeline = Pipeline.create(rec)
    kept = []
    pipeline.source.stale_entity_removal_handler.add_entity_to_state = (
        lambda kind, urn: kept.append((kind, urn))
    )
    pipeline.run()
    assert (
        "agentSkill",
        "urn:li:agentSkill:example-org.analytics.weekly-report",
    ) in kept
    written = json.loads((tmp_path / "mcps.json").read_text())
    assert not [m for m in written if "weekly-report" in m["entityUrn"]]


def _deploy(monkeypatch, root, graph_error=None, refused=(), *args):
    """`ctx deploy --json` with the pipeline faked (test_lifecycle's harness), against a DataHub that answers the
    agentSkill probe with `graph_error` (a response, or an exception it raises; default 404, supported) and refuses writes to `refused` URNs."""
    import test_lifecycle
    from test_lifecycle import _DataHub, _deploy_cli

    from datahub_context import lifecycle as lc

    class _Skills(_DataHub):
        # The agentSkill probe (`deploy_skills.support`): OpenAPI v3 through the graph's session.
        config = type("Config", (), {"server": "http://gms:8080"})()

        @property
        def _session(self):
            return self

        def get(self, url, params=None):
            if isinstance(graph_error, Exception):
                raise graph_error
            return graph_error or _Response(404)

        def emit_mcp(self, mcp, **_kw):
            if mcp.entityUrn in refused:
                raise RuntimeError("Unauthorized (requires EDIT_ENTITY)")
            self.events.append((mcp.aspectName, mcp.entityUrn))

    recipes: list = []
    recipe = dp.recipe

    def recording(**kw):
        recipes.append(kw)
        return recipe(**kw)

    monkeypatch.setattr(test_lifecycle, "_DataHub", _Skills)
    monkeypatch.setattr(dp, "recipe", recording)
    events: list = []
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        *args,
        env={"HOME": str(root.parent)},
        events=events,
    )
    return r, events, recipes


SKILL_URN = "urn:li:agentSkill:example-org.analytics.weekly-report"


def test_deploy_publishes_each_skill_after_the_pages(monkeypatch, make_repo):
    root = _deploy_repo(make_repo)
    r, events, created = _deploy(monkeypatch, root)
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["skills"] == [
        {"id": "skill:weekly-report", "urn": SKILL_URN, "path": BUNDLE}
    ]
    assert doc["skills_not_published"] is None
    assert ("agentSkillInfo", SKILL_URN) in events and ("domains", SKILL_URN) in events
    # After the pages.
    assert events.index(("agentSkillInfo", SKILL_URN)) > events.index(
        ("page", events[0][1])
    )
    assert created[0]["graph"]["skill_state_urns"] == [SKILL_URN]


def test_a_datahub_without_agentskill_publishes_the_pages_and_says_so(
    monkeypatch, make_repo
):
    root = _deploy_repo(make_repo)
    r, events, created = _deploy(
        monkeypatch,
        root,
        _Response(
            400,
            '{"error":"Failed to find entity with name agentSkill in EntityRegistry"}',
        ),
    )
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["skills"] == []
    assert "no agentSkill entity" in doc["skills_not_published"]
    assert not [e for e in events if e[1] == SKILL_URN]
    # Not kept in the state: a server without the entity has nothing to soft-delete.
    assert "skill_state_urns" not in created[0]["graph"]


def test_a_datahub_that_cannot_be_asked_keeps_its_skills(monkeypatch, make_repo):
    root = _deploy_repo(make_repo)
    r, events, created = _deploy(monkeypatch, root, ConnectionError("unreachable"))
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert (
        "the skills DataHub already has stay as they are" in doc["skills_not_published"]
    )
    assert created[0]["graph"]["skill_state_urns"] == [SKILL_URN]


def test_a_refused_skill_is_a_warning_not_a_failed_deploy(monkeypatch, make_repo):
    root = _deploy_repo(make_repo)
    r, _, _ = _deploy(monkeypatch, root, None, (SKILL_URN,))
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["skills"] == []
    assert doc["skills_not_written"] == {
        "skill:weekly-report": "Unauthorized (requires EDIT_ENTITY)"
    }


def test_a_dry_run_writes_the_skills_records_to_a_file(monkeypatch, make_repo):
    root = _deploy_repo(make_repo)
    r, events, _ = _deploy(monkeypatch, root, None, (), "--dry-run")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["skills"] and not [e for e in events if e[1] == SKILL_URN]
    (out,) = (root.parent).rglob("skills.json")
    assert {m["aspectName"] for m in json.loads(out.read_text())} >= {
        "agentSkillInfo",
        "status",
    }


# Files git would not commit, deleted bundles, ids and URNs


def test_files_git_would_not_commit_are_not_checked(skill_repo):
    _write(skill_repo, f"{BUNDLE}/.DS_Store", b"\x00\x00\x00\x01Bud1")
    _write(
        skill_repo, f"{BUNDLE}/scripts/__pycache__/build.cpython-312.pyc", b"\x00pyc"
    )
    _write(skill_repo, ".gitignore", "out.bin\n")
    _write(skill_repo, f"{BUNDLE}/assets/out.bin", b"\x00out")
    assert not [f for f in _findings(skill_repo) if f.rule == "SKL004"]
    (s,) = agent_skills.skills(Repo(skill_repo))
    assert not [
        f for f in s.files if "DS_Store" in f or "pycache" in f or "out.bin" in f
    ]


def test_a_deleted_bundle_selects_its_evals_with_the_base(skill_repo):
    _write(skill_repo, "domains/revenue/evals/weekly-report.yaml", EVAL)
    git(skill_repo, "add", "-A")
    git(skill_repo, "commit", "-qm", "eval")
    base = git(skill_repo, "rev-parse", "HEAD").strip()
    git(skill_repo, "rm", "-rqf", BUNDLE)
    git(skill_repo, "commit", "-qm", "remove the skill")
    repo = Repo(skill_repo)
    gone = [f"{BUNDLE}/SKILL.md"]
    assert affected_evals(repo.pages(), gone, repo, base) == ["eval:weekly-report"]


def test_the_urn_follows_the_folder_and_a_second_bundle_with_one_id_is_not_published(
    make_repo,
):
    renamed = SKILL.replace("name: weekly-report", "name: weekly-report-v2")
    root = _deploy_repo(
        make_repo,
        **{
            f"{BUNDLE.replace('/', '__')}__SKILL.md": renamed,
            "skills__weekly-report__SKILL.md": SKILL,
        },
    )
    repo = Repo(root, ref="HEAD")
    graph = dp.plan(repo, "example-org/analytics", repo.config(), {})
    (s,) = graph["skills"]
    assert s["urn"] == "urn:li:agentSkill:example-org.analytics.weekly-report"
    assert any("another bundle has this id" in u for u in graph["unresolved"])


def test_zwj_and_zwnj_are_not_hidden_text(skill_repo):
    _write(
        skill_repo,
        f"{BUNDLE}/references/notes.md",
        "family: \U0001f468‍\U0001f469‍\U0001f467, می‌خواهم\n",
    )
    assert not [f for f in _findings(skill_repo) if f.rule == "SKL006"]


def test_skl003_counts_lines_in_a_crlf_skill_md(skill_repo):
    _write(skill_repo, f"{BUNDLE}/SKILL.md", SKILL.replace("\n", "\r\n").encode())
    (skill_repo / BUNDLE / "scripts/build.py").unlink()
    (f,) = [f for f in _findings(skill_repo) if f.rule == "SKL003"]
    assert f.line == 12


def test_a_bundle_in_a_nested_domain_folder_is_a_skill():
    assert skill_roots(["domains/finance/ar/skills/close/SKILL.md"]) == [
        "domains/finance/ar/skills/close"
    ]


# Review round (PR #156)


def test_a_broken_skill_md_keeps_the_published_skill(monkeypatch, make_repo):
    root = _deploy_repo(make_repo)
    broken = SKILL.replace("description: Builds", "description: 'Builds")
    _write(root, f"{BUNDLE}/SKILL.md", broken)
    git(root, "commit", "-qam", "break the frontmatter")
    r, events, created = _deploy(monkeypatch, root)
    assert r.exit_code == 0, r.output
    assert not [e for e in events if e[1] == SKILL_URN]
    # Kept in the state: stale removal leaves the skill DataHub has as it is.
    assert created[0]["graph"]["skill_state_urns"] == [SKILL_URN]


def test_a_skills_folder_in_a_folder_of_pages_is_no_bundle():
    assert skill_roots(
        [
            "domains/engagement/guides/skills/x/SKILL.md",
            "domains/finance/tables/skills/y/SKILL.md",
            "domains/finance/ar/skills/close/SKILL.md",
        ]
    ) == ["domains/finance/ar/skills/close"]


def test_an_undeclared_nested_domain_is_named_as_domain_names_it():
    assert skill_domain("domains/finance/ar/skills/close") == "finance.ar"


def test_a_leading_bom_still_reads_the_frontmatter(skill_repo):
    _write(skill_repo, f"{BUNDLE}/SKILL.md", "﻿" + SKILL)
    assert not [f for f in _findings(skill_repo) if f.rule == "SKL001"]


def test_a_pinned_urn_that_is_no_agentskill_is_ignored():
    identity = {"skills": {"skill:weekly-report": {"urn": "urn:li:document:x"}}}
    assert ds.urn_of("example-org/analytics", "weekly-report", identity) == SKILL_URN
    pinned = {"skills": {"skill:weekly-report": {"urn": "urn:li:agentSkill:mine"}}}
    assert (
        ds.urn_of("example-org/analytics", "weekly-report", pinned)
        == "urn:li:agentSkill:mine"
    )


def test_eval_yaml_inside_a_bundle_is_not_an_eval_for_ctx_test(skill_repo):
    _write(skill_repo, f"{BUNDLE}/assets/sample.yaml", EVAL)
    git(skill_repo, "add", "-A")
    git(skill_repo, "commit", "-qm", "asset")
    base = git(skill_repo, "rev-parse", "HEAD").strip()
    git(skill_repo, "switch", "-qc", "change")
    _write(skill_repo, f"{BUNDLE}/references/notes.md", "Changed.\n")
    git(skill_repo, "commit", "-qam", "notes")
    evals, _ = sel.affected_evals(
        sel.Git(skill_repo), base, "HEAD", {"skill:weekly-report"}, evals_from="repo"
    )
    assert evals == []


def test_an_embedded_root_selects_the_skill_of_a_changed_bundle(make_repo):
    root = make_repo({f"context/{k}": v for k, v in _files().items()})
    base = git(root, "rev-parse", "HEAD").strip()
    git(root, "switch", "-qc", "change")
    _write(root, f"context/{BUNDLE}/scripts/build.py", "print('better')\n")
    git(root, "commit", "-qam", "change the script")
    g = sel.Git(root)
    assert sel.touched_skills(g, base, "HEAD", "context/") == {"skill:weekly-report"}
    assert sel.touched_skills(g, base, "HEAD") == set()


def test_a_missing_skill_privilege_warns_and_the_deploy_publishes(
    monkeypatch, make_repo
):
    from datahub_context import doctor
    from datahub_context.plugins import ACCESS_MISSING, AccessCheck

    monkeypatch.setattr(
        doctor,
        "skills",
        lambda gql, actor, urns: AccessCheck(
            doctor.SKILLS,
            ACCESS_MISSING,
            "1 skill(s)",
            f"Edit Entity {doctor.SKILLS_FIX}",
        ),
    )
    root = _deploy_repo(make_repo)
    r, events, _ = _deploy(monkeypatch, root)
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["ok"]
    (check,) = [c for c in doc["access"] if c["name"] == doctor.SKILLS]
    assert check["status"] == "missing" and not check["blocking"]
    assert ("agentSkillInfo", SKILL_URN) in events


def test_a_skills_check_that_fails_never_stops_the_deploy(monkeypatch, make_repo):
    from datahub_context import doctor

    def boom(gql, actor, urns):
        raise RuntimeError("the check broke")

    monkeypatch.setattr(doctor, "skills", boom)
    root = _deploy_repo(make_repo)
    r, events, _ = _deploy(monkeypatch, root)
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["ok"]
    assert ("agentSkillInfo", SKILL_URN) in events


def test_an_undeclared_domain_may_have_any_name():
    assert skill_roots(["domains/policies/skills/x/SKILL.md"]) == [
        "domains/policies/skills/x"
    ]


def test_every_shell_command_in_the_guides_parses():
    import re
    import shutil
    import subprocess

    import datahub_context

    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    folder = Path(datahub_context.__file__).parent / "guide"
    blocks = [
        (md.name, b)
        for md in sorted(folder.glob("*.md"))
        for b in re.findall(r"```bash\n(.*?)```", md.read_text(), re.S)
    ]
    assert blocks
    for name, block in blocks:
        r = subprocess.run([bash, "-n"], input=block, text=True, capture_output=True)
        assert r.returncode == 0, f"{name}: {r.stderr}\n{block}"
