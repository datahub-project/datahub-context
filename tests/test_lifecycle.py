# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
import datetime as dt
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from datahub_context import deploy as dp
from datahub_context import lifecycle as lc
from datahub_context import migrate, scaffold
from datahub_context.identity import file_urn
from datahub_context.lint import lint
from datahub_context.pages import Repo

PATH = "shared/guides/mau.md"
URN = file_urn("example-org/context", PATH)
STAMP = "verified: {by: human:alice@example.com, at: 2026-11-01T00:00:00Z}\n"


def page(body: str = "Count distinct users.\n", extra: str = "") -> str:
    return f"---\nid: guide:mau\ntype: Guide\ntitle: MAU\n{extra}---\n\n{body}"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout


def _commit(root: Path, text: str, msg: str) -> None:
    (root / PATH).parent.mkdir(parents=True, exist_ok=True)
    (root / PATH).write_text(text)
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _commit(root, page(), "init")
    return root


def covers(root: Path, ref: str = "HEAD") -> bool | None:
    def show(commit: str, path: str) -> str | None:
        try:
            return _git(root, "show", f"{commit}:{path}")
        except subprocess.CalledProcessError:
            return None

    text = show(ref, PATH) or ""
    change = lc.last_change(lambda *a: _git(root, *a), show, ref, PATH, dp.page_view)
    return lc.stamp_covers(
        lc.latest_stamp(dp.split_frontmatter(text)[0]), change, dp.split_frontmatter
    )


# Settings


def test_defaults_publish_every_page_as_before():
    assert lc.settings(None) == lc.DEFAULTS
    decision = lc.decide(
        {"status": "draft"}, lc.settings(None), lambda: pytest.fail("no stamp")
    )
    assert decision.status == "draft" and decision.held is None


def test_a_domain_overrides_only_the_keys_it_sets_and_children_inherit():
    config = {
        "lifecycle": {"default_status": "draft"},
        "domains": {
            "finance": {"lifecycle": {"publish": {"require_verified": True}}},
            "finance.revenue": {
                "lifecycle": {"certification": {"on_content_change": "revoke"}}
            },
        },
    }
    s = lc.settings(config, "finance.revenue")
    assert s["default_status"] == "draft"
    assert s["publish"] == {"min_status": "draft", "require_verified": True}
    assert s["certification"] == {"requires": [], "on_content_change": "revoke"}
    assert lc.settings(config, "sales")["publish"]["require_verified"] is False


def test_invalid_settings_are_lif001():
    config = {
        "lifecycle": {
            "default_status": "certified",
            "publish": {"min_status": "verified"},
        },
        "domains": {
            "x": {
                "lifecycle": {
                    "certification": {"on_content_change": "drop"},
                    "extra": 1,
                }
            }
        },
    }
    problems = lc.problems(config)
    assert len(problems) == 4
    assert any("lifecycle.default_status: 'certified'" in p for p in problems)
    assert any(p.startswith("domains.x.lifecycle.extra") for p in problems)
    found = [f for f in lint([], config=config) if f.rule == "LIF001"]
    assert len(found) == 4 and all(f.path == "ctx.yaml" for f in found)
    assert not lc.problems({"lifecycle": lc.DEFAULTS})


# Stamps and history


def test_only_a_person_verifies():
    fm = {
        "verified": [
            {"by": "process:ci", "at": "2026-11-05T00:00:00Z"},
            {"by": "human:bob", "at": dt.datetime(2026, 11, 2, tzinfo=dt.timezone.utc)},
            {"by": "human:alice", "at": dt.date(2026, 11, 1)},
        ]
    }
    assert [s.actor for s in lc.human_stamps(fm)] == ["bob", "alice"]
    latest = lc.latest_stamp(fm)
    assert latest.actor == "bob"
    assert lc.latest_stamp({"verified": {"by": "process:ci"}}) is None


def test_a_stamp_added_after_the_text_covers_it(repo):
    assert covers(repo) is False  # no stamp
    _commit(repo, page(extra=STAMP), "verify")
    assert covers(repo) is True


def test_a_stamp_merged_with_the_text_covers_it(repo):
    _commit(
        repo, page("Count distinct active users.\n", extra=STAMP), "rewrite, verified"
    )
    assert covers(repo) is True


def test_a_text_change_after_the_stamp_ends_it(repo):
    _commit(repo, page(extra=STAMP), "verify")
    _commit(repo, page("Count distinct active users.\n", extra=STAMP), "rewrite")
    assert covers(repo) is False
    # A frontmatter-only change after that does not bring it back.
    _commit(
        repo,
        page("Count distinct active users.\n", extra=STAMP + "owners: [a@x]\n"),
        "owners",
    )
    assert covers(repo) is False
    # A new stamp does.
    _commit(
        repo,
        page("Count distinct active users.\n", extra=STAMP.replace("11-01", "11-07")),
        "re-verify",
    )
    assert covers(repo) is True


def test_a_shallow_clone_that_misses_the_change_is_unknown(repo, tmp_path):
    _commit(repo, page(extra=STAMP), "verify")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{repo}", str(shallow))
    assert covers(shallow) is None


def test_hold_back_reasons():
    stable_only = lc.settings({"lifecycle": {"publish": {"min_status": "stable"}}})
    assert lc.decide({"status": "draft"}, stable_only, lambda: None).held
    assert lc.decide({}, stable_only, lambda: None).held is None  # absent means stable
    drafts = lc.settings(
        {"lifecycle": {"default_status": "draft", "publish": {"min_status": "stable"}}}
    )
    assert lc.decide({}, drafts, lambda: None).held  # absent now means draft
    verified = lc.settings({"lifecycle": {"publish": {"require_verified": True}}})
    stamped = {"verified": {"by": "human:alice", "at": "2026-11-01T00:00:00Z"}}
    assert lc.decide({}, verified, lambda: None).held == "no human verified stamp"
    assert "predates" in lc.decide(stamped, verified, lambda: False).held
    assert "history" in lc.decide(stamped, verified, lambda: None).held
    d = lc.decide(stamped, verified, lambda: True)
    assert d.held is None and d.as_json()["stamp"]["actor"] == "alice"


def test_plan_carries_each_pages_decision(repo):
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft, verified")
    cfg = {"lifecycle": {"publish": {"min_status": "stable"}}}
    life = dp.plan(Repo(repo, ref="HEAD"), "example-org/context", cfg, {})["docs"][
        PATH
    ]["lifecycle"]
    assert life["status"] == "draft" and life["held"]
    assert (
        life["stamp"]["actor"] == "alice@example.com" and life["stamp_covers"] is True
    )
    assert life["requires"] == [] and life["on_content_change"] == "flag"


# The source


DEPLOYER = "urn:li:corpuser:deployer"
# DataHub's users: alice signs in with her email as her id (SSO); bob has a short id and an email.
USERS = {
    "urn:li:corpuser:alice@example.com": "alice@example.com",
    "urn:li:corpuser:bob": "bob@example.com",
}


