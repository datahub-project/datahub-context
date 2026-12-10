# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from jsonschema import Draft202012Validator

from datahub_context import integrations, output
from datahub_context.cli import main
from datahub_context.scaffold import (
    EMBEDDED_EDITS,
    InitOptions,
    build,
    embed_workflow,
    keep_team_files,
    parse_domain,
    team_file_todos,
    write,
)


def _opts(**kw):
    return InitOptions(
        project="Acme",
        domains=[parse_domain("finance:Finance"), parse_domain("growth")],
        **kw,
    )


def test_build_creates_profile_layout_and_eval_gate():
    files = build(_opts())
    cfg = yaml.safe_load(files["ctx.yaml"])
    assert set(cfg["domains"]) == {"finance", "growth"}
    assert cfg["sync"]["table_document_urn"] == "urn:li:document:context-{fqn_dashed}"
    # OKF is written out, so a new repo shows it is on (and how to turn it off).
    # A new repo's merges only dry-run until the team sets deploy: merge.
    assert cfg["publish"]["targets"] == [
        {"datahub": {"okf": True, "deploy": "dry_run"}}
    ]
    for d in ("finance", "growth"):
        assert (
            f"domains/{d}/domain.md" in files
            and f"domains/{d}/tables/.gitkeep" in files
        )
        assert (
            f"domains/{d}/guides/.gitkeep" in files
            and f"domains/{d}/decisions/.gitkeep" in files
        )
        assert f"/domains/{d}/" in files["CODEOWNERS"]
    # Each workflow and its job are named for the command they run; a new repo has no eval-gate job.
    assert ".github/workflows/eval-gate.yml" not in files
    assert list(yaml.safe_load(files[".github/workflows/ctx-test.yml"])["jobs"]) == [
        "ctx-test"
    ]
    assert list(yaml.safe_load(files[".github/workflows/ctx-check.yml"])["jobs"]) == [
        "ctx-check"
    ]
    # CI runs the evals through ctx; nothing is copied into the repo.
    assert not any(f.startswith(".github/ctx-gate/") for f in files)
    assert "ctx test --repo ." in files[".github/workflows/ctx-test.yml"]
    assert "ctx check --repo ." in files[".github/workflows/ctx-check.yml"]
    assert "--base" in files[".github/workflows/ctx-check.yml"]
    assert "'ctx:skip-evals'" in files[".github/workflows/ctx-test.yml"]
    for kind in ("routing", "decisions", "guides", "evals"):
        assert f"shared/{kind}/.gitkeep" in files
    for s in (
        "table-page",
        "domain-index",
        "eval",
        "recipe",
        "guide",
        "runbook",
        "routing",
        "decision",
    ):
        assert f"schemas/{s}.schema.json" in files


def test_ctx_test_uploads_its_run_folder_as_the_artifact_the_comment_names():
    from datahub_context.answer.report import RUN_ARTIFACT

    wf = yaml.safe_load(build(_opts())[".github/workflows/ctx-test.yml"])
    step = next(
        s for s in wf["jobs"]["ctx-test"]["steps"] if s.get("name") == "Upload results"
    )
    assert step["uses"].startswith("actions/upload-artifact@") and step[
        "if"
    ].startswith("always()")
    assert step["with"]["name"] == RUN_ARTIFACT and step["with"]["retention-days"] == 14
    assert "${{ runner.temp }}/gate/" in step["with"]["path"]


def test_embedded_puts_context_under_context_dir_and_points_the_gate_there():
    files = build(_opts(embedded=True))
    assert "context/ctx.yaml" in files and "context/domains/finance/domain.md" in files
    wf = files[".github/workflows/ctx-test.yml"]
    assert '"context/**"' in wf and "--root context" in wf
    assert (
        "ctx check --repo . --root context" in files[".github/workflows/ctx-check.yml"]
    )
    assert ".github/CODEOWNERS" in files


def _ctx_commands(workflow: str) -> list[str]:
    """Every ctx command a workflow's steps run, continuation lines joined."""
    out = []
    for job in yaml.safe_load(workflow)["jobs"].values():
        for step in job.get("steps") or []:
            script = re.sub(r"\\\n\s*", " ", step.get("run") or "")
            out += [
                ln.strip() for ln in script.splitlines() if re.match(r"\s*ctx ", ln)
            ]
    return out


def test_every_ctx_command_in_an_embedded_workflow_runs_at_context():
    files = build(_opts(embedded=True))
    workflows = {
        p.rsplit("/", 1)[1]: t
        for p, t in files.items()
        if p.startswith(".github/workflows/")
    }
    # A workflow added to the templates needs its embedded edits too.
    assert set(workflows) == set(EMBEDDED_EDITS)
    for name, text in workflows.items():
        commands = [c for c in _ctx_commands(text) if not c.startswith("ctx plugins")]
        assert commands, name
        for command in commands:
            assert "--root context" in command, (name, command)
    standalone = build(_opts())
    for name in EMBEDDED_EDITS:
        assert "--root" not in standalone[f".github/workflows/{name}"]
    # The evals and the deploy run only when context changes; ctx check runs on every PR (a model change can
    # break a page's table links).
    for name in ("ctx-test.yml", "ctx-deploy.yml"):
        on = yaml.safe_load(workflows[name])[True]
        event = on.get("pull_request") or on.get("push")
        assert "context/**" in event["paths"], name
        assert "**" not in event["paths"], name
    assert "paths" not in (
        yaml.safe_load(workflows["ctx-check.yml"])[True]["pull_request"] or {}
    )


def test_a_template_the_embedded_edits_no_longer_match_fails_the_build():
    with pytest.raises(ValueError, match="workflow template changed"):
        embed_workflow("run: ctx check --repo=.\n", EMBEDDED_EDITS["ctx-check.yml"])


@pytest.mark.skipif(
    not shutil.which("actionlint"), reason="actionlint is not installed"
)
@pytest.mark.parametrize("embedded", [False, True])
def test_the_workflows_pass_actionlint(tmp_path: Path, embedded: bool):
    files = build(_opts(embedded=embedded))
    paths = []
    for rel, text in files.items():
        if rel.startswith(".github/workflows/"):
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / rel).write_text(text)
            paths.append(rel)
    # shellcheck's info-level notes (tr ranges for an ASCII host name) are not errors.
    run = subprocess.run(
        ["actionlint", "-shellcheck=", *paths],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, run.stdout + run.stderr


@pytest.mark.parametrize(
    "existing", [".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"]
)
def test_an_existing_codeowners_anywhere_github_reads_it_is_kept(
    tmp_path: Path, existing: str
):
    """GitHub reads the first CODEOWNERS it finds (.github/, the root, docs/): writing .github/CODEOWNERS next
    to a data repo's root CODEOWNERS would replace its review routing."""
    (tmp_path / existing).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / existing).write_text("* @data-team\n")
    files = build(_opts(embedded=True))
    todo = keep_team_files(tmp_path, files)
    assert not any(p.endswith("CODEOWNERS") for p in files)
    assert (
        todo[0]
        == f"todo: add these lines to {existing} (it exists, so ctx left it alone):"
    )
    assert "  /context/domains/finance/ @TODO/finance-owners" in todo


def test_claude_md_and_pre_commit_are_kept_and_say_what_to_add(tmp_path: Path):
    (tmp_path / "CLAUDE.md").write_text("# Ours\n")
    (tmp_path / ".pre-commit-config.yaml").write_text("repos: []\n")
    files = build(_opts(embedded=True))
    todo = keep_team_files(tmp_path, files)
    assert "CLAUDE.md" not in files and ".pre-commit-config.yaml" not in files
    assert todo[0].endswith(": @context/AGENTS.md")
    assert any("ctx check --changed" in t for t in todo)
    # Already importing AGENTS.md: nothing to add.
    (tmp_path / "CLAUDE.md").write_text("# Ours\n@context/AGENTS.md\n")
    files = build(_opts(embedded=True))
    assert not any("CLAUDE.md" in t for t in keep_team_files(tmp_path, files))


def test_write_refuses_to_overwrite_without_force(tmp_path: Path):
    files = build(_opts())
    write(tmp_path, files)
    with pytest.raises(FileExistsError):
        write(tmp_path, files)
    write(tmp_path, files, force=True)


def test_parse_domain():
    assert parse_domain("project_ops:Project Ops").slug == "project_ops"
    assert parse_domain("Fraud & Integrity").slug == "fraud_and_integrity"


