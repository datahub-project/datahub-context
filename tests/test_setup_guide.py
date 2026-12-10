# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What a setup guide promises, made true: owners from CODEOWNERS, domains by exact name, imports that stage what
they write, a marker-only first publish, the import's field-by-field differences, a suggested domain for every
imported eval, no EVL002 on a METADATA eval, init's wording on an existing repo, and the deploy's job summary."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from test_deploy_hooks import EP, _deploy

from datahub_context import codeowners, importer, integrations
from datahub_context import deploy as dp
from datahub_context import deploy_evals as de
from datahub_context import eval_files as ef
from datahub_context import plugins as pl
from datahub_context import reconcile as rc
from datahub_context.cli import main
from datahub_context.identity import file_urn
from datahub_context.lint import lint
from datahub_context.pages import Repo
from datahub_context.ruleset import PRESETS

GROUP = "urn:li:corpGroup:g-browsers"
ADMINS = "urn:li:corpGroup:context-admins"
JDOE = "urn:li:corpuser:jdoe"
GROUPS = {
    GROUP: {"name": "Browsers-Owners"},
    ADMINS: {"name": "context admins"},
    "urn:li:corpGroup:marketing-1": {"name": "marketing"},
    "urn:li:corpGroup:marketing-2": {"properties": {"displayName": "Marketing"}},
}
LEAD = "urn:li:corpuser:lead@example.com"
USERS = {
    JDOE: {"username": "jdoe", "properties": {"email": "jane@example.com"}},
    LEAD: {"username": "lead@example.com"},
}


def gql(query: str, variables: dict[str, Any]) -> dict[str, Any]:
    """DataHub's GraphQL as the owner lookups use it. Search is fuzzy: it returns every user or group."""
    if "searchAcrossEntities" in query:
        pool = GROUPS if variables["types"] == ["CORP_GROUP"] else USERS
        return {
            "searchAcrossEntities": {
                "searchResults": [
                    {"entity": {"urn": u, "properties": {}, **d}}
                    for u, d in pool.items()
                ]
            }
        }
    return {
        "entities": [
            {"urn": u, "exists": u in GROUPS or u in USERS} for u in variables["urns"]
        ]
    }


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


# ---------------------------------------------------------------- CODEOWNERS


CODEOWNERS = """# routing
*                     @example-org/context-admins
/domains/browsers/    @example-org/browsers-owners   # the team
/domains/marketing/   @example-org/nobody jane@example.com
docs/*                @jdoe
*.sql                 @example-org/sql-reviewers
"""


@pytest.mark.parametrize(
    "path,owners",
    [
        ("README.md", ["@example-org/context-admins"]),
        ("shared/guides/a.md", ["@example-org/context-admins"]),
        ("domains/browsers/guides/a.md", ["@example-org/browsers-owners"]),
        ("domains/marketing/evals/x.yaml", ["@example-org/nobody", "jane@example.com"]),
        ("docs/a.md", ["@jdoe"]),
        # `docs/*` is not recursive, as GitHub reads it.
        ("docs/sub/a.md", ["@example-org/context-admins"]),
        # Last match wins: an unanchored pattern matches at any depth.
        ("domains/browsers/evals/x.sql", ["@example-org/sql-reviewers"]),
    ],
)
def test_codeowners_last_match_wins_as_github_reads_it(path, owners):
    assert codeowners.owners_for(codeowners.parse(CODEOWNERS), path) == owners


def test_a_codeowners_entry_resolves_to_a_datahub_user_or_group():
    found, why, errored = codeowners.resolve(
        [
            "@example-org/browsers-owners",  # a group's name, any case
            "@example-org/g-browsers",  # a group's id
            "@example-org/context-admins",  # mapped explicitly
            "@jdoe",  # a user's id
            "jane@example.com",  # a user's email
            "@example-org/marketing",  # two groups have that name
            "@example-org/nobody",
        ],
        gql,
        codeowners.mapping(
            {"owners": {"map": {"@Example-Org/Context-Admins": ADMINS}}}
        ),
    )
    assert found == {
        "@example-org/browsers-owners": GROUP,
        "@example-org/g-browsers": GROUP,
        "@example-org/context-admins": ADMINS,
        "@jdoe": JDOE,
        "jane@example.com": JDOE,
    }
    assert (
        "urn:li:corpGroup:marketing-1, urn:li:corpGroup:marketing-2"
        in why["@example-org/marketing"]
    )
    assert "names no DataHub group" in why["@example-org/nobody"]
    assert errored == set()
    assert "owners.map" in why["@example-org/nobody"]


def test_every_lookup_failing_is_said_once():
    def refused(_q, _v):
        raise RuntimeError("401 Unauthorized")

    with pytest.raises(RuntimeError, match="401"):
        codeowners.resolve(["@example-org/a", "@b"], refused)


def test_owners_map_problems():
    assert codeowners.map_problems({}) == []
    assert codeowners.map_problems({"owners": {"map": {"@a/b": GROUP}}}) == []
    assert codeowners.map_problems({"owners": {"map": {"@a/b": "team-b"}}}) == [
        "owners.map: @a/b: 'team-b' is not a urn:li:corpuser: or urn:li:corpGroup: URN"
    ]
    assert codeowners.map_problems({"owners": ["@a/b"]})


BROWSERS = "domains/browsers/guides/active-users.md"
OWNED = "domains/browsers/guides/owned.md"
PLACEHOLDER = "domains/marketing/guides/campaigns.md"


@pytest.fixture
def owners_repo(tmp_path: Path) -> Path:
    root = tmp_path / "ctx"
    files = {
        "CODEOWNERS": CODEOWNERS,
        "ctx.yaml": "project: t\ndomains:\n  browsers: {name: Browsers}\n  marketing: {name: Marketing}\n",
        BROWSERS: "---\nid: guide:active-users\ntype: Guide\ntitle: Active users\ndescription: d\n---\n\nText.\n",
        OWNED: "---\nid: guide:owned\ntype: Guide\ntitle: Owned\ndescription: d\nowners: [lead@example.com]\n"
        "---\n\nText.\n",
        PLACEHOLDER: "---\nid: guide:campaigns\ntype: Guide\ntitle: Campaigns\ndescription: d\n"
        "owners: ['TODO(owner)']\n---\n\nText.\n",
    }
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    return root


def test_a_page_that_names_no_owner_takes_codeowners(owners_repo):
    graph = dp.plan(Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {})
    assert graph["codeowners_file"] == "CODEOWNERS"
    assert graph["github_owners"] == {
        BROWSERS: ["@example-org/browsers-owners"],
        PLACEHOLDER: ["@example-org/nobody", "jane@example.com"],
    }
    assert graph["codeowners"] == [BROWSERS, PLACEHOLDER]
    dp.check_owners(graph, gql)
    out = dp.github_owners(graph, gql)
    # CODEOWNERS' owners are kept apart: ctx adds them, unattributed, and never removes one.
    assert graph["docs"][BROWSERS]["codeowners_owners"] == [GROUP]
    assert graph["docs"][BROWSERS]["owners"] == []
    assert graph["docs"][PLACEHOLDER]["codeowners_owners"] == [JDOE]
    # Explicit owners win: CODEOWNERS is not read for them.
    assert graph["docs"][OWNED]["owners"] == ["urn:li:corpuser:lead@example.com"]
    # What resolves to no one is listed, not an error.
    assert [(o.path, o.owner) for o in out] == [(PLACEHOLDER, "@example-org/nobody")]
    assert out[0].why.startswith("(from CODEOWNERS) names no DataHub group")
    line = dp.owner_lines(out)[0]
    assert line.startswith(
        f"owner @example-org/nobody (1 file: {PLACEHOLDER}) (from CODEOWNERS)"
    )


