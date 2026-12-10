# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ctx.yaml `deploy` on the datahub target: a new repo's merges only dry-run until the team sets `deploy: merge`."""

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from test_lifecycle import _cli_repo, _commit, _deploy_cli, _git, page

from datahub_context import deploy as dp
from datahub_context import deploy_mode as dm
from datahub_context import integrations, migrate, scaffold
from datahub_context import lifecycle as lc
from datahub_context.cli import main

GUIDE = "shared/guides/mau.md"
OWNED = 'owners: ["TODO(owner)", "@example-org/analytics", "ana@example.com"]\n'


def _set_deploy(root: Path, value: str | None) -> None:
    """The datahub target with `deploy: <value>` (None: without the key), committed."""
    target = "datahub: {okf: true" + (f", deploy: {value}" if value else "") + "}"
    (root / "ctx.yaml").write_text(f"project: t\npublish:\n  targets:\n  - {target}\n")
    _commit(root, page(extra=OWNED), f"deploy {value}")


@pytest.fixture
def recipes(monkeypatch) -> list:
    """Each ingestion recipe ctx deploy builds: its sink says whether the run writes to DataHub."""
    seen: list = []
    real = dp.recipe

    def capture(**kw):
        rec = real(**kw)
        seen.append(rec)
        return rec

    monkeypatch.setattr(dp, "recipe", capture)
    return seen


# ---------------------------------------------------------------- the setting


def test_init_writes_dry_run_and_says_how_to_publish():
    text = scaffold.ctx_yaml(scaffold.InitOptions(project="p", domains=[]))
    assert f"      deploy: dry_run  # {dm.INIT_COMMENT}\n" in text
    target = dp.datahub_target(yaml.safe_load(text))
    assert dm.mode(target) == dm.DRY_RUN and "merge" in dm.INIT_COMMENT


@pytest.mark.parametrize(
    ("target", "mode"),
    [
        (None, dm.MERGE),
        ({}, dm.MERGE),  # the bare string `datahub`
        ({"okf": True}, dm.MERGE),  # a repo from before the setting keeps publishing
        ({"deploy": "merge"}, dm.MERGE),
        ({"deploy": "dry_run"}, dm.DRY_RUN),
    ],
)
def test_an_absent_setting_means_merge(target, mode):
    assert dm.mode(target) == mode and dm.problems(target) == []


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ("release", "release is not supported yet; use dry_run or merge"),
        ("publish", "must be dry_run or merge, not 'publish'"),
        ("true", "must be dry_run or merge, not True"),
    ],
)
def test_check_rejects_release_and_unknown_values(tmp_path, value, says):
    root = _cli_repo(tmp_path)
    _set_deploy(root, value)
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json"])
    found = [f for f in json.loads(r.stdout)["findings"] if f["rule"] == "DPL002"]
    assert r.exit_code == 1 and [f["message"] for f in found] == [
        f"publish.targets.datahub.deploy: {says}"
    ]
    # ctx deploy refuses it before reading DataHub.
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--on-merge"])
    assert r.exit_code == 2 and says in r.output


# ---------------------------------------------------------------- the workflow


def test_the_deploy_workflow_asks_ctx_what_a_merge_does():
    text = scaffold.build(scaffold.InitOptions(project="p", domains=[]))[
        ".github/workflows/ctx-deploy.yml"
    ]
    inputs = yaml.safe_load(text)[True]["workflow_dispatch"]["inputs"]
    assert inputs["publish"] == {
        "description": "Publish to DataHub (not just a dry run)",
        "required": False,
        "default": False,
        "type": "boolean",
    }
    assert {"max_retire", "keep"} <= set(inputs)
    # A merge follows the setting (--on-merge); a hand run publishes only with `publish` checked.
    assert (
        "PUBLISH: ${{ inputs.publish }}" in text
        and "EVENT: ${{ github.event_name }}" in text
    )
    assert (
        'if [ "$EVENT" != "workflow_dispatch" ]; then\n            args+=(--on-merge)\n'
        '          elif [ "$PUBLISH" != "true" ]; then\n            args+=(--dry-run)'
        in text
    )
    embedded = scaffold.build(
        scaffold.InitOptions(project="p", domains=[], embedded=True)
    )[".github/workflows/ctx-deploy.yml"]
    assert "--root context" in embedded and "args+=(--on-merge)" in embedded


