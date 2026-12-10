# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A repo is written in OKF and the standards it chooses: `ctx init --standard`, `ctx standards add|remove|list`
(SPEC §2.1)."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from conftest import git

from datahub_context import migrate, scaffold, standard, status
from datahub_context import repo_standards as rs
from datahub_context.cli import main
from datahub_context.migrate import _profile


def ctx(*args: str):
    return CliRunner().invoke(main, list(args))


def make(tmp_path: Path, *chosen: str) -> Path:
    opts = scaffold.InitOptions(
        project="Acme",
        domains=[scaffold.parse_domain("revenue:Revenue")],
        repo_id="0" * 32,
        standards=chosen,
    )
    root = tmp_path / "acme"
    scaffold.write(root, scaffold.build(opts))
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "init")
    return root


def profile(root: Path) -> dict:
    return yaml.safe_load((root / "ctx.yaml").read_text())["profile"]


# ---------------------------------------------------------------- which standards apply


@pytest.mark.parametrize(
    ("cfg", "ossie", "odcs"),
    [
        # A legacy profile (none, no version, before 0.8) predates the choice: Ossie and RDF apply.
        ({}, True, False),
        ({"profile": {"okf": "0.2"}}, True, False),
        ({"profile": {"version": "0.6", "okf": "0.2", "osi": "0.1"}}, True, False),
        ({"profile": {"version": "0.8", "okf": "0.2"}}, False, False),
        (
            {"profile": {"version": "0.8", "okf": "0.2", "ossie": "0.3.0.dev0"}},
            True,
            False,
        ),
        (
            {
                "profile": {
                    "version": "0.8",
                    "okf": "0.2",
                    "ossie": False,
                    "odcs": "3.2.0",
                }
            },
            False,
            True,
        ),
        ({"profile": {"version": "0.8", "okf": "0.2", "ossie": None}}, False, False),
    ],
)
def test_a_standard_applies_where_the_profile_names_it(cfg, ossie, odcs):
    assert standard.named(standard.OKF, cfg)
    assert standard.named(standard.OSSIE, cfg) is ossie
    assert standard.named(standard.ODCS, cfg) is odcs


def test_pins_are_okf_and_the_chosen_in_run_order():
    assert standard.pins() == {"okf": standard.OKF.version}
    assert list(standard.pins(["rdf", "ossie"])) == ["okf", "ossie", "rdf"]
    with pytest.raises(KeyError):
        standard.pins(["nope"])


# ---------------------------------------------------------------- ctx init


def test_init_writes_okf_alone_by_default(tmp_path):
    root = make(tmp_path)
    assert profile(root) == {
        "name": "context-as-code",
        "version": scaffold.PROFILE_VERSION,
        "okf": "0.2",
    }
    for folder in ("semantic", "ontology", "contracts", "domains/revenue/semantic"):
        assert not (root / folder).exists(), folder
    agents = (root / "AGENTS.md").read_text()
    assert "Apache Ossie" not in agents and "ctx standards add" in agents
    assert ctx("check", "-C", str(root), "-q").exit_code == 0


def test_init_with_standards_lays_out_their_folders(tmp_path):
    root = make(tmp_path, "ossie", "rdf")
    assert (
        profile(root)["ossie"] == standard.OSSIE.version
        and profile(root)["rdf"] == "1.1"
    )
    for rel in (
        "semantic/README.md",
        "ontology/README.md",
        "domains/revenue/semantic/.gitkeep",
    ):
        assert (root / rel).is_file(), rel
    assert "Apache Ossie" in (root / "AGENTS.md").read_text()


def test_init_cli_takes_standard_and_keeps_it_when_run_again(tmp_path):
    root = tmp_path / "r"
    run = ctx("init", str(root), "--domain", "sales", "--standard", "ossie", "--json")
    assert run.exit_code == 0, run.output
    assert "ossie" in profile(root) and (root / "semantic/README.md").is_file()
    again = ctx("init", str(root), "--domain", "sales", "--json")
    assert again.exit_code == 0, again.output
    assert "ossie" in profile(root)