class _Graph:
    """A DataHub holding one document: its DocumentInfo, and (optionally) certification over GraphQL, with its
    users and what the deploy token (DEPLOYER) may do."""

    def __init__(
        self,
        info=None,
        cert=None,
        certification=True,
        users=None,
        can_certify=True,
        me_fails=False,
        exists=True,
        readable_after=0,
        service_account=None,
    ):
        self.info, self.cert, self.certification = info, cert, certification
        # Whether DataHub marks DEPLOYER a service account (None: its answer has no marker to read).
        self.service_account = service_account
        self.users = USERS if users is None else users
        self.can_certify, self.me_fails, self.exists = can_certify, me_fails, exists
        self.granted_calls = 0
        # DataHub writes asynchronously: a new document shows up after this many reads (None: never).
        self.readable_after, self.ready_reads = readable_after, 0

    def get_aspect(self, urn, aspect_class):
        return (
            self.info
            if urn == URN and aspect_class.__name__ == "DocumentInfoClass"
            else None
        )

    def execute_graphql(self, query, variables=None):
        if "__type(name" in query:
            return {"__type": {"name": "Certification"} if self.certification else None}
        if "me {" in query:
            if self.me_fails:
                raise RuntimeError("me is unavailable")
            user = {"urn": DEPLOYER}
            if self.service_account is not None and "aspects" in query:
                names = ["SERVICE_ACCOUNT"] if self.service_account else []
                user["aspects"] = [
                    {
                        "aspectName": "subTypes",
                        "payload": json.dumps({"typeNames": names}),
                    }
                ]
            return {"me": {"corpUser": user}}
        if "ownership" in query:  # is the new document readable yet?
            self.ready_reads += 1
            seen = (
                self.readable_after is not None
                and self.ready_reads > self.readable_after
            )
            return {"entities": [{"urn": u, "exists": seen} for u in variables["urns"]]}
        if "getGrantedPrivileges" in query:
            self.granted_calls += 1
            if self.readable_after is None or self.ready_reads <= self.readable_after:
                # Asked before the document is readable, a policy scoped to it says no.
                if not self.exists:
                    names = ["EDIT_ENTITY"]
                    return {"p" + k[1:]: {"privileges": names} for k in variables}
            names = ["EDIT_ENTITY"] + (["CERTIFY_ENTITY"] if self.can_certify else [])
            out = {}
            for key, spec in variables.items():
                assert spec["actorUrn"] == DEPLOYER
                out["p" + key[1:]] = {"privileges": names}
            return out
        if "CORP_USER" in query:
            hits = [u for u, e in self.users.items() if e == variables["email"]]
            return {
                "searchAcrossEntities": {
                    "total": len(hits),
                    "searchResults": [{"entity": {"urn": u}} for u in hits],
                }
            }
        if "CorpUser" in query:
            return {
                "entities": [
                    {"urn": u, "exists": u in self.users} for u in variables["urns"]
                ]
            }
        return {
            "entities": [
                {"urn": u, "exists": self.exists, "certification": self.cert}
                for u in variables["urns"]
            ]
        }

    def __getattr__(self, name):
        raise AttributeError(name)


def _certifying(cfg):
    """`cfg` with the certification policy ctx init writes, unless it sets its own."""
    life = dict(cfg.get("lifecycle") or {})
    cert = dict(life.get("certification") or {})
    if "requires" not in cert and "from_verified" not in cert:
        cert["requires"] = [lc.HUMAN_VERIFIED]
    return {**cfg, "lifecycle": {**life, "certification": cert}}


def _run(repo, cfg, graph, refuse=None, dry_run=False, failed_urns=(), as_init=True):
    """The source over `repo` against the fake `graph`, then its certification writes after it, as `ctx deploy`
    makes them: out["certification"] holds what was written; `refuse(mcp)` returns an error to refuse one.
    `as_init`: `cfg` gets requires: [human_verified] (what ctx init writes) unless it sets requires itself."""
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.ingestion.api.common import PipelineContext

    cfg = _certifying(cfg) if as_init else cfg

    plan = dp.plan(Repo(repo, ref="HEAD"), "example-org/context", cfg, {})
    config = dp.recipe(
        repo_path=repo,
        prefix="",
        owner_repo="example-org/context",
        branch="main",
        ref="HEAD",
        target={"okf": True},
        sink={},
        graph=plan,
    )["source"]["config"]
    config["stateful_ingestion"] = {"enabled": False}
    ctx = PipelineContext(run_id="t")
    ctx.graph = graph  # type: ignore[assignment]
    source = dp.LocalGitHubDocumentsSource.create(config, ctx)
    source.certifications.sleep = lambda _s: None
    out: dict[str, list] = {"documentInfo": [], "certification": []}
    for wu in source.get_workunits_internal():
        name = getattr(wu.metadata, "aspectName", None)
        assert name != "certification", "certification is written after the pipeline"
        if name in out and wu.metadata.entityUrn == URN:
            out[name].append(wu.metadata.aspect)

    def emit(mcp):
        error = refuse(mcp) if refuse else None
        if error:
            raise RuntimeError(error)
        out["certification"].append(json.loads(mcp.aspect.value))

    mcps = source.certifications.write(None if dry_run else emit, failed_urns)
    if dry_run:
        out["certification"] = [json.loads(m.aspect.value) for m in mcps]
    return source, out


STABLE_ONLY = {"lifecycle": {"publish": {"min_status": "stable"}}}


def test_a_held_back_page_publishes_unpublished(repo):
    _commit(repo, page(extra="status: draft\n"), "draft")
    source, out = _run(repo, STABLE_ONLY, _Graph(certification=False))
    assert [i.status.state for i in out["documentInfo"]] == ["UNPUBLISHED"]
    assert PATH in source.lifecycle.held
    source, out = _run(repo, {}, _Graph(certification=False))
    assert [i.status.state for i in out["documentInfo"]] == ["PUBLISHED"]


def test_an_unchanged_page_is_republished_when_it_qualifies(repo):
    from datahub.ingestion.source.repository_documents.source import (
        compute_source_hash,
    )
    from datahub.metadata.schema_classes import OkfBundleClass

    text = page(extra="status: draft\n")
    _commit(repo, text, "draft")
    bundle = OkfBundleClass(
        location="https://github.com/example-org/context", rootPath="."
    )
    unpublished = SimpleNamespace(
        title="MAU",
        contents=SimpleNamespace(text="Count distinct users.\n"),
        customProperties={
            "source_content_hash": compute_source_hash(
                text, bundle=bundle, enable_okf=True
            ),
            dp.PUBLISHED_HASH_KEY: dp.published_hash("MAU", "Count distinct users.\n"),
        },
        status=SimpleNamespace(state="UNPUBLISHED"),
    )
    # Still held: unchanged, skipped as before.
    _, out = _run(repo, STABLE_ONLY, _Graph(unpublished, certification=False))
    assert out["documentInfo"] == []
    # The policy now publishes drafts: written again, as PUBLISHED, though the file did not change.
    _, out = _run(repo, {}, _Graph(unpublished, certification=False))
    assert [i.status.state for i in out["documentInfo"]] == ["PUBLISHED"]


def test_an_unchanged_page_is_rewritten_when_it_gains_a_link(repo):
    """A table template added after a page was published reaches the page, though the file did not change."""
    from datahub.ingestion.source.repository_documents.source import (
        compute_source_hash,
    )
    from datahub.metadata.schema_classes import OkfBundleClass

    text = page(extra="covers: [table:db.s.t]\n")
    _commit(repo, text, "covers")
    bundle = OkfBundleClass(
        location="https://github.com/example-org/context", rootPath="."
    )
    dataset = "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.t,PROD)"
    linked = {"sync": {"table_dataset_urn": dataset.replace("db.s.t", "{fqn}")}}

    def published(assets):
        return SimpleNamespace(
            title="MAU",
            contents=SimpleNamespace(text="Count distinct users.\n"),
            customProperties={
                "source_content_hash": compute_source_hash(
                    text, bundle=bundle, enable_okf=True
                ),
                dp.PUBLISHED_HASH_KEY: dp.published_hash(
                    "MAU", "Count distinct users.\n"
                ),
            },
            status=SimpleNamespace(state="PUBLISHED"),
            relatedAssets=[SimpleNamespace(asset=a) for a in assets],
        )

    # No template: nothing to link, unchanged, skipped.
    _, out = _run(repo, {}, _Graph(published([]), certification=False))
    assert out["documentInfo"] == []
    # The template is added: written again with the link.
    _, out = _run(repo, linked, _Graph(published([]), certification=False))
    assert [[a.asset for a in i.relatedAssets] for i in out["documentInfo"]] == [
        [dataset]
    ]
    # DataHub has the link, and one added there: skipped, the added one is left alone.
    extra = "urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.other,PROD)"
    _, out = _run(
        repo, linked, _Graph(published([dataset, extra]), certification=False)
    )
    assert out["documentInfo"] == []


def test_a_certified_page_is_never_held_back(repo):
    _commit(repo, page(extra="status: draft\n"), "draft")
    manual = {
        "status": "CERTIFIED",
        "lastModified": 1,
        "actor": "urn:li:corpuser:x",
        "source": "MANUAL",
        "note": None,
    }
    source, out = _run(repo, STABLE_ONLY, _Graph(cert=manual))
    assert [i.status.state for i in out["documentInfo"]] == ["PUBLISHED"]
    assert source.lifecycle.kept_certified == [PATH] and not source.lifecycle.held


