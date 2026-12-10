# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""One ownership model in every message: owners come from CODEOWNERS, `owners.map` maps a GitHub handle or team whose
DataHub user or group differs, and a page's own `owners` is the exception. `ctx doctor` checks each CODEOWNERS entry
resolves, the deploy leads with how many pages publish with no owners, and the drift messages say where an owner
added in DataHub belongs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import requests
from click.testing import CliRunner
from test_deploy_hooks import _deploy
from test_setup_guide import (  # noqa: F401 - hooks and owners_repo are fixtures
    ALICE,
    BROWSERS,
    GROUP,
    _git,
    _hourly,
    _owner,
    gql,
    hooks,
    owners_repo,
)

from datahub_context import codeowners, datahub, doctor
from datahub_context import deploy as dp
from datahub_context import deploy_mode as dm
from datahub_context import drift_diff as dd
from datahub_context import plugins as pl
from datahub_context.cli import _added_lines, _drift_markdown, main
from datahub_context.pages import Repo

USER = "@example-user"
TEAM = "@example-org/analytics"
SALES = "domains/sales/guides/s.md"
SALES_EVAL = "domains/sales/evals/e.yaml"
SHARED = "shared/guides/g.md"
OWN = "domains/sales/guides/own.md"
ANALYTICS = "urn:li:corpGroup:analytics"