def test_a_merge_under_dry_run_writes_nothing_and_summarizes(
    monkeypatch, tmp_path, recipes
):
    root = _cli_repo(tmp_path)
    _set_deploy(root, "dry_run")
    summary = tmp_path / "summary.md"
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)}
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--on-merge", env=env)
    assert r.exit_code == 0, r.output
    # The sink is a local file: nothing reaches DataHub, and the stateful cleanup's state does not move.
    assert recipes[-1]["sink"]["type"] == "file"
    assert recipes[-1]["source"]["config"]["stateful_ingestion"] == {"enabled": False}
    assert "would publish" in r.output and r.output.rstrip().endswith(dm.NOT_PUBLISHED)
    text = summary.read_text()
    # A placeholder names no owner, so the Owners cell leaves it out; the note below names the page.
    assert f"| `{GUIDE}` | MAU |" in text
    assert "1 page(s) still name a TODO owner" in text and f"`{GUIDE}`" in text
    assert "`@example-org/analytics`" in text.split("### Needs a look")[1]
    assert "`ana@example.com`" not in text.split("### Needs a look")[1]
    assert text.rstrip().endswith(
        "Not published: `deploy` is `dry_run`. When this looks right, set `deploy: merge` in ctx.yaml."
    )
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--on-merge", "--json", env=env)
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["dry_run"] and doc["published"] is False
    assert doc["deploy_mode"] == "dry_run" and doc["next"] == []
    assert (
        doc["todo"][0]["path"] == "ctx.yaml"
        and "deploy: merge" in doc["todo"][0]["detail"]
    )


def test_publish_checked_deploys_whatever_the_setting(monkeypatch, tmp_path, recipes):
    root = _cli_repo(tmp_path)
    _set_deploy(root, "dry_run")
    # The workflow with `publish` checked runs ctx deploy without --on-merge, as a person does by hand.
    r = _deploy_cli(
        monkeypatch, root, lc.Report(), "--json", env={"HOME": str(tmp_path)}
    )
    assert r.exit_code == 0, r.output
    assert recipes[-1]["sink"]["type"] == "datahub-rest"
    # Written synchronously, so a read right after the deploy sees what it published.
    assert recipes[-1]["sink"]["config"]["mode"] == "SYNC"
    doc = json.loads(r.stdout)
    assert doc["published"] is True and doc["deploy_mode"] == "dry_run"
    assert dm.HAND_RUN_NOTE in r.stderr


@pytest.mark.parametrize("value", [None, "merge"])
def test_a_merge_publishes_under_merge_or_no_setting(
    monkeypatch, tmp_path, recipes, value
):
    root = _cli_repo(tmp_path)
    _set_deploy(root, value)
    summary = tmp_path / "summary.md"
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)}
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--on-merge", "--json", env=env)
    assert r.exit_code == 0, r.output
    assert recipes[-1]["sink"]["type"] == "datahub-rest"
    doc = json.loads(r.stdout)
    assert doc["published"] is True and doc["deploy_mode"] == "merge"
    # A publish writes its job summary too: what it published.
    assert summary.read_text().startswith("## ctx deploy: published ")
    assert dm.HAND_RUN_NOTE not in r.stderr


def test_a_merge_under_dry_run_before_the_secrets_are_set_still_passes(
    monkeypatch, tmp_path
):
    pytest.importorskip("datahub.ingestion.run.pipeline")
    root = _cli_repo(tmp_path)
    _set_deploy(root, "dry_run")

    def no_credentials(*_a):
        raise RuntimeError("no DATAHUB_GMS_URL")

    monkeypatch.setattr(integrations, "datahub_credentials", no_credentials)
    summary = tmp_path / "summary.md"
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)}
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--on-merge"], env=env)
    assert r.exit_code == 0, r.output
    text = summary.read_text()
    assert f"`{GUIDE}`" in text and "DataHub was not read" in text
    assert text.rstrip().endswith(dm.NOT_PUBLISHED)
    # Asked to publish, it needs the credentials as before.
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root)], env=env)
    assert r.exit_code == 3


def test_the_drift_check_under_dry_run_has_nothing_to_compare(tmp_path):
    root = _cli_repo(tmp_path)
    _set_deploy(root, "dry_run")
    # No credentials and no DataHub: it never reads one, so the hourly issue is never opened.
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--check"])
    assert r.exit_code == 0 and dm.NOTHING_TO_COMPARE in r.output
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--check", "--json"])
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["check"] and doc["published"] is False
    assert doc["deploy_mode"] == "dry_run" and doc["warning"] == dm.NOTHING_TO_COMPARE


