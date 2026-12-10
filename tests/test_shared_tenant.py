# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Adopting ctx on a DataHub tenant other teams share: a page whose frontmatter does not parse is a finding, not a
crash; `ctx import evals` takes only the evals a team asks for; `ctx import datahub --from-map` lists what it would
adopt and asks first."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from datahub_context import pages, standards
from datahub_context.cli import main
from datahub_context.datahub import Document
from datahub_context.importer import name_matches, select_evals

BAD = "---\ntype: Guide\ndescription: Cross-team handbook: retention and churn\n---\n\n# Handbook\n\nBody.\n"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def ctx_repo(tmp_path: Path) -> Path:
    root = tmp_path / "ctx"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    # ctx init commits, and CI runners have no git identity
    _git(root, "config", "user.email", "t@t")
    _git(root, "config", "user.name", "t")
    r = CliRunner().invoke(main, ["init", str(root), "--domain", "analytics"])
    assert r.exit_code == 0, r.output
    _git(
        root, "remote", "add", "origin", "https://github.com/example-org/analytics.git"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", "init")
    return root


def _check(root: Path, *args: str) -> tuple[int, list[dict]]:
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json", *args])
    assert r.exception is None or isinstance(r.exception, SystemExit), r.output
    return r.exit_code, json.loads(r.stdout)["findings"]


# ---------------------------------------------------------------- frontmatter that does not parse


def test_a_page_that_does_not_parse_is_not_a_page():
    assert pages.classify("shared/handbook.md", BAD) is None
    assert pages.classify("shared/evals/x.yaml", "id: eval:x\nquestion: a: b\n") is None
    assert (
        pages.parse("shared/dated.md", "---\ntype: Guide\nat: 2026-13-01\n---\n")
        is None
    )


def test_check_names_the_file_and_line_and_checks_the_rest(ctx_repo: Path):
    (ctx_repo / "shared/handbook.md").write_text(BAD)
    # Another page with a problem of its own: still checked.
    (ctx_repo / "shared/other.md").write_text(
        "---\ntype: Guide\nstatus: shipped\n---\n\n# Other\n\nText.\n"
    )
    code, found = _check(ctx_repo)
    assert code == 1
    okf002 = [f for f in found if f["rule"] == "OKF002"]
    assert [(f["path"], f["line"]) for f in okf002] == [("shared/handbook.md", 3)]
    assert "mapping values are not allowed here" in okf002[0]["message"]
    assert "needs quotes" in okf002[0]["message"]
    assert any(f["rule"] == "OKF005" and f["path"] == "shared/other.md" for f in found)


def test_check_fix_status_test_and_new_do_not_crash(ctx_repo: Path):
    (ctx_repo / "shared/handbook.md").write_text(BAD)
    runner = CliRunner()
    r = runner.invoke(main, ["check", "-C", str(ctx_repo), "--fix"])
    assert r.exit_code == 1 and isinstance(r.exception, SystemExit), r.output
    assert "shared/handbook.md:3" in r.output and "Traceback" not in r.output
    r = runner.invoke(main, ["status", "-C", str(ctx_repo), "--json"])
    assert json.loads(r.stdout)["check"]["errors"] >= 1, r.output
    r = runner.invoke(main, ["test", "-C", str(ctx_repo), "--static"])
    assert r.exit_code == 1 and "OKF002" in r.output, r.output
    r = runner.invoke(main, ["test", "-C", str(ctx_repo)])
    assert (
        r.exit_code == 1
        and "shared/handbook.md:3" in r.output
        and "no eval ran" in r.output
    ), r.output
    r = runner.invoke(
        main,
        ["new", "guide", "retention", "--domain", "analytics", "-C", str(ctx_repo)],
    )
    assert r.exit_code == 0, r.output


def test_an_eval_that_does_not_parse_is_okf002_with_its_line(ctx_repo: Path):
    evals = ctx_repo / "domains/analytics/evals"
    evals.mkdir(parents=True, exist_ok=True)
    (evals / "churn.yaml").write_text(
        "id: eval:churn\nquestion: What is churn: monthly?\n"
    )
    code, found = _check(ctx_repo)
    assert code == 1
    assert [(f["path"], f["line"]) for f in found if f["rule"] == "OKF002"] == [
        ("domains/analytics/evals/churn.yaml", 2)
    ]


def test_a_date_yaml_rejects_is_okf002_on_its_line(ctx_repo: Path):
    with pytest.raises(standards.FrontmatterError, match="month must be in 1..12") as e:
        standards.split_frontmatter(
            "---\ntype: Guide\nid: guide:x\nat: 2026-13-01\n---\nText\n", strict=True
        )
    assert e.value.line == 4
    (ctx_repo / "shared/dated.md").write_text(
        "---\ntype: Guide\ndates:\n  - 2026-01-01\n  - 2026-02-30\n---\n\nText.\n"
    )
    _, found = _check(ctx_repo)
    assert [(f["path"], f["line"]) for f in found if f["rule"] == "OKF002"] == [
        ("shared/dated.md", 5)
    ]
    # a merge key has no value of its own: it doesn't stop the line finder
    (ctx_repo / "shared/dated.md").write_text(
        "---\ntype: Guide\nbase: &b {x: 1}\n<<: *b\nat: 2026-13-01\n---\n\nText.\n"
    )
    _, found = _check(ctx_repo)
    assert [(f["path"], f["line"]) for f in found if f["rule"] == "OKF002"] == [
        ("shared/dated.md", 5)
    ]


def test_a_repo_that_parses_gets_no_new_finding(ctx_repo: Path):
    """recommended-2026.11 is frozen: on a repo whose YAML parses, nothing here adds a finding."""
    (ctx_repo / "shared/fine.md").write_text(
        '---\ntype: Guide\ndescription: "Handbook: retention and churn"\nat: 2026-01-31\n---\n\n# Fine\n\nText.\n'
    )
    _, found = _check(ctx_repo)
    assert not [f for f in found if f["rule"] == "OKF002"]


def test_files_ctx_does_not_read_as_pages_get_no_new_finding(ctx_repo: Path):
    """recommended-2026.11 is frozen: a bad date where the page loader never looks (a README, a listing), or YAML
    that does not parse in an evals/ subfolder ctx does not read evals from, is not OKF002."""
    (ctx_repo / "shared/README.md").write_text(
        "---\ntype: Readme\nat: 2026-13-01\n---\n\n# Shared\n"
    )
    (ctx_repo / "shared/evals/fixtures").mkdir(parents=True)
    (ctx_repo / "shared/evals/fixtures/broken.yaml").write_text("a: b: c\n")
    (ctx_repo / "shared/evals/notes.yml").write_text("a: b: c\n")
    _, found = _check(ctx_repo)
    assert [f for f in found if f["rule"] == "OKF002"] == []


def _deploy(root: Path, monkeypatch, tmp_path: Path):
    for var in ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN", "GITHUB_ACTIONS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return CliRunner().invoke(main, ["deploy", "-C", str(root), "--dry-run"])


def test_deploy_stops_on_a_page_or_eval_that_does_not_parse(
    ctx_repo: Path, monkeypatch, tmp_path: Path
):
    (ctx_repo / "shared/handbook.md").write_text(BAD)
    (ctx_repo / "shared/evals").mkdir(parents=True, exist_ok=True)
    (ctx_repo / "shared/evals/churn.yaml").write_text(
        "id: eval:churn\nquestion: a: b\n"
    )
    _git(ctx_repo, "add", "-A")
    _git(ctx_repo, "commit", "-q", "-m", "broken")
    r = _deploy(ctx_repo, monkeypatch, tmp_path)
    assert r.exit_code == 2, r.output
    assert (
        "not deployed: YAML that does not parse (OKF002; ctx check shows the line): "
        "shared/evals/churn.yaml, shared/handbook.md" in r.output
    )


def test_deploy_check_still_runs_and_fails_on_unparsable_files(
    ctx_repo: Path, monkeypatch, tmp_path: Path
):
    (ctx_repo / "shared/handbook.md").write_text(BAD)
    _git(ctx_repo, "add", "-A")
    _git(ctx_repo, "commit", "-q", "-m", "broken")
    seen = []
    monkeypatch.setattr(
        "datahub_context.cli._deploy", lambda **kw: seen.append(kw["check_only"])
    )
    r = CliRunner().invoke(main, ["deploy", "-C", str(ctx_repo), "--check"])
    assert seen == [True]  # the comparison ran
    assert r.exit_code == 1
    assert (
        "✗ YAML that does not parse (OKF002; ctx check shows the line): shared/handbook.md"
        in r.output
    )

    def differs(**kw):
        raise SystemExit(3)

    monkeypatch.setattr("datahub_context.cli._deploy", differs)
    r = CliRunner().invoke(main, ["deploy", "-C", str(ctx_repo), "--check"])
    assert r.exit_code == 3  # a check that could not run keeps its own exit


def test_deploy_of_a_healthy_repo_goes_on(ctx_repo: Path, monkeypatch, tmp_path: Path):
    # Files ctx does not read as pages may hold YAML it cannot read: they never stopped a deploy.
    (ctx_repo / "shared/README.md").write_text(
        "---\ntype: Readme\nat: 2026-13-01\n---\n\n# Shared\n"
    )
    _git(ctx_repo, "add", "-A")
    _git(ctx_repo, "commit", "-q", "-m", "readme")
    r = _deploy(ctx_repo, monkeypatch, tmp_path)
    assert "not deployed" not in r.output
    assert r.exit_code == 3 and "DataHub credentials" in r.output, r.output


# ---------------------------------------------------------------- ctx import evals filters


def _eval(n: int, name: str, **extra) -> dict:
    return {
        "urn": f"urn:li:eval:{n}",
        "name": name,
        "question": f"{name}?",
        "evalType": "SQL",
        "referenceOutputs": [{"output": "SELECT * FROM db.s.accounts"}],
        **extra,
    }


def _domain(urn: str, name: str) -> dict:
    return {"domain": {"urn": urn, "properties": {"name": name}}}


EVALS = [
    _eval(
        1,
        "Monthly churn",
        domain=_domain("urn:li:domain:growth", "Growth"),
    ),
    _eval(2, "Churn by plan", domain=_domain("urn:li:domain:finance", "Finance")),
    _eval(3, "Weekly revenue"),
]


@pytest.mark.parametrize(
    ("kwargs", "names"),
    [
        ({}, ["Monthly churn", "Churn by plan", "Weekly revenue"]),
        ({"matches": ["churn"]}, ["Monthly churn", "Churn by plan"]),
        ({"matches": ["churn*"]}, ["Churn by plan"]),  # a glob matches the whole name
        (
            {"matches": ["CHURN", "revenue"]},
            ["Monthly churn", "Churn by plan", "Weekly revenue"],
        ),
        ({"urns": ["urn:li:eval:3"]}, ["Weekly revenue"]),
        (
            {"urns": ["urn:li:eval:1", "urn:li:eval:2"], "matches": ["plan"]},
            ["Churn by plan"],
        ),
        ({"domains": ["growth"]}, ["Monthly churn"]),
        ({"domains": ["Finance"]}, ["Churn by plan"]),
        ({"domains": ["urn:li:domain:finance"]}, ["Churn by plan"]),
    ],
)
def test_select_evals(kwargs, names):
    assert [e["name"] for e in select_evals(EVALS, **kwargs)] == names


def test_name_matches():
    assert name_matches("Monthly churn", "CHURN")
    assert name_matches("Monthly churn", "monthly*")
    assert not name_matches("Monthly churn", "churn*")


class FakeEvals:
    def __init__(self, evals: list[dict]):
        self._evals, self.asked = evals, []

    def evals(self, **kwargs):
        self.asked.append(kwargs)
        return self._evals


def _import_evals(root: Path, monkeypatch, evals: list[dict], *args: str):
    fake = FakeEvals(evals)
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: fake)
    r = CliRunner().invoke(main, ["import", "evals", "-C", str(root), *args])
    return r, fake