def test_init_dry_run_shows_the_standards_folders(tmp_path):
    run = ctx("init", str(tmp_path / "r"), "--standard", "rdf", "--dry-run")
    assert run.exit_code == 0, run.output
    assert "ontology/README.md" in run.output and "semantic/README.md" not in run.output
    assert not (tmp_path / "r").exists()


# ---------------------------------------------------------------- ctx standards


def test_add_pins_lays_out_and_is_idempotent(tmp_path):
    root = make(tmp_path)
    text = (root / "ctx.yaml").read_text()
    doc = json.loads(ctx("standards", "add", "ossie", "-C", str(root), "--json").output)
    assert doc["ok"] and not doc["already"]
    assert {
        "ctx.yaml",
        "semantic/README.md",
        "domains/revenue/semantic/.gitkeep",
        "AGENTS.md",
    } <= set(doc["files"])
    assert profile(root)["ossie"] == standard.OSSIE.version
    # Only the pin is added: the rest of ctx.yaml, comments included, is as it was.
    after = (root / "ctx.yaml").read_text()
    assert after.replace(f"  ossie: {standard.OSSIE.version}\n", "") == text
    assert "Apache Ossie" in (root / "AGENTS.md").read_text()
    assert ctx("check", "-C", str(root), "-q").exit_code == 0
    again = json.loads(
        ctx("standards", "add", "ossie", "-C", str(root), "--json").output
    )
    assert again["already"] and again["files"] == []


def test_add_dry_run_changes_nothing(tmp_path):
    root = make(tmp_path)
    run = ctx("standards", "add", "rdf", "-C", str(root), "--dry-run")
    assert run.exit_code == 0 and "would turn on rdf" in run.output
    assert git(root, "status", "--porcelain") == ""


def test_add_refuses_a_version_this_ctx_does_not_check(tmp_path):
    root = make(tmp_path)
    run = ctx("standards", "add", "odcs", "--version", "9.9", "-C", str(root))
    assert run.exit_code == 2 and "3.2.0" in run.output


def test_add_leaves_an_edited_agents_md_alone(tmp_path):
    root = make(tmp_path)
    (root / "AGENTS.md").write_text("# Ours\n")
    doc = json.loads(ctx("standards", "add", "ossie", "-C", str(root), "--json").output)
    assert "AGENTS.md" not in doc["files"] and any(
        "ctx upgrade" in n for n in doc["notes"]
    )
    assert (root / "AGENTS.md").read_text() == "# Ours\n"


def test_remove_unpins_and_leaves_the_files(tmp_path):
    root = make(tmp_path, "ossie")
    assert (
        ctx("new", "metric", "arr", "--domain", "revenue", "-C", str(root)).exit_code
        == 0
    )
    doc = json.loads(
        ctx("standards", "remove", "ossie", "-C", str(root), "--json").output
    )
    assert doc["ok"] and "ossie" not in profile(root)
    assert doc["left"] and all(
        p.startswith("domains/revenue/semantic/") for p in doc["left"]
    )
    assert all((root / p).is_file() for p in doc["left"])
    assert "Apache Ossie" not in (root / "AGENTS.md").read_text()
    # Ossie is off, so its files are neither checked nor counted.
    status = json.loads(ctx("status", "-C", str(root), "--json").output)
    assert status["metrics"] == 0
    off = json.loads(
        ctx("standards", "remove", "ossie", "-C", str(root), "--json").output
    )
    assert off["already"]


def test_list_says_what_is_on(tmp_path):
    root = make(tmp_path, "rdf")
    doc = json.loads(ctx("standards", "list", "-C", str(root), "--json").output)
    on = {r["name"]: r["on"] for r in doc["standards"]}
    assert on == {"okf": True, "ossie": False, "rdf": True, "odcs": False}
    text = ctx("standards", "list", "-C", str(root)).output
    assert "next: ctx standards add ossie" in text