def test_a_verified_page_is_certified_by_the_token_naming_its_reviewer(repo):
    """DataHub accepts a certification only as made by its writer, so the deploy token's user is the actor and
    the note names the reviewer."""
    _commit(repo, page(extra=STAMP), "verify")
    source, out = _run(repo, {}, _Graph())
    (cert,) = out["certification"]
    at = int(dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
    assert (
        cert["current"]["status"] == "CERTIFIED"
        and cert["current"]["source"] == "INGESTION"
    )
    assert cert["current"]["certified"] == {"time": at, "actor": DEPLOYER}
    assert cert["lastModified"] == {"time": at, "actor": DEPLOYER}
    assert cert["current"]["note"] == (
        f"ctx: verified by human:alice@example.com on 2026-11-01 in {PATH}"
    )
    assert source.lifecycle.certified == [PATH]
    assert source.lifecycle.not_certified == {}
    # Already certified with that note: nothing to write.
    ours = {
        "status": "CERTIFIED",
        "lastModified": at,
        "source": "INGESTION",
        "note": cert["current"]["note"],
    }
    _, out = _run(repo, {}, _Graph(cert=ours))
    assert out["certification"] == []
    # Turned off: no certification from stamps, and the run says so for the page.
    source, out = _run(repo, {}, _Graph(), as_init=False)
    assert out["certification"] == []
    assert source.lifecycle.not_certified[PATH] == (
        "certification is off: ctx.yaml lifecycle.certification.requires is not set"
    )


@pytest.mark.parametrize(
    "actor",
    [
        "bob",  # the DataHub user id
        "urn:li:corpuser:bob",  # the user's URN
        "bob@example.com",  # the user's email, though the id is not the email
        "alice@example.com",  # an id that is an email (SSO)
    ],
)
def test_each_identity_form_of_a_datahub_user_certifies(repo, actor):
    _commit(repo, page(extra=STAMP.replace("alice@example.com", actor)), "verify")
    source, out = _run(repo, {}, _Graph())
    assert len(out["certification"]) == 1, source.lifecycle.not_certified
    assert source.lifecycle.certified == [PATH]
    assert f"verified by human:{actor} on" in out["certification"][0]["current"]["note"]


def _skipped(repo, actor="alice@example.com", **graph):
    _commit(repo, page(extra=STAMP.replace("alice@example.com", actor)), "verify")
    source, out = _run(repo, {}, _Graph(**graph))
    assert out["certification"] == [] and source.lifecycle.certified == []
    return source.lifecycle.not_certified[PATH]


def test_a_stamp_by_someone_datahub_does_not_know_says_which_form_to_use(repo):
    why = _skipped(repo, "octocat")  # a GitHub login, not a DataHub user
    assert "human:octocat is not a DataHub user" in why
    assert "urn:li:corpuser:octocat does not exist" in why
    assert lc.IDENTITY_FORMS in why
    why = _skipped(repo, "carol@example.com")
    assert "no user has that id or email" in why


def test_an_email_two_users_share_is_not_guessed(repo):
    two = {"urn:li:corpuser:a": "x@example.com", "urn:li:corpuser:b": "x@example.com"}
    assert "more than one DataHub user" in _skipped(repo, "x@example.com", users=two)


def test_a_token_that_cannot_certify_says_so_for_the_page(repo):
    why = _skipped(repo, can_certify=False)
    assert (
        why
        == f"the token's user {DEPLOYER} lacks Certify (CERTIFY_ENTITY) on documents"
    )


def test_a_stamp_that_predates_the_text_says_what_changed(repo):
    _commit(repo, page(extra=STAMP), "verify")
    _commit(repo, page("Count distinct active users.\n", extra=STAMP), "rewrite")
    source, out = _run(repo, {}, _Graph())
    why = source.lifecycle.not_certified[PATH]
    sha = _git(repo, "rev-parse", "HEAD").strip()[:10]
    assert why.startswith(
        f"the human verified stamp predates the page's last change: commit {sha} ("
    )
    assert "changed its text;" in why and out["certification"] == []
    # The title alone.
    _commit(
        repo,
        page("Count distinct active users.\n", extra=STAMP).replace(
            "title: MAU", "title: M"
        ),
        "t",
    )
    source, _ = _run(repo, {}, _Graph())
    assert "changed its title;" in source.lifecycle.not_certified[PATH]


def test_a_stamp_is_certified_whatever_other_pages_link(repo):
    """A page that links others came before the stamped page; its last link once stood in for the git revision,
    so no stamp ever covered."""
    other = repo / "shared/guides/a-first.md"
    other.write_text(
        "---\nid: guide:first\ntype: Guide\ntitle: First\nrelated: [guide:mau]\ncovers: [table:db.s.accounts]\n"
        "---\n\nSee MAU.\n"
    )
    _commit(repo, page(extra=STAMP), "verify, and a page that links it")
    plan = dp.plan(Repo(repo, ref="HEAD"), "example-org/context", {}, {})
    life = plan["docs"][PATH]["lifecycle"]
    assert (
        life["stamp_covers"] is True and life["stamp"]["actor"] == "alice@example.com"
    )
    source, out = _run(repo, {}, _Graph())
    assert source.lifecycle.certified == [PATH] and len(out["certification"]) == 1


def test_a_failed_history_read_is_the_pages_reason(repo, monkeypatch):
    _commit(repo, page(extra=STAMP), "verify")

    def broken(*_a, **_k):
        raise subprocess.CalledProcessError(
            128, "git", stderr="fatal: bad revision 'x'"
        )

    monkeypatch.setattr(lc, "last_change", broken)
    source, _ = _run(repo, {}, _Graph())
    assert source.lifecycle.not_certified[PATH] == (
        "git could not read the page's history: fatal: bad revision 'x'"
    )


def test_a_server_without_certification_is_skipped_and_said_once(repo):
    _commit(repo, page(extra=STAMP), "verify")
    source, out = _run(repo, {}, _Graph(certification=False))
    assert out["certification"] == []
    assert source.lifecycle.unsupported == "this DataHub has no certification"
    assert source.lifecycle.not_certified == {
        PATH: "not certified: this DataHub has no certification"
    }


def _outdated(repo, policy, cert):
    _commit(repo, page(extra=STAMP), "verify")
    _commit(repo, page("Count distinct active users.\n", extra=STAMP), "rewrite")
    cfg = {"lifecycle": {"certification": {"on_content_change": policy}}}
    return _run(repo, cfg, _Graph(cert=cert))


OURS = {
    "status": "CERTIFIED",
    "lastModified": 1,
    "source": "INGESTION",
    "note": "ctx: verified by human:alice ...",
}


def test_a_changed_page_loses_its_certification_as_the_installer_says(repo):
    source, out = _outdated(repo, "flag", OURS)
    assert source.lifecycle.outdated == [PATH] and out["certification"] == []
    source, out = _outdated(repo, "keep", OURS)
    assert not source.lifecycle.outdated and out["certification"] == []
    source, out = _outdated(repo, "revoke", OURS)
    (cleared,) = out["certification"]
    assert "current" not in cleared and cleared["lastModified"]["actor"] == DEPLOYER
    assert source.lifecycle.revoked == [PATH]


def test_a_certification_made_in_datahub_is_outdated_only_by_a_later_change(repo):
    later = {
        "status": "CERTIFIED",
        "lastModified": 4102444800000,
        "source": "MANUAL",
        "note": None,
    }
    source, out = _outdated(
        repo, "revoke", later
    )  # certified after the last change (year 2100)
    assert not source.lifecycle.revoked and out["certification"] == []
    earlier = {**later, "lastModified": 1}
    source, out = _outdated(repo, "flag", earlier)
    assert source.lifecycle.outdated == [PATH]


# The commands


def _cli_repo(tmp_path: Path, lifecycle: str = "") -> Path:
    root = tmp_path / "cli"
    (root / ".ctx").mkdir(parents=True)
    (root / "ctx.yaml").write_text(
        "project: t\npublish:\n  targets: [datahub]\n" + lifecycle
    )
    (root / ".ctx/datahub.yaml").write_text(
        "version: 1\npublish:\n  repo: example-org/context\npages: {}\n"
    )
    _git(root, "init", "-q", "-b", "main")
    _commit(root, page(), "init")
    return root


class _BatchSink:
    """DataHub's REST sink as ctx uses it (ASYNC_BATCH): records go in batches, and the server rejects a whole
    batch when any item in it is refused. Its callbacks get keyword arguments, as DatahubRestSink's SYNC mode
    passes them; ASYNC and ASYNC_BATCH pass them positionally (test_a_failed_page_write_is_seen_through_positional_
    callbacks)."""

    def __init__(self, refuse, report_writes=True):
        from datahub.utilities.lossy_collections import LossyList

        self.refuse = refuse  # record -> error or None
        # DatahubRestSink in SYNC mode calls the callbacks but never updates its report.
        self.report_writes = report_writes
        self.report = SimpleNamespace(total_records_written=0, failures=LossyList())
        self.batch: list = []

    def get_report(self):
        return self.report

    def write_record_async(self, record_envelope, write_callback):
        self.batch.append((record_envelope, write_callback))

    def flush(self):
        errors = [e for e in (self.refuse(env.record) for env, _ in self.batch) if e]
        for env, cb in self.batch:
            if errors:
                if self.report_writes:
                    self.report.failures.append({"error": errors[0], "info": {}})
                cb.on_failure(
                    record_envelope=env,
                    failure_exception=RuntimeError(errors[0]),
                    failure_metadata={},
                )
            else:
                if self.report_writes:
                    self.report.total_records_written += 1
                cb.on_success(record_envelope=env, success_metadata={})
        self.batch = []


class _DataHub(SimpleNamespace):
    """DataHubGraph for the certification writes after the pipeline: each is recorded, or refused."""

    def __init__(self, events, refused=()):
        super().__init__()
        self.events, self.refused = events, set(refused)

    def emit_mcp(self, mcp, **_kw):
        if mcp.entityUrn in self.refused:
            raise RuntimeError("Unauthorized (requires CERTIFY_ENTITY)")
        self.events.append(("certification", mcp.entityUrn))


def _grant(path=PATH):
    return dp.CertAction(
        "grant",
        path,
        file_urn("example-org/context", path),
        {},
        1,
        f"ctx: verified by human:bob on x in {path}",
    )


def _deploy_cli(
    monkeypatch,
    root,
    life: lc.Report,
    *args,
    env=None,
    actions=(),
    refused=(),
    page_refused=None,
    events=None,
    links_not_written=None,
    sink_reports=True,
):
    """`ctx deploy` with the pipeline faked: the source reports `life` and plans `actions`; the pages go through
    a batching sink (`page_refused(record)` refuses one), and the certifications after it through DataHubGraph
    (`refused` URNs), so the command's own output and ordering are tested."""
    pytest.importorskip("datahub.ingestion.run.pipeline")
    import datahub.ingestion.graph.client as client
    import datahub.ingestion.run.pipeline as pipeline
    from click.testing import CliRunner

    from datahub_context import integrations
    from datahub_context.cli import main

    events = [] if events is None else events
    report = SimpleNamespace(
        files_processed=1,
        folders_processed=1,
        files_skipped_unchanged=0,
        files_skipped=0,
        failures=[],
    )
    certs = dp.Certifications(_Graph(), life)
    certs.actions = list(actions)
    source = SimpleNamespace(
        get_report=lambda: report,
        drift=dp.Drift(),
        lifecycle=life,
        certifications=certs,
        links_not_written=links_not_written or {},
    )
    sink = _BatchSink(page_refused or (lambda _record: None), sink_reports)
    noop = SimpleNamespace(
        on_success=lambda *_a, **_k: None, on_failure=lambda *_a, **_k: None
    )

    def run():
        for urn in {URN, *(a.urn for a in actions)}:
            record = SimpleNamespace(entityUrn=urn, aspectName="documentInfo")
            envelope = SimpleNamespace(record=record, metadata={"workunit_id": urn})
            sink.write_record_async(envelope, noop)
            events.append(("page", urn))
        sink.flush()

    fake = SimpleNamespace(
        run=run,
        source=source,
        sink=sink,
        has_failures=lambda: bool(report.failures or sink.report.failures),
    )
    monkeypatch.setattr(
        integrations, "datahub_credentials", lambda *_: ("http://x", "t")
    )
    datahub = _DataHub(events, refused)
    monkeypatch.setattr(client, "DataHubGraph", lambda *_a, **_k: datahub)
    monkeypatch.setattr(pipeline.Pipeline, "create", lambda *_a, **_k: fake)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return CliRunner().invoke(main, ["deploy", "--repo", str(root), *args], env=env)


def test_certifications_are_written_after_the_pages_and_a_refusal_is_a_warning(
    monkeypatch, tmp_path
):
    root = _cli_repo(tmp_path)
    _commit(root, page(extra=STAMP), "verify")
    events: list = []
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        actions=[_grant()],
        refused=[URN],
        events=events,
    )
    assert r.exit_code == 0, r.output
    doc = json.loads(r.output)
    assert doc["ok"] and doc["report"]["write_failures"] == 0
    assert doc["lifecycle"]["certification_skipped"] == {
        PATH: "the certification write failed: Unauthorized (requires CERTIFY_ENTITY)"
    }
    events = []
    r = _deploy_cli(
        monkeypatch, root, lc.Report(), "--json", actions=[_grant()], events=events
    )
    assert events == [("page", URN), ("certification", URN)]
    assert json.loads(r.output)["lifecycle"]["certified"] == [PATH]