def test_import_evals_lists_each_and_filters(ctx_repo: Path, monkeypatch):
    r, fake = _import_evals(ctx_repo, monkeypatch, EVALS, "--match", "churn")
    assert r.exit_code == 0, r.output
    assert fake.asked == [{}]
    lines = r.output.splitlines()
    assert lines[0] == "Imported 2 eval(s) of 3 on the tenant:"
    assert (
        lines[1] == "  Monthly churn  shared/evals/monthly_churn.yaml  covers 1  "
        "suggested domain: none (no domain's guides cover its tables)"
    )
    assert (
        lines[2]
        == f"  Churn by plan  shared/evals/churn_by_plan.yaml  covers 1  {NONE}"
    )
    assert sorted(p.name for p in (ctx_repo / "shared/evals").glob("*.yaml")) == [
        "churn_by_plan.yaml",
        "monthly_churn.yaml",
    ]
    written = yaml.safe_load((ctx_repo / "shared/evals/monthly_churn.yaml").read_text())
    assert written["provenance"]["datahub"] == "urn:li:eval:1"


def test_import_evals_dry_run_writes_nothing(ctx_repo: Path, monkeypatch):
    r, _ = _import_evals(ctx_repo, monkeypatch, EVALS, "--dry-run")
    assert r.exit_code == 0, r.output
    assert r.output.splitlines()[0] == "Would import 3 eval(s):"
    assert "Nothing written (--dry-run)." in r.output
    assert not (ctx_repo / "shared/evals").exists() or not list(
        (ctx_repo / "shared/evals").glob("*.yaml")
    )