def test_new_metric_says_how_to_turn_ossie_on(tmp_path):
    root = make(tmp_path)
    run = ctx("new", "metric", "arr", "--domain", "revenue", "-C", str(root))
    assert run.exit_code == 2 and "ctx standards add ossie" in run.output
    assert not (root / "domains/revenue/semantic").exists()


# ---------------------------------------------------------------- editing ctx.yaml in place


CTX = """# ours
profile:
  name: context-as-code
  version: '0.8'
  okf: '0.2'
  rdf: false  # off for now
project: x  # keep
"""


def test_set_pin_inserts_after_the_last_pin_and_replaces_an_off_one():
    added = rs.set_pin(CTX, "ossie", "0.3.0.dev0")
    assert (
        added.splitlines()[6] == "  ossie: 0.3.0.dev0" and "project: x  # keep" in added
    )
    replaced = rs.set_pin(CTX, "rdf", "1.1")
    assert "  rdf: '1.1'" in replaced and "rdf: false" not in replaced


def test_a_legacy_profile_asks_for_ctx_upgrade_first(tmp_path):
    root = make(tmp_path, "ossie", "rdf")
    cfg = root / "ctx.yaml"
    cfg.write_text(cfg.read_text().replace("version: '0.8'", "version: '0.6'"))
    for verb in ("add", "remove"):
        run = ctx("standards", verb, "rdf", "-C", str(root))
        assert run.exit_code == 1 and "ctx upgrade" in run.output, run.output
    assert ctx("upgrade", "-C", str(root)).exit_code == 0
    assert profile(root)["version"] == "0.8" and {"ossie", "rdf"} <= set(profile(root))
    assert ctx("standards", "remove", "rdf", "-C", str(root)).exit_code == 0


def test_drop_pin_removes_only_that_line():
    out = rs.drop_pin(CTX, "rdf")
    assert out == CTX.replace("  rdf: false  # off for now\n", "")


# ---------------------------------------------------------------- ctx upgrade


def test_upgrade_repins_only_what_the_profile_names():
    okf_only = "profile:\n  name: c\n  version: '0.8'\n  okf: '0.2'\nproject: x\n"
    assert "ossie" not in _profile(okf_only) and "rdf" not in _profile(okf_only)
    off = "profile:\n  version: '0.8'\n  okf: '0.2'\n  ossie: '0.2.0.dev0'\n  rdf: false\nx: 1\n"
    out = _profile(off)
    assert f"ossie: {standard.OSSIE.version}" in out and "rdf: false" in out
    # A legacy profile applied both whatever it said: upgrading pins them, once each.
    legacy = _profile("profile:\n  okf: '0.2'\n  osi: '0.1'\n  rdf: false\nx: 1\n")
    assert yaml.safe_load(legacy)["profile"] == {
        "version": scaffold.PROFILE_VERSION,
        "okf": "0.2",
        "ossie": standard.OSSIE.version,
        "rdf": "1.1",
    }


@pytest.mark.parametrize("off", ["''", '""', "no", "off", "FALSE", "null"])
def test_upgrade_reads_an_off_pin_as_ctx_does(off):
    text = f"profile:\n  version: '0.8'\n  okf: '0.2'\n  rdf: {off}\nx: 1\n"
    out = _profile(text)
    assert not standard.named(standard.RDF, yaml.safe_load(out))
    assert f"rdf: {off}" in out