def test_the_self_stamp_fix_is_said_once_for_the_run(monkeypatch, tmp_path):
    root = _cli_repo(tmp_path)
    _commit(root, page(extra=STAMP), "verify")
    note = "the stamp names the deploy token's own user (x): deploy with a service account's token"
    pages = {
        f"p{i}.md": "the stamp names the deploy token's own user (x)" for i in range(3)
    }
    life = lc.Report(not_certified=dict(pages), self_stamp_note=note)
    r = _deploy_cli(monkeypatch, root, life)
    assert r.exit_code == 0, r.output
    assert r.output.count(note) == 1
    assert r.output.count("gh secret set") <= 1
    life = lc.Report(not_certified=dict(pages), self_stamp_note=note)
    doc = json.loads(_deploy_cli(monkeypatch, root, life, "--json").output)
    assert doc["lifecycle"]["certification_note"] == note


def test_a_failed_page_write_is_seen_through_keyword_callbacks(monkeypatch, tmp_path):
    """DatahubRestSink calls on_failure(record_envelope=, failure_exception=, failure_metadata=)."""
    root = _cli_repo(tmp_path)
    _commit(root, page(extra=STAMP), "verify")
    events: list = []
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        actions=[_grant()],
        page_refused=lambda record: "HTTP 500",
        events=events,
    )
    assert r.exit_code == 1, r.output
    doc = json.loads(r.output)
    assert "certification" not in [e[0] for e in events]
    assert (
        "the batch holding the page's write failed"
        in doc["lifecycle"]["certification_skipped"][PATH]
    )


def test_thirty_refused_certifications_are_each_reported(monkeypatch, tmp_path):
    root = _cli_repo(tmp_path)
    paths = [f"shared/guides/p{i:02}.md" for i in range(30)]
    refused = [file_urn("example-org/context", p) for p in paths[1:]]
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        actions=[_grant(p) for p in paths],
        refused=refused,
    )
    doc = json.loads(r.output)
    assert r.exit_code == 0 and doc["lifecycle"]["certified"] == [paths[0]]
    assert sorted(doc["lifecycle"]["certification_skipped"]) == paths[1:]


def test_a_refused_revoke_is_listed_as_still_certified(monkeypatch, tmp_path):
    root = _cli_repo(tmp_path)
    _commit(root, page(extra=STAMP), "verify")
    clear = dp.CertAction("clear", PATH, URN, {}, None, None)
    r = _deploy_cli(monkeypatch, root, lc.Report(), actions=[clear], refused=[URN])
    assert r.exit_code == 0, r.output
    assert (
        "! content changed since it was certified, but the certification could not be cleared:\n"
        f"    {PATH}: not cleared: Unauthorized (requires CERTIFY_ENTITY); DataHub still shows it certified"
    ) in r.output
    assert "verified by a person, but not certified" not in r.output


def test_a_dry_run_writes_no_certification_and_lists_it(monkeypatch, tmp_path):
    root = _cli_repo(tmp_path)
    _commit(root, page(extra=STAMP), "verify")
    events: list = []
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--dry-run",
        actions=[_grant()],
        events=events,
        env={"HOME": str(tmp_path)},
    )
    assert r.exit_code == 0, r.output
    assert "certification" not in [e[0] for e in events]
    assert f"certified from a human verified stamp:\n    {PATH}" in r.output
    assert "certifications (written after the pages):" in r.output


