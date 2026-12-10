# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ctx deploy holds back the starter pages ctx init writes (domain.md, gotchas.md) until someone writes them."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_lifecycle import _cli_repo, _deploy_cli, _git, _Graph

from datahub_context import deploy as dp
from datahub_context import deploy_mode as dm
from datahub_context import integrations, scaffold, starters
from datahub_context import lifecycle as lc
from datahub_context.cli import main
from datahub_context.identity import file_urn
from datahub_context.pages import Repo

REPO = "example-org/context"
DOMAIN = "domains/commerce/domain.md"
GOTCHAS = "domains/commerce/gotchas.md"
GUIDE = "domains/commerce/guides/returns.md"
DOMAIN_URN = "urn:li:domain:commerce"
RETURNS = (
    "---\nid: guide:returns\ntype: Guide\ntitle: Returns\nrelated: [domain:commerce]\n---\n\n"
    "Count a return once, on the day it is refunded.\n"
)


def _urn(path: str) -> str:
    return file_urn(REPO, path)


def _commit_all(root: Path, msg: str) -> None:
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)


@pytest.fixture
def fresh(tmp_path: Path) -> Path:
    """A repo as `ctx init --domain commerce` writes it (the domain linked to DataHub), and one written guide."""
    root = tmp_path / "r"
    opts = scaffold.InitOptions(
        project="p", domains=[scaffold.Domain("commerce", "Commerce", urn=DOMAIN_URN)]
    )
    scaffold.write(root, scaffold.build(opts))
    (root / GUIDE).write_text(RETURNS)
    _git(root, "init", "-q", "-b", "main")
    _commit_all(root, "init")
    return root


def _edit(root: Path, path: str, old: str, new: str) -> None:
    text = (root / path).read_text()
    assert old in text
    (root / path).write_text(text.replace(old, new))
    _commit_all(root, f"edit {path}")


def _plan(root: Path) -> dict:
    return dp.plan(Repo(root, ref="HEAD"), REPO, Repo(root).config(), {})


# ---------------------------------------------------------------- what counts as a placeholder


def test_init_s_starter_pages_are_placeholders_and_nothing_else_is():
    files = scaffold.build(
        scaffold.InitOptions(
            project="p", domains=[scaffold.Domain("commerce", "Commerce")]
        )
    )
    for path in (DOMAIN, GOTCHAS):
        fm, body = dp.split_frontmatter(files[path])
        assert starters.placeholder(fm, body), path
        # Blank lines and spacing within a line aside.
        assert starters.placeholder(
            fm, "\n\n" + body.replace(" ", "  ").replace("\n\n", "\n") + "\n"
        )
    fm, body = dp.split_frontmatter(files[DOMAIN])
    assert not starters.placeholder(fm, body + "\nOrders, returns and refunds.\n")
    assert not starters.placeholder(
        fm, body.replace("Business context", "Business rules")
    )
    assert not starters.placeholder({**fm, "type": "Guide"}, body)
    assert not starters.placeholder(None, body)
    # Real owners alone do not write the page: a reader still sees only init's text.
    assert starters.placeholder({**fm, "owners": ["ana@example.com"]}, body)
    # What earlier builds of ctx init wrote.
    old = "# Commerce\n\nBusiness context, scope and owners for the Commerce domain.\n\n## Tables\n\n(none yet)\n"
    assert starters.placeholder(fm, old)
    # A heading and text that name different domains are not init's.
    assert not starters.placeholder(fm, body.replace("# Commerce", "# Retail"))
    fm, body = dp.split_frontmatter(files[GOTCHAS])
    assert not starters.placeholder(fm, body + "\n- Refunds post a day late.\n")
    # Written gotchas whose last lines happen to be init's text: matched line by line, not across lines.
    assert not starters.placeholder(
        fm,
        "# Sales gotchas\n\n- Refunds are negative rows.\n\n## Other gotchas\n\n"
        + starters._GOTCHAS_LINE,
    )
    assert not starters.placeholder(
        fm,
        "# Sales gotchas\n\nRefund rows are negative; see dbt gotchas\n\n"
        + starters._GOTCHAS_LINE,
    )
    # A sentence rewrapped over two lines is not init's line either: narrow, so a written page is never held.
    assert not starters.placeholder(
        fm,
        "# Sales gotchas\n\nCross-table gotchas for this domain.\nTable-specific gotchas live on each table page.",
    )
    fm, body = dp.split_frontmatter(files[DOMAIN])
    assert not starters.placeholder(
        fm, "# Commerce\n\nOrders and refunds.\n\n" + body.split("\n\n", 1)[1]
    )