def test_job_summary_lists_pages_owners_and_ends_with_the_closing_line():
    pages = [
        {"path": "a.md", "title": "A | B", "owners": []},
        {"path": "b.md", "title": "B", "owners": ["TODO(owner)"]},
    ]
    text = dm.job_summary(
        "example-org/analytics",
        "0123456789abcdef",
        pages,
        no_identity=[],
        held={"b.md": "status is draft"},
        unresolved=["table:db.s.accounts"],
        warnings=["the token cannot do this: x"],
        closing=dm.NOT_PUBLISHED,
    )
    assert "dry run of example-org/analytics@0123456789" in text
    assert "| `a.md` | A \\| B | none |" in text
    assert "1 page(s) have no owners: `a.md`" in text
    assert "`b.md` (status is draft)" in text and "`table:db.s.accounts`" in text
    assert "- the token cannot do this: x" in text
    assert text.endswith(dm.NOT_PUBLISHED + "\n")


def test_the_evals_heading_counts_evals_not_lines():
    """A rehearsal's summary said "Evals (6)" for 3 evals: each was created or updated, then given owners."""
    lines = [
        "would create eval:nested_fields_count",
        "would update eval:weekly_usd_revenue (urn:li:eval:85a42edb): marker-only update",
        "would update eval:yesterday_revenue (urn:li:eval:175ee7c7): marker-only update",
        "would add owners to eval:nested_fields_count: urn:li:corpuser:ana",
        "would add owners to eval:weekly_usd_revenue: urn:li:corpuser:ana",
        "would add owners to eval:yesterday_revenue: urn:li:corpuser:ana",
    ]
    text = dm.job_summary(
        "example-org/analytics",
        "0123456789abcdef",
        [],
        no_identity=[],
        held={},
        unresolved=[],
        warnings=[],
        closing=dm.NOT_PUBLISHED,
        evals=lines,
    )
    assert "### Evals (3)" in text
    assert all(f"- {line}" in text for line in lines)
    assert (
        dm.eval_count(
            ["would retire urn:li:eval:gone (eval:gone: removed from the repo)"]
        )
        == 1
    )


# ---------------------------------------------------------------- status and upgrade


def test_status_says_merges_only_dry_run(tmp_path):
    root = _cli_repo(tmp_path)
    _set_deploy(root, "dry_run")
    r = CliRunner().invoke(main, ["status", "-C", str(root)])
    assert f"dry_run: {dm.STATUS_NOTE}" in r.output
    doc = json.loads(
        CliRunner().invoke(main, ["status", "-C", str(root), "--json"]).stdout
    )
    assert doc["deploy_mode"] == "dry_run"
    _set_deploy(root, None)
    doc = json.loads(
        CliRunner().invoke(main, ["status", "-C", str(root), "--json"]).stdout
    )
    assert doc["deploy_mode"] == "merge"
    assert not [t for t in doc["todo"] if "dry_run" in t["detail"]]


OLD_CFG = """project: t
publish:
  targets:
  - datahub:  # where the pages go
      okf: true   # DataHub 2.4.4 or later
      drift_check: false
rules: {}
"""


def test_upgrade_makes_merge_visible_keeping_comments():
    new = migrate.upgraded_ctx_yaml(OLD_CFG)
    assert f"      deploy: merge  # {dm.UPGRADE_COMMENT}\n" in new
    assert "  - datahub:  # where the pages go\n" in new
    assert "      okf: true   # DataHub 2.4.4 or later\n" in new
    cfg = yaml.safe_load(new)
    assert dp.datahub_target(cfg) == {
        "okf": True,
        "drift_check": False,
        "deploy": "merge",
    }
    # Idempotent, and what the repo already meant: absent was merge.
    assert migrate.upgraded_ctx_yaml(new) == new
    assert dm.mode(dp.datahub_target(yaml.safe_load(OLD_CFG))) == dm.mode(
        dp.datahub_target(cfg)
    )