def test_import_evals_asks_datahub_to_filter_what_it_can(ctx_repo: Path, monkeypatch):
    r, fake = _import_evals(
        ctx_repo,
        monkeypatch,
        EVALS,
        "--agent",
        "urn:li:dataHubAgent:sales",
        "--type",
        "sql",
        "--domain",
        "Growth",
        "--dry-run",
    )
    assert r.exit_code == 0, r.output
    assert fake.asked == [
        {
            "agent": "urn:li:dataHubAgent:sales",
            "eval_type": "SQL",
            "domain": True,
        }
    ]
    assert r.output.splitlines()[0] == "Would import 1 eval(s) of 3 listed:"


def test_import_evals_hints_at_filters_past_ten(ctx_repo: Path, monkeypatch):
    many = [_eval(i, f"Question {i}") for i in range(11)]
    r, _ = _import_evals(ctx_repo, monkeypatch, many, "--dry-run")
    assert (
        "hint: that is every eval on the tenant" in r.output and "--match" in r.output
    )
    r, _ = _import_evals(ctx_repo, monkeypatch, many[:10], "--dry-run")
    assert "hint:" not in r.output
    r, _ = _import_evals(
        ctx_repo, monkeypatch, many, "--match", "question", "--dry-run"
    )
    assert "hint:" not in r.output