# ---------------------------------------------------------------- the plan


def test_a_fresh_init_repo_holds_back_its_stubs_and_publishes_the_rest(fresh):
    docs = _plan(fresh)["docs"]
    assert docs[DOMAIN]["lifecycle"]["held"] == starters.HELD
    assert docs[GOTCHAS]["lifecycle"]["held"] == starters.HELD
    assert docs[GUIDE]["lifecycle"]["held"] is None
    # The page under the held-back domain page keeps its domain and its link to the domain's document.
    assert docs[GUIDE]["domain"] == DOMAIN_URN
    assert docs[GUIDE]["related_documents"] == [_urn(DOMAIN)]
    assert docs[GOTCHAS]["domain"] == DOMAIN_URN
    repo = Repo(fresh, ref="HEAD")
    assert dp.placeholders(repo) == [DOMAIN, GOTCHAS]
    assert [p["path"] for p in dp.preview(repo)] == [GUIDE]


def test_a_written_page_publishes(fresh):
    _edit(
        fresh,
        GOTCHAS,
        "live on each table page.",
        "live on each table page.\n\n- Refunds post a day late.",
    )
    _edit(
        fresh,
        DOMAIN,
        "Its pages are listed in index.md.",
        "Orders, returns and refunds. Its pages are listed in index.md.",
    )
    _edit(fresh, DOMAIN, "TODO(owner)", "ana@example.com")
    docs = _plan(fresh)["docs"]
    assert docs[GOTCHAS]["lifecycle"]["held"] is None
    assert docs[DOMAIN]["lifecycle"]["held"] is None
    assert dp.placeholders(Repo(fresh, ref="HEAD")) == []


def test_a_domain_page_with_a_real_owner_and_init_s_text_is_still_held(fresh):
    _edit(fresh, DOMAIN, "TODO(owner)", "ana@example.com")
    assert _plan(fresh)["docs"][DOMAIN]["lifecycle"]["held"] == starters.HELD


# ---------------------------------------------------------------- what the source writes


class _Docs(_Graph):
    """A DataHub holding the documents in `infos` (by URN), without certification."""

    def __init__(self, infos=None):
        super().__init__(certification=False)
        self.infos = infos or {}

    def get_aspect(self, urn, aspect_class):
        return (
            self.infos.get(urn)
            if aspect_class.__name__ == "DocumentInfoClass"
            else None
        )