@pytest.mark.parametrize(
    "targets",
    [
        "  targets: [datahub]\n",
        "  targets:\n  - datahub\n",
        "  targets:\n  - datahub: {okf: true}\n",
    ],
)
def test_upgrade_writes_merge_in_each_target_form(targets):
    new = migrate.upgraded_ctx_yaml(f"project: t\npublish:\n{targets}rules: {{}}\n")
    target = dp.datahub_target(yaml.safe_load(new))
    # A flow list ctx cannot edit by line is left as it is: absent still means merge.
    assert target is not None and dm.mode(target) == dm.MERGE
    if "[datahub]" not in targets:
        assert target["deploy"] == "merge"


def test_upgrade_leaves_a_dry_run_repo_alone(tmp_path, monkeypatch):
    for k in (
        "GIT_AUTHOR",
        "GIT_COMMITTER",
    ):  # ctx init commits; CI runners have no git identity
        monkeypatch.setenv(f"{k}_NAME", "t")
        monkeypatch.setenv(f"{k}_EMAIL", "t@example.com")
    path = tmp_path / "repo"
    r = CliRunner().invoke(main, ["init", str(path), "--domain", "finance"])
    assert r.exit_code == 0, r.output
    assert "note: merges to main only dry-run (deploy: dry_run in ctx.yaml)" in r.output
    before = (path / "ctx.yaml").read_text()
    assert "deploy: dry_run" in before
    r = CliRunner().invoke(main, ["upgrade", "-C", str(path), "--dry-run", "--json"])
    assert json.loads(r.stdout)["changed"] == []
    # A repo from before the setting gets deploy: merge, and its workflow gets the publish input.
    (path / "ctx.yaml").write_text(
        before.replace(f"      deploy: dry_run  # {dm.INIT_COMMENT}\n", "")
    )
    wf = path / ".github/workflows/ctx-deploy.yml"
    wf.write_text(wf.read_text().replace("      publish:\n", "      old_publish:\n"))
    _git(
        path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "older ctx"
    )
    r = CliRunner().invoke(main, ["upgrade", "-C", str(path)])
    assert r.exit_code == 0, r.output
    cfg = yaml.safe_load((path / "ctx.yaml").read_text())
    assert dm.mode(dp.datahub_target(cfg)) == dm.MERGE
    assert dp.datahub_target(cfg)["deploy"] == "merge"
    assert "      publish:\n" in wf.read_text()
    r = CliRunner().invoke(main, ["upgrade", "-C", str(path), "--dry-run", "--json"])
    assert json.loads(r.stdout)["changed"] == []


# ---------------------------------------------------------------- review fixes


def test_published_is_false_when_the_deploy_failed_before_writing(
    monkeypatch, tmp_path
):
    root = _cli_repo(tmp_path)
    _set_deploy(root, "merge")
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        page_refused=lambda record: "HTTP 500",
        env={"HOME": str(tmp_path)},
    )
    doc = json.loads(r.stdout)
    assert r.exit_code == 1 and not doc["ok"]
    assert doc["report"]["records_written"] == 0 and doc["published"] is False


def test_a_hand_run_dry_run_in_ci_before_the_secrets_are_set_passes(
    monkeypatch, tmp_path
):
    """The workflow run by hand with `publish` unchecked passes --dry-run: before the secrets are set it lists the
    pages from the repo alone, as a merge does."""
    pytest.importorskip("datahub.ingestion.run.pipeline")
    root = _cli_repo(tmp_path)
    _set_deploy(root, "merge")

    def no_credentials(*_a):
        raise RuntimeError("no DATAHUB_GMS_URL")

    monkeypatch.setattr(integrations, "datahub_credentials", no_credentials)
    summary = tmp_path / "summary.md"
    env = {
        "HOME": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_ACTIONS": "true",
    }
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--dry-run"], env=env)
    assert r.exit_code == 0, r.output
    text = summary.read_text()
    assert f"`{GUIDE}`" in text and "DataHub was not read" in text
    assert text.rstrip().endswith(dm.EXPLICIT_DRY_RUN)
    r = CliRunner().invoke(
        main, ["deploy", "--repo", str(root), "--dry-run", "--json"], env=env
    )
    doc = json.loads(r.stdout)
    assert doc["ok"] and doc["dry_run"] and doc["published"] is False
    # At a terminal, a dry run without credentials still says so (exit 3); so does a check, in CI too.
    local = {**env, "GITHUB_ACTIONS": ""}
    r = CliRunner().invoke(
        main, ["deploy", "--repo", str(root), "--dry-run"], env=local
    )
    assert r.exit_code == 3
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--check"], env=env)
    assert r.exit_code == 3