def test_a_github_team_written_in_owners_is_looked_up_too(owners_repo):
    page = owners_repo / OWNED
    page.write_text(
        page.read_text().replace(
            "[lead@example.com]", "['@example-org/browsers-owners']"
        )
    )
    _git(owners_repo, "commit", "-qam", "team")
    graph = dp.plan(Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {})
    assert graph["github_owners"][OWNED] == ["@example-org/browsers-owners"]
    assert OWNED not in graph["codeowners"]
    dp.github_owners(graph, gql)
    assert graph["docs"][OWNED]["owners"] == [GROUP]
    assert dp.effective_owners(
        ["@example-org/browsers-owners", "a@example.com"],
        OWNED,
        {"resolved": graph["github_resolved"]},
    ) == [GROUP, "a@example.com"]


@pytest.mark.parametrize("okf", [True, False])
def test_codeowners_owners_are_published_with_the_page(owners_repo, tmp_path, okf):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.run.pipeline import Pipeline

    graph = dp.plan(
        Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {"okf": okf}
    )
    dp.check_owners(graph, gql)
    dp.github_owners(graph, gql)
    out = tmp_path / "mcps.json"
    rec = dp.recipe(
        repo_path=owners_repo,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": okf},
        sink={"type": "file", "config": {"filename": str(out)}},
        graph=graph,
    )
    rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    Pipeline.create(rec).run()
    mcps = json.loads(out.read_text())

    def owners(path: str) -> str:
        urn = file_urn("example-org/context", path)
        return json.dumps(
            [
                m
                for m in mcps
                if m.get("entityUrn") == urn and m.get("aspectName") == "ownership"
            ]
        )

    assert GROUP in owners(BROWSERS)
    assert JDOE in owners(PLACEHOLDER)
    assert "lead@example.com" in owners(OWNED) and GROUP not in owners(OWNED)


def test_codeowners_owners_are_never_handed_to_the_okf_import():
    found = {"resolved": {"@example-org/browsers-owners": GROUP}, "errored": set()}
    # A page that names no owner: the import gets nothing; ctx adds CODEOWNERS' owners itself.
    assert dp.effective_owners(None, BROWSERS, found) is None
    assert dp.effective_owners(["TODO(owner)"], BROWSERS, found) == ["TODO(owner)"]
    # Nothing looked up (a dry run without credentials): as written.
    assert dp.effective_owners(None, BROWSERS, None) is None
    assert dp.effective_owners(["a@example.com"], BROWSERS, found) == ["a@example.com"]


def test_a_failed_lookup_is_handed_on_unresolved_so_nothing_is_removed():
    found = {"resolved": {}, "errored": {"@example-org/flaky"}}
    # Kept as written: the import cannot resolve it, so it removes nothing from the key.
    assert dp.effective_owners(
        ["@example-org/flaky", "a@example.com"], OWNED, found
    ) == [
        "@example-org/flaky",
        "a@example.com",
    ]
    # One that names no one is left out, as before.
    assert (
        dp.effective_owners(
            ["@example-org/nobody"], OWNED, {"resolved": {}, "errored": set()}
        )
        == []
    )


def test_resolve_marks_failed_lookups_and_shares_its_cache():
    calls: list = []

    def flaky(q, v):
        calls.append(v)
        if "q" in v and v["q"] == "flaky":
            raise RuntimeError("timeout")
        return gql(q, v)

    cache: codeowners.Cache = {}
    found, why, errored = codeowners.resolve(
        ["@example-org/flaky", "@jdoe"], flaky, cache=cache
    )
    assert found == {"@jdoe": JDOE} and errored == {"@example-org/flaky"}
    assert "could not be looked up" in why["@example-org/flaky"]
    n = len(calls)
    codeowners.resolve(["@jdoe", "@example-org/flaky"], flaky, cache=cache)
    assert len(calls) == n  # asked once per deploy, pages and evals alike


def test_an_eval_that_names_no_owner_takes_codeowners(owners_repo):
    evals = owners_repo / "domains/browsers/evals"
    evals.mkdir(parents=True)
    (evals / "dau.yaml").write_text(
        "id: eval:dau\ntier: candidate\ngrading: answer\nquestion: How many?\nreference_answer: '3'\n"
        "owners: ['TODO(owner)']\n"
    )
    (evals / "mine.yaml").write_text(
        "id: eval:mine\ntier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: '1'\n"
        "owners: ['@jdoe']\n"
    )
    _git(owners_repo, "add", "-A")
    _git(owners_repo, "commit", "-qm", "evals")
    repo = Repo(owners_repo, ref="HEAD")
    found, _ = de.collect(repo, repo.config())
    out, problems = dp.eval_owners(found, repo, gql)
    by_id = {e.id: e for e in out}
    assert by_id["eval:dau"].owners_checked == (GROUP,)
    assert by_id["eval:mine"].owners_checked == (JDOE,)
    assert problems == []


def test_an_eval_keeps_only_the_codeowners_entries_datahub_has(owners_repo):
    """The access check counts an eval's CODEOWNERS owners only when the deploy would add them: a team DataHub has
    no group for (`@example-org/nobody`) is added to nothing, so it needs no Edit Owners on evals."""
    for domain in ("browsers", "marketing"):
        evals = owners_repo / f"domains/{domain}/evals"
        evals.mkdir(parents=True)
        (evals / f"{domain}.yaml").write_text(
            f"id: eval:{domain}\ntier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: '1'\n"
            "owners: ['TODO(owner)']\n"
        )
    _git(owners_repo, "add", "-A")
    _git(owners_repo, "commit", "-qm", "evals")
    repo = Repo(owners_repo, ref="HEAD")
    found, _ = de.collect(repo, repo.config())
    as_written = {e.id: e.owners_codeowners for e in found}
    assert as_written["eval:marketing"] == ("@example-org/nobody", "jane@example.com")
    out = {e.id: e for e in dp.eval_owners(found, repo, gql)[0]}
    assert out["eval:browsers"].owners_codeowners == ("@example-org/browsers-owners",)
    assert out["eval:marketing"].owners_codeowners == ("jane@example.com",)
    assert out["eval:marketing"].owners_checked == (JDOE,)


