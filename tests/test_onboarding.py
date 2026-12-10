# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import copy
import difflib

import yaml

from datahub_context import cutover
from datahub_context.datahub import Document
from datahub_context.identity import Backlink, file_urn
from datahub_context.importer import import_git_guides
from datahub_context.lint import lint
from datahub_context.pages import Repo, parse
from datahub_context.reconcile import (
    amend_map,
    apply_decisions,
    drift,
    dump_map,
    reconcile,
    to_map,
)

GUIDE_BODY = "\n# Revenue\n\n" + " ".join(f"word{i}" for i in range(80)) + "\n"


def guide(
    gid: str, name: str, migrated_from: str, body: str = GUIDE_BODY, **extra
) -> str:
    fm = {
        "id": gid,
        "type": "Guide",
        "name": name,
        "description": "d",
        "covers": ["table:db.s.orders"],
        "migrated_from": migrated_from,
        **extra,
    }
    return "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n" + body


def doc(urn, text, title="", subtype=None, backlink=None, folder=False):
    return Document(
        urn=urn,
        title=title,
        text=text,
        subtype=subtype,
        platform="datahub",
        state="PUBLISHED",
        backlink=backlink,
        folder=folder,
    )


def test_file_urn_matches_the_connector():
    # Pins the connector's rule (sanitised source id + sha256[:16]); the same function reproduced URNs
    # the GitHub documents connector minted on a live tenant.
    assert file_urn("example-org/analytics", "guides/sales/pipeline-coverage.md") == (
        "urn:li:document:github.example-org.analytics.guides.sales.pipeline-coverage-236f30f8b15903e9"
    )


def test_reconcile_classifies_every_document(tmp_path, monkeypatch):
    pages = [
        parse(
            "domains/rev/guides/revenue.md",
            guide("guide:revenue", "Revenue", "old/repo/guides/rev/revenue.md@abc1234"),
        ),
        parse(
            "shared/decisions/adr-1.md",
            "---\nid: decision:adr-1\ntype: Decision\ntitle: ADR 1\nsource: urn:li:document:adr1\n"
            "migrated_from: t urn:li:document:adr1\n---\n\nWe chose X.\n",
        ),
        parse(
            "shared/guides/new.md",
            guide(
                "guide:new",
                "New",
                "old/repo/guides/new.md@abc1234",
                body="\n# New\n\nfresh text\n",
            ),
        ),
    ]
    docs = [
        doc(
            "urn:li:document:gh-rev",
            GUIDE_BODY,
            backlink=Backlink("old/repo", "guides/rev/revenue.md", "x"),
        ),
        doc("urn:li:document:adr1", "We chose X.", "ADR 1", "Decision"),
        doc("urn:li:document:copy", GUIDE_BODY, "Revenue copy", "Context"),
        doc(
            "urn:li:document:drift",
            "totally different words here",
            "Revenue",
            "Context",
        ),
        doc("urn:li:document:norm", "a norm", "Norm", "Norm"),
        doc("urn:li:document:analysis", "an analysis", "Q3", "Analysis"),
        doc("urn:li:document:ref", "a reference", "Ref", "Reference"),
        doc(
            "urn:li:document:other",
            "readme",
            "README",
            backlink=Backlink("old/repo", "README.md", "y"),
        ),
        doc("urn:li:document:dir", "", "guides", folder=True),
    ]
    rec = reconcile(pages, docs, "acme/context")
    ids = {p.path: p for p in rec.pages}
    rev = ids["domains/rev/guides/revenue.md"]
    assert (rev.urn, rev.how) == ("urn:li:document:gh-rev", "backlink")
    assert [r.urn for r in rev.supersedes] == ["urn:li:document:copy"]
    assert [r.urn for r in rev.review] == ["urn:li:document:drift"]
    assert (
        ids["shared/decisions/adr-1.md"].urn,
        ids["shared/decisions/adr-1.md"].how,
    ) == ("urn:li:document:adr1", "adopted")
    assert ids["shared/guides/new.md"].how == "new"
    assert ids["shared/guides/new.md"].urn == file_urn(
        "acme/context", "shared/guides/new.md"
    )
    assert [d.urn for d in rec.adopt] == ["urn:li:document:norm"]
    assert [d.urn for d in rec.ambient] == ["urn:li:document:analysis"]
    assert [d.urn for d in rec.undecided] == ["urn:li:document:ref"]
    assert [d.urn for d in rec.out_of_scope] == ["urn:li:document:other"]
    # The map holds the repo's own pages; DataHub-only documents (often customer calls and tickets) are listed
    # outside the repo, where `ctx import datahub --from-map` reads them.
    written = yaml.safe_load(to_map(rec, "https://t", "acme/context"))
    assert "adopt" not in written and "undecided" not in written
    from datahub_context import reconcile as rc

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    listed = yaml.safe_load(rc.write_candidates(rec, "acme/context").read_text())
    assert [a["urn"] for a in listed["adopt"]] == ["urn:li:document:norm"]
    assert rc.candidates_path("acme/context").is_relative_to(tmp_path / "cache")
    old = {"pages": {}, "adopt": [{"urn": "x"}], "undecided": [{"urn": "y"}]}
    assert set(rc.amend_map(old, rc.drift(rec, {"pages": {}}))) == {"pages"}

    plan = cutover.plan(
        yaml.safe_load(to_map(rec, "https://t", "acme/context")), ["old/repo"]
    )
    assert {r["urn"] for r in plan.rebind} == {
        "urn:li:document:gh-rev",
        "urn:li:document:adr1",
    }
    assert [u["urn"] for u in plan.unpublish] == ["urn:li:document:copy"]
    assert plan.blocked_by_review == ["domains/rev/guides/revenue.md"]
    assert "path_prefix" in plan.recipe and "sync_back" in plan.recipe


