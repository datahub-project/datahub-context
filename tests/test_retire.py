# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import pytest

from datahub_context import retire as rt

OLD = "urn:li:document:old-copy"
OLDER = "urn:li:document:older-copy"
OWN = "urn:li:document:github.example-org.ctx.guides.a-1234"


def imap(**pages):
    return {"pages": pages}


class Fake:
    """A DataHub holding documents by state; records every write."""

    def __init__(self, docs, fail=()):
        self.docs, self.fail, self.writes = dict(docs), set(fail), []
        self.props: dict[str, dict[str, str]] = {}
        self.unresolvable: set[int] = (
            set()
        )  # result positions DataHub cannot resolve for this caller

    def __call__(self, query, variables):
        if query == rt.OWNED_QUERY:
            assert variables["q"].startswith('"')  # never a match-everything scan
            rows = [
                {
                    "entity": {
                        "urn": u,
                        "info": {
                            "status": {"state": st},
                            "customProperties": [
                                {"key": k, "value": v}
                                for k, v in self.props.get(u, {}).items()
                            ],
                        },
                    }
                }
                for u, st in self.docs.items()
            ]
            start, count = variables["s"], variables["c"]
            if self.unresolvable & set(range(start, start + count)):
                raise RuntimeError("non null type entity")
            ranked = [
                r for r in rows if "github.example-org.old." in r["entity"]["urn"]
            ]
            ranked += [r for r in rows if r not in ranked]
            return {
                "searchAcrossEntities": {
                    "total": len(rows),
                    "searchResults": ranked[start : start + count],
                }
            }
        if query == rt.STATE_QUERY:
            state = self.docs.get(variables["u"])
            return {
                "document": {"info": {"status": {"state": state}}} if state else None
            }
        urn = variables["i"]["urn"]
        if urn in self.fail:
            raise RuntimeError("boom")
        self.writes.append(urn)
        self.docs[urn] = variables["i"]["state"]
        return {"updateDocumentStatus": True}


def test_the_plan_is_exactly_the_committed_supersedes():
    p = rt.plan(
        imap(
            **{
                "guides/a.md": {
                    "urn": OWN,
                    "supersedes": [{"urn": OLD}, {"urn": OLDER}],
                },
                "guides/b.md": {"supersedes": [{"urn": OLD}]},  # listed twice: once
                "guides/c.md": {
                    "review": [{"urn": "urn:li:document:undecided"}]
                },  # review is never retired
            }
        )
    )
    assert [(c.urn, c.page) for c in p.copies] == [
        (OLD, "guides/a.md"),
        (OLDER, "guides/a.md"),
    ]
    assert p.errors == []


def test_a_copy_that_is_a_page_of_this_repo_is_an_error():
    p = rt.plan(imap(**{"guides/a.md": {"urn": OWN, "supersedes": [{"urn": OWN}]}}))
    assert p.copies == [] and "publishes to" in p.errors[0]
    q = rt.plan(imap(**{"guides/a.md": {"supersedes": [{"urn": OWN}]}}), {OWN})
    assert q.copies == [] and "publishes to" in q.errors[0]


def test_only_document_urns_are_accepted():
    p = rt.plan(
        imap(
            **{
                "guides/a.md": {
                    "supersedes": [{"urn": "urn:li:dataset:x"}, {"title": "no urn"}]
                }
            }
        )
    )
    assert p.copies == [] and len(p.errors) == 2


def test_an_empty_or_missing_map_retires_nothing():
    assert rt.plan({}).copies == []
    assert rt.plan({"pages": {"guides/a.md": {"urn": OWN}}}).copies == []


def test_only_published_copies_change_and_missing_ones_are_skipped():
    run = Fake({OLD: rt.PUBLISHED, OLDER: rt.UNPUBLISHED})
    copies = [
        rt.Copy(OLD, "p"),
        rt.Copy(OLDER, "p"),
        rt.Copy("urn:li:document:gone", "p"),
    ]
    cur = rt.states(run, copies)
    assert cur == {
        OLD: rt.PUBLISHED,
        OLDER: rt.UNPUBLISHED,
        "urn:li:document:gone": None,
    }
    assert rt.to_unpublish(cur) == [OLD]
    assert run.writes == []  # reading never writes