def test_upgrade_gives_a_versionless_or_missing_profile_a_version():
    versionless = _profile("profile:\n  name: c\n  okf: '0.2'\nproject: x\n")
    cfg = yaml.safe_load(versionless)
    assert not standard.legacy(cfg) and standard.chosen(cfg) == ("ossie", "rdf")
    assert versionless.splitlines()[2] == f"  version: '{scaffold.PROFILE_VERSION}'"
    missing = yaml.safe_load(_profile("project: x\n"))
    assert not standard.legacy(missing) and standard.chosen(missing) == ("ossie", "rdf")
    assert missing["project"] == "x"
    flow = "profile: {okf: '0.2'}\nproject: x\n"
    assert _profile(flow) == flow  # not editable in place: left as it is


def test_a_versionless_repo_can_change_its_standards_after_upgrade(tmp_path):
    root = make(tmp_path, "ossie", "rdf")
    cfg = root / "ctx.yaml"
    cfg.write_text(cfg.read_text().replace("  version: '0.8'\n", ""))
    assert ctx("standards", "remove", "rdf", "-C", str(root)).exit_code == 1
    listed = json.loads(ctx("standards", "list", "-C", str(root), "--json").output)
    assert listed["next"] == ["ctx upgrade"]
    assert ctx("upgrade", "-C", str(root)).exit_code == 0
    run = ctx("standards", "remove", "rdf", "-C", str(root))
    assert run.exit_code == 0, run.output
    assert "rdf" not in profile(root)


def test_upgrade_keeps_an_okf_only_repo_as_it_is(tmp_path):
    root = make(tmp_path)
    doc = json.loads(ctx("upgrade", "-C", str(root), "--dry-run", "--json").output)
    assert doc["changed"] == []


# ---------------------------------------------------------------- what ctx standards edits, and how


def test_a_commented_profile_line_and_crlf_endings_are_edited_in_place(tmp_path):
    root = make(tmp_path)
    cfg = root / "ctx.yaml"
    text = (
        cfg.read_text()
        .replace("profile:\n", "profile:  # the standards we use\n")
        .replace("\n", "\r\n")
    )
    cfg.write_bytes(text.encode())
    assert ctx("standards", "add", "ossie", "-C", str(root)).exit_code == 0
    after = cfg.read_bytes().decode()
    assert "\n" not in after.replace("\r\n", "") and "  # the standards we use" in after
    assert "ossie" in yaml.safe_load(after)["profile"]
    assert ctx("standards", "remove", "ossie", "-C", str(root)).exit_code == 0
    assert cfg.read_bytes().decode() == text


def test_a_flow_style_profile_says_what_to_change_by_hand(tmp_path):
    root = make(tmp_path, "rdf")
    cfg = root / "ctx.yaml"
    flow = "profile: {name: context-as-code, version: '0.8', okf: '0.2', rdf: '1.1'}\n"
    body = cfg.read_text()
    cfg.write_text(flow + body[body.index("project:") :])
    before = cfg.read_text()
    for args in (["add", "ossie"], ["remove", "rdf"]):
        run = ctx("standards", *args, "-C", str(root))
        assert run.exit_code == 1 and "by hand" in run.output, run.output
    assert cfg.read_text() == before  # remove did not claim a change it never made


def test_init_inherits_standards_only_from_a_ctx_yaml_ctx_wrote(tmp_path):
    (tmp_path / "ctx.yaml").write_text("tool: something-else\n")
    assert scaffold.chosen_in(tmp_path) == ()
    (tmp_path / "ctx.yaml").write_text(": not yaml :\n  - [")
    assert scaffold.chosen_in(tmp_path) == ()
    (tmp_path / "ctx.yaml").write_text(
        "profile:\n  version: '0.8'\n  okf: '0.2'\n  rdf: '1.1'\n"
    )
    assert scaffold.chosen_in(tmp_path) == ("rdf",)


def test_add_dry_run_says_the_listings_change_too(tmp_path):
    root = make(tmp_path)
    run = ctx("standards", "add", "ossie", "-C", str(root), "--dry-run", "--json")
    assert any("index.md" in n for n in json.loads(run.output)["notes"])


# ---------------------------------------------------------------- second review