def test_cli_dry_run_changes_nothing(tmp_path: Path):
    target = tmp_path / "repo"
    r = CliRunner().invoke(
        main,
        [
            "init",
            str(target),
            "--domain",
            "finance",
            "--github",
            "acme/context",
            "--protect",
            "--dry-run",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Would: create private GitHub repo acme/context" in r.output
    assert not target.exists()


def test_cli_requires_github_for_secrets_and_protection(tmp_path: Path):
    r = CliRunner().invoke(main, ["init", str(tmp_path), "--protect", "--dry-run"])
    assert r.exit_code != 0


def test_datahub_domains_skips_nested_domains(monkeypatch):
    page = {
        "data": {
            "listDomains": {
                "total": 2,
                "domains": [
                    {
                        "urn": "urn:li:domain:a",
                        "properties": {"name": "Finance"},
                        "parentDomains": {"count": 0},
                        "ownership": {"owners": [{"owner": {"username": "jdoe"}}]},
                    },
                    {
                        "urn": "urn:li:domain:b",
                        "properties": {"name": "Billing"},
                        "parentDomains": {"count": 1},
                    },
                ],
            }
        }
    }

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return page

    monkeypatch.setattr(integrations.requests, "post", lambda *a, **k: R())
    doms = integrations.datahub_domains("https://acme.example.com/gms", "t")
    assert [(d.slug, d.owners) for d in doms] == [("finance", ["jdoe"])]


@pytest.mark.parametrize("embedded", [False, True])
def test_init_ships_the_import_skill_at_the_git_root(embedded):
    files = build(_opts(embedded=embedded))
    skill = files[".claude/skills/ctx-import/SKILL.md"]
    front = yaml.safe_load(skill.split("---")[1])
    assert front["name"] == "ctx-import" and front["description"]
    agents = files["context/AGENTS.md" if embedded else "AGENTS.md"]
    assert ".claude/skills/ctx-import/SKILL.md" in agents


def test_init_links_tables_only_when_told_the_platform():
    cfg_text = build(_opts())["ctx.yaml"]
    # Without a platform the template is shown, commented out, so the gap is visible in the file.
    assert "table_dataset_urn" not in yaml.safe_load(cfg_text)["sync"]
    assert (
        "# table_dataset_urn: urn:li:dataset:(urn:li:dataPlatform:<platform>,{fqn},PROD)"
        in cfg_text
    )
    opts = _opts()
    opts.table_platform = "snowflake"
    cfg = yaml.safe_load(build(opts)["ctx.yaml"])
    assert (
        cfg["sync"]["table_dataset_urn"]
        == "urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)"
    )


def test_cli_table_platform(tmp_path: Path, monkeypatch):
    # ctx init commits; CI has no git identity.
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@example.com")
    r = CliRunner().invoke(
        main,
        [
            "init",
            str(tmp_path / "a"),
            "--domain",
            "growth",
            "--table-platform",
            "bigquery",
        ],
    )
    assert r.exit_code == 0, r.output
    cfg = yaml.safe_load((tmp_path / "a/ctx.yaml").read_text())
    assert "dataPlatform:bigquery,{fqn}" in cfg["sync"]["table_dataset_urn"]
    assert "sync.table_dataset_urn" not in r.output
    r = CliRunner().invoke(main, ["init", str(tmp_path / "b"), "--domain", "growth"])
    assert "sync.table_dataset_urn" in r.output


PLAN_LIMIT_403 = "gh: Upgrade to GitHub Pro or make this repository public to enable this feature. (HTTP 403)"
REPO = "example-org/analytics"
GMS = "https://datahub.example.com/gms"
GET_PROTECTION = f"api repos/{REPO}/branches/main/protection"  # a GET: no -X between api and the path
PUT_PROTECTION = f"-X PUT repos/{REPO}/branches/main/protection"
INIT_SCHEMA = Draft202012Validator(output.envelope_schema("init"))
REAL_RUN = integrations._run


class FakeGh:
    """integrations._run with real git and a fake gh. `gh repo create` makes a local bare repo (served for
    https://github.com/<owner>/<name> through url.insteadOf) and adds it as origin. `fail` maps a substring of a
    call to gh's stderr; `answers` maps one to its stdout."""

    def __init__(self, remotes: Path):
        self.remotes = remotes
        self.calls: list[list[str]] = []
        self.fail: dict[str, str] = {}
        self.answers: dict[str, str] = {}

    def bare(self, repo: str = REPO) -> Path:
        path = self.remotes / f"{repo}.git"
        if not path.exists():
            subprocess.run(
                ["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True
            )
        return path

    def __call__(self, cmd, cwd=None, input_text=None):
        self.calls.append(cmd)
        joined = " ".join(cmd)
        for key, stderr in self.fail.items():
            if key in joined:
                raise RuntimeError(f"`{' '.join(cmd[:3])} …` failed: {stderr}")
        if cmd[0] == "git":
            return REAL_RUN(cmd, cwd, input_text)
        if cmd[1:3] == ["repo", "create"]:
            self.bare(cmd[3])
            src = cmd[cmd.index("--source") + 1]
            REAL_RUN(
                ["git", "remote", "add", "origin", f"https://github.com/{cmd[3]}.git"],
                Path(src),
            )
            return ""
        return next((out for key, out in self.answers.items() if key in joined), "")

    def ran(self, part: str) -> bool:
        return any(part in " ".join(c) for c in self.calls)


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch):
    """Real git with an identity, GitHub as local bare repos, gh faked, no DataHub credentials."""
    for k in ("GIT_AUTHOR", "GIT_COMMITTER"):  # CI runners have no git identity
        monkeypatch.setenv(f"{k}_NAME", "t")
        monkeypatch.setenv(f"{k}_EMAIL", "t@example.com")
    remotes = tmp_path / "remotes"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remotes}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/")
    for k in ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    fake = FakeGh(remotes)
    monkeypatch.setattr(integrations, "_run", fake)
    return fake


github = fake_gh


def _init(
    tmp_path: Path,
    *extra: str,
    github: bool = True,
    protect: bool = True,
    at: str = "repo",
):
    args = ["init", str(tmp_path / at), "--domain", "finance"]
    args += ["--github", REPO] if github else []
    args += ["--protect"] if protect else []
    return CliRunner().invoke(main, [*args, *extra])


def _envelope(r) -> dict:
    doc = json.loads(
        r.stdout
    )  # progress and warnings go to stderr: stdout is one envelope
    INIT_SCHEMA.validate(doc)
    return doc


def _git(cwd: Path, *a: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *a], capture_output=True, text=True, check=True
    ).stdout.strip()


def _refs(bare: Path) -> str:
    return _git(bare, "for-each-ref")


def _with_datahub(
    monkeypatch,
    *,
    cloud: bool | None = True,
    doctor: str = "ok",
    actor: str = "urn:li:corpuser:service_1",
    account: str | None = "service_account",
):
    """DataHub credentials, a tenant index (Cloud or not) and a doctor report (each check `doctor`; the token is
    `actor`, `account` as deploy_token.account says), all faked."""
    monkeypatch.setenv("DATAHUB_GMS_URL", GMS)
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", "tok")
    _tenant(monkeypatch, cloud)
    _doctor_with(monkeypatch, doctor, actor=actor, account=account)


def _tenant(monkeypatch, cloud: bool | None):
    monkeypatch.setattr(
        integrations,
        "tenant_index",
        lambda *a, **k: integrations.TenantIndex(
            url="https://datahub.example.com/integrations/curator/simple/",
            cloud=cloud,
            plugins=["example-ctx-plugin"] if cloud else [],
            reason="" if cloud else "its index did not answer",
        ),
    )
    monkeypatch.setattr(integrations, "github_variables", lambda repo: {})


def _doctor_with(
    monkeypatch,
    status: str | None,
    actor: str = "urn:li:corpuser:service_1",
    account: str | None = "service_account",
):
    """_access answers every check with `status`, or raises when it is None."""
    from datahub_context import cli, doctor
    from datahub_context.plugins import AccessCheck

    def access(*a, **k):
        if status is None:
            raise ConnectionError("DataHub is unreachable")
        check = AccessCheck(
            "documents: create",
            status,
            fix="Manage Documents" if status == "missing" else "",
        )
        return doctor.Report(
            server=GMS, actor=actor, checks=[("", check)], account=account
        )

    monkeypatch.setattr(cli, "_access", access)


def _first_init_on_github(tmp_path: Path, gh) -> tuple[Path, Path]:
    """What the user whose first run hit the 403 has: ctx's commit, pushed to an origin ctx did not create."""
    bare = gh.bare()
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    repo = tmp_path / "repo"
    _git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo, bare


# ---------------------------------------------------------------- a repo init creates