def test_unpublishing_is_idempotent():
    run = Fake({OLD: rt.PUBLISHED})
    out = rt.unpublish(run, rt.to_unpublish(rt.states(run, [rt.Copy(OLD, "p")])))
    assert out.unpublished == [OLD] and run.docs[OLD] == rt.UNPUBLISHED
    assert (
        rt.to_unpublish(rt.states(run, [rt.Copy(OLD, "p")])) == []
    )  # a second deploy has nothing to do


def test_the_cap_stops_a_large_change_before_any_write():
    urns = [f"urn:li:document:c{i}" for i in range(3)]
    assert rt.too_many(urns, 3) is None
    assert "above --max-retire 2" in rt.too_many(urns, 2)


def test_one_failure_does_not_stop_the_rest_and_is_reported():
    run = Fake({OLD: rt.PUBLISHED, OLDER: rt.PUBLISHED}, fail={OLD})
    out = rt.unpublish(run, [OLD, OLDER])
    assert out.unpublished == [OLDER]
    assert list(out.failed) == [OLD]


def test_a_url_removed_from_supersedes_is_not_republished():
    run = Fake({OLD: rt.UNPUBLISHED})
    p = rt.plan(imap(**{"guides/a.md": {"urn": OWN}}))  # OLD no longer listed
    assert p.copies == [] and run.writes == []


def test_a_repo_is_live_until_its_map_says_otherwise():
    me = "example-org/old"
    assert rt.retirement({}, me) is None
    assert rt.retirement({"retired": False}, me) is None
    r = rt.retirement({"moved_to": "example-org/new"}, me)
    assert r and r.moved_to == "example-org/new" and r.errors == []
    r = rt.retirement({"retired": True}, me)
    assert r and r.moved_to is None and r.errors == []


def test_a_malformed_declaration_is_an_error_not_a_live_repo():
    me = "example-org/old"
    assert rt.retirement({"moved_to": "new"}, me).errors  # not owner/repo
    assert rt.retirement({"moved_to": "example-org/OLD"}, me).errors  # itself
    assert rt.retirement({"retired": "yes"}, me).errors
    assert rt.retirement({"retired": False, "moved_to": "example-org/new"}, me).errors


def test_owned_documents_are_the_repos_prefix_less_another_repos_files():
    me = "example-org/old"
    mine = "urn:li:document:github.example-org.old.guides.a-0123456789abcdef"
    root = "urn:li:document:github.example-org.old._repo-fa21250e19b18c89"
    other = "urn:li:document:github.example-org.older.guides.a-0123456789abcdef"
    same_id = "urn:li:document:github.example-org.old.b.x-0123456789abcdef"
    run = Fake(
        {
            mine: rt.PUBLISHED,
            root: rt.PUBLISHED,
            other: rt.PUBLISHED,
            same_id: rt.PUBLISHED,
            OLD: rt.PUBLISHED,
        }
    )
    run.props[same_id] = {
        "github_repo": "example-org/old.b"
    }  # a repo `old.b` minted it
    assert rt.owned(run, me) == {mine: rt.PUBLISHED, root: rt.PUBLISHED}


def test_an_unresolvable_result_is_skipped_not_fatal():
    me = "example-org/old"
    mine = [
        f"urn:li:document:github.example-org.old.p{i}-0123456789abcdef"
        for i in range(30)
    ]
    run = Fake({u: rt.PUBLISHED for u in mine})
    run.unresolvable = {3, 27}  # one in each page
    got = rt.owned(run, me)
    assert len(got) == 28 and all(u in mine for u in got)


def test_a_search_that_fails_for_every_row_is_an_error_not_an_empty_repo():
    def broken(query, variables):
        raise RuntimeError("Unused variable")

    with pytest.raises(RuntimeError, match="Unused variable"):
        rt.owned(broken, "example-org/old")


def test_the_search_stops_after_quiet_pages_instead_of_walking_every_document():
    me = "example-org/old"
    mine = "urn:li:document:github.example-org.old.a-0123456789abcdef"
    docs = {mine: rt.PUBLISHED}
    docs.update({f"urn:li:document:other.{i}": rt.PUBLISHED for i in range(500)})
    run = Fake(docs)
    calls = []
    inner = run.__call__

    def counting(query, variables):
        calls.append(variables["s"])
        return inner(query, variables)

    assert rt.owned(counting, me) == {mine: rt.PUBLISHED}
    assert len(calls) == 1 + rt.QUIET_PAGES