def test_the_hand_run_inputs_say_publish_must_be_checked():
    text = scaffold.build(scaffold.InitOptions(project="p", domains=[]))[
        ".github/workflows/ctx-deploy.yml"
    ]
    inputs = yaml.safe_load(text)[True]["workflow_dispatch"]["inputs"]
    assert (
        "publishes only with `publish` checked" in inputs["max_retire"]["description"]
    )


def test_the_drift_workflow_leaves_the_issue_alone_under_dry_run():
    text = scaffold.build(scaffold.InitOptions(project="p", domains=[]))[
        ".github/workflows/ctx-drift.yml"
    ]
    steps = yaml.safe_load(text)["jobs"]["ctx-drift"]["steps"]
    check = next(s for s in steps if s.get("id") == "check")
    # It knows ctx compared nothing by the line ctx prints, and neither opens nor closes the issue then.
    assert f'grep -qF "{dm.NOTHING_TO_COMPARE}"' in check["run"]
    assert 'echo "skipped=true" >> "$GITHUB_OUTPUT"' in check["run"]
    track = next(s for s in steps if s.get("name") == "Track it in one issue")
    assert "steps.check.outputs.skipped != 'true'" in track["if"]
    # A skipped check exits 0, so the failing step does not run either: the hourly job stays green.
    fail = next(
        s for s in steps if s.get("name") == "Fail on a check that could not run"
    )
    assert "steps.check.outputs.code != '0'" in fail["if"]


@pytest.mark.parametrize("value", ["release", "publish"])
def test_status_says_an_invalid_setting_is_invalid(tmp_path, value):
    root = _cli_repo(tmp_path)
    _set_deploy(root, value)
    r = CliRunner().invoke(main, ["status", "-C", str(root)])
    assert f"invalid: deploy: {value} in ctx.yaml" in r.output and "DPL002" in r.output
    assert "merges to main publish" not in r.output
    doc = json.loads(
        CliRunner().invoke(main, ["status", "-C", str(root), "--json"]).stdout
    )
    assert doc["deploy_mode"] == value
    assert dm.mode({"deploy": value}) == value and not dm.valid(value)
    assert dm.mode({}) == dm.MERGE and dm.valid(dm.mode(None))


TARGET_FORMS = [
    "  - datahub\n",
    "  - datahub: {okf: true}\n",
    "  - datahub: {okf: true}  # where the pages go\n",
    "  - datahub:\n      okf: true\n",
]


@pytest.mark.parametrize("target", TARGET_FORMS)
def test_upgrade_writes_both_deploy_and_evals_in_each_target_form(tmp_path, target):
    """ctx upgrade's two edits on the datahub target, `deploy: merge` and then `evals: false` (a repo with evals
    imported from DataHub), both land whatever form the target is in, and the review note says what was written."""
    root = _cli_repo(tmp_path)
    (root / "ctx.yaml").write_text(
        f"project: t\npublish:\n  targets:\n{target}rules: {{}}\n"
    )
    (root / "shared/evals").mkdir(parents=True, exist_ok=True)
    (root / "shared/evals/owner.yaml").write_text(
        "id: eval:owner\ntier: candidate\ngrading: answer\nquestion: Who owns accounts?\n"
        "reference_answer: The analytics team.\nprovenance: {datahub: 'urn:li:eval:abc'}\n"
    )
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "old")
    preview = json.loads(
        CliRunner()
        .invoke(main, ["upgrade", "-C", str(root), "--dry-run", "--json"])
        .stdout
    )
    r = CliRunner().invoke(main, ["upgrade", "-C", str(root), "--json"])
    doc = json.loads(r.stdout)
    assert r.exit_code == 0, r.output
    got = dp.datahub_target(yaml.safe_load((root / "ctx.yaml").read_text()))
    assert got is not None
    assert got["deploy"] == "merge" and got["evals"] is False
    assert {k: v for k, v in got.items() if k not in ("deploy", "evals")} == (
        {"okf": True} if "okf" in target else {}
    )
    if "# where the pages go" in target:
        assert "# where the pages go;" in (root / "ctx.yaml").read_text()
    evals_todo = [t["detail"] for t in doc["todo"] if "evals" in t["detail"]]
    assert len(evals_todo) == 1 and evals_todo[0].startswith(
        "1 evals were imported from DataHub (provenance.datahub): set `evals: false`"
    )
    # The dry run said the same thing it then did.
    assert [t for t in preview["todo"] if "evals" in t["detail"]] == [
        t for t in doc["todo"] if "evals" in t["detail"]
    ]
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "up")
    again = json.loads(
        CliRunner()
        .invoke(main, ["upgrade", "-C", str(root), "--dry-run", "--json"])
        .stdout
    )
    assert "ctx.yaml" not in again["changed"]
    assert not [t for t in again["todo"] if "evals" in t["detail"]]