def test_import_evals_warns_of_an_urn_the_tenant_lacks(ctx_repo: Path, monkeypatch):
    r, _ = _import_evals(
        ctx_repo, monkeypatch, EVALS, "--urn", "urn:li:eval:9", "--dry-run"
    )
    assert "warning: no eval urn:li:eval:9 on the tenant" in r.output
    assert "Would import 0 eval(s) of 3 on the tenant." in r.output
    # A server-side filter may be what left it out: the warning does not say the tenant lacks it.
    r, _ = _import_evals(
        ctx_repo,
        monkeypatch,
        EVALS,
        "--urn",
        "urn:li:eval:9",
        "--type",
        "sql",
        "--dry-run",
    )
    assert (
        "warning: no eval urn:li:eval:9 among the evals --type let through" in r.output
    )
    assert "on the tenant" not in r.output.splitlines()[0]


def test_owner_is_not_offered(ctx_repo: Path, monkeypatch):
    """listEvals reads no ownership aspect, so an owner filter would always import nothing."""
    r, _ = _import_evals(ctx_repo, monkeypatch, EVALS, "--owner", "ana")
    assert r.exit_code == 2 and "No such option '--owner'" in r.output


ADOPTED = """id: eval:monthly
tier: gate
owners: [ana]
question: Monthly churn?
covers: [table:db.s.accounts]
grading: query
reference_query: churn.sql
gate: domain
provenance:
  datahub: urn:li:eval:1
  name: Monthly churn
"""


def _adopted_repo(root: Path) -> Path:
    """Eval urn1, imported earlier and adopted by a domain: moved, renamed and curated."""
    evals = root / "domains/analytics/evals"
    evals.mkdir(parents=True, exist_ok=True)
    (evals / "monthly.yaml").write_text(ADOPTED)
    (evals / "churn.sql").write_text("SELECT 1 FROM db.s.accounts\n")
    return evals


NONE = "suggested domain: none (no domain's guides cover its tables)"