def test_retiring_a_repo_unpublishes_only_what_is_still_published():
    me = "example-org/old"
    a = "urn:li:document:github.example-org.old.a-0123456789abcdef"
    b = "urn:li:document:github.example-org.old.b-0123456789abcdef"
    run = Fake({a: rt.PUBLISHED, b: rt.UNPUBLISHED, OLD: rt.PUBLISHED})
    urns = rt.to_unpublish(rt.owned(run, me))
    assert urns == [a]
    assert "above --max-retire 0" in rt.too_many(urns, 0, "documents")
    assert rt.unpublish(run, urns).unpublished == [a]
    assert run.docs[OLD] == rt.PUBLISHED  # another repo's document is untouched
    assert rt.to_unpublish(rt.owned(run, me)) == []  # idempotent


def _retired_repo(tmp_path, moved="moved_to: example-org/new", pages=False):
    import subprocess

    root = tmp_path / "old"
    (root / ".ctx").mkdir(parents=True)
    (root / "ctx.yaml").write_text("project: old\npublish:\n  targets: [datahub]\n")
    (root / ".ctx/datahub.yaml").write_text(
        f"version: 1\\npublish:\\n  repo: example-org/old\\n{moved}\\npages: {{}}\\n".replace(
            "\\n", "\n"
        )
    )
    if pages:
        (root / "guides").mkdir()
        (root / "guides/a.md").write_text(
            "---\nid: guide:a\ntype: Guide\ntitle: A\n---\n\n# A\n"
        )
    for c in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"],
    ):
        subprocess.run(["git", "-C", str(root), *c], check=True, capture_output=True)
    return root


def _deploy(monkeypatch, root, docs, *extra):
    import types

    pytest.importorskip("datahub.ingestion.graph.client")
    import datahub.ingestion.graph.client as client
    from click.testing import CliRunner

    from datahub_context import integrations
    from datahub_context.cli import main

    fake = Fake(docs)
    monkeypatch.setattr(
        integrations, "datahub_credentials", lambda *_: ("http://x", "t")
    )
    monkeypatch.setattr(
        client, "DataHubGraph", lambda *_a, **_k: types.SimpleNamespace()
    )
    monkeypatch.setattr(rt, "graphql_runner", lambda _g: fake)
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), *extra])
    return r, fake


def test_deploy_of_a_moved_repo_unpublishes_what_it_published(monkeypatch, tmp_path):
    mine = "urn:li:document:github.example-org.old.guides.a-0123456789abcdef"
    docs = {mine: rt.PUBLISHED, OLD: rt.PUBLISHED}
    r, fake = _deploy(monkeypatch, _retired_repo(tmp_path), docs)
    assert r.exit_code == 0, r.output
    assert (
        "retired example-org/old" in r.output and "moved to example-org/new" in r.output
    )
    assert fake.writes == [mine] and fake.docs[OLD] == rt.PUBLISHED


def test_a_dry_run_of_a_moved_repo_writes_nothing(monkeypatch, tmp_path):
    mine = "urn:li:document:github.example-org.old.guides.a-0123456789abcdef"
    r, fake = _deploy(
        monkeypatch, _retired_repo(tmp_path), {mine: rt.PUBLISHED}, "--dry-run"
    )
    assert r.exit_code == 0 and "would unpublish " + mine in r.output
    assert fake.writes == []


def test_a_retired_repo_that_still_has_pages_is_not_deployed(monkeypatch, tmp_path):
    mine = "urn:li:document:github.example-org.old.guides.a-0123456789abcdef"
    r, fake = _deploy(
        monkeypatch,
        _retired_repo(tmp_path, "retired: true", pages=True),
        {mine: rt.PUBLISHED},
    )
    assert r.exit_code == 1 and "still has 1 pages" in r.output
    assert fake.writes == []


def test_the_cap_applies_to_retiring_a_repo(monkeypatch, tmp_path):
    docs = {
        f"urn:li:document:github.example-org.old.p{i}-0123456789abcdef": rt.PUBLISHED
        for i in range(3)
    }
    r, fake = _deploy(monkeypatch, _retired_repo(tmp_path), docs, "--max-retire", "2")
    assert r.exit_code == 1 and "above --max-retire 2" in r.output
    assert fake.writes == []