def _grown_page():
    """A page that grew after an older copy of it was published in DataHub."""
    later = "\n## Later section\n\n" + " ".join(f"later{i}" for i in range(120)) + "\n"
    return parse(
        "domains/rev/guides/revenue.md",
        guide(
            "guide:revenue",
            "Revenue",
            "old/repo/guides/rev/revenue.md@abc1234",
            body=GUIDE_BODY + later,
        ),
    )


def test_an_older_copy_the_page_now_holds_is_superseded():
    rec = reconcile(
        [_grown_page()],
        [doc("urn:li:document:old", GUIDE_BODY, "Revenue", "Context")],
        "acme/context",
    )
    (copy,) = rec.pages[0].supersedes
    assert (copy.urn, copy.match, copy.covered) == (
        "urn:li:document:old",
        "subset",
        1.0,
    )
    assert (
        copy.containment < 0.5
    )  # most of the page is not in the copy, so the page-side score alone missed it


def test_a_page_another_context_repo_publishes_is_never_a_copy():
    sibling = doc(
        "urn:li:document:sibling",
        GUIDE_BODY,
        "Revenue",
        "Context",
        backlink=Backlink("acme/sales-context", "domains/sales/guides/revenue.md", "z"),
    )
    rec = reconcile([_grown_page()], [sibling], "acme/context")
    assert (rec.pages[0].supersedes, rec.pages[0].review) == ([], [])
    assert [d.urn for d in rec.out_of_scope] == ["urn:li:document:sibling"]


def test_check_lists_copies_the_map_does_not_and_keeps_owner_decisions():
    docs = [
        doc("urn:li:document:old", GUIDE_BODY, "Revenue", "Context"),
        doc(
            "urn:li:document:kept", "totally different words here", "Revenue", "Context"
        ),
        doc("urn:li:document:owned", "other words entirely", "Revenue", "Context"),
    ]
    old = {
        "pages": {
            "domains/rev/guides/revenue.md": {
                "review": [{"urn": "urn:li:document:old"}],
                "keep": [{"urn": "urn:li:document:kept", "match": "same_title"}],
                "supersedes": [
                    {"urn": "urn:li:document:owned", "match": "owner"},
                    {"urn": "urn:li:document:unpublished", "match": "owner"},
                ],
            }
        }
    }
    rec = apply_decisions(reconcile([_grown_page()], docs, "acme/context"), old)
    page = rec.pages[0]
    assert {r.urn for r in page.supersedes} == {
        "urn:li:document:old",
        "urn:li:document:owned",
        "urn:li:document:unpublished",
    }
    assert [r.urn for r in page.keep] == ["urn:li:document:kept"] and page.review == []
    d = drift(rec, old)
    assert [r.urn for _, r in d.move] == ["urn:li:document:old"] and d.new == []

    d = drift(
        apply_decisions(
            reconcile([_grown_page()], docs, "acme/context"), {"pages": {}}
        ),
        {"pages": {}},
    )
    assert {r.urn for _, r in d.new} == {
        "urn:li:document:old",
        "urn:li:document:kept",
        "urn:li:document:owned",
    }
    m = yaml.safe_load(to_map(rec, "https://t", "acme/context"))["pages"][
        "domains/rev/guides/revenue.md"
    ]
    assert [x["urn"] for x in m["keep"]] == ["urn:li:document:kept"]
    assert "1.00 of it in the page" in m["supersedes"][0]["match"]