def _report() -> lc.Report:
    return lc.Report(
        held={PATH: "status is draft; lifecycle.publish.min_status is stable"},
        certified=["shared/guides/other.md"],
        outdated=["shared/guides/old.md"],
        not_certified={
            "shared/guides/stamped.md": "human:octocat is not a DataHub user"
        },
    )


def test_deploy_reports_the_lifecycle_and_exits_0(monkeypatch, tmp_path):
    r = _deploy_cli(monkeypatch, _cli_repo(tmp_path), _report())
    assert r.exit_code == 0, r.output
    assert (
        "held_back=1, certified=1, certification_skipped=1, certification_outdated=1"
        in r.output
    )
    assert (
        "! verified by a person, but not certified:\n"
        "    shared/guides/stamped.md: human:octocat is not a DataHub user" in r.output
    )
    assert f"{PATH} (status is draft" in r.output
    assert (
        "certified from a human verified stamp:\n    shared/guides/other.md" in r.output
    )
    assert (
        "certified, but the page changed since (its text, or a status certification requires): 1"
        in r.output
    )
    assert "::warning" not in r.output  # not in GitHub Actions


def test_deploy_json_carries_the_lifecycle(monkeypatch, tmp_path):
    r = _deploy_cli(monkeypatch, _cli_repo(tmp_path), _report(), "--json")
    doc = json.loads(r.output)
    assert r.exit_code == 0 and doc["ok"]
    assert doc["lifecycle"]["held"] == {
        PATH: "status is draft; lifecycle.publish.min_status is stable"
    }
    assert doc["lifecycle"]["outdated"] == ["shared/guides/old.md"]
    assert doc["report"]["certification_revoked"] == 0
    assert "page changed since" in doc["warning"]
    assert doc["lifecycle"]["certification_skipped"] == {
        "shared/guides/stamped.md": "human:octocat is not a DataHub user"
    }
    assert doc["report"]["certification_skipped"] == 1


def test_deploy_says_why_certification_was_skipped_when_a_page_has_a_stamp(
    monkeypatch, tmp_path
):
    root = _cli_repo(tmp_path)
    _commit(root, page(extra=STAMP), "verify")
    life = lc.Report(
        unsupported="this DataHub has no certification",
        not_certified={PATH: "not certified: this DataHub has no certification"},
    )
    r = _deploy_cli(monkeypatch, root, life)
    assert f"{PATH}: not certified: this DataHub has no certification" in r.output
    # The dry run says the same.
    r = _deploy_cli(monkeypatch, root, life, "--dry-run", "--json")
    doc = json.loads(r.output)
    assert doc["dry_run"] and doc["lifecycle"]["certification_skipped"] == {
        PATH: "not certified: this DataHub has no certification"
    }


REFUSED = "Unauthorized to change certification on entity (requires CERTIFY_ENTITY)"


def test_deploy_annotates_outdated_certifications_in_github_actions(
    monkeypatch, tmp_path
):
    r = _deploy_cli(
        monkeypatch, _cli_repo(tmp_path), _report(), env={"GITHUB_ACTIONS": "true"}
    )
    assert r.exit_code == 0
    assert (
        "::warning title=ctx deploy::certified, but the page changed since (its text, or a status certification requires): 1"
        in r.output
    )
    assert "shared/guides/old.md" in r.output.split("::warning")[1]
    assert (
        "::warning title=ctx deploy::verified by a person, but not certified: "
        "shared/guides/stamped.md" in r.output
    )


def test_a_dry_run_says_where_it_wrote_outside_github_actions(monkeypatch, tmp_path):
    r = _deploy_cli(monkeypatch, _cli_repo(tmp_path), lc.Report(), "--dry-run")
    assert r.exit_code == 0 and "metadata: " in r.output and "mcps.json" in r.output


def test_check_reports_an_invalid_lifecycle_setting(tmp_path):
    from click.testing import CliRunner

    from datahub_context.cli import main

    root = _cli_repo(tmp_path, "lifecycle:\n  publish: {min_status: verified}\n")
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json"])
    found = [f for f in json.loads(r.output)["findings"] if f["rule"] == "LIF001"]
    assert r.exit_code == 1 and len(found) == 1
    assert "min_status: 'verified'" in found[0]["message"]
    assert found[0]["docs"] == "ctx explain LIF001"


def test_the_agent_docs_say_an_agent_never_writes_a_human_stamp():
    from importlib import resources

    pkg = resources.files("datahub_context")
    docs = {
        "AGENTS.md": scaffold.AGENTS_MD,
        "ctx-author": (pkg / "skills/ctx-author/SKILL.md").read_text(),
        "ctx-import": (pkg / "skills/ctx-import/SKILL.md").read_text(),
        "explain model": (pkg / "guide/model.md").read_text(),
    }
    for name, text in docs.items():
        flat = " ".join(text.split())
        assert "human:" in flat and (
            "never write" in flat.lower() or "never writes" in flat.lower()
        ), name


def test_odd_settings_and_dates_are_handled():
    assert lc.problems({"lifecycle": "stable"}) == ["lifecycle: must be a mapping"]
    stamp = lc.latest_stamp({"verified": {"by": "human:alice", "at": "last tuesday"}})
    assert stamp.actor == "alice" and stamp.at is None and stamp.millis is None


def test_a_page_deleted_and_restored_starts_its_history_at_the_restore(repo):
    _commit(repo, page(extra=STAMP), "verify")
    (repo / PATH).unlink()
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "delete")
    _commit(repo, page(extra=STAMP), "restore, same text")
    assert covers(repo) is True  # restored with its stamp, in one reviewed commit


class _Failing(_Graph):
    """A DataHub whose GraphQL refuses every call."""

    def execute_graphql(self, query, variables=None):
        raise RuntimeError("503 from GraphQL")


def test_a_datahub_that_cannot_answer_is_reported_and_the_page_still_held(repo):
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft")
    source, out = _run(repo, STABLE_ONLY, _Failing())
    # Certification cannot be read: not certified, so the held page stays held, and the run says why.
    assert [i.status.state for i in out["documentInfo"]] == ["UNPUBLISHED"]
    assert out["certification"] == []
    assert "could not read certification support: 503" in source.lifecycle.unsupported