def test_the_access_check_counts_no_codeowners_owner_when_the_lookup_fails(owners_repo):
    """A deploy whose owner lookups fail publishes the evals without those owners, so its access check, which
    looks them up the same way first, counts none."""
    from datahub_context.cli import _owners_looked_up

    evals = owners_repo / "domains/browsers/evals"
    evals.mkdir(parents=True)
    (evals / "dau.yaml").write_text(
        "id: eval:dau\ntier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: '1'\n"
        "owners: ['TODO(owner)']\n"
    )
    _git(owners_repo, "add", "-A")
    _git(owners_repo, "commit", "-qm", "evals")
    repo = Repo(owners_repo, ref="HEAD")
    found, _ = de.collect(repo, repo.config())

    def refused(q: str, v: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("403")

    (got,) = _owners_looked_up(found, repo, refused, None)
    assert got.owners_codeowners == () and got.owners_checked == ()
    (got,) = _owners_looked_up(found, repo, gql, None)
    assert got.owners_codeowners == (
        "@example-org/browsers-owners",
    ) and got.owners_checked == (GROUP,)


def test_the_dry_run_summary_names_codeowners_owners(owners_repo):
    from datahub_context import deploy_mode as dm

    pages = dp.preview(Repo(owners_repo, ref="HEAD"))
    text = dm.job_summary(
        "example-org/context",
        "a" * 40,
        pages,
        no_identity=[],
        held={},
        unresolved=[],
        warnings=[],
        closing=".",
    )
    assert (
        f"| `{BROWSERS}` | Active users | `@example-org/browsers-owners` (CODEOWNERS) |"
        in text
    )
    assert "have no owners" not in text


# ---------------------------------------------------------------- domains by exact name


def test_a_domain_with_a_unique_name_is_not_ambiguous():
    top = [
        ("urn:li:domain:web-marketing", "Web Marketing"),
        ("urn:li:domain:m1", "Marketing"),
        ("urn:li:domain:m2", "marketing "),
        ("urn:li:domain:m3", "Marketing"),
    ]
    specs = {
        "marketing": {"name": " web marketing "},
        "ads": {"name": "Marketing"},
        "browsers": {},
    }
    m = rc.match_domains(specs, {}, lambda parent: top if parent is None else [])
    assert m.linked == {
        "marketing": {"urn": "urn:li:domain:web-marketing", "match": "name"}
    }
    why = dict(m.unmatched)
    assert why["ads"] == (
        "3 DataHub domains named Marketing at the top level: urn:li:domain:m1, urn:li:domain:m2, urn:li:domain:m3"
    )
    assert why["browsers"] == "no DataHub domain named browsers at the top level"


def test_a_nested_domain_is_not_a_top_level_one(monkeypatch):
    from datahub_context import datahub

    dh = datahub.DataHub.__new__(datahub.DataHub)
    page = {
        "listDomains": {
            "total": 2,
            "domains": [
                {
                    "urn": "urn:li:domain:a",
                    "properties": {"name": "Marketing"},
                    "parentDomains": {"count": 0},
                },
                {
                    "urn": "urn:li:domain:b",
                    "properties": {"name": "Marketing"},
                    "parentDomains": {"count": 1},
                },
            ],
        }
    }
    monkeypatch.setattr(datahub.DataHub, "graphql", lambda self, q, v=None: page)
    assert dh.domains() == [("urn:li:domain:a", "Marketing")]
    assert len(dh.domains("urn:li:domain:x")) == 2


# ---------------------------------------------------------------- imports stage what they write


@pytest.fixture
def import_repo(make_repo, monkeypatch):
    for k in ("DATAHUB_GMS_URL", "DATAHUB_GMS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: object())
    monkeypatch.setattr(
        importer,
        "tenant_exists",
        lambda dh, platforms=(), template=None: lambda names: set(),
    )
    return make_repo(
        {
            "ctx.yaml": "domains:\n  browsers: {}\n",
            "README.md": "# r\n",
            "other.md": "x\n",
        },
        "ctx",
    )


def test_import_guides_stages_only_what_it_writes_so_git_mv_works(
    import_repo, make_repo
):
    src = make_repo({"guides/active.md": "# Active\n\nText.\n"}, "src")
    (import_repo / "notes.txt").write_text("not ctx's\n")
    r = CliRunner().invoke(
        main,
        [
            "import",
            "guides",
            "-C",
            str(import_repo),
            "--from",
            str(src),
            "--source-repo",
            "example-org/a",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "Staged 1 file(s) with git add" in r.output
    assert "Owners: from CODEOWNERS" in r.output
    assert _git(import_repo, "diff", "--cached", "--name-only").split() == [
        "shared/guides/active.md"
    ]
    assert "notes.txt" in _git(import_repo, "status", "--porcelain")
    (import_repo / "domains/browsers/guides").mkdir(parents=True)
    _git(import_repo, "mv", "shared/guides/active.md", "domains/browsers/guides/")


def test_import_guides_json_says_what_it_staged(import_repo, make_repo):
    src = make_repo({"guides/active.md": "# Active\n\nText.\n"}, "src")
    r = CliRunner().invoke(
        main,
        [
            "import",
            "guides",
            "-C",
            str(import_repo),
            "--from",
            str(src),
            "--source-repo",
            "example-org/a",
            "--json",
        ],
    )
    assert json.loads(r.stdout)["staged"] == 1


def test_outside_git_nothing_is_staged(tmp_path):
    from datahub_context.cli import _stage

    (tmp_path / "a.md").write_text("x")
    assert _stage(tmp_path, "", ["a.md"]).count == 0


# ---------------------------------------------------------------- import evals --from: staging, diffs, domains


FIXTURES = Path(__file__).parent / "fixtures" / "graders_evals"


@pytest.fixture
def eval_repo(tmp_path: Path, monkeypatch) -> Path:
    from test_eval_file_import import BIGQUERY, DATAHUB_EVALS, FakeDataHub

    root = tmp_path / "ctx"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    r = CliRunner().invoke(
        main, ["init", str(root), "--domain", "analytics", "--domain", "retention"]
    )
    assert r.exit_code == 0, r.output
    cfg = root / "ctx.yaml"
    commented = "  # table_dataset_urn: urn:li:dataset:(urn:li:dataPlatform:<platform>,{fqn},PROD)"
    cfg.write_text(
        cfg.read_text().replace(commented, f"  table_dataset_urn: {BIGQUERY}")
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "init")
    monkeypatch.setattr(
        "datahub_context.cli._datahub", lambda env: FakeDataHub(DATAHUB_EVALS)
    )
    return root


def _import_from(repo: Path, *args: str):
    import shutil

    folder = repo.parent / "evals"
    if not folder.exists():
        shutil.copytree(FIXTURES / "repo", folder)
    return CliRunner().invoke(
        main,
        [
            "import",
            "evals",
            "-C",
            str(repo),
            "--from",
            str(folder),
            "--map",
            str(FIXTURES / "graders.map.yaml"),
            *args,
        ],
    )


def test_import_evals_lists_each_difference_field_by_field(eval_repo):
    r = _import_from(eval_repo)
    assert r.exit_code == 1, r.output
    tail = r.output.split("Held back:", 1)[1]
    assert "active_users_by_country" in tail
    assert "    referenceOutputs:\n" in tail
    assert "      --- file\n      +++ DataHub\n" in tail
    # The answer that changed, line by line, not cut at 200 characters.
    minus = [x for x in tail.splitlines() if x.startswith("      -  ")]
    plus = [x for x in tail.splitlines() if x.startswith("      +  ")]
    assert minus and plus and minus != plus
    doc = json.loads(_import_from(eval_repo, "--json").stdout)
    (d,) = doc["differences"]
    assert set(d["diff"]) == set(d["fields"])


def test_field_diffs_show_the_changed_lines_of_a_long_answer():
    long = "SELECT\n" + "\n".join(f"  col_{i}," for i in range(60)) + "\n  x\nFROM t"
    mine = {"referenceOutputs": [{"output": long}]}
    theirs = {"referenceOutputs": [{"output": long.replace("col_42", "col_forty_two")}]}
    diff = ef.field_diffs(mine, theirs, ["referenceOutputs"])["referenceOutputs"]
    assert "-    col_42," in diff and "+    col_forty_two," in diff
    assert len(diff) < 10


def test_import_evals_stages_and_suggests_a_domain_for_every_eval(eval_repo):
    r = _import_from(eval_repo, "--prefer", "file")
    assert r.exit_code == 0, r.output
    staged = _git(eval_repo, "diff", "--cached", "--name-only").split()
    assert "ctx.yaml" in staged and all(
        p == "ctx.yaml" or p.startswith("shared/evals/") for p in staged
    )
    assert "Staged " in r.output
    for f in (eval_repo / "shared/evals").glob("*.yaml"):
        doc = yaml.safe_load(f.read_text())
        assert "suggested_domain" in doc, f.name
        assert doc["suggested_domain"]["domain"] or doc["suggested_domain"]["reason"]
    retention = yaml.safe_load(
        (eval_repo / "shared/evals/weekly_retention.yaml").read_text()
    )
    assert retention["suggested_domain"]["domain"] == "domain:retention"
    assert retention["suggested_domain"]["by"] == "folder"


def test_an_eval_with_no_domain_says_why():
    res = importer.import_evals(
        [
            {
                "name": "Q",
                "question": "Q?",
                "evalType": "METADATA",
                "ctx": {"path": "misc/q.yaml"},
            }
        ],
        [],
        domains=["browsers"],
    )
    doc = yaml.safe_load(res.files["shared/evals/q.yaml"])
    assert doc["suggested_domain"] == {
        "domain": None,
        "reason": "it covers no table, and no folder in misc/q.yaml is named for a domain",
    }
    assert lint_clean_schema(doc)


def lint_clean_schema(doc: dict) -> bool:
    from jsonschema import Draft202012Validator

    schema = json.loads(
        (
            Path(importer.__file__).parent / "templates/schemas/eval.schema.json"
        ).read_text()
    )
    return not list(Draft202012Validator(schema).iter_errors(doc))


# ---------------------------------------------------------------- a marker-only first publish


def test_published_sql_has_no_trailing_newline_and_compares_equal(tmp_path):
    root = tmp_path / "r"
    (root / "shared/evals").mkdir(parents=True)
    (root / "ctx.yaml").write_text("project: t\n")
    (root / "shared/evals/q.yaml").write_text(
        "id: eval:q\ntier: candidate\ngrading: query\nquestion: Q?\nreference_query: [q.sql, q.2.sql]\n"
    )
    (root / "shared/evals/q.sql").write_text("SELECT 1\nGROUP BY 1\n")
    (root / "shared/evals/q.2.sql").write_text("SELECT 2\n\n")
    (e,), _ = de.collect(Repo(root), {})
    assert e.definition["referenceOutputs"] == [
        {"output": "SELECT 1\nGROUP BY 1"},
        {"output": "SELECT 2"},
    ]
    # An eval published before, with the newline: nothing but the marker differs, so no update.
    held = {
        **e.definition,
        "referenceOutputs": [
            {"output": "SELECT 1\nGROUP BY 1\n"},
            {"output": "SELECT 2\n"},
        ],
    }
    held["description"] = de.marker(e, "example-org/context")
    assert de.changes(held, e, "example-org/context") == []


# ---------------------------------------------------------------- EVL002


def test_a_metadata_eval_is_not_told_to_anchor_its_answer(tmp_path):
    root = tmp_path / "r"
    (root / "shared/evals").mkdir(parents=True)
    (root / "ctx.yaml").write_text("project: t\n")
    meta = "id: eval:m\ntier: candidate\ngrading: answer\neval_type: METADATA\nquestion: Q?\nreference_answer: a\n"
    (root / "shared/evals/m.yaml").write_text(meta)
    (root / "shared/evals/v.yaml").write_text(
        meta.replace("eval:m", "eval:v").replace("METADATA", "SQL")
    )
    found = [f for f in lint(Repo(root).pages(), config={}) if f.rule == "EVL002"]
    assert [f.path for f in found] == ["shared/evals/v.yaml"]
    assert "EVL002" in PRESETS["recommended-2026.11"]


# ---------------------------------------------------------------- ctx init on an existing repo


def test_init_on_an_existing_repo_keeps_its_files_and_pushes_the_current_branch(
    tmp_path, monkeypatch
):
    root = tmp_path / "analytics"
    root.mkdir()
    (root / "README.md").write_text("# Our context\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "ours")
    _git(root, "switch", "-qc", "ctx-setup")
    monkeypatch.setattr(
        integrations,
        "github_publish",
        lambda t, r, e: {
            "url": f"https://github.com/{r}",
            "created": False,
            "push": "not_pushed",
            "detail": "origin has commits",
            "remote_main": True,
        },
    )
    r = CliRunner().invoke(
        main,
        [
            "init",
            str(root),
            "--force",
            "--domain",
            "browsers:Browsers",
            "--github",
            "example-org/analytics",
        ],
    )
    assert r.exit_code == 0, r.output
    assert (root / "README.md").read_text() == "# Our context\n"
    assert "kept 1 existing file(s) as they are" in r.output
    assert "merge by hand" not in r.output
    assert (
        "push -u origin ctx-setup && gh pr create --repo example-org/analytics --head ctx-setup"
        in r.output
    )
    assert "HEAD:ctx-init" not in r.output


# ---------------------------------------------------------------- the deploy's job summary


@pytest.fixture
def hooks(monkeypatch):
    """Deploy hooks to install (no other plugin changes)."""
    extra: list = []
    real = pl._entry_points
    monkeypatch.setattr(
        pl,
        "_entry_points",
        lambda group: extra if group == "ctx.deploy_hooks" else real(group),
    )
    return extra


class MarkerOnly(pl.DeployHook):
    """Publishes evals as DataHub Cloud's hook reports an imported one: a marker-only update."""

    name = "marker-only"
    needs_token = True
    handles = frozenset({"evals"})

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        verb = "would " if ctx.dry_run else ""
        return pl.DeployHookResult(
            [
                f"{verb}update {e.id} (urn:li:eval:abc): marker-only update"
                for e in ctx.evals or ()
                if e.datahub_urn
            ]
        )


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_job_summary_lists_each_page_and_eval(
    monkeypatch, tmp_path, hooks, dry_run
):
    from test_deploy_hooks import _eval_repo

    hooks.append(EP("marker-only", MarkerOnly))
    root = _eval_repo(tmp_path)
    (root / "shared/evals/other.yaml").write_text(
        "id: eval:other\ntier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: a\n"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "other")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    r, _, _ = _deploy(
        monkeypatch,
        root,
        *(["--dry-run"] if dry_run else []),
        gql=lambda q, variables=None: gql(q, variables),
    )
    assert r.exit_code == 0, r.output
    text = summary.read_text()
    head = "dry run of" if dry_run else "published"
    assert f"## ctx deploy: {head} example-org/analytics@" in text
    assert "| `shared/guides/g.md` | G |" in text
    verb = "would " if dry_run else ""
    assert f"- {verb}update eval:active (urn:li:eval:abc): marker-only update\n" in text
    assert "- eval:other: unchanged\n" in text


# ---------------------------------------------------------------- owners are only added (review of #107)

ALICE = "urn:li:corpuser:alice@example.com"


class _OwnersGraph:
    """A DataHub whose documents hold the given owners (urn -> [OwnerClass]), and nothing else the source reads."""

    def __init__(self, owners):
        self.owners = owners

    def get_aspect(self, urn, aspect_class):
        from datahub.metadata.schema_classes import OwnershipClass

        if aspect_class.__name__ == "OwnershipClass" and urn in self.owners:
            return OwnershipClass(owners=self.owners[urn])
        return None

    def exists(self, urn):
        return False

    def get_urns_by_filter(self, *args, **kwargs):
        return []

    def __getattr__(self, name):
        raise AttributeError(name)


def _owner(urn, attributed=False, ctx_added=False):
    from datahub.metadata.schema_classes import (
        MetadataAttributionClass,
        OwnerClass,
        OwnershipSourceClass,
        OwnershipTypeClass,
    )

    return OwnerClass(
        owner=urn,
        type=OwnershipTypeClass.TECHNICAL_OWNER,
        source=OwnershipSourceClass(
            type="SOURCE_CONTROL",
            url="https://github.com/example-org/context/blob/main/CODEOWNERS",
        )
        if ctx_added
        else None,
        attribution=MetadataAttributionClass(
            time=0, actor="urn:li:corpuser:datahub", source="okf"
        )
        if attributed
        else None,
    )


def _source(root: Path, okf: bool, owners: dict):
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext

    graph = dp.plan(Repo(root, ref="HEAD"), "example-org/context", {}, {"okf": okf})
    dp.check_owners(graph, gql)
    dp.github_owners(graph, gql)
    config = dp.recipe(
        repo_path=root,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": okf},
        sink={},
        graph=graph,
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    ctx.graph = _OwnersGraph(owners)  # type: ignore[assignment]
    return dp.LocalGitHubDocumentsSource.create(config, ctx)


def _ownership_writes(source, path: str) -> list[dict]:
    urn = file_urn("example-org/context", path)
    out = []
    for wu in source.get_workunits_internal():
        m = wu.metadata
        if (
            getattr(m, "entityUrn", None) == urn
            and getattr(m, "aspectName", None) == "ownership"
        ):
            out.append(json.loads(json.dumps(m.to_obj(), default=str)))
    return out


def _ops(writes: list[dict]) -> list[dict]:
    ops = []
    for w in writes:
        assert w["changeType"] == "PATCH", (
            w
        )  # never the whole aspect, which would drop the others
        value = json.loads(w["aspect"]["value"])
        ops += value["patch"] if isinstance(value, dict) else value
    return ops


@pytest.mark.parametrize("okf", [True, False])
def test_an_owner_added_in_datahub_survives_a_deploy(owners_repo, okf):
    held = {
        file_urn("example-org/context", p): [_owner(ALICE)] for p in (BROWSERS, OWNED)
    }
    for path, want in ((BROWSERS, GROUP), (OWNED, LEAD)):
        source = _source(owners_repo, okf, held)
        ops = _ops(_ownership_writes(source, path))
        assert all(o["op"] == "add" for o in ops), ops
        assert not any(ALICE in json.dumps(o) for o in ops)
        if path == BROWSERS or not okf:
            assert any(want in json.dumps(o) for o in ops)


def test_codeowners_never_claims_or_removes_an_owner(owners_repo):
    urn = file_urn("example-org/context", BROWSERS)
    # A person added the same group in DataHub: it stays theirs (unattributed); ctx's add is the same entry.
    source = _source(owners_repo, True, {urn: [_owner(GROUP)]})
    ops = _ops(_ownership_writes(source, BROWSERS))
    assert ops and all(o["op"] == "add" for o in ops)
    assert all("attribution" not in json.dumps(o.get("value") or {}) for o in ops)
    # CODEOWNERS now names another team: nobody is removed.
    (owners_repo / "CODEOWNERS").write_text(
        CODEOWNERS.replace(
            "@example-org/browsers-owners", "@example-org/context-admins"
        )
    )
    _git(owners_repo, "commit", "-qam", "reroute")
    source = _source(owners_repo, True, {urn: [_owner(GROUP)]})
    ops = _ops(_ownership_writes(source, BROWSERS))
    assert all(o["op"] == "add" for o in ops)
    assert not any(GROUP in json.dumps(o) for o in ops)


def test_when_every_lookup_fails_codeowners_is_skipped_for_the_run(owners_repo):
    def refused(_q, _v):
        raise RuntimeError("403 Forbidden")

    graph = dp.plan(Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {})
    with pytest.raises(RuntimeError):
        dp.github_owners(graph, refused)
    # Nothing looked up: no page gets CODEOWNERS' owners, and the OKF import is handed the file as written.
    assert "github_resolved" not in graph
    assert not any(d.get("codeowners_owners") for d in graph["docs"].values())


@pytest.mark.parametrize("okf", [True, False])
def test_the_hourly_check_after_an_upgrade_says_not_deployed_not_edited(
    owners_repo, monkeypatch, okf
):
    """An already-published page whose owners now come from CODEOWNERS: DataHub lacks them until the next deploy.
    That is not an edit made in DataHub: listed as not deployed, which never fails --check or opens an issue."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.source.github_documents.github_documents_source import (
        GitHubDocumentsSource,
    )

    monkeypatch.setattr(
        GitHubDocumentsSource, "_should_skip_unchanged_file", lambda *a, **k: True
    )
    urn = file_urn("example-org/context", BROWSERS)
    text = (owners_repo / BROWSERS).read_text()
    for held, deployed in (([], False), ([_owner(GROUP)], True)):
        source = _source(owners_repo, okf, {urn: held})
        source.client.last_file = (BROWSERS, text)
        skip = source._should_skip_unchanged_file(urn, is_okf_concept=okf)
        assert skip is deployed
        assert source.drift.not_deployed == ([] if deployed else [BROWSERS])
        assert not source.drift.overwritten and not source.drift.kept
        assert not source.drift.added_in_datahub and not source.drift.values


# ---------------------------------------------------------------- domains: links kept, a loose match noted


def test_a_linked_domain_stays_linked_when_its_name_no_longer_matches():
    top = [
        ("urn:li:domain:growth", "Growth"),
        ("urn:li:domain:other", "Growth Analytics Old"),
    ]
    old = {"growth": {"urn": "urn:li:domain:growth", "match": "name"}}
    specs = {"growth": {"name": "Growth Analytics"}}
    m = rc.match_domains(specs, old, lambda parent: top)
    assert m.linked == {"growth": {"urn": "urn:li:domain:growth", "match": "name"}}
    # A link whose Domain is gone is matched again.
    m = rc.match_domains(specs, old, lambda parent: top[1:])
    assert "growth" not in m.linked


def test_without_an_exact_name_a_loose_match_is_linked_and_noted():
    top = [("urn:li:domain:ecom", "E Commerce")]
    m = rc.match_domains({"ecommerce": {"name": "E-Commerce"}}, {}, lambda parent: top)
    assert m.linked == {"ecommerce": {"urn": "urn:li:domain:ecom", "match": "name"}}
    (note,) = m.notes
    assert (
        "named exactly E-Commerce" in note[1]
        and "urn:li:domain:ecom (E Commerce)" in note[1]
    )
    assert "note: ecommerce:" in rc.domains_report(m)


def test_domains_are_listed_on_a_datahub_without_parent_domains(monkeypatch):
    from datahub_context import datahub

    dh = datahub.DataHub.__new__(datahub.DataHub)
    page = {
        "listDomains": {
            "total": 1,
            "domains": [{"urn": "urn:li:domain:a", "properties": {"name": "A"}}],
        }
    }

    def gql_(self, q, v=None):
        if "parentDomains" in q:
            raise RuntimeError("Validation error: field parentDomains undefined")
        return page

    monkeypatch.setattr(datahub.DataHub, "graphql", gql_)
    assert dh.domains() == [("urn:li:domain:a", "A")]


# ---------------------------------------------------------------- lows


def test_a_codeowners_path_with_an_escaped_space():
    rules = codeowners.parse("/docs/My\\ Notes/ @example-org/writers\n")
    assert codeowners.owners_for(rules, "docs/My Notes/a.md") == [
        "@example-org/writers"
    ]
    assert codeowners.owners_for(rules, "docs/My/a.md") == []


def test_staging_says_what_it_left_out(make_repo):
    from datahub_context.cli import _stage, _unstaged

    root = make_repo({"ctx.yaml": "project: t\n", ".gitignore": "*.tmp\n"}, "s")
    (root / "ctx.yaml").write_text("project: t\n# mine\n")
    assert _unstaged(root, "", "ctx.yaml")
    (root / "a.md").write_text("a")
    (root / "b.tmp").write_text("b")
    st = _stage(root, "", ["a.md", "b.tmp", "ctx.yaml"], held=["ctx.yaml"])
    assert st.count == 1
    assert _git(root, "diff", "--cached", "--name-only").split() == ["a.md"]
    assert any("ctx.yaml: not staged" in n for n in st.notes)
    assert any("git ignores them" in n and "b.tmp" in n for n in st.notes)


def test_evals_off_are_not_called_unchanged(tmp_path):
    from datahub_context.cli import _eval_lines

    root = tmp_path / "r"
    (root / "shared/evals").mkdir(parents=True)
    (root / "ctx.yaml").write_text("project: t\n")
    (root / "shared/evals/q.yaml").write_text(
        "id: eval:q\ntier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: a\n"
    )
    lines = _eval_lines([], None, Repo(root), {"evals": False})
    assert lines and "not published" in lines[0] and "unchanged" not in " ".join(lines)


def _hourly(root, monkeypatch, okf, held, path=BROWSERS):
    """The hourly check on an unchanged, published page: what it reports as drift."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.source.github_documents.github_documents_source import (
        GitHubDocumentsSource,
    )

    monkeypatch.setattr(
        GitHubDocumentsSource, "_should_skip_unchanged_file", lambda *a, **k: True
    )
    urn = file_urn("example-org/context", path)
    source = _source(root, okf, {urn: held})
    source.client.last_file = (path, (root / path).read_text())
    source._should_skip_unchanged_file(urn, is_okf_concept=okf)
    return source.drift


def test_the_patch_marks_codeowners_owners_by_their_source(owners_repo):
    source = _source(owners_repo, True, {})
    ops = _ops(_ownership_writes(source, BROWSERS))
    (add,) = [o for o in ops if GROUP in json.dumps(o)]
    assert add["value"]["source"] == {
        "type": "SOURCE_CONTROL",
        "url": "https://github.com/example-org/context/blob/main/CODEOWNERS",
    }
    assert dp.from_codeowners(_owner(GROUP, ctx_added=True))
    assert not dp.from_codeowners(_owner(GROUP))


@pytest.mark.parametrize("okf", [True, False])
def test_an_owner_ctx_added_from_codeowners_is_never_drift_once_codeowners_moves_on(
    owners_repo, monkeypatch, okf
):
    added = [_owner(GROUP, ctx_added=True)]
    # Deployed: clean.
    drift = _hourly(owners_repo, monkeypatch, okf, added)
    assert not (
        drift.added_in_datahub or drift.overwritten or drift.kept or drift.values
    )
    # CODEOWNERS rerouted: the group ctx added is not an owner "added in DataHub".
    (owners_repo / "CODEOWNERS").write_text(
        CODEOWNERS.replace(
            "@example-org/browsers-owners", "@example-org/context-admins"
        )
    )
    _git(owners_repo, "commit", "-qam", "reroute")
    drift = _hourly(
        owners_repo, monkeypatch, okf, added + [_owner(ADMINS, ctx_added=True)]
    )
    assert not (
        drift.added_in_datahub or drift.overwritten or drift.kept or drift.values
    )
    # The page gains owners of its own: the same.
    page = owners_repo / BROWSERS
    page.write_text(
        page.read_text().replace(
            "description: d\n", "description: d\nowners: [lead@example.com]\n"
        )
    )
    _git(owners_repo, "commit", "-qam", "own")
    held = added + [_owner(ADMINS, ctx_added=True), _owner(LEAD, attributed=okf)]
    drift = _hourly(owners_repo, monkeypatch, okf, held)
    assert not (drift.added_in_datahub or drift.overwritten or drift.kept)
    # A person's own owner is still reported.
    drift = _hourly(owners_repo, monkeypatch, okf, held + [_owner(ALICE)])
    if okf:
        assert drift.added_in_datahub == {BROWSERS: {"owners": [ALICE]}}


def test_when_a_codeowners_lookup_fails_no_owner_drift_is_reported(
    owners_repo, monkeypatch
):
    def failing(q, v):
        if "searchAcrossEntities" in q or "ctxOwnerExists" in q:
            raise RuntimeError("timeout")
        return gql(q, v)

    # Every CODEOWNERS owner ctx added earlier, and one a person added: nothing is said while lookups fail.
    held = [_owner(GROUP, ctx_added=True), _owner(ALICE)]
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext
    from datahub.ingestion.source.github_documents.github_documents_source import (
        GitHubDocumentsSource,
    )

    monkeypatch.setattr(
        GitHubDocumentsSource, "_should_skip_unchanged_file", lambda *a, **k: True
    )
    graph = dp.plan(
        Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {"okf": True}
    )
    dp.check_owners(graph, gql)
    with pytest.raises(RuntimeError):
        dp.github_owners(graph, failing)
    config = dp.recipe(
        repo_path=owners_repo,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={},
        graph=graph,
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    urn = file_urn("example-org/context", BROWSERS)
    ctx.graph = _OwnersGraph({urn: held})  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    source.client.last_file = (BROWSERS, (owners_repo / BROWSERS).read_text())
    source._should_skip_unchanged_file(urn, is_okf_concept=True)
    d = source.drift
    assert not (
        d.added_in_datahub or d.overwritten or d.kept or d.values or d.not_deployed
    )


# ---------------------------------------------------------------- owners and domains as the guide says (rehearsal 7)

EVAL = "domains/browsers/evals/dau.yaml"
DAU = (
    "id: eval:dau\ntier: {tier}\ngrading: query\nquestion: How many daily active users?\n"
    "covers: [table:db.s.events]\nowners: ['TODO(owner)']\nreference_query: SELECT 1 FROM db.s.events\n"
)


def _eval_meta(make_repo, codeowners_text: str, tier: str = "candidate") -> dict:
    from datahub_context.answer import selection

    root = make_repo(
        {"CODEOWNERS": codeowners_text, EVAL: DAU.format(tier=tier)}, "evals"
    )
    git = selection.Git(root)
    evals, _ = selection.affected_evals(git, "HEAD", "HEAD", {"table:db.s.events"})
    (ev,) = evals
    return ev["meta"]


def test_ctx_test_reads_an_evals_owners_from_codeowners_as_deploy_does(make_repo):
    from datahub_context.answer import report

    meta = _eval_meta(make_repo, CODEOWNERS)
    assert meta["effective_owners"] == ["@example-org/browsers-owners"]
    assert meta["owners_from_codeowners"] is True
    flags = report.health(meta, [])
    assert "no owner" not in flags
    # A candidate still never blocks: the tier governs blocking, not the owner.
    assert "candidate eval" in flags and not report.blocks_merge(flags)


def test_a_locked_eval_codeowners_owns_blocks(make_repo):
    from datahub_context.answer import report

    meta = _eval_meta(make_repo, CODEOWNERS, tier="locked")
    assert report.blocks_merge(report.health(meta, []))


@pytest.mark.parametrize(
    "text", ["", "/domains/browsers/ @TODO/browsers-owners\n"], ids=["none", "init's"]
)
def test_no_owner_only_when_neither_the_eval_nor_codeowners_names_one(make_repo, text):
    from datahub_context.answer import report

    meta = _eval_meta(make_repo, text or "# nothing\n", tier="locked")
    assert meta["effective_owners"] == []
    flags = report.health(meta, [])
    assert "no owner" in flags and not report.blocks_merge(flags)


def test_an_evals_own_owners_win_over_codeowners():
    meta_owners = codeowners.effective(
        ["TODO(owner)", "lead@example.com"],
        codeowners.parse(CODEOWNERS),
        EVAL,
    )
    assert meta_owners == (["lead@example.com"], False)


def test_status_asks_for_a_domains_owners_only_when_codeowners_names_none(make_repo):
    from datahub_context import status

    domain = "---\nid: domain:browsers\ntype: Domain\ntitle: Browsers\nowners: ['TODO(owner)']\n---\n\nText.\n"
    files = {
        "ctx.yaml": "domains:\n  browsers: {name: Browsers}\n",
        "domains/browsers/domain.md": domain,
    }

    def asks(codeowners_text: str, name: str) -> bool:
        root = make_repo({**files, "CODEOWNERS": codeowners_text}, name)
        return any(
            t["detail"].startswith("name the domain's owners")
            for t in status.collect(root)["todo"]
        )

    assert not asks(CODEOWNERS, "owned")
    assert asks("/domains/browsers/ @TODO/browsers-owners\n", "placeholder")


GUIDE_TEXT = "---\nid: guide:active-users\ntype: Guide\ntitle: Active users\ndescription: d\n---\n\nText.\n"


def test_check_fix_writes_the_domain_upgrade_would(make_repo):
    from datahub_context.migrate import _with_domain

    root = make_repo(
        {
            "ctx.yaml": "domains:\n  browsers: {name: Browsers}\n  sales: {name: Sales}\n",
            "domains/browsers/guides/active-users.md": GUIDE_TEXT,
            "domains/browsers/guides/named.md": GUIDE_TEXT.replace(
                "type: Guide\n", "type: Guide\ndomain: domain:sales\n"
            ).replace("active-users", "named"),
            # As `ctx import guides` writes a page from a source subfolder: a domain ctx.yaml doesn't declare.
            "domains/browsers/guides/imported.md": GUIDE_TEXT.replace(
                "type: Guide\n", "type: Guide\ndomain: domain:data\n"
            ).replace("active-users", "imported"),
            "domains/browsers/guides/first.md": GUIDE_TEXT.replace(
                "---\nid:", "---\ndomain: domain:data\nid:"
            ).replace("active-users", "first"),
            "domains/browsers/guides/listed.md": GUIDE_TEXT.replace(
                "type: Guide\n", "type: Guide\ndomain:\n  - domain:data\n"
            ).replace("active-users", "listed"),
            "domains/undeclared/guides/x.md": GUIDE_TEXT.replace("active-users", "x"),
            "shared/guides/shared.md": GUIDE_TEXT.replace("active-users", "shared"),
        },
        "fix",
    )
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--fix"])
    assert "fixed domains/browsers/guides/active-users.md" in r.output
    moved = (root / "domains/browsers/guides/active-users.md").read_text()
    assert moved.startswith(
        "---\nid: guide:active-users\ntype: Guide\ndomain: domain:browsers\n"
    )
    # What ctx upgrade would add, it now finds there: nothing left to add.
    assert _with_domain("domains/browsers/guides/active-users.md", moved) == moved
    # The setup guide, step 4: "Move each page into its domain folder with `git mv`, then run `ctx check --fix`."
    # A page naming a domain ctx.yaml doesn't declare (DOM001) takes its folder's.
    assert "fixed domains/browsers/guides/imported.md" in r.output
    imported = (root / "domains/browsers/guides/imported.md").read_text()
    assert "domain: domain:browsers\n" in imported and "domain:data" not in imported
    # Wherever the key sits in the frontmatter.
    assert (
        "---\ndomain: domain:browsers\nid: guide:first\n"
        in (root / "domains/browsers/guides/first.md").read_text()
    )
    # A list is not a domain to replace: left to the author, and ctx check still reports it.
    assert (
        "  - domain:data\n" in (root / "domains/browsers/guides/listed.md").read_text()
    )
    assert "fixed domains/browsers/guides/listed.md" not in r.output
    # A page that names another declared domain, one in an undeclared folder, and a shared page are left as they are.
    assert (
        "domain: domain:sales"
        in (root / "domains/browsers/guides/named.md").read_text()
    )
    assert "domain:" not in (root / "domains/undeclared/guides/x.md").read_text()
    assert "domain:" not in (root / "shared/guides/shared.md").read_text()
    # Owners stay CODEOWNERS': --fix writes none.
    assert "owners" not in moved


def test_the_deploy_log_lists_each_pages_owners(owners_repo):
    from datahub_context.cli import _published_lines

    graph = dp.plan(Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {})
    dp.check_owners(graph, gql)
    dp.github_owners(graph, gql)
    docs = [
        {"path": path, "urn": d["urn"], "kind": "page"}
        for path, d in sorted(graph["docs"].items())
    ]
    lines = _published_lines(docs, graph, held={})
    by_path = {ln.split()[0]: ln for ln in lines[1:]}
    assert by_path[BROWSERS].endswith(f"  owners: {GROUP} (CODEOWNERS)")
    assert by_path[OWNED].endswith(f"  owners: {LEAD}")
    # @example-org/nobody resolves to no one; jane@example.com to jdoe.
    assert by_path[PLACEHOLDER].endswith(f"  owners: {JDOE} (CODEOWNERS)")


def test_the_job_summary_shows_resolved_owners_and_lists_unlinked_ones_apart(
    owners_repo,
):
    from datahub_context import deploy_mode as dm

    graph = dp.plan(Repo(owners_repo, ref="HEAD"), "example-org/context", {}, {})
    dp.check_owners(graph, gql)
    out = dp.github_owners(graph, gql)
    pages = dp.preview(Repo(owners_repo, ref="HEAD"))
    for p in pages:
        doc = graph["docs"][p["path"]]
        p["linked"] = doc["owners"]
        p["linked_codeowners"] = doc.get("codeowners_owners") or []
    text = dm.job_summary(
        "example-org/context",
        "a" * 40,
        pages,
        no_identity=[],
        held={},
        unresolved=[],
        warnings=[],
        closing=".",
        owners_not_linked=dp.owner_lines(out),
    )
    assert f"| `{BROWSERS}` | Active users | `{GROUP}` (CODEOWNERS) |" in text
    assert f"| `{OWNED}` | Owned | `{LEAD}` |" in text
    section = text.split("### Owners not linked (1 owner entry)\n\n", 1)[1]
    assert section.startswith("- owner @example-org/nobody (1 file: ")
    assert "Needs a look" not in text


def test_owners_not_linked_count_entries_not_files():
    from datahub_context.cli import _distinct_owners

    items = [
        dp.OwnerNotLinked(f"domains/marketing/{n}.md", "@example-org/nobody", "why")
        for n in ("a", "b", "c", "d")
    ] + [dp.OwnerNotLinked("shared/evals/r.yaml", "@context-admins", "why")]
    assert _distinct_owners(items) == "2 owner entries"
    assert _distinct_owners(items[:1]) == "1 owner entry"


def test_a_same_named_file_is_a_note_with_what_to_do(import_repo, make_repo):
    (import_repo / "shared/guides").mkdir(parents=True)
    (import_repo / "shared/guides/active.md").write_text(GUIDE_TEXT)
    src = make_repo({"guides/active.md": "# Active\n\nText.\n"}, "src")
    r = CliRunner().invoke(
        main,
        [
            "import",
            "guides",
            "-C",
            str(import_repo),
            "--from",
            str(src),
            "--source-repo",
            "example-org/a",
        ],
    )
    assert r.exit_code == 1, r.output
    assert "error:" not in r.output
    assert "note: 1 file(s) not imported: their page is taken" in r.output
    assert "Merge each into the page that is there by hand" in r.output


def test_an_eval_edited_in_datahub_is_held_back_with_what_to_run(eval_repo):
    r = _import_from(eval_repo)
    assert r.exit_code == 1, r.output
    assert "error:" not in r.output
    assert "Held back: 1 eval(s) differ from DataHub's" in r.output
    assert "--prefer datahub to keep DataHub's version" in r.output


# ---------------------------------------------------------------- review of #108: placeholders, why it blocks, --fix


@pytest.mark.parametrize(
    "entry,placeholder",
    [
        ("@context-admins", True),
        ("@Context-Admins", True),
        ("@TODO/browsers-owners", True),
        ("TODO(owner)", True),
        ("todo: find one", True),
        ("", True),
        ("@example-org/context-admins", False),
        ("@example-org/browsers-owners", False),
        ("todo@example.com", False),
    ],
)
def test_placeholder_entries(entry, placeholder):
    assert codeowners.placeholder_entry(entry) is placeholder


def test_inits_context_admins_never_counts_as_an_owner(make_repo):
    from datahub_context.answer import report

    meta = _eval_meta(make_repo, "* @context-admins\n", tier="locked")
    assert meta["effective_owners"] == []
    flags = report.health(meta, [])
    assert "no owner" in flags and not report.blocks_merge(flags)


def test_a_placeholder_in_an_evals_own_owners_falls_back_to_codeowners():
    assert codeowners.effective(
        ["@TODO/x-owners", "TODO(owner)", "@context-admins"],
        codeowners.parse(CODEOWNERS),
        EVAL,
    ) == (["@example-org/browsers-owners"], True)
    assert not dp.names_owners(["@TODO/x-owners", "@context-admins"])


def test_deploy_never_looks_a_placeholder_up():
    asked: list = []

    def run(q, v):
        asked.append(v)
        return gql(q, v)

    found, why, errored = codeowners.resolve(["@context-admins", "@TODO/a-owners"], run)
    assert asked == [] and found == {} and errored == set()
    assert why["@context-admins"] == why["@TODO/a-owners"] == codeowners.PLACEHOLDER_WHY


def test_the_comment_says_why_a_blocking_eval_blocks(make_repo):
    from datahub_context.answer import report

    meta = _eval_meta(make_repo, CODEOWNERS, tier="locked")
    assert (
        report.blocks_why(meta)
        == "locked; owner @example-org/browsers-owners from CODEOWNERS"
    )
    row = {
        "outcome": "got worse",
        "relevance": "tests the change",
        "ceiling": False,
        "followed": None,
        "blocks": True,
        "blocks_why": report.blocks_why(meta),
    }
    # The table names why it blocks, the owner's mention broken so it notifies nobody.
    assert report._cell_result(row).endswith(
        "(blocks: locked; owner @\u200bexample-org/browsers-owners from CODEOWNERS)"
    )
    own = {
        **meta,
        "effective_owners": ["lead@example.com"],
        "owners_from_codeowners": False,
    }
    assert report.blocks_why(own) == "locked; owner lead@example.com from its owners"


def test_check_fix_leaves_an_empty_domain_key_and_keeps_crlf(make_repo):
    from datahub_context.migrate import write_domains

    root = make_repo(
        {
            "ctx.yaml": "domains:\n  browsers: {name: Browsers, path: teams/browsers}\n",
            "teams/browsers/guides/a.md": GUIDE_TEXT.replace("\n", "\r\n"),
            "teams/browsers/guides/empty.md": GUIDE_TEXT.replace(
                "type: Guide\n", "type: Guide\ndomain:\n"
            ).replace("active-users", "empty"),
        },
        "crlf",
    )
    assert write_domains(root) == ["teams/browsers/guides/a.md"]
    raw = (root / "teams/browsers/guides/a.md").read_bytes().decode()
    assert "type: Guide\r\ndomain: domain:browsers\r\n" in raw
    assert "\n" not in raw.replace("\r\n", "")
    assert write_domains(root) == []  # idempotent
    assert (root / "teams/browsers/guides/empty.md").read_text().count("domain") == 1


def test_a_pages_placeholder_owners_show_codeowners_entries():
    from datahub_context import deploy_mode as dm

    page = {
        "path": PLACEHOLDER,
        "title": "Campaigns",
        "owners": [],
        "codeowners": ["@example-org/nobody"],
        "linked": [],
        "linked_codeowners": [],
    }
    assert dm._owners_cell(page) == "`@example-org/nobody` (CODEOWNERS, not linked)"
    mixed = {**page, "owners": ["TODO(owner)", "@TODO/x"], "codeowners": []}
    assert dm._owners_cell(mixed) == "none"