@pytest.mark.parametrize("force", [False, True])
def test_an_eval_the_repo_has_is_skipped_and_new_ones_import(
    ctx_repo: Path, monkeypatch, force: bool
):
    evals = _adopted_repo(ctx_repo)
    before = sorted(p.name for p in evals.iterdir())
    tenant = [_eval(1, "Monthly churn"), _eval(2, "Monthly churn"), _eval(3, "Churn")]
    r, _ = _import_evals(ctx_repo, monkeypatch, tenant, *(["--force"] if force else []))
    assert r.exit_code == 0, r.output
    assert r.output.splitlines() == [
        "Imported 2 eval(s):",
        f"  Monthly churn  shared/evals/monthly_churn.yaml  covers 1  {NONE}",
        f"  Churn  shared/evals/churn.yaml  covers 1  {NONE}",
        "Already in the repo, skipped (1):",
        "  Monthly churn  domains/analytics/evals/monthly.yaml",
        # SPEC §7.3.3: an import turns evals on when the datahub target does not set them.
        "Turned evals on (evals: true on the datahub target in ctx.yaml): ctx deploy publishes the imported evals",
        # Staged, so `git mv` moves them: the four files written and ctx.yaml.
        "Staged 5 file(s) with git add, so git mv moves them.",
    ]
    # The adopted eval is untouched: its tier, owners, gate and reference file stay.
    assert (evals / "monthly.yaml").read_text() == ADOPTED
    assert sorted(p.name for p in evals.iterdir()) == before
    # A new one never takes an existing eval's id or file name.
    new = yaml.safe_load((ctx_repo / "shared/evals/monthly_churn.yaml").read_text())
    assert (
        new["id"] == "eval:monthly_churn"
        and new["provenance"]["datahub"] == "urn:li:eval:2"
    )


def test_dry_run_reports_skips_and_the_clash_the_run_would_stop_on(
    ctx_repo: Path, monkeypatch
):
    _adopted_repo(ctx_repo)
    r, _ = _import_evals(
        ctx_repo, monkeypatch, [_eval(1, "Monthly churn")], "--dry-run"
    )
    assert r.exit_code == 0, r.output
    assert r.output.splitlines() == [
        "Would import 0 eval(s).",
        "Already in the repo, skipped (1):",
        "  Monthly churn  domains/analytics/evals/monthly.yaml",
        "Nothing written (--dry-run).",
    ]
    # A file in shared/evals that is not an eval still clashes with nothing: new names avoid it.
    (ctx_repo / "shared/evals").mkdir(parents=True, exist_ok=True)
    (ctx_repo / "shared/evals/weekly.yaml").write_text("notes: not an eval\n")
    r, _ = _import_evals(ctx_repo, monkeypatch, [_eval(4, "Weekly")], "--dry-run")
    assert (
        "  Weekly  shared/evals/weekly_2.yaml" in r.output
        and "would stop" not in r.output
    )
    # Nor an id an eval in the repo already has, wherever it sits.
    r, _ = _import_evals(ctx_repo, monkeypatch, [_eval(6, "Monthly")], "--dry-run")
    assert "  Monthly  shared/evals/monthly_2.yaml" in r.output


def test_a_new_name_clash_stops_the_run_and_the_dry_run_says_so(
    ctx_repo: Path, monkeypatch
):
    # Whatever would stop the run, the dry run says it too.
    monkeypatch.setattr(
        "datahub_context.cli._clash",
        lambda *a: "1 file(s) exist, e.g. x; use --force to overwrite",
    )
    r, _ = _import_evals(ctx_repo, monkeypatch, [_eval(5, "New")], "--dry-run")
    assert (
        "The run would stop: 1 file(s) exist, e.g. x; use --force to overwrite."
        in r.output
    )


# ---------------------------------------------------------------- --from-map lists and asks


def _doc(n: int, title: str, domain: tuple[str, str] | None = None) -> Document:
    return Document(
        urn=f"urn:li:document:d{n}",
        title=title,
        text=f"How {title.lower()} works.",
        subtype="Decision",
        platform="datahub",
        state=None,
        backlink=None,
        domain=domain,
    )


DOCS = [
    _doc(1, "Churn definition", ("urn:li:domain:growth", "Growth")),
    _doc(2, "Revenue recognition", ("urn:li:domain:finance", "Finance")),
    _doc(3, "Churn window", ("urn:li:domain:finance", "Finance")),
]


class FakeDocs:
    """DataHub's documents: `DOCS` through search, and `unindexed` too when read by URN (search lags)."""

    ui = "https://datahub.example.com"

    def __init__(self):
        self.asked: list[dict] = []
        self.unindexed: list[Document] = []

    def documents(self, **kwargs):
        self.asked.append(kwargs)
        domain = kwargs.get("domain")
        return [
            d if domain else Document(**{**d.__dict__, "domain": None}) for d in DOCS
        ]

    def document(self, urn, domain=False):
        found = [d for d in DOCS + self.unindexed if d.urn == urn]
        return Document(**{**found[0].__dict__, "domain": None}) if found else None