def test_a_certification_cleared_in_datahub_after_the_stamp_stays_cleared(repo):
    _commit(repo, page(extra=STAMP), "verify")  # stamp at 2026-11-01
    stamp_at = int(dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
    cleared = {"status": None, "lastModified": stamp_at + 1, "source": "MANUAL"}
    source, out = _run(repo, {}, _Graph(cert=cleared))
    assert out["certification"] == [] and source.lifecycle.cleared == [PATH]
    assert (
        "cleared in DataHub after the latest verified stamp"
        in (source.lifecycle.not_certified[PATH])
    )
    # Cleared before the stamp (an older revocation): the stamp certifies.
    older = {**cleared, "lastModified": stamp_at - 1}
    source, out = _run(repo, {}, _Graph(cert=older))
    assert len(out["certification"]) == 1 and not source.lifecycle.cleared
    # A newer stamp than the clearing certifies again.
    _commit(repo, page(extra=STAMP.replace("11-01", "11-09")), "verify again")
    source, out = _run(repo, {}, _Graph(cert=cleared))
    assert len(out["certification"]) == 1 and source.lifecycle.certified == [PATH]


def test_the_certification_note_gives_the_stamp_s_own_date(repo):
    """A rehearsal stamped `2026-11-22T20:30-08:00` and the note said "on 2026-11-23" (the UTC date)."""
    late = "verified: {by: human:alice@example.com, at: '2026-11-22T20:30-08:00'}\n"
    _commit(repo, page(extra=late), "verify late")
    _, out = _run(repo, {}, _Graph())
    (cert,) = out["certification"]
    assert cert["current"]["note"] == (
        f"ctx: verified by human:alice@example.com on 2026-11-22 in {PATH}"
    )
    # A grant ctx made before, whose note has the UTC date, still counts as this stamp's: nothing is rewritten.
    utc = {**_ours("2026-11-23"), "lastModified": cert["current"]["certified"]["time"]}
    _, out = _run(repo, {}, _Graph(cert=utc))
    assert out["certification"] == []
    ours = {**_ours("2026-11-22"), "lastModified": cert["current"]["certified"]["time"]}
    _, out = _run(repo, {}, _Graph(cert=ours))
    assert out["certification"] == []


# Review of certification stamps


def _ours(day="2026-11-01"):
    return {
        "status": "CERTIFIED",
        "lastModified": 1,
        "source": "INGESTION",
        "note": f"ctx: verified by human:alice@example.com on {day} in {PATH}",
    }


def _restamped(repo, actor, rewrite=True):
    """alice verified v1 (ctx certified it); a later commit rewrites the text (or not) and adds actor's stamp."""
    _commit(repo, page(extra=STAMP), "verify v1")
    both = (
        "verified:\n- {by: human:alice@example.com, at: 2026-11-01T00:00:00Z}\n"
        f"- {{by: 'human:{actor}', at: 2026-11-09T00:00:00Z}}\n"
    )
    body = "Count distinct active users.\n" if rewrite else "Count distinct users.\n"
    _commit(repo, page(body, extra=both), "v2")


@pytest.mark.parametrize("policy", ["flag", "revoke"])
@pytest.mark.parametrize(
    "actor, graph, why",
    [
        ("octocat", {}, "human:octocat is not a DataHub user"),
        ("bob", {"can_certify": False}, "lacks Certify (CERTIFY_ENTITY)"),
        ("bob", {"me_fails": True}, "could not tell which DataHub user the token is"),
    ],
)
def test_a_blocked_regrant_still_ends_the_old_certification_on_changed_text(
    repo, policy, actor, graph, why
):
    _restamped(repo, actor)
    cfg = {"lifecycle": {"certification": {"on_content_change": policy}}}
    source, out = _run(repo, cfg, _Graph(cert=_ours(), **graph))
    life = source.lifecycle
    assert why in life.not_certified[PATH] and not life.certified
    if policy == "flag":
        assert life.outdated == [PATH] and out["certification"] == []
    elif graph.get("me_fails"):
        # Cannot clear it without knowing the writer: said, not silently flagged.
        assert out["certification"] == [] and not life.revoked
        assert "could not tell which DataHub user" in life.revoke_failed[PATH]
    else:
        (cleared,) = out["certification"]
        assert "current" not in cleared and life.revoked == [PATH]


def test_a_blocked_restamp_of_unchanged_text_leaves_the_old_certification(repo):
    _restamped(repo, "octocat", rewrite=False)
    cfg = {"lifecycle": {"certification": {"on_content_change": "revoke"}}}
    source, out = _run(repo, cfg, _Graph(cert=_ours()))
    assert out["certification"] == [] and not source.lifecycle.revoked
    assert not source.lifecycle.outdated
    assert "octocat" in source.lifecycle.not_certified[PATH]


def test_a_held_back_page_is_not_certified_from_its_stamp(repo):
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft, verified")
    source, out = _run(repo, STABLE_ONLY, _Graph())
    assert out["certification"] == []
    assert [i.status.state for i in out["documentInfo"]] == ["UNPUBLISHED"]
    assert source.lifecycle.not_certified[PATH] == (
        "held back: status is draft; lifecycle.publish.min_status is stable"
    )
    # Run 2, after an edit and a new stamp: still a draft, still held, still not certified.
    _commit(
        repo,
        page(
            "Count distinct active users.\n",
            "status: draft\n" + STAMP.replace("11-01", "11-09"),
        ),
        "edit",
    )
    source, out = _run(repo, STABLE_ONLY, _Graph())
    assert out["certification"] == [] and PATH in source.lifecycle.held
    assert source.lifecycle.not_certified[PATH].startswith("held back:")


def test_ctx_s_own_certification_does_not_keep_a_held_page_published(repo):
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft, verified")
    source, out = _run(repo, STABLE_ONLY, _Graph(cert=_ours()))
    assert [i.status.state for i in out["documentInfo"]] == ["UNPUBLISHED"]
    assert not source.lifecycle.kept_certified


SECRET_HINT = (
    "create a service account in DataHub, give it a token, and replace the secret: gh secret set DATAHUB_GMS_TOKEN "
    "--repo example-org/context (it reads the token from stdin: paste it at the prompt, or pipe it in)"
)


def _self_stamped(repo, **graph):
    """A page stamped by the deploy token's own user: (the page's reason, the run's note)."""
    users = {**USERS, DEPLOYER: "deployer@example.com"}
    _commit(repo, page(extra=STAMP.replace("alice@example.com", "deployer")), "verify")
    source, out = _run(repo, {}, _Graph(users=users, **graph))
    assert out["certification"] == [] and source.lifecycle.certified == []
    return source.lifecycle.not_certified[PATH], source.lifecycle.self_stamp_note


def test_the_token_s_own_user_cannot_be_the_stamp_s_person(repo):
    """The page gets a short reason; the fix is said once for the run. DataHub does not say what the token is,
    so the advice is conditional."""
    why, note = _self_stamped(repo)
    assert why == f"the stamp names the deploy token's own user ({DEPLOYER})"
    assert note == (
        f"the stamp names the deploy token's own user ({DEPLOYER}): the token that certifies cannot vouch for "
        "itself. If CI deploys with a person's token, that person's stamps never certify: deploy with a service "
        "account's token: " + SECRET_HINT
    )


def test_a_service_account_s_own_stamp_needs_a_person_not_another_account(repo):
    why, note = _self_stamped(repo, service_account=True)
    assert why == f"the stamp names the deploy token's own user ({DEPLOYER})"
    assert note == (
        f"the stamp names the deploy token's own user ({DEPLOYER}), a service account: a verified stamp is a "
        "person's review, so a person reviews the page and stamps it with their own DataHub user"
    )
    assert "create a service account" not in note


def test_an_unmarked_deployer_gets_the_conditional_advice(repo):
    _, note = _self_stamped(repo, service_account=False)
    assert "If CI deploys with a person's token" in note and SECRET_HINT in note


def test_a_deploy_without_self_stamps_does_not_ask_what_the_token_is(repo):
    _commit(repo, page(extra=STAMP), "verify")
    graph = _Graph()
    asked = []
    real = graph.execute_graphql
    graph.execute_graphql = lambda q, variables=None: (
        asked.append(q),
        real(q, variables),
    )[1]
    source, _ = _run(repo, {}, graph)
    assert source.lifecycle.self_stamp_note is None
    assert not [q for q in asked if "ctxTokenAccount" in q or "ServiceAccount" in q]


def test_a_first_deploy_waits_until_the_new_document_is_readable(repo):
    """The sink only queues writes: until DataHub shows the new document, a policy scoped to it says no. ctx waits
    (bounded), then asks; a document still not readable is skipped, never reported as lacking Certify."""
    _commit(repo, page(extra=STAMP), "verify")
    graph = _Graph(exists=False, readable_after=2)
    source, out = _run(repo, {}, graph)
    assert graph.ready_reads == 3 and len(out["certification"]) == 1
    assert source.lifecycle.certified == [PATH]
    # Readable, and the scoped policy says no: a real answer.
    source, out = _run(repo, {}, _Graph(exists=False, can_certify=False))
    assert "lacks Certify (CERTIFY_ENTITY)" in source.lifecycle.not_certified[PATH]
    # Never readable within the wait.
    graph = _Graph(exists=False, readable_after=None)
    source, out = _run(repo, {}, graph)
    assert out["certification"] == [] and graph.granted_calls == 0
    assert source.lifecycle.not_certified[PATH] == (
        "not certified: the new document is not yet readable in DataHub; the next deploy checks it again"
    )
    # A dry run asks before the document exists: unknown, so it would certify.
    source, out = _run(repo, {}, _Graph(exists=False, can_certify=False), dry_run=True)
    assert len(out["certification"]) == 1 and source.lifecycle.certified == [PATH]


def test_a_refused_certification_fails_no_page_write(repo):
    """DataHub rejects a whole ingest batch over one refused item, so certification never shares one: the
    pipeline carries pages only, and each certification is its own write afterwards."""
    _commit(repo, page(extra=STAMP), "verify")
    source, out = _run(repo, {}, _Graph(), refuse=lambda mcp: "requires CERTIFY_ENTITY")
    assert [i.status.state for i in out["documentInfo"]] == ["PUBLISHED"]
    assert out["certification"] == [] and source.lifecycle.certified == []
    assert source.lifecycle.not_certified[PATH] == (
        "the certification write failed: requires CERTIFY_ENTITY"
    )


def test_a_page_whose_write_failed_is_not_certified(repo):
    _commit(repo, page(extra=STAMP), "verify")
    source, out = _run(repo, {}, _Graph(), failed_urns=[URN])
    assert out["certification"] == []
    assert (
        "the batch holding the page's write failed"
        in source.lifecycle.not_certified[PATH]
    )


@pytest.mark.parametrize("policy", ["flag", "revoke"])
def test_a_regrant_the_server_refuses_ends_the_old_grant_on_changed_text(repo, policy):
    _restamped(repo, "bob")
    cfg = {"lifecycle": {"certification": {"on_content_change": policy}}}

    def refuse(mcp):  # the grant is refused; a clear goes through
        return "refused" if b'"current"' in mcp.aspect.value else None

    source, out = _run(repo, cfg, _Graph(cert=_ours()), refuse=refuse)
    life = source.lifecycle
    assert life.not_certified[PATH] == "the certification write failed: refused"
    if policy == "flag":
        assert life.outdated == [PATH] and out["certification"] == []
    else:
        (cleared,) = out["certification"]
        assert "current" not in cleared and life.revoked == [PATH]


@pytest.mark.parametrize("policy", ["flag", "revoke"])
def test_two_ungrantable_stamps_with_an_edit_do_not_keep_the_old_grant(repo, policy):
    """The stamp ctx granted from decides, not whether some stamp covers (second review, M2)."""
    _commit(repo, page(extra=STAMP), "verify v1")
    three = (
        "verified:\n- {by: human:alice@example.com, at: 2026-11-01T00:00:00Z}\n"
        "- {by: 'human:octocat', at: 2026-11-08T00:00:00Z}\n"
        "- {by: 'human:zed', at: 2026-11-09T00:00:00Z}\n"
    )
    _commit(
        repo, page("Count distinct active users.\n", extra=three), "v2 + two stamps"
    )
    cfg = {"lifecycle": {"certification": {"on_content_change": policy}}}
    source, out = _run(repo, cfg, _Graph(cert=_ours()))
    life = source.lifecycle
    assert life.outdated == [PATH] if policy == "flag" else life.revoked == [PATH]


def test_ctx_s_grant_on_a_page_now_held_back_is_cleared(repo):
    """dd0b114 certified stamped drafts; a held-back page's ctx certification is cleared, and the page says so."""
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft, verified")
    held = "held back: status is draft; lifecycle.publish.min_status is stable"
    source, out = _run(repo, STABLE_ONLY, _Graph(cert=_ours()))
    (cleared,) = out["certification"]
    life = source.lifecycle
    assert "current" not in cleared and life.cleared_held == [PATH] and not life.revoked
    assert life.not_certified[PATH] == f"{held}; ctx's certification cleared"
    # DataHub refuses the clear: still certified, said with the held wording.
    source, out = _run(
        repo, STABLE_ONLY, _Graph(cert=_ours()), refuse=lambda _m: "denied"
    )
    life = source.lifecycle
    assert (
        not life.cleared_held and not life.revoked and life.not_certified[PATH] == held
    )
    assert life.revoke_failed[PATH] == (
        f"{held}; ctx's certification could not be cleared: denied; DataHub still shows it certified"
    )


def test_privileges_are_asked_in_batches():
    calls = []

    def gql(query, variables):
        calls.append(len(variables))
        return {f"p{k[1:]}": {"privileges": ["CERTIFY_ENTITY"]} for k in variables}

    got = dp.granted_many(gql, DEPLOYER, [f"urn:li:document:d{i}" for i in range(30)])
    assert calls == [25, 5] and all(got.values())


def _covers_at(root: Path, path: str) -> tuple[bool | None, "lc.Change | None"]:
    def show(commit: str, p: str) -> str | None:
        try:
            return _git(root, "show", f"{commit}:{p}")
        except subprocess.CalledProcessError:
            return None

    change = lc.last_change(lambda *a: _git(root, *a), show, "HEAD", path, dp.page_view)
    stamp = lc.latest_stamp(dp.split_frontmatter(show("HEAD", path) or "")[0])
    return lc.stamp_covers(stamp, change, dp.split_frontmatter), change


MOVED = "shared/metrics/mau.md"


def _move(repo, text):
    (repo / MOVED).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", PATH, MOVED)
    (repo / MOVED).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "move")