def test_init_creates_the_repo_pushes_main_and_protects_it(tmp_path: Path, fake_gh):
    r = _init(tmp_path, "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    repo = tmp_path / "repo"
    assert doc["ok"] is True and doc["github"] == f"https://github.com/{REPO}"
    assert doc["push"] == {
        "created": True,
        "push": "pushed",
        "detail": None,
        "remote_main": True,
    }
    assert _git(fake_gh.bare(), "rev-parse", "main") == _git(repo, "rev-parse", "HEAD")
    assert not fake_gh.ran(
        "--push"
    )  # never gh's push, which pushes the current branch under its own name
    p = doc["protection"]
    assert p["applied"] is True and p["applied_parts"] == [
        "required_checks",
        "code_owner_review",
    ]
    assert fake_gh.ran(PUT_PROTECTION) and not fake_gh.ran(GET_PROTECTION)
    assert doc["warnings"] == [] and [t["kind"] for t in doc["todo"]] == [
        "create",
        "create",
    ]
    assert doc["next"] == [f"ctx status -C {repo.resolve()}"]


def test_init_carries_on_when_github_plan_has_no_branch_protection(
    tmp_path: Path, fake_gh
):
    fake_gh.fail = {PUT_PROTECTION: PLAN_LIMIT_403}
    r = _init(tmp_path)
    assert r.exit_code == 0, r.output
    assert r.exception is None
    assert (tmp_path / "repo" / ".github/workflows/ctx-check.yml").exists()
    assert f"Pushed main: https://github.com/{REPO}" in r.output
    assert (
        'warning: main is not protected. GitHub said: "Upgrade to GitHub Pro'
        in r.output
    )
    todo = next(
        ln for ln in r.output.splitlines() if ln.startswith("todo: Branch protection")
    )
    assert (
        "paid GitHub plan" in todo
        and "ctx-check and ctx-test" in todo
        and "review from code owners" in todo
    )
    assert "✓ ready, with warnings above" in r.output


def test_a_clean_init_says_ready_plainly(tmp_path: Path, fake_gh):
    r = _init(tmp_path)
    assert r.exit_code == 0, r.output
    assert "✓ ready\n" in r.output and "with warnings" not in r.output


def test_init_json_says_protection_was_not_applied(tmp_path: Path, fake_gh):
    fake_gh.fail = {PUT_PROTECTION: PLAN_LIMIT_403}
    r = _init(tmp_path, "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    target = str((tmp_path / "repo").resolve())
    assert doc["ok"] is True and doc["path"] == target
    p = doc["protection"]
    assert (
        p["applied"] is False
        and p["applied_parts"] == []
        and p["existing_rule"] is False
    )
    assert (
        p["plan_limit"] is True
        and p["http_status"] == 403
        and "Upgrade to GitHub Pro" in p["reason"]
    )
    assert doc["warnings"] == [f'main is not protected. GitHub said: "{p["reason"]}"']
    assert [t["kind"] for t in doc["todo"]] == ["edit", "create", "create"]
    assert "paid GitHub plan" in doc["todo"][0]["detail"]
    assert doc["next"] == [f"ctx status -C {target}"]
    assert doc["todo"][1]["detail"].endswith(
        f"ctx new guide <name> --domain finance -C {target}"
    )


def test_init_carries_on_when_github_refuses_protection_for_another_reason(
    tmp_path: Path, fake_gh
):
    fake_gh.fail = {PUT_PROTECTION: "gh: Not Found (HTTP 404)"}
    r = _init(tmp_path, "--json")
    assert r.exit_code == 0, r.output
    p = _envelope(r)["protection"]
    assert p["http_status"] == 404 and p["plan_limit"] is False
    assert "needs repo admin" in p["manual"] and "paid" not in p["manual"]


def test_init_commits_and_pushes_only_ctx_s_files(tmp_path: Path, fake_gh):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "secrets.env").write_text("TOKEN=hunter2\n")
    r = _init(tmp_path, "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert "secrets.env" not in _git(repo, "ls-files")
    assert "secrets.env" not in _git(
        fake_gh.bare(), "ls-tree", "-r", "--name-only", "main"
    )
    other = [t for t in doc["todo"] if "not ctx's" in t["detail"]]
    assert len(other) == 1 and other[0]["lines"] == ["  ?? secrets.env"]


@pytest.mark.parametrize("branch", ["master", "feature", "detached"])
def test_only_ctx_s_own_history_becomes_main(tmp_path: Path, fake_gh, branch):
    repo = tmp_path / "repo"
    if branch == "master":
        # Stock git names the first branch master: ctx's commit there still goes to main.
        _git(tmp_path, "init", "-q", "-b", "master", str(repo))
        r = _init(tmp_path, "--json")
        assert r.exit_code == 0, r.output
        assert _envelope(r)["push"]["push"] == "pushed"
        assert "refs/heads/main" in _refs(fake_gh.bare()) and "master" not in _refs(
            fake_gh.bare()
        )
        return
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "wip.txt").write_text("private work in progress\n")
    _git(repo, "add", "wip.txt")
    _git(repo, "commit", "-q", "-m", "wip")
    if branch == "detached":
        _git(repo, "checkout", "-q", "--detach")
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["push"]["push"] == "not_pushed" and doc["push"]["remote_main"] is False
    assert _refs(fake_gh.bare()) == ""
    assert any("<branch>:main" in t["detail"] for t in doc["todo"])
    # No main on GitHub: protection waits for it, and says so.
    p = doc["protection"]
    assert (
        p["applied"] is False
        and p["reason"] == "main is not on GitHub yet"
        and "push main" in p["manual"]
    )
    assert not fake_gh.ran(PUT_PROTECTION)


def test_embedded_with_no_origin_creates_the_repo_and_waits_for_main(
    tmp_path: Path, fake_gh, make_repo
):
    data = make_repo({"models/orders.sql": "select 1\n"}, name="data")
    r = CliRunner().invoke(
        main, ["init", str(data), "--embedded", "--github", REPO, "--protect", "--json"]
    )
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["push"]["created"] is True and doc["push"]["push"] == "not_pushed"
    assert doc["push"]["remote_main"] is False and _refs(fake_gh.bare()) == ""
    assert not fake_gh.ran(PUT_PROTECTION) and not fake_gh.ran(GET_PROTECTION)
    assert doc["protection"]["reason"] == "main is not on GitHub yet"
    assert any("push your main branch" in t["detail"] for t in doc["todo"])


# ---------------------------------------------------------------- an origin that exists


def test_a_force_rerun_of_a_pushed_repo_skips_the_push(tmp_path: Path, fake_gh):
    repo, bare = _first_init_on_github(tmp_path, fake_gh)
    before = _refs(bare)
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["push"]["push"] == "already_pushed" and doc["push"]["created"] is False
    assert "Nothing new to commit." in r.stderr
    assert not fake_gh.ran("git push") and not fake_gh.ran("repo create")
    assert (
        _refs(bare) == before and len(_git(repo, "log", "--oneline").splitlines()) == 1
    )
    assert not [t for t in doc["todo"] if t["kind"] == "edit"]


def test_a_force_rerun_over_a_remote_that_moved_on_pushes_nothing(
    tmp_path: Path, fake_gh
):
    repo, bare = _first_init_on_github(tmp_path, fake_gh)
    other = tmp_path / "teammate"
    subprocess.run(
        ["git", "clone", "-q", f"https://github.com/{REPO}.git", str(other)], check=True
    )
    (other / "README.md").write_text("# The team's edits\n")
    _git(other, "commit", "-q", "-am", "team edit")
    _git(other, "push", "-q", "origin", "main")
    before = _refs(bare)
    (repo / "README.md").write_text("# local edits, which --force keeps\n")
    _git(repo, "commit", "-q", "-am", "local edit")
    r = _init(tmp_path, "--force", "--json", protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert (repo / "README.md").read_text() == "# local edits, which --force keeps\n"
    assert any(t.get("lines") == ["  README.md"] for t in doc["todo"])
    assert doc["push"]["push"] == "not_pushed" and doc["push"]["remote_main"] is True
    assert _refs(bare) == before and not fake_gh.ran("git push")
    todo = [t for t in doc["todo"] if "ctx pushed nothing" in t["detail"]]
    assert len(todo) == 1 and "gh pr create" in todo[0]["detail"]


def test_an_empty_existing_remote_gets_init_s_commit(tmp_path: Path, fake_gh):
    bare = fake_gh.bare()
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    repo = tmp_path / "repo"
    ssh = f"git@GitHub.com:{REPO.upper()}.git/"  # any case, ssh, .git and a trailing / still name the repo
    _git(repo, "remote", "add", "origin", ssh)
    _git(repo, "config", f"url.{bare}.insteadOf", ssh)
    r = _init(tmp_path, "--force", "--json", protect=False)
    assert r.exit_code == 0, r.output
    assert _envelope(r)["push"]["push"] == "pushed"
    assert _git(bare, "rev-parse", "main") == _git(repo, "rev-parse", "HEAD")


def test_embedded_never_pushes_the_data_repo_s_commits(
    tmp_path: Path, fake_gh, make_repo
):
    bare = fake_gh.bare()
    data = make_repo({"models/orders.sql": "select 1\n"}, name="data")
    _git(data, "remote", "add", "origin", f"https://github.com/{REPO}")
    _git(data, "push", "-q", "-u", "origin", "main")
    (data / "models/orders.sql").write_text("select 2\n")
    _git(data, "commit", "-q", "-am", "unpushed work")
    before = _refs(bare)
    r = CliRunner().invoke(
        main, ["init", str(data), "--embedded", "--github", REPO, "--json"]
    )
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["push"] == {
        "created": False,
        "push": "not_pushed",
        "detail": "--embedded commits nothing, so ctx has nothing of its own to push",
        "remote_main": True,
    }
    assert _refs(bare) == before and not fake_gh.ran("git push")
    assert any("open a PR" in t["detail"] for t in doc["todo"])
    assert "skip push to existing origin" in " ".join(doc["steps"])


@pytest.mark.parametrize(
    "setup, message",
    [
        (
            ["remote", "add", "origin", "https://github.com/example-org/other.git"],
            "origin is https://github.com/",
        ),
        (
            ["remote", "add", "origin", f"https://gitlab.com/{REPO}.git"],
            "is on gitlab.com: ctx init --github",
        ),
    ],
)
def test_origin_naming_another_repo_or_host_stops_init(
    tmp_path: Path, fake_gh, setup, message
):
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    _git(tmp_path / "repo", *setup)
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 3, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and message in doc["error"] and doc["next"] == []
    assert not fake_gh.ran("git push")


@pytest.mark.parametrize("how", ["pushurl", "pushInsteadOf"])
def test_a_push_url_to_another_repo_stops_init(tmp_path: Path, fake_gh, how):
    bare = fake_gh.bare()
    other = fake_gh.bare("example-org/other")
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    repo = tmp_path / "repo"
    _git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    if how == "pushurl":
        _git(
            repo,
            "config",
            "remote.origin.pushurl",
            "https://github.com/example-org/other.git",
        )
    else:
        _git(
            repo,
            "config",
            f"url.{other}.pushInsteadOf",
            f"https://github.com/{REPO}.git",
        )
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 3, r.output
    assert "pushes only to that repo" in _envelope(r)["error"]
    assert _refs(bare) == "" and _refs(other) == ""


def test_a_dry_run_that_would_stop_says_so(tmp_path: Path, fake_gh):
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    _git(
        tmp_path / "repo",
        "remote",
        "add",
        "origin",
        "https://github.com/example-org/other.git",
    )
    r = _init(tmp_path, "--dry-run", "--json")
    assert r.exit_code == 3, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and doc["dry_run"] is True and doc["next"] == []
    assert doc["error"].startswith(
        "GitHub: origin is https://github.com/example-org/other.git"
    )


@pytest.mark.parametrize(
    "url, names",
    [
        ("https://github.com/example-org/analytics", True),
        ("https://github.com/Example-Org/Analytics.git", True),
        ("https://github.com/example-org/analytics/", True),
        ("https://user@github.com:443/example-org/analytics.git", True),
        ("git@github.com:example-org/analytics.git", True),
        ("ssh://git@github.com/example-org/analytics.git", True),
        ("https://github.com/example-org/analytics-old.git", False),
        ("https://gitlab.com/example-org/analytics.git", False),
        ("https://notgithub.com/example-org/analytics.git", False),
        ("https://gitlab.com/x/github.com/example-org/analytics", False),
        ("git@gitlab.com:github.com/example-org/analytics.git", False),
        ("/srv/git/example-org/analytics.git", False),
        (None, False),
    ],
)
def test_remote_names_the_repo_on_github_only(url, names):
    assert integrations.remote_names(url, REPO) is names


# ---------------------------------------------------------------- protection on a repo init did not create


def _rule(checks: dict | None = None, reviews: dict | None = None) -> str:
    rule: dict = {"restrictions": {"users": [], "teams": [{"slug": "data"}]}}
    if checks is not None:
        rule["required_status_checks"] = checks
    if reviews is not None:
        rule["required_pull_request_reviews"] = reviews
    return json.dumps(rule)


def _patches(gh: FakeGh, inputs: list) -> dict:
    return {c[2]: json.loads(i or "{}") for c, i in inputs if "PATCH" in c}


@pytest.fixture
def spy(fake_gh, monkeypatch):
    """Every gh call with its stdin; PATCHes answer nothing."""
    inputs: list = []

    def run(cmd, cwd=None, input_text=None):
        inputs.append((cmd, input_text))
        return fake_gh(cmd, cwd, input_text)

    monkeypatch.setattr(integrations, "_run", run)
    return inputs


def test_protect_adds_to_an_existing_rule_and_never_lowers_it(
    tmp_path: Path, fake_gh, spy
):
    _first_init_on_github(tmp_path, fake_gh)
    fake_gh.answers = {
        GET_PROTECTION: _rule(
            {"strict": True, "contexts": ["lint", "ctx-test"]},
            {"required_approving_review_count": 2, "require_code_owner_reviews": False},
        )
    }
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    p = _envelope(r)["protection"]
    assert p["applied"] is True and p["existing_rule"] is True
    assert not fake_gh.ran(PUT_PROTECTION)
    patches = _patches(fake_gh, spy)
    assert patches[f"repos/{REPO}/branches/main/protection/required_status_checks"] == {
        "contexts": ["lint", "ctx-test", "ctx-check"]
    }
    assert patches[
        f"repos/{REPO}/branches/main/protection/required_pull_request_reviews"
    ] == {"require_code_owner_reviews": True}


def test_protect_keeps_the_app_a_check_is_pinned_to(tmp_path: Path, fake_gh, spy):
    _first_init_on_github(tmp_path, fake_gh)
    # GitHub's GET shape: app_id null means any app, an integer pins the check to that app.
    pinned = [
        {"context": "lint", "app_id": 15368},
        {"context": "build", "app_id": None},
    ]
    fake_gh.answers = {
        GET_PROTECTION: _rule(
            {"strict": True, "contexts": ["lint", "build"], "checks": pinned},
            {"require_code_owner_reviews": True},
        )
    }
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    assert _envelope(r)["protection"]["applied"] is True
    assert _patches(fake_gh, spy)[
        f"repos/{REPO}/branches/main/protection/required_status_checks"
    ] == {
        "checks": [
            {"context": "lint", "app_id": 15368},
            {"context": "build", "app_id": -1},
            {"context": "ctx-check"},
            {"context": "ctx-test"},
        ]
    }


def test_a_partial_protection_failure_says_what_is_in_place(
    tmp_path: Path, fake_gh, spy
):
    _first_init_on_github(tmp_path, fake_gh)
    fake_gh.answers = {
        GET_PROTECTION: _rule(
            {"contexts": ["lint"]}, {"require_code_owner_reviews": False}
        )
    }
    fake_gh.fail = {
        "required_pull_request_reviews": "gh: Resource not accessible (HTTP 403)"
    }
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    p = doc["protection"]
    assert (
        p["applied"] is False
        and p["applied_parts"] == ["required_checks"]
        and p["existing_rule"] is True
    )
    assert p["http_status"] == 403
    assert p["manual"] == (
        "in the repo's Settings > Branches, edit main's existing rule: require a pull request review from code owners"
    )
    assert doc["warnings"][0].startswith("main's protection is incomplete")


def test_protect_on_an_existing_rule_without_checks_says_what_to_add(
    tmp_path: Path, fake_gh
):
    _first_init_on_github(tmp_path, fake_gh)
    fake_gh.answers = {GET_PROTECTION: _rule()}
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    p = doc["protection"]
    assert (
        p["applied"] is False
        and p["existing_rule"] is True
        and p["http_status"] is None
    )
    assert "require the status checks ctx-check and ctx-test" in p["manual"]
    assert "review from code owners" in p["manual"] and "existing rule" in p["manual"]
    assert not fake_gh.ran(PUT_PROTECTION)


def test_a_main_with_no_rule_gets_the_whole_rule(tmp_path: Path, fake_gh):
    _first_init_on_github(tmp_path, fake_gh)
    fake_gh.fail = {GET_PROTECTION: "gh: Branch not protected (HTTP 404)"}
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    assert _envelope(r)["protection"]["applied"] is True
    assert fake_gh.ran(PUT_PROTECTION)


def test_a_missing_branch_is_not_read_as_no_rule(tmp_path: Path, fake_gh):
    _first_init_on_github(tmp_path, fake_gh)
    fake_gh.fail = {GET_PROTECTION: "gh: Branch not found (HTTP 404)"}
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    p = _envelope(r)["protection"]
    assert p["applied"] is False and p["reason"].startswith("main is not on GitHub")
    assert "push main" in p["manual"] and not fake_gh.ran(PUT_PROTECTION)


# ---------------------------------------------------------------- secrets, the token check, the dry run


def test_init_json_set_secrets_reports_evals_and_doctor(
    tmp_path: Path, monkeypatch, fake_gh
):
    _with_datahub(monkeypatch)
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["ok"] is True and doc["secrets_set"] is True and doc["warnings"] == []
    assert any("set variable CTX_HARNESS = curator" in ln for ln in doc["evals"])
    assert doc["doctor"]["ok"] is True and doc["doctor"]["lines"]
    assert len(doc["next"]) == 1 and doc["next"][0].startswith("ctx status -C ")


def test_init_json_set_secrets_warns_when_the_token_cannot_deploy(
    tmp_path: Path, monkeypatch, fake_gh
):
    _with_datahub(monkeypatch, cloud=None, doctor="missing")
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["ok"] is True and doc["doctor"]["ok"] is False
    assert any("Manage Documents" in ln for ln in doc["doctor"]["lines"])
    assert any("evals not configured" in w for w in doc["warnings"])
    assert any("cannot do everything ctx deploy needs" in w for w in doc["warnings"])
    assert doc["next"][0].startswith("ctx doctor -C ") and doc["next"][1].startswith(
        "ctx status -C "
    )


def test_next_s_doctor_uses_the_same_credentials_file(
    tmp_path: Path, monkeypatch, fake_gh
):
    env_file = tmp_path / "my datahubenv"
    env_file.write_text(f"gms:\n  server: {GMS}\n  token: tok\n")
    _tenant(monkeypatch, True)
    _doctor_with(monkeypatch, "missing")
    r = _init(tmp_path, "--set-secrets", "--datahubenv", str(env_file), "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert (
        doc["next"][0]
        == f"ctx doctor -C {(tmp_path / 'repo').resolve()} --datahubenv '{env_file}'"
    )


def test_doctor_that_could_not_tell_is_not_ok(tmp_path: Path, monkeypatch, fake_gh):
    _with_datahub(monkeypatch, doctor="unknown")
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["doctor"]["ok"] is None and doc["doctor"]["error"] is None
    assert any("could not tell whether the DataHub token" in w for w in doc["warnings"])
    assert doc["next"][0].startswith("ctx doctor -C ")


def test_doctor_that_broke_is_reported_once(tmp_path: Path, monkeypatch, fake_gh):
    _with_datahub(monkeypatch, doctor=None)
    r = _init(tmp_path, "--set-secrets")
    assert r.exit_code == 0, r.output
    assert r.output.count("DataHub is unreachable") == 1
    assert (
        "warning: could not check what the DataHub token can do (DataHub is unreachable)"
        in r.output
    )


JANE = "urn:li:corpuser:jane@example.com"
GH_SECRET = (
    f"gh secret set DATAHUB_GMS_TOKEN --repo {REPO} (it reads the token from stdin: paste it at the prompt, or "
    "pipe it in)"
)


CONDITIONAL_FIX = (
    f"If {JANE} is a person's account, use a service account's token instead, so that person's stamps certify "
    "and deploys keep working when they leave: create a service account in DataHub, give it a token, and replace "
    "the secret: " + GH_SECRET
)
TOKEN_VALUE = "ctx-test-token-value-3f9a"


def test_set_secrets_says_ci_deploys_as_an_unmarked_user(
    tmp_path: Path, monkeypatch, fake_gh
):
    """A newcomer stores their own token: init says their own stamps will never certify, and how to swap it. An
    unmarked user may be a service account from before DataHub had the marker, so the advice is conditional."""
    _with_datahub(monkeypatch, actor=JANE, account="not_marked")
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", TOKEN_VALUE)
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["ok"] is True and doc["secrets_set"] is True
    assert (
        f"CI will deploy as {JANE}, which DataHub does not mark as a service account: pages {JANE} stamps as "
        f"verified will not be certified (a stamp by the deploy token's own user never is). "
        + CONDITIONAL_FIX
    ) in doc["notes"]
    assert TOKEN_VALUE not in r.output  # the token's value is never printed
    r = _init(tmp_path, "--set-secrets", "--force")
    assert (
        f"note: CI will deploy as {JANE}, which DataHub does not mark as a service account"
        in r.output
    )
    assert TOKEN_VALUE not in r.output


def test_set_secrets_says_nothing_more_for_a_service_account(
    tmp_path: Path, monkeypatch, fake_gh
):
    _with_datahub(monkeypatch)
    doc = _envelope(_init(tmp_path, "--set-secrets", "--json"))
    assert not [n for n in doc["notes"] if "CI will deploy as" in n]
    assert not [n for n in doc["notes"] if "gh secret set" in n]


def test_set_secrets_when_datahub_does_not_say_what_the_token_is(
    tmp_path: Path, monkeypatch, fake_gh
):
    _with_datahub(monkeypatch, actor=JANE, account=None)
    doc = _envelope(_init(tmp_path, "--set-secrets", "--json"))
    (note,) = [n for n in doc["notes"] if "CI will deploy as" in n]
    assert note == (
        f"CI will deploy as {JANE}, and DataHub did not say whether it is a service account: pages {JANE} stamps "
        f"as verified will not be certified (a stamp by the deploy token's own user never is). "
        + CONDITIONAL_FIX
    )


def test_set_secrets_offline_says_only_a_neutral_line(
    tmp_path: Path, monkeypatch, fake_gh
):
    # DataHub unreachable: who the token is is unknown.
    _with_datahub(monkeypatch, doctor=None)
    doc = _envelope(_init(tmp_path, "--set-secrets", "--json"))
    notes = [n for n in doc["notes"] if "gh secret set" in n]
    assert notes == [
        "ctx could not tell which DataHub user the token is. CI deploys as that user, and a page that user stamps "
        "as verified is never certified, so CI should use a service account's token; to replace it: "
        + GH_SECRET
    ]


def test_set_secrets_without_a_datahub_target_says_nothing_about_the_token(
    tmp_path: Path, monkeypatch, fake_gh
):
    """Nothing was checked, so there is nothing to say: not even that ctx could not tell."""
    from datahub_context import deploy

    _with_datahub(monkeypatch)
    monkeypatch.setattr(deploy, "datahub_target", lambda cfg: None)
    doc = _envelope(_init(tmp_path, "--set-secrets", "--json"))
    assert doc["doctor"] is None
    assert not [
        n for n in doc["notes"] if "gh secret set" in n or "could not tell" in n
    ]


def test_init_json_dry_run_has_the_same_shape_and_says_what_to_run(
    tmp_path: Path, monkeypatch, fake_gh
):
    _with_datahub(monkeypatch)
    r = _init(tmp_path, "--set-secrets", "--dry-run", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["ok"] is True and doc["dry_run"] is True
    assert not (tmp_path / "repo").exists() and fake_gh.calls == []
    assert ".github/workflows/ctx-drift.yml" in doc["files"]
    assert any("would set variable CTX_HARNESS = curator" in ln for ln in doc["evals"])
    assert doc["github"] is None and doc["protection"] is None and doc["doctor"] is None
    target = str((tmp_path / "repo").resolve())
    assert doc["next"] == [
        f"ctx init {target} --domain finance --github {REPO} --set-secrets --protect --json"
    ]


# ---------------------------------------------------------------- failures


def test_a_usage_error_under_json_is_an_envelope(tmp_path: Path, fake_gh):
    r = _init(tmp_path, "--json", github=False)
    assert r.exit_code == 2, r.output
    doc = _envelope(r)
    assert (
        doc["ok"] is False
        and "--protect need --github" in doc["error"]
        and doc["next"] == []
    )
    r = _init(tmp_path, github=False)
    assert r.exit_code == 2 and "Usage:" in r.output


def test_init_without_credentials_is_an_environment_error(tmp_path: Path, fake_gh):
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 3, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and doc["error"].startswith(
        "DataHub credentials: No DataHub connection"
    )
    assert (
        doc["next"] == [] and doc["github"] is None and not (tmp_path / "repo").exists()
    )
    r = _init(tmp_path, "--set-secrets")
    assert r.exit_code == 3 and isinstance(r.exception, SystemExit)
    assert "error: DataHub credentials: No DataHub connection" in r.output


def test_init_over_existing_files_is_a_conflict(tmp_path: Path, fake_gh):
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    # A rerun over the same bytes changes nothing; an edited file is a clash.
    (tmp_path / "repo" / "README.md").write_text("# Ours now\n")
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert r.exit_code == 1, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and "already exist" in doc["error"] and doc["next"] == []
    assert (
        doc["todo"][-1]["kind"] == "review" and "--force" in doc["todo"][-1]["detail"]
    )
    r = _init(tmp_path, github=False, protect=False)
    assert (
        r.exit_code == 1
        and isinstance(r.exception, SystemExit)
        and "already exist" in r.output
    )


def test_force_never_overwrites_the_user_s_own_claude_md(tmp_path: Path, fake_gh):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "CLAUDE.md").write_text("# Our own notes\n")
    (repo / "README.md").write_text("# Ours\n")
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert r.exit_code == 1, r.output
    doc = _envelope(r)
    assert doc["error"].startswith(
        "2 file(s) already exist: README.md, CLAUDE.md (1 of them yours"
    )
    assert "leaves every other file as it is" in doc["todo"][-1]["detail"]
    r = _init(tmp_path, "--force", "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert (repo / "CLAUDE.md").read_text() == "# Our own notes\n"
    assert "CLAUDE.md" not in _git(repo, "ls-files").split()
    assert any(t["path"] == "CLAUDE.md" and t["kind"] == "edit" for t in doc["todo"])
    # ctx's own committed copy is ctx's to rewrite on --force.
    (repo / "CLAUDE.md").unlink()
    assert _init(tmp_path, "--force", github=False, protect=False).exit_code == 0
    ours = (repo / "CLAUDE.md").read_text()
    (repo / "CLAUDE.md").write_text(ours)  # unchanged: no todo, nothing to rewrite
    r = _init(tmp_path, "--force", "--json", github=False, protect=False)
    assert not [t for t in _envelope(r)["todo"] if t["path"] == "CLAUDE.md"]


@pytest.mark.parametrize(
    "fail, pushed",
    [
        ({"repo create": "gh: HTTP 401: Bad credentials"}, False),
        ({"secret set": "gh: HTTP 403: no admin"}, True),
    ],
)
def test_a_gh_failure_is_an_environment_error(
    tmp_path: Path, monkeypatch, fake_gh, fail, pushed
):
    _with_datahub(monkeypatch)
    fake_gh.fail = fail
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 3, r.output
    doc = _envelope(r)
    assert (
        doc["ok"] is False and doc["error"].startswith("GitHub: ") and doc["next"] == []
    )
    assert doc["github"] == (f"https://github.com/{REPO}" if pushed else None)
    assert doc["secrets_set"] is False and doc["protection"] is None
    assert "fix gh" in doc["todo"][-1]["detail"]
    assert not fake_gh.ran("/protection")


def test_a_file_that_already_says_what_ctx_writes_needs_no_todo(tmp_path: Path):
    files = build(_opts(embedded=True))
    (tmp_path / ".pre-commit-config.yaml").write_text(files[".pre-commit-config.yaml"])
    assert keep_team_files(tmp_path, files) == []
    assert ".pre-commit-config.yaml" in files  # untracked: kept, so ctx commits it
    assert team_file_todos(tmp_path, files, clean=lambda rel: True) == []
    assert (
        ".pre-commit-config.yaml" not in files
    )  # tracked and matching HEAD: nothing to write


def test_force_keeps_the_team_s_committed_edits_and_uncommitted_work(
    tmp_path: Path, fake_gh
):
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    repo = tmp_path / "repo"
    ctx_yaml = (repo / "ctx.yaml").read_text() + "# the team's setting\n"
    (repo / "ctx.yaml").write_text(ctx_yaml)
    workflow = repo / ".github/workflows/ctx-test.yml"
    workflow.write_text(workflow.read_text() + "# the team's step\n")
    _git(repo, "commit", "-q", "-am", "team edits")
    wip = (
        repo / "domains/finance/domain.md"
    ).read_text() + "\nWork in progress, not committed.\n"
    (repo / "domains/finance/domain.md").write_text(wip)
    agents = (repo / "AGENTS.md").read_text()
    (repo / "AGENTS.md").write_text("stale\n")  # not committed either: kept too
    r = _init(tmp_path, "--force", "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert (repo / "ctx.yaml").read_text() == ctx_yaml
    assert workflow.read_text().endswith("# the team's step\n")
    assert (repo / "domains/finance/domain.md").read_text() == wip
    assert (repo / "AGENTS.md").read_text() == "stale\n" != agents
    kept = next(t for t in doc["todo"] if t["detail"].startswith("--force kept"))
    assert sorted(kept["lines"]) == sorted(
        f"  {p}"
        for p in (
            "ctx.yaml",
            ".github/workflows/ctx-test.yml",
            "domains/finance/domain.md",
            "AGENTS.md",
        )
    )
    assert (
        _git(repo, "log", "-1", "--format=%s") == "team edits"
    )  # nothing of ctx's changed: no commit


def test_a_retry_after_a_failed_commit_commits_every_file(tmp_path: Path, fake_gh):
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    r = _init(tmp_path, "--json")
    assert r.exit_code == 3 and _envelope(r)["error"].startswith("git: ")
    hook.unlink()
    r = _init(tmp_path, "--force", "--json")
    assert r.exit_code == 0, r.output
    assert _envelope(r)["push"]["push"] == "pushed"
    on_main = _git(fake_gh.bare(), "ls-tree", "-r", "--name-only", "main").split()
    assert {"CLAUDE.md", "CODEOWNERS", ".pre-commit-config.yaml"} <= set(on_main)


@pytest.mark.parametrize(
    "name", ["analytics", "https://github.com/example-org/analytics"]
)
def test_github_takes_owner_slash_name(tmp_path: Path, fake_gh, name):
    r = CliRunner().invoke(
        main, ["init", str(tmp_path / "repo"), "--github", name, "--json"]
    )
    assert r.exit_code == 2, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and "--github takes owner/name" in doc["error"]
    assert fake_gh.calls == [] and not (tmp_path / "repo").exists()


def test_a_dry_run_over_a_clash_fails_like_the_real_run(tmp_path: Path, fake_gh):
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    (tmp_path / "repo" / "README.md").write_text("# Ours now\n")
    r = _init(tmp_path, "--dry-run", "--json", github=False, protect=False)
    assert r.exit_code == 1, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and doc["dry_run"] is True and doc["next"] == []
    assert doc["error"].startswith("1 file(s) already exist: README.md")
    assert "--force" in doc["todo"][-1]["detail"]


def test_ignored_ctx_files_are_committed_and_named(tmp_path: Path, fake_gh):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".claude/\n.github/\n")
    r = _init(tmp_path, "--json", protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    on_main = _git(fake_gh.bare(), "ls-tree", "-r", "--name-only", "main").split()
    assert (
        ".github/workflows/ctx-check.yml" in on_main
        and ".claude/skills/ctx-author/SKILL.md" in on_main
    )
    warning = next(w for w in doc["warnings"] if ".gitignore" in w)
    assert ".github/workflows/ctx-check.yml" in warning and "Unignore them" in warning


def test_a_team_file_that_is_not_utf8_is_kept(tmp_path: Path, fake_gh):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "CLAUDE.md").write_bytes(b"# Notes\n\xff\xfe latin-1 \xe9\n")
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert (repo / "CLAUDE.md").read_bytes() == b"# Notes\n\xff\xfe latin-1 \xe9\n"
    assert any(t["path"] == "CLAUDE.md" for t in doc["todo"])


def test_origin_errors_never_show_a_token(tmp_path: Path, fake_gh):
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    _git(
        tmp_path / "repo",
        "remote",
        "add",
        "origin",
        "https://user:ghp_x@github.com/other/x",
    )
    for extra in (("--json",), ("--dry-run", "--json"), ()):
        r = _init(tmp_path, "--force", *extra)
        assert r.exit_code == 3, r.output
        assert "ghp_x" not in r.output and "user:" not in r.output
        assert (
            "origin is https://github.com/other/x, not example-org/analytics"
            in r.output
        )
    assert "ghp_x" not in integrations.redact(
        "see https://user:ghp_x@github.com/other/x and ssh://a:b@host/x"
    )


# ---------------------------------------------------------------- what a rerun leaves alone


def _ctx_repo(tmp_path: Path) -> Path:
    assert _init(tmp_path, github=False, protect=False).exit_code == 0
    return tmp_path / "repo"


def test_an_uncommitted_deletion_stays_deleted(tmp_path: Path, fake_gh):
    repo = _ctx_repo(tmp_path)
    (repo / "AGENTS.md").unlink()
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert not (repo / "AGENTS.md").exists() and "AGENTS.md" not in doc["files"]
    assert any(n.startswith("AGENTS.md is deleted in the working tree") and "git checkout HEAD -- AGENTS.md" in n
               for n in doc["notes"])  # fmt: skip
    assert doc["warnings"] == []


@pytest.mark.parametrize("how", ["rm", "mv"])
def test_a_committed_deletion_or_move_stays(tmp_path: Path, fake_gh, how):
    repo = _ctx_repo(tmp_path)
    rel = ".github/workflows/ctx-drift.yml"
    if how == "rm":
        _git(repo, "rm", "-q", rel)
    else:
        _git(repo, "mv", rel, ".github/workflows/hourly-drift.yml")
    _git(repo, "commit", "-q", "-m", f"{how} the drift workflow")
    sha = _git(repo, "rev-parse", "--short", "HEAD")
    for extra in ((), ("--force",)):
        r = _init(tmp_path, *extra, "--json", github=False, protect=False)
        assert r.exit_code == 0, r.output
        doc = _envelope(r)
        assert not (repo / rel).exists()
        assert (
            f"{rel} was deleted or moved in {sha}, so ctx left it out; to restore it: git checkout {sha}^ -- {rel}"
            in doc["notes"]
        )
    assert _git(repo, "log", "-1", "--format=%s") == f"{how} the drift workflow"


def test_a_shallow_clone_does_not_recreate_what_it_cannot_see(tmp_path: Path, fake_gh):
    repo = _ctx_repo(tmp_path)
    _git(repo, "rm", "-q", "AGENTS.md")
    _git(repo, "commit", "-q", "-m", "drop AGENTS.md")
    (repo / "notes.txt").write_text("later\n")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-q", "-m", "later")
    bare = tmp_path / "shallow-source.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(bare)], check=True)
    subprocess.run(
        [
            "git",
            "clone",
            "-q",
            "--depth",
            "1",
            f"file://{bare}",
            str(tmp_path / "clone"),
        ],
        check=True,
    )
    r = _init(
        tmp_path, "--name", "repo", "--json", github=False, protect=False, at="clone"
    )
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert not (tmp_path / "clone" / "AGENTS.md").exists()
    note = next(n for n in doc["notes"] if n.startswith("AGENTS.md"))
    assert "shallow clone" in note and "never committed here" in note


def test_a_file_never_committed_is_created_again(tmp_path: Path, fake_gh):
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    hook = repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    assert _init(tmp_path, github=False, protect=False).exit_code == 3
    hook.unlink()
    (repo / "AGENTS.md").unlink()
    r = _init(tmp_path, "--force", "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    assert (repo / "AGENTS.md").exists() and "AGENTS.md" in _git(
        repo, "ls-files"
    ).split()
    assert not [n for n in _envelope(r)["notes"] if "AGENTS.md" in n]


def test_force_rewrites_what_ctx_committed_and_nobody_changed(tmp_path: Path, fake_gh):
    repo = _ctx_repo(tmp_path)
    before = (repo / "CODEOWNERS").read_text(), (repo / "domains/index.md").read_text()
    r = _init(
        tmp_path, "--force", "--domain", "growth", "--json", github=False, protect=False
    )
    assert r.exit_code == 0, r.output
    after = (repo / "CODEOWNERS").read_text(), (repo / "domains/index.md").read_text()
    assert "growth" in after[0] and "growth" in after[1] and after != before
    assert _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "log", "-1", "--format=%s").endswith("(ctx init)")
    changed = _git(repo, "diff", "--name-only", "HEAD~1", "HEAD").split()
    assert {"CODEOWNERS", "domains/index.md"} <= set(changed)


def test_a_rerun_leaves_files_with_ctx_s_bytes_alone(tmp_path: Path, fake_gh):
    repo = _ctx_repo(tmp_path)
    names = (
        ".github/workflows/ctx-test.yml",
        "AGENTS.md",
        "ctx.yaml",
        "README.md",
        "CODEOWNERS",
    )
    mtimes = {n: (repo / n).stat().st_mtime_ns for n in names}
    head = _git(repo, "rev-parse", "HEAD")
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert (
        _git(repo, "rev-parse", "HEAD") == head
        and _git(repo, "status", "--porcelain") == ""
    )
    assert all((repo / n).read_bytes() for n in names)
    assert doc["warnings"] == [] and not [
        t for t in doc["todo"] if t["kind"] != "create"
    ]
    assert "Nothing new to commit." in r.stderr
    assert {
        n: (repo / n).stat().st_mtime_ns for n in names
    } == mtimes  # not even rewritten


def test_a_rerun_with_nothing_new_does_not_warn_about_gitignore(
    tmp_path: Path, fake_gh
):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text(".claude/\n")
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert any(".gitignore" in w for w in _envelope(r)["warnings"])
    r = _init(tmp_path, "--json", github=False, protect=False)
    assert r.exit_code == 0, r.output
    assert _envelope(r)["warnings"] == []


def test_a_force_rerun_counts_files_written_apart_from_unchanged(
    tmp_path: Path, fake_gh
):
    repo = _ctx_repo(tmp_path)
    total = len(
        _envelope(_init(tmp_path, "--json", "--dry-run", github=False, protect=False))[
            "files"
        ]
    )
    r = _init(tmp_path, "--force", github=False, protect=False)
    assert r.exit_code == 0, r.output
    assert (
        f"Writing 0 file(s) in {repo.resolve()} (1 domain(s); {total} already up to date)"
        in r.output
    )
    assert "Nothing new to commit." in r.output
    (repo / "AGENTS.md").write_text((repo / "AGENTS.md").read_text() + "\n")
    _git(
        repo, "commit", "-qam", "touch (ctx init)"
    )  # still ctx's own, so --force rewrites it
    r = _init(tmp_path, "--force", github=False, protect=False)
    assert (
        f"Writing 1 file(s) in {repo.resolve()} (1 domain(s); {total - 1} already up to date)"
        in r.output
    )


SECRET = "s3cret-token-value"


def _secret_calls_leak(fake_gh) -> bool:
    return any(SECRET in " ".join(c) for c in fake_gh.calls)


def test_a_rerun_with_set_secrets_sets_them_and_writes_nothing(
    tmp_path: Path, monkeypatch, fake_gh
):
    repo, bare = _first_init_on_github(tmp_path, fake_gh)
    (repo / "README.md").write_text("# Ours now\n")  # a clash a plain re-run stops on
    head, remote = _git(repo, "rev-parse", "HEAD"), _refs(bare)
    _with_datahub(monkeypatch)
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", SECRET)
    r = _init(tmp_path, "--set-secrets", "--json", protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["ok"] is True and doc["secrets_set"] is True and doc["files"] == []
    assert doc["github"] == f"https://github.com/{REPO}" and doc["push"] is None
    assert any(
        s.startswith(f"skip writing files: ctx.yaml exists and origin is {REPO}")
        for s in doc["steps"]
    )
    assert any(s.startswith("skip the commit and the push") for s in doc["steps"])
    assert (repo / "README.md").read_text() == "# Ours now\n"
    assert _git(repo, "rev-parse", "HEAD") == head and _refs(bare) == remote
    assert fake_gh.ran("secret set") and not fake_gh.ran("repo create")
    assert not [t for t in doc["todo"] if t["kind"] == "create"]
    assert (
        "ignored on this re-run (they only shape the files init writes): --domain"
        in doc["notes"]
    )
    assert not _secret_calls_leak(fake_gh) and SECRET not in r.output
    # The same run without --set-secrets still stops on the clash.
    assert _init(tmp_path, github=False, protect=False).exit_code == 1


def test_a_protect_rerun_only_protects_main_and_stores_no_token(
    tmp_path: Path, monkeypatch, fake_gh
):
    """--protect on a repo ctx already set up: no --set-secrets needed, no file written, no token stored."""
    repo, bare = _first_init_on_github(tmp_path, fake_gh)
    (repo / "README.md").write_text("# Ours now\n")  # a clash a plain re-run stops on
    head, remote = _git(repo, "rev-parse", "HEAD"), _refs(bare)
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", SECRET)  # in the shell, and never stored
    r = _init(tmp_path, "--json")  # --protect, no --set-secrets
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["files"] == [] and doc["secrets_set"] is False and doc["push"] is None
    assert doc["protection"]["applied"] is True
    assert any(
        s.startswith(
            f"skip writing files: ctx.yaml exists and origin is {REPO}, so this run only protects main"
        )
        for s in doc["steps"]
    )
    assert not any("set secrets" in s for s in doc["steps"])
    assert not fake_gh.ran("secret set") and not fake_gh.ran("variable set")
    assert fake_gh.ran(PUT_PROTECTION) or fake_gh.ran("protection")
    assert not [n for n in doc["notes"] if "repository secrets" in n]
    assert (repo / "README.md").read_text() == "# Ours now\n"
    assert _git(repo, "rev-parse", "HEAD") == head and _refs(bare) == remote
    assert "only protects main; it stores no token" in r.stderr
    assert not _secret_calls_leak(fake_gh)


def test_a_secrets_rerun_names_ignored_options_and_skips_the_datahub_lookup(
    tmp_path: Path, monkeypatch, fake_gh
):
    _first_init_on_github(tmp_path, fake_gh)
    _with_datahub(monkeypatch)

    def no_lookup(*a, **k):
        raise AssertionError("a secrets-only re-run reads no domains")

    monkeypatch.setattr(integrations, "datahub_domains", no_lookup)
    r = _init(
        tmp_path,
        "--set-secrets",
        "--from-datahub",
        "--table-platform",
        "bigquery",
        "--json",
        protect=False,
    )
    assert r.exit_code == 0, r.output
    assert (
        "ignored on this re-run (they only shape the files init writes): --domain, --from-datahub, "
        "--table-platform" in _envelope(r)["notes"]
    )


def test_a_secrets_rerun_dry_run_says_what_it_skips_and_changes_nothing(
    tmp_path: Path, monkeypatch, fake_gh
):
    repo, _ = _first_init_on_github(tmp_path, fake_gh)
    _with_datahub(monkeypatch)
    r = _init(tmp_path, "--set-secrets", "--dry-run", "--json", protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["files"] == [] and doc["secrets_set"] is False
    assert any(
        s.startswith("skip writing files: ctx.yaml exists") for s in doc["steps"]
    )
    assert not fake_gh.ran("secret set")
    assert _git(repo, "status", "--porcelain") == ""


def test_a_secrets_rerun_of_a_repo_never_put_on_github_creates_and_pushes_it(
    tmp_path: Path, monkeypatch, fake_gh
):
    """init wrote and committed the files but `gh repo create` failed: the re-run publishes, as a first run does."""
    repo = _ctx_repo(tmp_path)  # no origin
    _with_datahub(monkeypatch)
    r = _init(tmp_path, "--set-secrets", "--json", protect=False)
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["push"]["created"] is True and doc["push"]["push"] == "pushed"
    assert _git(fake_gh.bare(), "rev-parse", "main") == _git(repo, "rev-parse", "HEAD")
    assert doc["secrets_set"] is True
    assert not any(s.startswith("skip") for s in doc["steps"])


def test_a_secrets_rerun_whose_origin_has_no_main_still_pushes_it(
    tmp_path: Path, monkeypatch, fake_gh
):
    """origin is the repo (gh created it) but the push never happened: the re-run pushes ctx's commit."""
    repo = _ctx_repo(tmp_path)
    bare = fake_gh.bare()
    _git(repo, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    (repo / "README.md").write_text(
        "# Ours now\n"
    )  # secrets-only still: files are left alone
    _with_datahub(monkeypatch)
    r = _init(tmp_path, "--set-secrets", "--json")
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["files"] == [] and doc["secrets_set"] is True
    assert doc["push"]["push"] == "pushed" and doc["push"]["remote_main"] is True
    assert _git(bare, "rev-parse", "main") == _git(repo, "rev-parse", "HEAD")
    assert any(
        s.startswith("skip the commit: this run writes nothing (main is not")
        for s in doc["steps"]
    )
    assert (repo / "README.md").read_text() == "# Ours now\n"
    assert doc["protection"]["applied"] is True


def test_a_secrets_rerun_without_origin_over_changed_files_refuses(
    tmp_path: Path, monkeypatch, fake_gh
):
    repo = _ctx_repo(tmp_path)
    (repo / "README.md").write_text("# Ours now\n")
    _with_datahub(monkeypatch)
    r = _init(tmp_path, "--set-secrets", "--json", protect=False)
    assert r.exit_code == 1, r.output
    doc = _envelope(r)
    assert doc["ok"] is False and "already exist" in doc["error"]
    assert not fake_gh.ran("secret set") and not fake_gh.ran("repo create")


def test_a_secrets_rerun_with_origin_naming_another_repo_stops(
    tmp_path: Path, monkeypatch, fake_gh
):
    repo, _ = _first_init_on_github(tmp_path, fake_gh)
    _with_datahub(monkeypatch)
    r = CliRunner().invoke(
        main,
        ["init", str(repo), "--github", "example-org/other", "--set-secrets", "--json"],
    )
    assert r.exit_code == 3, r.output
    assert "not example-org/other" in _envelope(r)["error"]
    assert not fake_gh.ran("secret set")


def test_force_with_set_secrets_rewrites_ctx_s_files_and_sets_them(
    tmp_path: Path, monkeypatch, fake_gh
):
    repo, _ = _first_init_on_github(tmp_path, fake_gh)
    _with_datahub(monkeypatch)
    r = _init(
        tmp_path,
        "--force",
        "--set-secrets",
        "--domain",
        "growth",
        "--json",
        protect=False,
    )
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert doc["secrets_set"] is True and "domains/growth/domain.md" in doc["files"]
    assert (repo / "domains/growth/domain.md").exists()
    assert not any(s.startswith("skip") for s in doc["steps"])


@pytest.mark.parametrize("embedded", [False, True])
def test_init_on_the_other_layout_names_the_flag(tmp_path: Path, fake_gh, embedded):
    args = ["--embedded"] if embedded else []
    assert _init(tmp_path, *args, github=False, protect=False).exit_code == 0
    r = _init(
        tmp_path,
        *([] if embedded else ["--embedded"]),
        "--json",
        github=False,
        protect=False,
    )
    assert r.exit_code == 2, r.output
    err = _envelope(r)["error"]
    assert ("with --embedded" in err) if embedded else ("without --embedded" in err)


def test_another_tool_s_root_ctx_yaml_does_not_stop_embedded(
    tmp_path: Path, fake_gh, make_repo
):
    data = make_repo({"ctx.yaml": "name: some-other-tool\nversion: 2\n"}, name="data")
    r = CliRunner().invoke(
        main, ["init", str(data), "--embedded", "--domain", "finance", "--json"]
    )
    assert r.exit_code == 0, r.output
    assert (data / "context/ctx.yaml").exists()
    assert (data / "ctx.yaml").read_text() == "name: some-other-tool\nversion: 2\n"


def test_an_embedded_rerun_with_set_secrets_sets_them_and_writes_nothing(
    tmp_path: Path, monkeypatch, fake_gh, make_repo
):
    data = make_repo({"models/orders.sql": "select 1\n"}, name="data")
    fake_gh.bare()
    _git(data, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    args = ["init", str(data), "--embedded", "--domain", "finance"]
    assert CliRunner().invoke(main, args).exit_code == 0
    _git(data, "add", "-A")
    _git(data, "commit", "-q", "-m", "add context")
    workflow = data / ".github/workflows/ctx-test.yml"
    workflow.write_text(workflow.read_text() + "# the team's step\n")
    stale = workflow.read_text()
    _with_datahub(monkeypatch)
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", SECRET)
    r = CliRunner().invoke(main, [*args, "--github", REPO, "--set-secrets"])
    assert r.exit_code == 0, r.output
    assert workflow.read_text() == stale
    assert f"is already a ctx repo (context/ctx.yaml exists) on {REPO}" in r.output
    assert "Will: skip writing files: context/ctx.yaml exists" in r.output
    assert "Secrets set." in r.output and fake_gh.ran("secret set")
    assert not _secret_calls_leak(fake_gh) and SECRET not in r.output


def test_embedded_force_rewrites_nothing_and_points_at_upgrade(
    tmp_path: Path, fake_gh, make_repo
):
    data = make_repo({"models/orders.sql": "select 1\n"}, name="data")
    assert (
        CliRunner()
        .invoke(main, ["init", str(data), "--embedded", "--domain", "finance"])
        .exit_code
        == 0
    )
    _git(data, "add", "-A")
    _git(data, "commit", "-q", "-m", "add context")
    workflow = data / ".github/workflows/ctx-test.yml"
    workflow.write_text(workflow.read_text() + "# the team's step\n")
    stale = workflow.read_text()
    r = CliRunner().invoke(
        main, ["init", str(data), "--embedded", "--domain", "finance", "--json"]
    )
    assert r.exit_code == 1, r.output
    doc = _envelope(r)
    detail = doc["todo"][-1]["detail"]
    assert (
        "ctx upgrade" in detail
        and "with --force" not in detail
        and "rerun" not in detail
    )
    assert doc["todo"][-1]["lines"] == ["  .github/workflows/ctx-test.yml"]
    r = CliRunner().invoke(
        main,
        ["init", str(data), "--embedded", "--domain", "finance", "--force", "--json"],
    )
    assert r.exit_code == 0, r.output
    doc = _envelope(r)
    assert workflow.read_text() == stale
    kept = next(t for t in doc["todo"] if "--force left these" in t["detail"])
    assert "never rewrites an existing file, --force included" in kept["detail"]
    assert kept["lines"] == ["  .github/workflows/ctx-test.yml"]


def test_an_empty_github_is_a_usage_error(tmp_path: Path, fake_gh):
    r = CliRunner().invoke(
        main, ["init", str(tmp_path / "repo"), "--github", "", "--json"]
    )
    assert r.exit_code == 2, r.output
    assert "--github takes owner/name" in _envelope(r)["error"]
    assert fake_gh.calls == [] and not (tmp_path / "repo").exists()


REAL_OKF_SUPPORTED = (
    integrations.okf_supported
)  # conftest stubs it for every test; these test the real one


class _Registry:
    def __init__(self, status: int, body):
        self.status_code, self.body = status, body

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"documentInfo": {}, "okfProperties": {}}, True),
        (200, {"documentInfo": {}, "status": {}}, False),
        (200, {"unrelated": {}}, None),  # not the document registry: can't tell
        (200, ["documentInfo"], None),
        (200, ValueError("not json"), None),
        (403, {"documentInfo": {}}, None),  # a refusing server never turns OKF off
        (404, None, None),
    ],
)
def test_okf_supported_says_false_only_when_the_registry_answers_without_the_aspect(
    monkeypatch, status, body, expected
):
    seen = {}

    def get(url, headers, timeout):
        seen.update(url=url, headers=headers)
        return _Registry(status, body)

    monkeypatch.setattr(integrations.requests, "get", get)
    assert REAL_OKF_SUPPORTED("http://localhost:8080", None) is expected
    assert seen["url"] == "http://localhost:8080" + integrations.DOCUMENT_ASPECTS
    assert seen["headers"] == {}  # a DataHub with auth off gets no Authorization header
    REAL_OKF_SUPPORTED("https://acme.example.com/gms", "tok")
    assert seen["headers"] == {"Authorization": "Bearer tok"}


def test_okf_supported_is_unknown_when_the_server_is_unreachable(monkeypatch):
    def get(*a, **k):
        raise integrations.requests.ConnectionError("refused")

    monkeypatch.setattr(integrations.requests, "get", get)
    assert REAL_OKF_SUPPORTED("http://localhost:1", None) is None


def test_datahub_server_needs_no_token(tmp_path: Path, monkeypatch):
    env = tmp_path / ".datahubenv"
    monkeypatch.setenv("HOME", str(tmp_path))
    for k in ("DATAHUB_GMS_TOKEN", "DATAHUB_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080/")
    assert integrations.datahub_server() == ("http://localhost:8080", None)
    monkeypatch.setenv("DATAHUB_GMS_TOKEN", "tok")
    assert integrations.datahub_server() == ("http://localhost:8080", "tok")
    monkeypatch.delenv("DATAHUB_GMS_URL")
    assert integrations.datahub_server() is None  # no file
    env.write_text("gms:\n  server: https://acme.example.com/gms\n")
    assert integrations.datahub_server() == ("https://acme.example.com/gms", None)
    env.write_text("gms:\n  server: https://acme.example.com/gms\n  token: t2\n")
    assert integrations.datahub_server(env) == ("https://acme.example.com/gms", "t2")
    env.write_text("gms: [not, a, mapping\n")
    assert integrations.datahub_server(env) is None


@pytest.fixture
def okf_probe(tmp_path: Path, monkeypatch):
    """ctx init against a configured DataHub whose okfProperties answer each test sets."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DATAHUB_GMS_URL", "http://localhost:8080")
    monkeypatch.delenv("DATAHUB_GMS_TOKEN", raising=False)
    calls: list[tuple] = []

    def answer(value):
        def probe(url, token):
            calls.append((url, token))
            return value

        monkeypatch.setattr(integrations, "okf_supported", probe)

    answer.calls = calls
    return answer


def _okf_setting(repo: Path):
    return yaml.safe_load((repo / "ctx.yaml").read_text())["publish"]["targets"][0][
        "datahub"
    ]["okf"]


def test_init_writes_okf_false_when_the_datahub_has_no_okf_properties(
    tmp_path: Path, okf_probe
):
    okf_probe(False)
    repo = tmp_path / "repo"
    r = CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"])
    assert r.exit_code == 0, r.output
    assert okf_probe.calls == [("http://localhost:8080", None)]
    assert _okf_setting(repo) is False
    text = (repo / "ctx.yaml").read_text()
    assert (
        "okf: false  # this DataHub has no okfProperties aspect; set true on DataHub 1.10"
        in text
    )
    assert (
        "warning: http://localhost:8080 has no okfProperties aspect, so ctx.yaml sets okf: false and the OKF "
        "import is off" in r.output
    )
    r = CliRunner().invoke(main, ["check", "-C", str(repo)])
    assert r.exit_code == 0, r.output


@pytest.mark.parametrize("answer", [True, None])
def test_init_keeps_okf_true_unless_the_server_says_it_lacks_the_aspect(
    tmp_path: Path, okf_probe, answer
):
    okf_probe(answer)
    repo = tmp_path / "repo"
    r = CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"])
    assert r.exit_code == 0, r.output
    assert len(okf_probe.calls) == 1
    assert _okf_setting(repo) is True
    assert "okfProperties" not in r.output


def test_init_does_not_ask_when_no_datahub_is_configured(
    tmp_path: Path, okf_probe, monkeypatch
):
    okf_probe(False)
    monkeypatch.delenv("DATAHUB_GMS_URL")
    repo = tmp_path / "repo"
    r = CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"])
    assert r.exit_code == 0, r.output
    assert okf_probe.calls == [] and _okf_setting(repo) is True


def test_init_again_never_asks_or_changes_the_teams_ctx_yaml(tmp_path: Path, okf_probe):
    okf_probe(True)
    repo = tmp_path / "repo"
    assert (
        CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"]).exit_code
        == 0
    )
    before = (repo / "ctx.yaml").read_bytes()
    okf_probe(False)
    okf_probe.calls.clear()
    r = CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"])
    assert r.exit_code == 0, r.output
    assert okf_probe.calls == []
    assert (repo / "ctx.yaml").read_bytes() == before


def test_okf_off_warns_only_when_okf_is_false_and_counts_pages_with_tags():
    from types import SimpleNamespace

    from datahub_context.scaffold import okf_off

    pages = [
        SimpleNamespace(path="a.md", fm={"tags": ["churn"]}),
        SimpleNamespace(path="b.md", fm={"tags": [" "], "owners": ["TODO(owner)"]}),
        SimpleNamespace(
            path="c.md", fm={"tags": "churn"}
        ),  # not a list: not a tag OKF maps
        SimpleNamespace(
            path="e.yaml", fm={"tags": ["x"], "owners": ["jdoe"]}
        ),  # an eval
        SimpleNamespace(
            path="d.md", fm={"owners": ["jdoe"], "glossary_terms": ["Churn"]}
        ),
    ]
    assert okf_off({"okf": True}, pages) is None
    assert okf_off({}, pages) is None  # the default is on
    warning = okf_off({"okf": False}, pages)
    assert warning is not None
    assert "OKF import is off: page tags, the page type" in warning
    assert "(1 page(s) have tags)" in warning
    assert "Owners, glossary terms and domains still publish" in warning
    assert "DataHub 1.10 or later" in warning
    assert "have tags" not in (okf_off({"okf": False}, []) or "")


def test_init_again_keeps_okf_false_byte_for_byte_and_with_force(
    tmp_path: Path, okf_probe
):
    okf_probe(False)
    repo = tmp_path / "repo"
    assert (
        CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"]).exit_code
        == 0
    )
    before = (repo / "ctx.yaml").read_bytes()
    okf_probe(True)
    okf_probe.calls.clear()
    r = CliRunner().invoke(main, ["init", str(repo), "--domain", "finance"])
    assert r.exit_code == 0, r.output
    assert okf_probe.calls == [] and (repo / "ctx.yaml").read_bytes() == before
    r = CliRunner().invoke(main, ["init", str(repo), "--domain", "finance", "--force"])
    assert r.exit_code == 0, r.output
    assert _okf_setting(repo) is False


def test_okf_enabled_reads_only_an_explicit_false():
    from datahub_context.scaffold import okf_enabled

    assert okf_enabled("publish:\n  targets:\n  - datahub: {okf: false}\n") is False
    assert okf_enabled("publish:\n  targets:\n  - datahub: {okf: true}\n") is True
    assert okf_enabled("publish:\n  targets:\n  - datahub: {}\n") is True
    assert okf_enabled("project: x\n") is True
    assert okf_enabled("publish: [") is True
    assert okf_enabled(None) is True