@pytest.fixture
def from_map(ctx_repo: Path, tmp_path: Path, monkeypatch) -> FakeDocs:
    listed = tmp_path / "candidates.yaml"
    listed.write_text(
        yaml.safe_dump({"adopt": [{"urn": d.urn, "title": d.title} for d in DOCS]})
    )
    monkeypatch.setattr(
        "datahub_context.reconcile.candidates_path", lambda repo: listed
    )
    fake = FakeDocs()
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: fake)
    monkeypatch.setattr(
        "datahub_context.importer.tenant_exists",
        lambda dh, *a, **k: lambda names: set(),
    )
    return fake


def _adopt(root: Path, *args: str, stdin: str | None = None):
    return CliRunner().invoke(
        main, ["import", "datahub", "-C", str(root), *args], input=stdin
    )


def _written(root: Path) -> list[str]:
    return sorted(
        p.name for p in (root / "shared").rglob("*.md") if p.parent.name == "decisions"
    )


def test_from_map_without_a_terminal_lists_and_stops(ctx_repo: Path, from_map):
    r = _adopt(ctx_repo, "--from-map")
    assert r.exit_code == 2
    lines = r.output.splitlines()
    assert lines[0] == "Would adopt 3 document(s) of 3 the last ctx reconcile listed:"
    assert (
        lines[1]
        == "  Churn definition  shared/decisions/churn-definition.md  suggested domain: none"
    )
    assert (
        "Rerun with --yes to adopt these 3, or narrow the list with --match, --domain or --urn."
        in r.output
    )
    assert _written(ctx_repo) == []


def test_from_map_yes_adopts_and_lists(ctx_repo: Path, from_map):
    r = _adopt(ctx_repo, "--from-map", "--yes")
    assert r.exit_code == 0, r.output
    assert r.output.splitlines()[0] == "Adopted 3 document(s) of 3 requested."
    assert _written(ctx_repo) == [
        "churn-definition.md",
        "churn-window.md",
        "revenue-recognition.md",
    ]


def test_from_map_asks_at_a_terminal(ctx_repo: Path, from_map, monkeypatch):
    monkeypatch.setattr("datahub_context.cli._interactive", lambda: True)
    r = _adopt(ctx_repo, "--from-map", stdin="n\n")
    assert r.exit_code == 0 and "Nothing adopted." in r.output, r.output
    assert _written(ctx_repo) == []
    r = _adopt(ctx_repo, "--from-map", stdin="y\n")
    assert r.exit_code == 0 and "Adopted 3 document(s)" in r.output, r.output
    assert len(_written(ctx_repo)) == 3


def test_from_map_narrowed_by_match_and_domain(ctx_repo: Path, from_map):
    r = _adopt(
        ctx_repo, "--from-map", "--match", "churn", "--domain", "Finance", "--yes"
    )
    assert r.exit_code == 0, r.output
    assert from_map.asked == [{"domain": True}]
    assert _written(ctx_repo) == ["churn-window.md"]
    r = _adopt(ctx_repo, "--from-map", "--match", "*/decisions/revenue-*", "--dry-run")
    assert r.exit_code == 0, r.output
    assert (
        r.output.splitlines()[0]
        == "Would adopt 1 document(s) of 3 the last ctx reconcile listed (narrowed by --match/--domain):"
    )
    assert (
        "Revenue recognition" in r.output and "Nothing written (--dry-run)." in r.output
    )


def test_urn_alone_adopts_as_before(ctx_repo: Path, from_map):
    r = _adopt(ctx_repo, "--urn", "urn:li:document:d2")
    assert r.exit_code == 0, r.output
    assert r.output.splitlines()[0] == "Adopted 1 document(s) of 1 requested."
    assert _written(ctx_repo) == ["revenue-recognition.md"]