def test_a_move_alone_keeps_the_stamp(repo):
    _commit(repo, page(extra=STAMP), "verify")
    _move(repo, page(extra=STAMP))
    assert _covers_at(repo, MOVED)[0] is True


def test_a_squashed_move_and_edit_ends_the_stamp(repo):
    long = (
        "Count distinct users who signed in.\nExclude test accounts.\nUse UTC days.\n"
    )
    _commit(repo, page(long, extra=STAMP), "verify")
    _move(repo, page(long.replace("UTC", "local"), extra=STAMP))
    covered, change = _covers_at(repo, MOVED)
    assert covered is False and change.moved_from == PATH
    why = lc.what_changed(
        change, dp.page_view(MOVED, change.before), dp.page_view(MOVED, page())
    )
    assert f"moved it from {PATH} and changed its text" in why


def test_a_move_that_rewrites_the_text_is_found_by_the_page_id(repo):
    """ctx check --fix records the move; the text is rewritten past git's rename detection."""
    _commit(repo, page(extra=STAMP), "verify")
    (repo / ".ctx").mkdir(exist_ok=True)
    (repo / ".ctx/datahub.yaml").write_text(
        f"pages:\n  {MOVED}: {{urn: {URN}, identity: backlink}}\n"
    )
    rewritten = "".join(
        f"Line {i} of an entirely new explanation.\n" for i in range(40)
    )
    _move(repo, page(rewritten, extra=STAMP))
    # Too different for git's rename detection: the history at the new path starts here.
    log = _git(
        repo, "log", "-M", "--follow", "--name-status", "--format=%H", "--", MOVED
    )
    assert "\nA\t" + MOVED in log and "R" not in log.split("\n")[2][:1]
    covered, change = _covers_at(repo, MOVED)
    assert covered is False and change.moved_from == PATH


def test_a_note_whose_path_holds_in_is_parsed(repo):
    path = "docs/Logging in to Snowflake.md"
    note = f"ctx: verified by human:alice@example.com on 2026-11-01 in {path}"
    at = int(dt.datetime(2026, 11, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
    assert dp._grant_covered(note, [["alice@example.com", at]])
    assert not dp._grant_covered(note, [["bob", at]])
    assert not dp._grant_covered(
        note.replace("2026-11-01", "2026-11-02"), [["alice@example.com", at]]
    )


def test_a_manual_certification_with_a_ctx_like_note_is_never_ctx_s(repo):
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft, verified")
    manual = {**_ours(), "source": "MANUAL"}
    source, out = _run(repo, STABLE_ONLY, _Graph(cert=manual))
    # A person's certification: never cleared, and it keeps the held page published.
    assert out["certification"] == [] and source.lifecycle.kept_certified == [PATH]
    assert [i.status.state for i in out["documentInfo"]] == ["PUBLISHED"]


@pytest.mark.parametrize("policy", ["flag", "revoke"])
def test_a_regrant_over_a_stale_grant_whose_page_write_failed_applies_the_policy(
    repo, policy
):
    _restamped(repo, "bob")
    cfg = {"lifecycle": {"certification": {"on_content_change": policy}}}
    source, out = _run(repo, cfg, _Graph(cert=_ours()), failed_urns=[URN])
    life = source.lifecycle
    assert "the batch holding the page's write failed" in life.not_certified[PATH]
    assert life.outdated == [PATH] if policy == "flag" else life.revoked == [PATH]


def test_a_sync_sink_s_writes_and_refusals_are_counted_from_the_callbacks(
    monkeypatch, tmp_path
):
    """Deploy writes in SYNC mode, where the REST sink calls each record's callback but never updates its report:
    the counts come from the callbacks, and a refused write still fails the deploy."""
    root = _cli_repo(tmp_path)
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        env={"HOME": str(tmp_path)},
        sink_reports=False,
    )
    doc = json.loads(r.stdout)
    assert r.exit_code == 0 and doc["report"]["records_written"] == 1, r.output
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--json",
        env={"HOME": str(tmp_path)},
        sink_reports=False,
        page_refused=lambda _record: "HTTP 500: refused",
    )
    doc = json.loads(r.stdout)
    assert r.exit_code != 0 and doc["ok"] is False, r.output
    assert (
        doc["report"]["write_failures"] == 1 and doc["report"]["records_written"] == 0
    )