@pytest.mark.parametrize("target", TARGET_FORMS)
def test_the_target_editor_applies_both_settings_in_either_order(target):
    text = f"project: t\npublish:\n  targets:\n{target}rules: {{}}\n"
    for first, second in (
        (("deploy", "merge", "a"), ("evals", "false", "b")),
        (("evals", "false", "b"), ("deploy", "merge", "a")),
    ):
        once = migrate._with_target_setting(text, *first)
        assert once is not None
        twice = migrate._with_target_setting(once, *second)
        assert twice is not None, once
        cfg = yaml.safe_load(twice)
        assert cfg["rules"] == {}
        target_cfg = dp.datahub_target(cfg)
        assert target_cfg is not None
        assert target_cfg["deploy"] == "merge" and target_cfg["evals"] is False


@pytest.mark.parametrize("settings", ["[a, b]", "release", "\n    - a\n    - b"])
def test_upgrade_leaves_a_target_that_is_not_a_mapping_to_ctx_check(tmp_path, settings):
    root = _cli_repo(tmp_path)
    cfg = f"project: t\npublish:\n  targets:\n  - datahub: {settings}\n"
    (root / "ctx.yaml").write_text(cfg)
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "x")
    r = CliRunner().invoke(main, ["upgrade", "-C", str(root), "--json"])
    assert r.exit_code == 0, r.output
    # The target is left as it is; upgrade only adds what this ctx.yaml lacked (a profile above, a repo id below).
    after = (root / "ctx.yaml").read_text()
    assert cfg in after and after.startswith("profile:\n")
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json"])
    found = [f for f in json.loads(r.stdout)["findings"] if f["rule"] == "DPL002"]
    assert r.exit_code == 1 and [f["message"] for f in found] == [dm.NOT_A_MAPPING]
    # ctx status reads it without a traceback, and ctx deploy stops with a usage error.
    assert CliRunner().invoke(main, ["status", "-C", str(root)]).exception is None
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root)])
    assert r.exit_code == 2 and dm.NOT_A_MAPPING in r.output


def test_status_says_ctx_yaml_is_stale_for_the_deploy_setting(tmp_path):
    root = _cli_repo(tmp_path)
    _set_deploy(root, None)
    doc = json.loads(
        CliRunner().invoke(main, ["status", "-C", str(root), "--json"]).stdout
    )
    stale = [s for s in doc["tooling"]["stale"] if s.startswith("ctx.yaml")]
    assert stale and "deploy: merge written on the datahub target" in stale[0]


@pytest.mark.parametrize("value", ["dry_run", "merge"])
def test_too_many_copies_warns_a_dry_run_merge_and_stops_a_publish(
    monkeypatch, tmp_path, recipes, value
):
    """A merge under dry_run unpublishes nothing, so the --max-retire limit is the first publish's: it warns."""
    from types import SimpleNamespace

    from datahub_context import retire as rt

    root = _cli_repo(tmp_path)
    _set_deploy(root, value)
    copies = [f"urn:li:document:copy-{i}" for i in range(30)]
    monkeypatch.setattr(
        rt, "plan", lambda *a, **k: SimpleNamespace(copies=copies, errors=[])
    )
    monkeypatch.setattr(rt, "states", lambda *a, **k: {})
    monkeypatch.setattr(rt, "to_unpublish", lambda *a, **k: copies)
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md")}
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--on-merge", "--json", env=env)
    if value == "merge":
        assert r.exit_code == 1 and "above --max-retire 25" in r.output
        return
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["published"] is False
    assert "the first publish would unpublish 30" in doc["warning"]
    assert (
        "the first publish would unpublish 30" in (tmp_path / "summary.md").read_text()
    )