def lookups(groups: dict[str, Any] | None = None, fail: bool = False) -> Any:
    """DataHub's GraphQL as the owner lookups use it: `groups` exist (by URN); search finds nothing else."""
    have = {ANALYTICS: {"name": "analytics"}} if groups is None else groups

    def run(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if fail and ("ctxOwnerExists" in query or "ctxOwnerSearch" in query):
            raise RuntimeError("timeout")
        if "ctxOwnerSearch" in query:
            pool = have if variables and variables["types"] == ["CORP_GROUP"] else {}
            return {
                "searchAcrossEntities": {
                    "searchResults": [
                        {"entity": {"urn": u, "properties": {}, **d}}
                        for u, d in pool.items()
                    ]
                }
            }
        if "ctxOwnerExists" in query:
            urns = (variables or {})["urns"]
            return {"entities": [{"urn": u, "exists": u in have} for u in urns]}
        raise AssertionError(f"not an owner lookup: {query}")

    return run


@pytest.fixture
def model_repo(make_repo: Any) -> Path:  # noqa: ANN401 - the fixture's factory
    """A folder per team in CODEOWNERS: `shared/` is a team DataHub has, `domains/sales/` a person's GitHub handle
    DataHub has no user for. One page names its own owner."""
    return make_repo(
        {
            "ctx.yaml": "project: t\ndomains:\n  sales: {name: Sales}\npublish:\n  targets:\n"
            "  - datahub: {okf: true}\n",
            ".ctx/datahub.yaml": "version: 1\npublish:\n  repo: example-org/analytics\npages: {}\n",
            "CODEOWNERS": f"* {TEAM}\n/domains/sales/ {USER}\n",
            SHARED: "---\nid: guide:g\ntype: Guide\ntitle: G\n---\n\nSay x.\n",
            SALES: "---\nid: guide:s\ntype: Guide\ntitle: S\n---\n\nSay y.\n",
            OWN: "---\nid: guide:own\ntype: Guide\ntitle: Own\nowners: [lead@example.com]\n---\n\nSay z.\n",
            SALES_EVAL: "id: eval:e\ntier: candidate\ngrading: answer\nquestion: Q?\nreference_answer: a\n"
            "owners: ['TODO(owner)']\n",
        }
    )


# ---------------------------------------------------------------- the shared pieces


def test_a_file_has_no_owner_only_when_none_of_its_entries_resolves():
    governed = {
        "a.md": [USER],
        "b.md": [USER, TEAM],  # the team resolves: b has an owner
        "c.md": [
            "@context-admins"
        ],  # only a placeholder: nothing to map (ctx check lists it)
        "d.md": ["@example-org/gone"],  # its lookup failed: unknown, not "no one"
        "e.md": [],  # no CODEOWNERS line
    }
    files, entries = codeowners.ownerless(
        governed, {TEAM: ANALYTICS}, errored=["@example-org/gone"]
    )
    assert files == ["a.md"]
    assert entries == [USER]


def test_the_no_owners_line_counts_pages_and_evals():
    assert codeowners.ownerless_line(3, 0, ["@a", "@b"]) == (
        "3 pages publish with no owners: CODEOWNERS entries @a, @b name no DataHub user or group; map them "
        "under owners.map in ctx.yaml"
    )
    assert codeowners.ownerless_line(1, 0, ["@a"]) == (
        "1 page publishes with no owners: CODEOWNERS entry @a names no DataHub user or group; map it under "
        "owners.map in ctx.yaml"
    )
    assert codeowners.ownerless_line(2, 1, ["@a"]).startswith(
        "2 pages and 1 eval publish with no owners: "
    )


def test_map_lines_are_ready_to_fill():
    assert codeowners.map_lines([TEAM, USER, "jane@example.com"]) == [
        "owners:",
        "  map:",
        f'    "{TEAM}": urn:li:corpGroup:<?>',
        f'    "{USER}": urn:li:corpuser:<?>',
        '    "jane@example.com": urn:li:corpuser:<?>',
    ]


def test_ownerless_resolves_as_the_deploy_does(model_repo):
    from datahub_context import deploy_evals as de

    repo = Repo(model_repo, ref="HEAD")
    evals = de.collect(repo, repo.config())[0]
    found = dp.codeowners_ownerless(repo, evals, lookups())
    # The page and eval under domains/sales/ take @example-user, which names no one; own.md names its own owner.
    assert found.pages == [SALES] and found.evals == [SALES_EVAL]
    assert found.entries == [USER]
    assert found.looked_up == [TEAM, USER]
    assert list(found.unresolved) == [USER]
    assert "names no DataHub user" in found.unresolved[USER]
    assert found.governs[USER] == [SALES_EVAL, SALES]
    assert found.line() == (
        "1 page and 1 eval publish with no owners: CODEOWNERS entry @example-user names no DataHub user or "
        "group; map it under owners.map in ctx.yaml"
    )
    # Mapped in ctx.yaml, the handle names its DataHub user: nobody is ownerless.
    mapped = dp.codeowners_ownerless(
        repo, evals, lookups(), {USER.casefold(): "urn:li:corpuser:jdoe"}
    )
    assert not (mapped.pages or mapped.evals or mapped.unresolved)
    assert mapped.line() is None


# ---------------------------------------------------------------- ctx doctor


class OwnersDataHub:
    """ctx doctor's questions about the token, all granted, and the owner lookups `lookups` answers."""

    def __init__(self, fail: bool = False) -> None:
        self.owners = lookups(fail=fail)

    def __call__(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if "ctxOwner" in query:
            return self.owners(query, variables)
        if "ctxDoctorMe" in query:
            return {
                "me": {
                    "corpUser": {"urn": "urn:li:corpuser:service_1"},
                    "platformPrivileges": {
                        "manageDocuments": True,
                        "createDocuments": True,
                    },
                }
            }
        if "ctxDoctorDocs" in query:
            return {
                "entities": [
                    {"urn": u, "privileges": {"canManageEntity": True}}
                    for u in (variables or {})["u"]
                ]
            }
        if "ctxCheckpoint" in query:
            return {"getGrantedPrivileges": {"privileges": ["EDIT_ENTITY"]}}
        if "ctxServiceAccountType" in query:
            return {"__type": {"name": "ServiceAccount"}}
        if "ctxTokenAccount" in query:
            aspects = [
                {
                    "aspectName": "subTypes",
                    "payload": json.dumps({"typeNames": ["SERVICE_ACCOUNT"]}),
                }
            ]
            return {
                "me": {
                    "corpUser": {"urn": "urn:li:corpuser:service_1", "aspects": aspects}
                }
            }
        if "__type" in query:
            return {"__type": None}
        raise AssertionError(f"ctx doctor only reads: {query}")


def _doctor(monkeypatch, repo: Path, fake: Any, *args: str) -> Any:  # noqa: ANN401
    # No deploy hook installed: only ctx's own checks, and the evals are not published.
    monkeypatch.setattr(
        "datahub_context.plugins._entry_points",
        lambda group, real=pl._entry_points: (
            [] if group == "ctx.deploy_hooks" else real(group)
        ),
    )
    monkeypatch.setattr(datahub.DataHub, "graphql", lambda self, q, v=None: fake(q, v))
    env = {"DATAHUB_GMS_URL": "http://x", "DATAHUB_GMS_TOKEN": "t"}
    return CliRunner().invoke(main, ["doctor", "-C", str(repo), *args], env=env)


def test_doctor_warns_of_an_entry_that_names_no_one_and_prints_the_map_lines(
    monkeypatch, model_repo
):
    r = _doctor(monkeypatch, model_repo, OwnersDataHub())
    # A warning: the privileges are all there, so doctor passes.
    assert r.exit_code == 0, r.output
    lines = r.output.splitlines()
    start = lines.index(
        "! owners: 1 of 2 CODEOWNERS entries names no DataHub user or group, so ctx deploy publishes without it "
        "(a warning)"
    )
    assert lines[start + 1] == (
        "  1 page publishes with no owners: CODEOWNERS entry @example-user names no DataHub user or group; map "
        "it under owners.map in ctx.yaml"
    )
    # Without a deploy hook that publishes evals, only the page counts.
    assert lines[start + 2].startswith(
        "  @example-user: 1 page gets no owner from it; it names no DataHub user"
    )
    assert lines[start + 4 : start + 7] == [
        "    owners:",
        "      map:",
        '        "@example-user": urn:li:corpuser:<?>',
    ]
    assert lines[-1] == "✓ this token can deploy the repo"
    r = _doctor(monkeypatch, model_repo, OwnersDataHub(), "--json")
    doc = json.loads(r.stdout)
    assert doc["ok"] is True
    assert doc["owners"]["pages"] == [SALES]
    assert doc["owners"]["entries"] == [USER]
    assert doc["owners"]["unresolved"][0]["entry"] == USER
    assert doc["owners"]["unresolved"][0]["governs"] == [SALES]


def test_doctor_says_every_entry_resolves(monkeypatch, model_repo):
    cfg = model_repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text() + f'owners:\n  map:\n    "{USER}": urn:li:corpuser:jdoe\n'
    )
    _git(model_repo, "commit", "-qam", "map")
    r = _doctor(monkeypatch, model_repo, OwnersDataHub())
    assert r.exit_code == 0, r.output
    assert "✓ owners: 2 CODEOWNERS entries, each a DataHub user or group" in r.output
    assert "! owners" not in r.output and "owners.map" not in r.output


def test_doctor_warns_when_the_owner_lookups_fail_and_still_passes(
    monkeypatch, model_repo
):
    # No deploy privilege depends on the owner lookups, and the deploy publishes without the owners it cannot
    # look up: a token that cannot search users must still be able to get a passing doctor.
    r = _doctor(monkeypatch, model_repo, OwnersDataHub(fail=True))
    assert r.exit_code == 0, r.output
    assert "! owners: could not look up the CODEOWNERS entries in DataHub" in r.output
    assert "a warning" in r.output and "✓ this token can deploy the repo" in r.output
    assert not r.output.splitlines()[-1].startswith("? could not check everything")
    j = json.loads(
        _doctor(monkeypatch, model_repo, OwnersDataHub(fail=True), "--json").output
    )
    assert j["ok"] is True
    assert j["owners_warning"].startswith("! owners: could not look up")


def test_doctor_owner_lines_count_pages_and_evals_apart():
    found = dp.Ownerless(
        pages=["a.md"],
        entries=[USER],
        unresolved={USER: "names no DataHub user (none has the id or name x)"},
        governs={USER: ["a.md", "b.md", "e.yaml"]},
        looked_up=[USER],
    )
    lines = doctor.owner_lines(found, ["e.yaml"])
    assert (
        "  @example-user: 2 pages and 1 eval get no owner from it; it names"
        in "\n".join(lines)
    )


# ---------------------------------------------------------------- the deploy's summary


def test_the_job_summary_leads_what_needs_a_look_with_the_no_owners_line():
    line = codeowners.ownerless_line(2, 0, [USER])
    text = dm.job_summary(
        "example-org/analytics",
        "a" * 40,
        [{"path": "a.md", "title": "A", "owners": ["TODO(owner)"]}],
        no_identity=[],
        held={},
        unresolved=[],
        warnings=["something else"],
        closing=".",
        owners_not_linked=[
            f"owner {USER} (1 file: a.md) (from CODEOWNERS) names no DataHub user"
        ],
        no_owners=line,
    )
    needs = text.split("### Needs a look\n\n", 1)[1]
    assert needs.startswith(f"- {line}\n")
    # The per-entry detail stays, in its own section.
    assert f"- owner {USER} (1 file: a.md)" in text


def test_a_dry_run_leads_its_owners_with_the_no_owners_line(
    monkeypatch,
    tmp_path,
    model_repo,
    hooks,  # noqa: F811 - the fixture
):
    pytest.importorskip("datahub.ingestion.run.pipeline")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    run = lookups()

    def answer(q: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "ctxOwner" in q:
            return run(q, variables)
        return gql(q, variables or {})

    r, _, _ = _deploy(monkeypatch, model_repo, "--dry-run", gql=answer)
    assert r.exit_code == 0, r.output
    want = (
        "1 page publishes with no owners: CODEOWNERS entry @example-user names no DataHub user or group; map it "
        "under owners.map in ctx.yaml"
    )
    lines = r.output.splitlines()
    at = lines.index(f"  ! {want}")
    assert lines[at + 1].startswith("  ! owners to check (1 owner entry;")
    assert lines[at + 2].startswith(
        f"    owner {USER} (1 file: {SALES}) (from CODEOWNERS) names no DataHub user"
    )
    assert f"- {want}\n" in summary.read_text().split("### Needs a look", 1)[1]
    r, _, _ = _deploy(monkeypatch, model_repo, "--dry-run", "--json", gql=answer)
    doc = json.loads(r.stdout)
    assert doc["no_owners"]["pages"] == [SALES] and doc["no_owners"]["entries"] == [
        USER
    ]


# ---------------------------------------------------------------- drift: where an owner added in DataHub belongs


def _drift(owners_from: dict[str, Any]) -> dp.Drift:
    d = dp.Drift()
    d.added_in_datahub = {
        "a.md": {"owners": [ALICE]},
        "b.md": {"owners": [ALICE], "tags": ["urn:li:tag:pii"]},
    }
    d.owners_from = owners_from
    return d


CO = {"source": "CODEOWNERS", "entries": [TEAM], "file": "CODEOWNERS"}
FM = {"source": "frontmatter", "entries": ["lead@example.com"]}


def test_an_owner_added_in_datahub_on_a_codeowners_page_never_says_add_it_to_the_file():
    lines = _added_lines(_drift({"a.md": CO, "b.md": FM}))
    a, b_owners, b_tags = lines
    assert a.startswith(
        f"a.md: owners {ALICE} added in DataHub: this page's owners come from its CODEOWNERS line"
    )
    assert f"({TEAM})" in a and "owners.map" in a and "remove them in DataHub" in a
    assert "to the file" not in a and "not in the file" not in a
    # Its own owners: the frontmatter is where it goes.
    assert "names its owners in its frontmatter: add them to its `owners`" in b_owners
    # Tags and terms stay the file's.
    assert b_tags == "b.md: tags urn:li:tag:pii added in DataHub, not in the file"


def test_the_drift_issue_splits_owners_from_tags_and_terms(monkeypatch, tmp_path):
    drift = _drift({"a.md": CO, "b.md": FM})
    issue = tmp_path / "issue.md"
    monkeypatch.setenv("CTX_DRIFT_ISSUE", str(issue))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _drift_markdown(dd.diffs(drift), drift, "example-org/analytics", "a" * 40)
    text = issue.read_text()
    assert (
        "Owners added in DataHub, on 2 pages (not removed). A page's owners come from its frontmatter `owners` "
        "when it names any, else from its CODEOWNERS line: add the person or group there (in CODEOWNERS, with "
        "`owners.map` in `ctx.yaml` where a GitHub handle or team differs from its DataHub user or group), or "
        "remove them in DataHub." in text
    )
    assert (
        "Tags or glossary terms added in DataHub that the files do not have, on 1 pages (not removed): add them "
        "to the file, or remove them in DataHub." in text
    )
    # Each page says where its owners come from; a GitHub handle in it mentions no one.
    a = text.split("<code>a.md</code>", 1)[1].split("</details>", 1)[0]
    assert "this page's owners come from its CODEOWNERS line" in a
    assert f"@\u200b{TEAM[1:]}" in a and f" {TEAM}" not in a
    b = text.split("<code>b.md</code>", 1)[1].split("</details>", 1)[0]
    assert "names its owners in its frontmatter" in b


def test_the_diff_says_where_owners_come_from_even_when_values_are_withheld():
    drift = _drift({"a.md": CO, "b.md": FM})
    pages = dd.withhold(dd.diffs(drift))
    assert pages["a.md"]["owners_from"] == CO
    text = "\n".join(dd.text_lines(pages))
    assert (
        "note: owners added in DataHub: this page's owners come from its CODEOWNERS line"
        in text
    )


def test_the_check_records_where_a_pages_owners_come_from(owners_repo, monkeypatch):  # noqa: F811
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    # A page that names no owner: its owners are its CODEOWNERS line's.
    drift = _hourly(
        owners_repo, monkeypatch, True, [_owner(GROUP, ctx_added=True), _owner(ALICE)]
    )
    assert drift.added_in_datahub == {BROWSERS: {"owners": [ALICE]}}
    assert drift.owners_from[BROWSERS] == {
        "source": "CODEOWNERS",
        "entries": ["@example-org/browsers-owners"],
        "file": "CODEOWNERS",
    }
    # The page names its own owner: the frontmatter is where an owner goes.
    page = owners_repo / BROWSERS
    page.write_text(
        page.read_text().replace(
            "description: d\n", "description: d\nowners: [lead@example.com]\n"
        )
    )
    _git(owners_repo, "commit", "-qam", "own")
    held = [
        _owner(GROUP, ctx_added=True),
        _owner("urn:li:corpuser:lead@example.com", attributed=True),
    ]
    drift = _hourly(owners_repo, monkeypatch, True, held + [_owner(ALICE)])
    assert drift.owners_from[BROWSERS] == {
        "source": "frontmatter",
        "entries": ["lead@example.com"],
    }


def test_doctor_asks_no_owner_lookups_of_a_datahub_it_could_not_reach(
    monkeypatch, model_repo
):
    # Each lookup is one request per CODEOWNERS entry, retried with backoff: against a DataHub that did not answer
    # who the token is, they would only add minutes to a run that already exits 3.
    asked: list[str] = []
    base = OwnersDataHub()

    def down(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "ctxOwner" in query:
            asked.append(query)
        if "ctxDoctorMe" in query:
            raise requests.ConnectionError("connection refused")
        return base(query, variables)

    r = _doctor(monkeypatch, model_repo, down)
    assert r.exit_code == 3, r.output
    assert "? token: could not ask DataHub" in r.output
    assert asked == []
    assert "owners: CODEOWNERS entries" not in r.output
    r = _doctor(monkeypatch, model_repo, down, "--json")
    assert json.loads(r.stdout)["owners"] is None


def test_a_new_eval_says_to_leave_todo_owner_as_agents_md_does(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (root / "ctx.yaml").write_text("project: t\ndomains:\n  sales: {name: Sales}\n")
    r = CliRunner().invoke(
        main,
        [
            "new",
            "eval",
            "weekly-users",
            "--domain",
            "sales",
            "--question",
            "Q?",
            "-C",
            str(root),
        ],
    )
    assert r.exit_code == 0, r.output
    text = (root / "domains/sales/evals/weekly-users.yaml").read_text()
    assert "replace TODO(owner)" not in text
    assert "its folder's CODEOWNERS team (leave TODO(owner) as it is)" in text