def test_a_failed_page_write_is_seen_through_positional_callbacks():
    """ASYNC and ASYNC_BATCH call on_failure(record_envelope, exc, info) positionally."""
    from datahub_context.cli import _PageWrites

    seen = []

    class Sink:
        def write_record_async(self, record_envelope, write_callback):
            write_callback.on_failure(record_envelope, RuntimeError("HTTP 500"), {})
            write_callback.on_success(record_envelope, {})

    sink, tracker = Sink(), _PageWrites()
    tracker.install(sink)
    envelope = SimpleNamespace(record=SimpleNamespace(entityUrn=URN), metadata={})
    inner = SimpleNamespace(
        on_failure=lambda *a: seen.append("failure"),
        on_success=lambda *a: seen.append("success"),
    )
    sink.write_record_async(envelope, inner)
    assert tracker.failed_urns == {URN} and seen == ["failure", "success"]


# certification.requires


BOTH = {"lifecycle": {"certification": {"requires": ["human_verified", "stable"]}}}


def test_without_requires_ctx_certifies_nothing(repo):
    assert not lc.certifies(lc.settings(None))
    assert not lc.certifies(
        lc.settings({"lifecycle": {"certification": {"requires": []}}})
    )
    _commit(repo, page(extra=STAMP), "verify")
    source, out = _run(repo, {}, _Graph(), as_init=False)
    assert out["certification"] == [] and source.lifecycle.certified == []
    assert "requires is not set" in source.lifecycle.not_certified[PATH]


def test_requiring_stable_does_not_certify_a_draft_and_says_why(repo):
    _commit(repo, page(extra="status: draft\n" + STAMP), "draft, verified")
    source, out = _run(repo, BOTH, _Graph())
    assert out["certification"] == [] and source.lifecycle.certified == []
    assert (
        source.lifecycle.not_certified[PATH]
        == "status is draft; certification requires stable"
    )
    # The same page with no status is stable (default_status), so it is certified.
    _commit(repo, page(extra=STAMP), "stable")
    source, out = _run(repo, BOTH, _Graph())
    assert len(out["certification"]) == 1 and source.lifecycle.certified == [PATH]


@pytest.mark.parametrize("policy", ["keep", "flag", "revoke"])
def test_a_page_ctx_certified_that_goes_back_to_draft_follows_on_content_change(
    repo, policy
):
    _commit(repo, page(extra="status: draft\n" + STAMP), "back to draft")
    cfg = {
        "lifecycle": {
            "certification": {
                **BOTH["lifecycle"]["certification"],
                "on_content_change": policy,
            }
        }
    }
    source, out = _run(repo, cfg, _Graph(cert=_ours()))
    life = source.lifecycle
    assert not life.certified
    if policy == "keep":
        assert out["certification"] == [] and not life.outdated and not life.revoked
    elif policy == "flag":
        assert out["certification"] == [] and life.outdated == [PATH]
    else:
        (cleared,) = out["certification"]
        assert "current" not in cleared and life.revoked == [PATH]


@pytest.mark.parametrize(
    ("requires", "why"),
    [
        (["stable"], "ctx certifies only from a person's verified stamp for now"),
        (
            ["human_verified", "reviewed"],
            "'reviewed' is not one of human_verified, stable",
        ),
        ("human_verified", "must be a list of human_verified, stable"),
    ],
)
def test_requires_problems_are_lif001(requires, why):
    config = {
        "domains": {"x": {"lifecycle": {"certification": {"requires": requires}}}}
    }
    (problem,) = lc.problems(config)
    assert (
        problem.startswith("domains.x.lifecycle.certification.requires: ")
        and why in problem
    )
    assert [f.level for f in lint([], config=config) if f.rule == "LIF001"] == ["error"]


def test_a_domain_replaces_requires_as_a_whole_list():
    config = {
        "lifecycle": {
            "certification": {
                "requires": ["human_verified", "stable"],
                "on_content_change": "revoke",
            }
        },
        "domains": {
            "finance": {
                "lifecycle": {"certification": {"requires": ["human_verified"]}}
            },
            "sales": {"lifecycle": {"certification": {"requires": []}}},
        },
    }
    assert lc.settings(config, "finance")["certification"] == {
        "requires": ["human_verified"],
        "on_content_change": "revoke",
    }
    assert not lc.certifies(lc.settings(config, "sales"))
    assert lc.settings(config, "hr")["certification"]["requires"] == [
        "human_verified",
        "stable",
    ]


@pytest.mark.parametrize(("old", "requires"), [(True, ["human_verified"]), (False, [])])
def test_from_verified_still_reads_as_requires_with_a_note_to_rename_it(old, requires):
    config = {"lifecycle": {"certification": {"from_verified": old}}}
    assert lc.settings(config)["certification"] == {
        "requires": requires,
        "on_content_change": "flag",
    }
    assert not lc.problems(config)
    (note,) = [f for f in lint([], config=config) if f.rule == "LIF001"]
    assert note.level == "warning" and note.message == (
        f"lifecycle.certification.from_verified is deprecated: write requires: "
        f"{'[human_verified]' if old else '[]'} instead (ctx upgrade rewrites it)"
    )


def test_from_verified_in_a_domain_overrides_its_parent():
    config = {
        "lifecycle": {"certification": {"requires": ["human_verified"]}},
        "domains": {"x": {"lifecycle": {"certification": {"from_verified": False}}}},
    }
    assert not lc.certifies(lc.settings(config, "x")) and lc.certifies(
        lc.settings(config)
    )


def test_requires_wins_over_from_verified():
    config = {
        "lifecycle": {
            "certification": {
                "requires": ["human_verified", "stable"],
                "from_verified": False,
            }
        }
    }
    assert lc.settings(config)["certification"]["requires"] == [
        "human_verified",
        "stable",
    ]
    assert lc.notes(config) == [
        "lifecycle.certification.from_verified is ignored: requires is set; remove from_verified"
    ]


@pytest.mark.parametrize("old", [True, False])
def test_from_verified_certifies_as_before(repo, old):
    _commit(repo, page(extra=STAMP), "verify")
    source, out = _run(
        repo, {"lifecycle": {"certification": {"from_verified": old}}}, _Graph()
    )
    assert len(out["certification"]) == int(old)
    assert (PATH in source.lifecycle.not_certified) is not old


def test_upgrade_rewrites_from_verified_keeping_comments():
    old = (
        "project: t\n"
        "lifecycle:\n"
        "  certification:\n"
        "    # how stamps certify\n"
        "    from_verified: true   # a person's stamp certifies\n"
        "    on_content_change: flag\n"
        "domains:\n"
        "  finance:\n"
        "    path: domains/finance\n"
        "    lifecycle:\n"
        "      certification:\n"
        "        from_verified: false\n"
        "  sales:\n"
        "    path: domains/sales\n"
        "    lifecycle:\n"
        "      certification:\n"
        "        requires: [human_verified, stable]\n"
        "        from_verified: true\n"
    )
    new = migrate.upgraded_ctx_yaml(old)
    assert "from_verified" not in new and not lc.notes(yaml.safe_load(new))
    assert (
        "    # how stamps certify\n    requires: [human_verified]  # a person's stamp certifies\n"
        in new
    )
    assert "        requires: []\n" in new
    assert new.count("requires: [human_verified, stable]") == 1
    cfg = yaml.safe_load(new)
    for d in (None, "finance", "sales"):
        assert lc.settings(cfg, d) == lc.settings(yaml.safe_load(old), d)
    assert migrate.upgraded_ctx_yaml(new) == new
    # A flow mapping is left as it is; ctx check still says what to write.
    flow = "project: t\nlifecycle: {certification: {from_verified: true}}\nlayout: standard\n"
    assert "from_verified: true" in migrate.upgraded_ctx_yaml(flow)


def test_init_writes_requires_human_verified():
    text = scaffold.ctx_yaml(scaffold.InitOptions(project="t", domains=[]))
    assert "  certification:\n    requires: [human_verified]\n" in text
    cfg = yaml.safe_load(text)
    assert cfg["lifecycle"] == {"certification": {"requires": ["human_verified"]}}
    assert lc.certifies(lc.settings(cfg)) and not lc.problems(cfg) and not lc.notes(cfg)