def test_upgrade_puts_a_new_profile_after_a_document_marker_and_comments():
    out = _profile("# ours\n---\nproject: x\n")
    cfg = yaml.safe_load(out)  # one document, not two
    assert out.startswith("# ours\n---\nprofile:\n") and cfg["project"] == "x"
    assert standard.chosen(cfg) == ("ossie", "rdf")


def test_upgrade_leaves_semantic_files_alone_where_ossie_is_off(tmp_path):
    root = make(tmp_path)
    old = "version: 0.2.0.dev0\nname: notes\ncustom_extensions: []\n"
    (root / "semantic").mkdir()
    (root / "semantic/notes.yaml").write_text(old)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "x")
    assert ctx("upgrade", "-C", str(root)).exit_code == 0
    assert (root / "semantic/notes.yaml").read_text() == old


def test_init_again_with_a_standard_keeps_the_ones_ctx_yaml_names(tmp_path):
    root = tmp_path / "r"
    assert ctx("init", str(root), "--domain", "s", "--standard", "ossie").exit_code == 0
    again = ctx("init", str(root), "--domain", "s", "--standard", "odcs", "--force")
    assert again.exit_code == 0, again.output
    assert {"ossie", "odcs"} <= set(profile(root))


def test_add_lays_out_a_domain_without_an_explicit_path(tmp_path):
    root = make(tmp_path)
    cfg = root / "ctx.yaml"
    cfg.write_text(cfg.read_text().replace("    path: domains/revenue\n", ""))
    assert "path:" not in yaml.safe_load(cfg.read_text())["domains"]["revenue"]
    assert ctx("standards", "add", "ossie", "-C", str(root)).exit_code == 0
    assert (root / "domains/revenue/semantic/.gitkeep").is_file()


def test_remove_counts_only_the_standards_folders_and_notes_an_edited_agents_md(
    tmp_path,
):
    root = make(tmp_path, "ossie")
    (root / "domains/revenue/semantic/m.yaml").write_text("name: m\n")
    (root / "domains/revenue/guides/semantic").mkdir(parents=True)
    (root / "domains/revenue/guides/semantic/x.yaml").write_text("x: 1\n")
    (root / "AGENTS.md").write_text("# Ours\n")
    doc = json.loads(
        ctx("standards", "remove", "ossie", "-C", str(root), "--json").output
    )
    assert doc["left"] == ["domains/revenue/semantic/m.yaml"]
    assert any("AGENTS.md" in n for n in doc["notes"])


def test_set_pin_keeps_a_comment_on_the_pin_line():
    text = CTX.replace(
        "  rdf: false  # off for now\n", "  rdf: false  # waiting on legal\n"
    )
    out = rs.set_pin(text, "rdf", "1.1")
    assert "  rdf: '1.1'  # waiting on legal" in out


@pytest.mark.parametrize(
    "agents_md, refreshed",
    [
        (None, False),  # as ctx init wrote it
        (
            "{fresh}\nAn older line ctx no longer writes.\n",
            True,
        ),  # ctx wrote it, an older build
        (
            "# Agents\n\nThis repo follows the Context-as-Code profile (v0.8).\n",
            True,
        ),  # the old wording
        ("# Ours\n", False),  # the team's own
    ],
)
def test_status_flags_the_agents_md_that_upgrade_refreshes(
    tmp_path, agents_md, refreshed
):
    root = make(tmp_path)
    fresh = (root / "AGENTS.md").read_text()
    if agents_md is not None:
        (root / "AGENTS.md").write_text(agents_md.replace("{fresh}", fresh))
    flagged = any(s.startswith("AGENTS.md") for s in status._tooling(root, ""))
    assert flagged == refreshed
    assert ("AGENTS.md" in migrate._tooling(root, "")) == refreshed
    if refreshed:
        assert (root / "AGENTS.md").read_text() == fresh
        assert not any(s.startswith("AGENTS.md") for s in status._tooling(root, ""))