def test_urn_reads_the_document_by_its_urn_and_adopts_one_without_a_subtype_as_a_guide(
    ctx_repo: Path, from_map
):
    """The setup guide: "adopt it by URN". A document made moments ago is not in search yet, and most documents on
    a tenant have no subtype: both are adopted, the second as a Guide."""
    plain = Document(**{**_doc(7, "Refund handling").__dict__, "subtype": None})
    dbt = Document(**{**_doc(8, "Model docs").__dict__, "subtype": "dbt Documentation"})
    from_map.unindexed = [plain, dbt]
    r = _adopt(ctx_repo, "--urn", plain.urn, "--urn", dbt.urn)
    assert r.exit_code == 0, r.output
    assert r.output.splitlines()[0] == "Adopted 2 document(s) of 2 requested."
    assert (
        f"note: {plain.urn}: has no subtype in DataHub; adopted as a Guide" in r.output
    )
    assert (
        f"note: {dbt.urn}: subtype dbt Documentation is not a kind ctx adopts; adopted as a Guide"
        in r.output
    )
    page = (ctx_repo / "shared/guides/refund-handling.md").read_text()
    assert "type: Guide" in page and "How refund handling works." in page
    assert from_map.asked == []  # no search scan for --urn


def test_urn_not_adopted_says_why_and_fails(ctx_repo: Path, from_map):
    anchor = Document(
        **{**_doc(9, "Orders anchor").__dict__, "subtype": "Semantic Anchor"}
    )
    from_map.unindexed = [anchor]
    r = _adopt(
        ctx_repo,
        "--urn",
        "urn:li:document:d2",
        "--urn",
        "urn:li:document:gone",
        "--urn",
        anchor.urn,
    )
    assert r.exit_code == 1, r.output
    assert "Adopted 1 document(s) of 3 requested." in r.output
    assert (
        "error: not adopted: urn:li:document:gone: DataHub has no document with this URN, or the token may not "
        "read it" in r.output
    )
    assert (
        f"error: not adopted: {anchor.urn}: is a semantic anchor, which stays in DataHub"
        in r.output
    )
    assert _written(ctx_repo) == ["revenue-recognition.md"]
    r = _adopt(ctx_repo, "--urn", "urn:li:document:gone", "--dry-run")
    assert r.exit_code == 1 and "Would adopt 0 document(s)." in r.output, r.output


def test_from_map_still_skips_a_document_without_a_kind_ctx_adopts(
    ctx_repo: Path, from_map, monkeypatch
):
    plain = Document(**{**_doc(7, "Refund handling").__dict__, "subtype": None})
    monkeypatch.setattr(from_map, "documents", lambda **kw: [*DOCS, plain])
    listed = yaml.safe_dump({"adopt": [{"urn": d.urn} for d in [*DOCS, plain]]})
    from datahub_context import reconcile

    reconcile.candidates_path("").write_text(listed)
    r = _adopt(ctx_repo, "--from-map", "--yes")
    assert r.exit_code == 0, r.output
    assert f"note: {plain.urn}: subtype None is not adoptable; skipped" in r.output
    assert r.output.splitlines()[0] == "Adopted 3 document(s) of 4 requested."


def test_match_needs_from_map(ctx_repo: Path, from_map):
    r = _adopt(ctx_repo, "--urn", "urn:li:document:d2", "--match", "x")
    assert (
        r.exit_code == 2 and "--match and --domain narrow --from-map's list" in r.output
    )


def test_datahub_reads_one_document_by_its_urn():
    from datahub_context.datahub import DataHub

    dh = DataHub("http://x/gms", "t")
    sent: list[dict] = []
    doc = {
        "urn": "urn:li:document:d7",
        "subType": None,
        "info": {"title": "Refund handling", "contents": {"text": "How refunds work."}},
    }

    def graphql(query, variables=None):
        sent.append(variables)
        if variables["u"] == "urn:li:document:typo":
            # As DataHub answers a URN it has nothing for: the key aspect alone, so the URN and no info.
            return {"document": {"urn": variables["u"], "subType": None, "info": None}}
        return {"document": doc if variables["u"] == doc["urn"] else None}

    dh.graphql = graphql  # type: ignore[method-assign]
    got = dh.document("urn:li:document:d7")
    assert got and got.title == "Refund handling" and got.subtype is None
    assert got.text == "How refunds work." and not got.folder
    assert dh.document("urn:li:document:gone") is None
    assert dh.document("urn:li:document:typo") is None  # not an empty Guide
    assert sent == [
        {"u": "urn:li:document:d7"},
        {"u": "urn:li:document:gone"},
        {"u": "urn:li:document:typo"},
    ]