def test_write_changes_only_the_entries_check_reports():
    docs = [doc("urn:li:document:old", GUIDE_BODY, "Revenue", "Context")]
    old = {
        "version": 1,
        "pages": {
            "domains/rev/guides/revenue.md": {
                "urn": "urn:li:document:page",
                "identity": "new",
                "review": [
                    {
                        "urn": "urn:li:document:old",
                        "title": "Revenue",
                        "match": "contains (hand-written)",
                    }
                ],
                "keep": [
                    {
                        "urn": "urn:li:document:kept",
                        "title": "Revenue",
                        "match": "same_title",
                    }
                ],
            },
            "domains/rev/tables/x.md": {"urn": "urn:li:document:x", "identity": "new"},
        },
    }
    before = dump_map(copy.deepcopy(old))
    rec = apply_decisions(reconcile([_grown_page()], docs, "acme/context"), old)
    after = dump_map(amend_map(copy.deepcopy(old), drift(rec, old)))
    e = yaml.safe_load(after)["pages"]["domains/rev/guides/revenue.md"]
    assert list(e) == ["urn", "identity", "supersedes", "keep"]
    assert [x["urn"] for x in e["supersedes"]] == ["urn:li:document:old"]
    assert "of it in the page" in e["supersedes"][0]["match"]
    assert e["keep"][0]["match"] == "same_title"
    changed = [
        ln
        for ln in difflib.ndiff(before.splitlines(), after.splitlines())
        if ln[:1] in "+-"
    ]
    assert len(changed) == 4, (
        changed
    )  # `review:` becomes `supersedes:`, and the entry's match text


def test_import_guides_keeps_bodies_and_maps_folders_to_domains(make_repo):
    body = "\n# Orders\n\nUse DB.S.ORDERS, not DB.S.GONE.\n"
    src = make_repo(
        {
            "guides/sales/orders.md": "---\nname: Orders\nrelatedGuides: [top]\n---\n"
            + body,
            "guides/top.md": "# Top\n\nplain\n",
        },
        "src",
    )
    res = import_git_guides(
        src,
        "acme/analytics",
        "guides",
        lambda names: {n for n in names if n == "db.s.orders"},
    )
    orders = res.files["domains/sales/guides/orders.md"]
    assert orders.split("---\n", 2)[2] == body
    fm = yaml.safe_load(orders.split("---\n")[1])
    assert (
        fm["covers"] == ["table:db.s.orders"]
        and fm["domain"] == "domain:sales"
        and fm["related"] == ["guide:top"]
    )
    assert fm["migrated_from"].startswith("acme/analytics/guides/sales/orders.md@")
    assert "shared/guides/top.md" in res.files


def test_lint_reports_schema_errors_and_dangling_references(make_repo):
    root = make_repo(
        {
            "domains/a/guides/ok.md": guide(
                "guide:ok", "Ok", "x/y/z.md@1", related=["guide:missing"]
            ),
            "domains/a/guides/bad.md": "---\nid: bad\ntype: Guide\n---\n\nbody as of 2026-01-01\n",
        }
    )
    found = lint(Repo(root).pages())
    msgs = [(f.path, f.level) for f in found]
    assert ("domains/a/guides/bad.md", "error") in msgs
    assert any(f.level == "error" and "guide:missing" in f.message for f in found)


def test_the_reconcile_report_leads_with_what_needs_action():
    from datahub_context import reconcile as rc

    page = parse(
        "shared/guides/new.md",
        guide("guide:new", "New", "old/repo/guides/new.md@abc1234"),
    )
    others = [
        doc(f"urn:li:document:r{i}", "a reference", f"R{i}", f"Kind{i}")
        for i in range(12)
    ]
    fresh = rc.report(
        reconcile([page], others, "acme/context", anchors=3),
        published=[
            "shared/guides/new.md",
            "domains/rev/domain.md",
            "domains/rev/gotchas.md",
        ],
        held=["domains/rev/domain.md"],
    )
    lines = fresh.split("\n")
    assert (
        lines[2] == "Nothing to retire: no copies of these pages were found in DataHub."
    )
    action = fresh[fresh.index("## Needs action") : fresh.index("## For information")]
    assert "Nothing." in action
    assert (
        "| … new to DataHub | 1 | the first deploy (or cutover) creates its document |"
        in fresh
    )
    # Squares the page count with what deploy publishes.
    assert (
        "ctx deploy publishes 3 files: the 1 page compared, and 2 other files" in fresh
    )
    assert "1 file still holds ctx init's starter text" in fresh
    # Many unclassified kinds are a capped, optional note, not a to-do.
    assert "and 2 more. Nothing happens to them. Optional:" in fresh

    copy = doc("urn:li:document:copy", GUIDE_BODY, "Revenue copy", "Context")
    found = rc.report(reconcile([page], [copy], "acme/context"))
    assert found.split("\n")[2].startswith("1 copy to retire:")

    # The first line covers everything under Needs action, documents worth adopting included.
    runbooks = [
        doc(f"urn:li:document:a{i}", f"restart step {i}", f"Restart {i}", "Runbook")
        for i in range(2)
    ]
    adopt = rc.report(reconcile([page], runbooks, "acme/context"))
    assert adopt.split("\n")[2] == (
        "Nothing to retire: no copies of these pages were found in DataHub; 2 DataHub documents worth adopting "
        "(Needs action below)."
    )
    assert "| DataHub documents worth adopting | 2 |" in adopt
    both = rc.report(reconcile([page], [copy, runbooks[0]], "acme/context"))
    assert both.split("\n")[2].endswith(
        "; 1 DataHub document worth adopting (Needs action below)."
    )
    assert "| Copies to retire | 1 |" in found and "ctx deploy publishes" not in found