def _written(root: Path, graph: _Docs) -> tuple:
    """The source over `root` against `graph`: each document's DocumentInfo written, by path, and the source."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext

    config = dp.recipe(
        repo_path=root,
        prefix="",
        owner_repo=REPO,
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={},
        graph=_plan(root),
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    ctx.graph = graph  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    by_urn = {_urn(p): p for p in (DOMAIN, GOTCHAS, GUIDE)}
    out: dict = {}
    for wu in source.get_workunits_internal():
        if (
            getattr(wu.metadata, "aspectName", None) == "documentInfo"
            and wu.metadata.entityUrn in by_urn
        ):
            out[by_urn[wu.metadata.entityUrn]] = wu.metadata.aspect
    return out, source


def _states(written: dict) -> dict:
    return {p: i.status.state for p, i in written.items()}


def test_the_stubs_publish_unpublished_and_the_pages_under_them_published(fresh):
    written, source = _written(fresh, _Docs())
    assert _states(written) == {
        DOMAIN: "UNPUBLISHED",
        GOTCHAS: "UNPUBLISHED",
        GUIDE: "PUBLISHED",
    }
    assert source.lifecycle.held == {DOMAIN: starters.HELD, GOTCHAS: starters.HELD}
    # The guide still links the domain page's document.
    assert [d.document for d in written[GUIDE].relatedDocuments] == [_urn(DOMAIN)]
    _edit(
        fresh,
        GOTCHAS,
        "live on each table page.",
        "live on each table page.\n\n- Refunds post a day late.",
    )
    written, source = _written(fresh, _Docs())
    assert written[GOTCHAS].status.state == "PUBLISHED"
    assert source.lifecycle.held == {DOMAIN: starters.HELD}


def test_a_stub_an_earlier_deploy_published_is_taken_down(fresh):
    """Unchanged since an earlier deploy published it: rewritten as UNPUBLISHED, not left in DataHub."""
    stubs = (DOMAIN, GOTCHAS)
    first, _ = _written(fresh, _Docs())

    def held_as(state: str) -> _Docs:
        # What DataHub holds after an earlier deploy of these files, in `state`.
        return _Docs(
            {
                _urn(p): SimpleNamespace(
                    title=first[p].title,
                    contents=first[p].contents,
                    customProperties=dict(first[p].customProperties),
                    status=SimpleNamespace(state=state),
                )
                for p in stubs
            }
        )

    written, source = _written(fresh, held_as("PUBLISHED"))
    assert {p: written[p].status.state for p in stubs} == {
        DOMAIN: "UNPUBLISHED",
        GOTCHAS: "UNPUBLISHED",
    }
    assert set(source.lifecycle.held) == set(stubs)
    # Taken down already: nothing to write, still reported.
    written, source = _written(fresh, held_as("UNPUBLISHED"))
    assert not set(written) & set(stubs) and set(source.lifecycle.held) == set(stubs)


# ---------------------------------------------------------------- what the run says


def _stub_repo(tmp_path: Path) -> Path:
    root = _cli_repo(tmp_path)
    files = scaffold.build(
        scaffold.InitOptions(
            project="p", domains=[scaffold.Domain("commerce", "Commerce")]
        )
    )
    for path in (DOMAIN, GOTCHAS):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(files[path])
    _commit_all(root, "stubs")
    return root


def _held() -> lc.Report:
    return lc.Report(
        held={
            DOMAIN: starters.HELD,
            GOTCHAS: starters.HELD,
            "shared/guides/draft.md": "status is draft; lifecycle.publish.min_status is stable",
        }
    )


def test_the_dry_run_lists_the_stubs_on_one_line_with_why(monkeypatch, tmp_path):
    root = _stub_repo(tmp_path)
    summary = tmp_path / "summary.md"
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)}
    r = _deploy_cli(monkeypatch, root, _held(), "--dry-run", env=env)
    assert r.exit_code == 0, r.output
    assert (
        f"  held back, published as UNPUBLISHED until written ({starters.HELD}): {DOMAIN}, {GOTCHAS}\n"
        in r.output
    )
    # A page the policy holds back is listed as before, and the stubs are not listed again.
    assert "    shared/guides/draft.md (status is draft" in r.output
    assert f"    {DOMAIN}" not in r.output
    text = summary.read_text()
    assert (
        f"2 page(s) held back, published as UNPUBLISHED until written ({starters.HELD}): `{DOMAIN}`, `{GOTCHAS}`"
        in (text)
    )
    assert "Would publish 1 page(s)" in text and f"| `{DOMAIN}`" not in text
    # The stubs' TODO owner is not a note of its own: they are not published.
    assert "still name a TODO owner" not in text


def test_a_starter_certified_in_datahub_is_listed_as_published(monkeypatch, tmp_path):
    """Certified by a person in DataHub, a held page publishes (kept_certified): the summary says so too."""
    root = _stub_repo(tmp_path)
    summary = tmp_path / "summary.md"
    env = {"HOME": str(tmp_path), "GITHUB_STEP_SUMMARY": str(summary)}
    life = lc.Report(held={GOTCHAS: starters.HELD}, kept_certified=[DOMAIN])
    r = _deploy_cli(monkeypatch, root, life, "--dry-run", env=env)
    assert r.exit_code == 0, r.output
    assert f"until written ({starters.HELD}): {GOTCHAS}\n" in r.output
    text = summary.read_text()
    assert (
        f"1 page(s) held back, published as UNPUBLISHED until written ({starters.HELD}): `{GOTCHAS}`"
        in text
    )
    assert f"| `{DOMAIN}` | Commerce |" in text and "Would publish 2 page(s)" in text


def test_deploy_json_gives_each_stub_its_reason(monkeypatch, tmp_path):
    r = _deploy_cli(monkeypatch, _stub_repo(tmp_path), _held(), "--json")
    doc = json.loads(r.output)
    assert r.exit_code == 0 and doc["ok"]
    assert doc["lifecycle"]["held"][DOMAIN] == starters.HELD
    assert doc["lifecycle"]["held"][GOTCHAS] == starters.HELD
    assert doc["report"]["held_back"] == 3


def test_a_dry_run_without_datahub_lists_the_stubs_from_the_repo(monkeypatch, tmp_path):
    pytest.importorskip("datahub.ingestion.run.pipeline")
    from click.testing import CliRunner

    root = _stub_repo(tmp_path)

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
    assert f"until written ({starters.HELD}): `{DOMAIN}`, `{GOTCHAS}`" in text
    assert text.rstrip().endswith(dm.EXPLICIT_DRY_RUN)


def test_many_stubs_stay_one_line():
    held = {f"domains/d{i:02}/gotchas.md": starters.HELD for i in range(25)}
    text = dm.job_summary(
        REPO,
        "0123456789abcdef",
        [],
        no_identity=[],
        held=held,
        unresolved=[],
        warnings=[],
        closing=".",
    )
    notes = [ln for ln in text.splitlines() if starters.HELD in ln]
    assert len(notes) == 1 and notes[0].endswith("and 5 more")


def test_status_says_to_write_or_delete_each_stub(fresh):
    from datahub_context import status

    todo = status.collect(fresh)["todo"]
    held = sorted(t["path"] for t in todo if starters.HELD in t["detail"])
    assert held == [DOMAIN, GOTCHAS]
    # One todo for the fresh domain page: its owners and its text.
    domain = [t for t in todo if t["path"] == DOMAIN]
    assert len(domain) == 1 and domain[0]["detail"].startswith(
        "name the domain's owners; "
    )


# ---------------------------------------------------------------- what ctx check says


def test_ctx_check_notes_the_starter_pages_deploy_will_hold_back(fresh):
    # Only deploy used to say so; ctx check passed in silence, so a new repo learned it from its first deploy.
    from click.testing import CliRunner

    # The fixture's guide has unrelated findings; the note follows the summary whatever they are.
    r = CliRunner().invoke(main, ["check", "--repo", str(fresh)])
    note = next(ln for ln in r.output.splitlines() if ln.startswith("note: "))
    # The summary counts pages by type and leaves these out: the note says how many, and that they aren't counted.
    assert note.startswith(
        "note: on deploy, 2 starter pages (domain and gotchas pages, not in the count above) are held back, "
        "published as UNPUBLISHED"
    )
    assert DOMAIN in note and GOTCHAS in note
    r = CliRunner().invoke(main, ["check", "--repo", str(fresh), "--json"])
    assert json.loads(r.output)["held_back"] == [DOMAIN, GOTCHAS]


def test_ctx_check_says_nothing_once_the_starters_are_written(fresh):
    from click.testing import CliRunner

    (fresh / GOTCHAS).unlink()
    (fresh / DOMAIN).write_text(
        "---\nid: domain:commerce\ntype: Domain\ntitle: Commerce\n---\n\nCommerce owns orders and returns.\n"
    )
    _commit_all(fresh, "write the starters")
    r = CliRunner().invoke(main, ["check", "--repo", str(fresh)])
    assert "starter page" not in r.output, r.output


def test_ctx_check_notes_init_s_placeholder_teams_in_codeowners(fresh):
    from click.testing import CliRunner

    r = CliRunner().invoke(main, ["check", "--repo", str(fresh)])
    note = next(ln for ln in r.output.splitlines() if "placeholder team" in ln)
    assert note.startswith("note: CODEOWNERS still names ctx init's placeholder teams ")
    assert "@context-admins" in note and "replace each with a real GitHub team" in note
    r = CliRunner().invoke(main, ["check", "--repo", str(fresh), "--json"])
    assert "@context-admins" in json.loads(r.output)["codeowners_placeholders"]
    text = (fresh / "CODEOWNERS").read_text()
    (fresh / "CODEOWNERS").write_text(
        text.replace("@context-admins", "@example-org/analytics")
    )
    _commit_all(fresh, "real teams")
    r = CliRunner().invoke(main, ["check", "--repo", str(fresh), "--json"])
    assert "@context-admins" not in json.loads(r.output)["codeowners_placeholders"]


def test_ctx_check_leaves_the_notes_out_of_a_scoped_or_quiet_run(fresh):
    from click.testing import CliRunner

    for extra in (["-q"], ["--changed"], [GUIDE]):
        r = CliRunner().invoke(main, ["check", "--repo", str(fresh), *extra])
        assert "note: " not in r.output, (extra, r.output)


def test_a_placeholder_team_owners_map_resolves_is_not_noted(fresh):
    from click.testing import CliRunner

    cfg = fresh / "ctx.yaml"
    cfg.write_text(
        cfg.read_text()
        + 'owners:\n  map:\n    "@context-admins": urn:li:corpGroup:admins\n'
    )
    _commit_all(fresh, "map the admins")
    r = CliRunner().invoke(main, ["check", "--repo", str(fresh), "--json"])
    assert "@context-admins" not in json.loads(r.output)["codeowners_placeholders"]
