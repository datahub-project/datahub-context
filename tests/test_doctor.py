# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx doctor`: what deploying the repo needs the DataHub token to do, asked of a fake DataHub; and the deploy
hooks' own checks (`DeployHook.access`)."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from datahub_context import datahub, doctor
from datahub_context import deploy_hooks as dh
from datahub_context import deploy_token as dt
from datahub_context import plugins as pl
from datahub_context.cli import main
from datahub_context.identity import file_urn

REPO = "example-org/analytics"
SERVICE = "urn:li:corpuser:service_1234"
PAGE = file_urn(REPO, "shared/guides/g.md")
COPY = "urn:li:document:old-copy"


class FakeDataHub:
    """Answers the questions ctx doctor asks; anything else (a write) fails the test."""

    def __init__(
        self,
        create: bool | None = True,
        denied: tuple[str, ...] = (),
        unanswered: tuple[str, ...] = (),
        actor: str = SERVICE,
        refuse: Exception | None = None,
        old: bool = False,
        certification: bool = False,
        cannot_certify: tuple[str, ...] = (),
        service_account: bool | None = True,
        checkpoint: bool | None = True,
        skills: list[str] | Exception | None = None,
    ) -> None:
        self.create, self.denied, self.unanswered = create, denied, unanswered
        self.actor, self.refuse, self.old = actor, refuse, old
        self.certification, self.cannot_certify = certification, cannot_certify
        # True/False: DataHub has service accounts and marks the actor one (or not); None: it has none.
        self.service_account = service_account
        # Whether DataHub grants Edit Entity on the deploy's checkpoint (None: it does not say).
        self.checkpoint = checkpoint
        self.checkpoint_asked: list[dict[str, Any]] = []
        # What DataHub grants on agent skills: privilege names, an error it raises, or None (it does not say).
        self.skills = skills
        self.skills_asked: list[dict[str, Any]] = []
        self.account_asked = 0
        self.asked: list[list[str]] = []
        self.certify_asked: list[str] = []

    def __call__(
        self, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if '__type(name: "Certification")' in query:
            return {"__type": {"name": "Certification"} if self.certification else None}
        if "ctxCheckpoint" in query:
            spec = (variables or {})["i"]
            assert spec["actorUrn"] == self.actor
            self.checkpoint_asked.append(spec["resourceSpec"])
            if self.checkpoint is None:
                return {"getGrantedPrivileges": None}
            names = ["EDIT_ENTITY"] if self.checkpoint else ["VIEW_ENTITY_PAGE"]
            return {"getGrantedPrivileges": {"privileges": names}}
        if "ctxSkills" in query:
            spec = (variables or {})["i"]
            assert spec["actorUrn"] == self.actor
            self.skills_asked.append(spec["resourceSpec"])
            if isinstance(self.skills, Exception):
                raise self.skills
            return {
                "getGrantedPrivileges": None
                if self.skills is None
                else {"privileges": self.skills}
            }
        if "ctxCertify" in query:
            out = {}
            for key, spec in (variables or {}).items():
                assert spec["actorUrn"] == self.actor
                urn = spec["resourceSpec"]["resourceUrn"]
                self.certify_asked.append(urn)
                out["p" + key[1:]] = (
                    None
                    if urn in self.unanswered
                    else {
                        "privileges": ["EDIT_ENTITY"]
                        + ([] if urn in self.cannot_certify else ["CERTIFY_ENTITY"])
                    }
                )
            return out
        if "ctxServiceAccountType" in query:
            self.account_asked += 1
            return {
                "__type": None
                if self.service_account is None
                else {"name": "ServiceAccount"}
            }
        if "ctxTokenAccount" in query:
            self.account_asked += 1
            subtypes = ["SERVICE_ACCOUNT"] if self.service_account else []
            aspects = [
                {
                    "aspectName": "subTypes",
                    "payload": json.dumps({"typeNames": subtypes}),
                }
            ]
            return {
                "me": {
                    "corpUser": {
                        "urn": self.actor,
                        "aspects": aspects if subtypes else [],
                    }
                }
            }
        if "ctxDoctorMe" in query:
            if self.refuse:
                raise self.refuse
            if self.old and "createDocuments" in query:
                raise RuntimeError(
                    "Validation error (FieldUndefined@[me/platformPrivileges/createDocuments])"
                )
            privileges = {"manageDocuments": bool(self.create)}
            if not self.old:
                privileges["createDocuments"] = self.create
            return {
                "me": {
                    "corpUser": {"urn": self.actor},
                    "platformPrivileges": privileges,
                }
            }
        if "ctxDoctorDocs" in query:
            urns = (variables or {})["u"]
            self.asked.append(urns)
            return {
                "entities": [
                    {
                        "urn": u,
                        "privileges": None
                        if u in self.unanswered
                        else {"canManageEntity": u not in self.denied},
                    }
                    for u in urns
                ]
            }
        raise AssertionError(f"ctx doctor only reads: {query}")


def statuses(rep: doctor.Report) -> dict[str, str]:
    return {c.name: c.status for _, c in rep.checks}


def test_everything_allowed() -> None:
    rep = doctor.check(FakeDataHub(), "http://x", [PAGE], [COPY], want_account=True)
    assert rep.ok and rep.actor == SERVICE and rep.personal is False
    assert statuses(rep) == {
        "documents: create": "ok",
        "documents: edit this repo's pages": "ok",
        "documents: unpublish superseded copies": "ok",
    }
    assert doctor.lines(rep)[0] == f"token: {SERVICE} (a DataHub service account)"
    assert not [ln for ln in doctor.lines(rep) if ln.startswith("note:")]


CERTIFY = "documents: certify verified pages"


def test_certifying_is_checked_only_for_pages_the_policy_would_certify() -> None:
    pages = [file_urn(REPO, f"p{i}.md") for i in range(30)]  # more than one batch
    fake = FakeDataHub(certification=True)
    rep = doctor.check(fake, "http://x", pages, certify_urns=pages)
    assert statuses(rep)[CERTIFY] == "ok" and fake.certify_asked == pages
    fake = FakeDataHub(certification=True)
    rep = doctor.check(fake, "http://x", pages)  # the policy certifies nothing
    assert CERTIFY not in statuses(rep) and fake.certify_asked == []


def test_a_token_that_cannot_certify_is_told_what_to_grant() -> None:
    fake = FakeDataHub(certification=True, cannot_certify=(PAGE,))
    rep = doctor.check(fake, "http://x", [PAGE], certify_urns=[PAGE])
    (check,) = [c for _, c in rep.checks if c.name == CERTIFY]
    assert (
        check.status == "missing"
        and check.fix == "Certify (CERTIFY_ENTITY) on documents"
    )
    assert (
        not check.blocking
    )  # the pages still publish; deploy says per page why they are not certified
    assert "  - Certify (CERTIFY_ENTITY) on documents" in doctor.lines(rep)
    unanswered = FakeDataHub(certification=True, unanswered=(PAGE,))
    rep = doctor.check(unanswered, "http://x", [], certify_urns=[PAGE])
    assert statuses(rep)[CERTIFY] == "unknown"


def test_a_datahub_without_certification_has_nothing_to_check() -> None:
    rep = doctor.check(FakeDataHub(), "http://x", [PAGE], certify_urns=[PAGE])
    assert CERTIFY not in statuses(rep) and rep.ok


def test_what_is_missing_says_what_to_grant_and_to_whom() -> None:
    pages = [file_urn(REPO, f"p{i}.md") for i in range(5)]
    rep = doctor.check(
        FakeDataHub(create=False, denied=tuple(pages[1:])), "http://x", pages
    )
    assert not rep.ok
    assert statuses(rep) == {
        "documents: create": "missing",
        "documents: edit this repo's pages": "missing",
    }
    text = doctor.lines(rep)
    assert any(
        line.startswith("✗ documents: edit this repo's pages: 4 of 5 pages: ")
        for line in text
    )
    assert text[-3:] == [
        f"grant {SERVICE}:",
        f"  - {doctor.CREATE_DOCUMENTS}",
        f"  - {doctor.EDIT_DOCUMENTS}",
    ]
    # The deploy warns about pages rather than stopping: ingestion may not apply DataHub's policies.
    assert not any(c.blocking for _, c in rep.checks)


def test_a_missing_privilege_that_stops_the_deploy_says_so() -> None:
    """Edit Owners on evals stops a deploy that adds owners to evals (`evals` unset or true): doctor says the deploy
    stops, under what to grant; a page privilege, which the deploy only warns about, does not."""
    owners = pl.AccessCheck(
        "evals: add owners",
        pl.ACCESS_MISSING,
        "1 evals name owners",
        "Edit Owners on evals",
        True,
    )
    rep = doctor.Report(
        "http://x",
        SERVICE,
        [("", pl.AccessCheck("documents: create", pl.ACCESS_MISSING, "", "Manage Documents")),
         ("hosted-evals", owners)],
    )  # fmt: skip
    assert doctor.lines(rep)[-1] == (
        "until then ctx deploy stops before writing anything (evals: add owners)"
    )
    rep.checks = rep.checks[:1]
    assert not any("stops" in line for line in doctor.lines(rep))


def test_many_pages_are_asked_in_batches() -> None:
    fake = FakeDataHub()
    pages = [file_urn(REPO, f"p{i}.md") for i in range(doctor.BATCH + 1)]
    assert doctor.check(fake, "http://x", pages).ok
    assert [len(b) for b in fake.asked] == [doctor.BATCH, 1]


def test_a_refused_token_stops_there() -> None:
    fake = FakeDataHub(refuse=RuntimeError("401 Client Error: Unauthorized"))
    rep = doctor.check(
        fake, "http://x", [PAGE], hooks=lambda: pytest.fail("no more checks")
    )
    assert statuses(rep) == {"token": "missing"} and rep.checks[0][1].blocking
    assert not fake.asked


def test_an_older_datahub_is_unknown_never_ok_or_missing() -> None:
    rep = doctor.check(
        FakeDataHub(create=False, old=True, unanswered=(PAGE,)), "http://x", [PAGE]
    )
    assert statuses(rep) == {
        "documents: create": "unknown",
        "documents: edit this repo's pages": "unknown",
    }
    assert rep.ok  # nothing known to be missing
    assert doctor.lines(rep)[1].startswith("? documents: create")
    # manageDocuments alone is enough to create documents.
    assert (
        statuses(doctor.check(FakeDataHub(create=True, old=True), "http://x", []))[
            "documents: create"
        ]
        == "ok"
    )


JANE = "urn:li:corpuser:jane@example.com"
GH_SECRET = (
    f"gh secret set DATAHUB_GMS_TOKEN --repo {REPO} (it reads the token from stdin: paste it at the prompt, or "
    "pipe it in)"
)
CONDITIONAL_FIX = (
    "If {u} is a person's account, use a service account's token instead, so that person's stamps certify and "
    "deploys keep working when they leave: create a service account in DataHub, give it a token, and replace "
    "the secret: " + GH_SECRET
)


def test_the_account_is_asked_only_when_wanted() -> None:
    """A deploy runs the same checks and needs no account: no extra read on its hot path."""
    fake = FakeDataHub(actor=JANE, service_account=False)
    rep = doctor.check(fake, "http://x", [])
    assert fake.account_asked == 0 and rep.account is None
    doctor.check(fake, "http://x", [], want_account=True)
    assert fake.account_asked == 2


def test_a_token_datahub_does_not_mark_a_service_account_is_said() -> None:
    """Doctor sees only the local token: it says what follows if that is also CI's. An unmarked user may still be
    a service account made before DataHub had the marker, so the advice is conditional."""
    rep = doctor.check(
        FakeDataHub(actor=JANE, service_account=False),
        "http://x",
        [],
        want_account=True,
    )
    assert rep.personal is True and rep.as_json()["account"] == "not_marked"
    out = doctor.lines(rep, REPO)
    assert out[0] == f"token: {JANE} (not marked as a DataHub service account)"
    assert out[1] == (
        f"note: if this token is also CI's DATAHUB_GMS_TOKEN: CI will deploy as {JANE}, which DataHub does not "
        f"mark as a service account: pages {JANE} stamps as verified will not be certified (a stamp by the "
        f"deploy token's own user never is). " + CONDITIONAL_FIX.format(u=JANE)
    )
    # In CI the local token is CI's own: no "if".
    assert doctor.lines(rep, REPO, ci=True)[1].startswith(
        f"note: CI will deploy as {JANE}, which"
    )


def test_a_service_account_gets_no_note() -> None:
    rep = doctor.check(FakeDataHub(), "http://x", [], want_account=True)
    out = doctor.lines(rep, REPO)
    assert out[0] == f"token: {SERVICE} (a DataHub service account)"
    assert not [ln for ln in out if ln.startswith("note:")]


def test_a_datahub_without_service_accounts_is_not_guessed_from_the_name() -> None:
    """No marker to read: the user's name (here one that looks like a service account's) decides nothing."""
    for actor in (JANE, SERVICE):
        rep = doctor.check(
            FakeDataHub(actor=actor, service_account=None),
            "http://x",
            [],
            want_account=True,
        )
        assert rep.personal is None and rep.account is None
        out = doctor.lines(rep, REPO)
        assert out[0] == f"token: {actor}"
        assert out[1] == (
            f"note: if this token is also CI's DATAHUB_GMS_TOKEN: CI will deploy as {actor}, and DataHub did not "
            f"say whether it is a service account: pages {actor} stamps as verified will not be certified (a "
            f"stamp by the deploy token's own user never is). "
            + CONDITIONAL_FIX.format(u=actor)
        )


def test_an_unreadable_account_is_unknown() -> None:
    def broken(query: str, variables: dict[str, Any] | None = None) -> dict:
        if "ctxTokenAccount" in query:
            raise RuntimeError(
                "Validation error (FieldUndefined@[me/corpUser/aspects])"
            )
        return FakeDataHub(actor=JANE)(query, variables)

    rep = doctor.check(broken, "http://x", [], want_account=True)
    assert rep.actor == JANE and rep.account is None and rep.personal is None
    assert "DataHub did not say whether" in doctor.lines(rep)[1]
    assert "<owner/name>" in doctor.lines(rep)[1]  # no repo known: a placeholder


def _answers(marker: Any, type_: Any = None) -> Any:
    """A GraphQL stand-in: `marker` is the `me` answer (or an exception), `type_` the introspection one."""

    def gql(query: str, variables: dict[str, Any]) -> Any:
        got = marker if "ctxTokenAccount" in query else type_
        if isinstance(got, Exception):
            raise got
        return got

    return gql


def _me(aspects: Any) -> dict[str, Any]:
    return {"me": {"corpUser": {"urn": JANE, "aspects": aspects}}}


def _sub(names: Any) -> list[dict[str, Any]]:
    return [{"aspectName": "subTypes", "payload": json.dumps({"typeNames": names})}]


HAS_TYPE = {"__type": {"name": "ServiceAccount"}}


@pytest.mark.parametrize(
    "marker, type_, expected",
    [
        (_me(_sub(["SERVICE_ACCOUNT"])), HAS_TYPE, "service_account"),
        # Introspection off: a readable marker still decides; its absence then proves nothing.
        (
            _me(_sub(["SERVICE_ACCOUNT"])),
            RuntimeError("introspection disabled"),
            "service_account",
        ),
        (_me([]), RuntimeError("introspection disabled"), None),
        (_me([]), HAS_TYPE, "not_marked"),
        (_me(_sub([])), HAS_TYPE, "not_marked"),
        (_me([]), {"__type": None}, None),  # no service accounts on this server
        (_me(None), HAS_TYPE, None),  # `aspects` came back null
        (
            {"me": None},
            HAS_TYPE,
            None,
        ),  # partial data (an error elsewhere in the answer)
        (None, HAS_TYPE, None),
        (_me([{"aspectName": "subTypes", "payload": "{not json"}]), HAS_TYPE, None),
        (_me([{"aspectName": "subTypes", "payload": "[1, 2]"}]), HAS_TYPE, None),
        (
            _me(
                [{"aspectName": "subTypes", "payload": json.dumps({"typeNames": "x"})}]
            ),
            HAS_TYPE,
            None,
        ),
        (_me([{"aspectName": "subTypes", "payload": None}]), HAS_TYPE, None),
        (_me(["junk"]), HAS_TYPE, "not_marked"),
        (RuntimeError("Field 'aspects' is undefined"), HAS_TYPE, None),
    ],
)
def test_account_reads_only_what_datahub_says(
    marker: Any, type_: Any, expected: str | None
) -> None:
    assert dt.account(_answers(marker, type_)) == expected


# ---------------------------------------------------------------- hooks


def _loaded(obj: Any) -> pl.Loaded:  # noqa: ANN401 - any hook
    return pl.Loaded("deploy_hook", obj.name, obj=obj, dist="example-plugin")


def _base(target: dict[str, Any]) -> pl.DeployContext:
    return pl.DeployContext(Path("."), REPO, "main", "abc", "", target, False, evals=())


class Checks(pl.DeployHook):
    name = "checks"
    needs_token = True
    handles = frozenset({"evals"})
    seen: list = []

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        raise AssertionError("ctx doctor never runs a hook")

    def access(self, ctx: pl.DeployContext) -> list[pl.AccessCheck]:
        Checks.seen.append(ctx)
        return [
            pl.AccessCheck("evals: manage", pl.ACCESS_MISSING, "", "Manage Evals", True)
        ]


def test_hooks_check_in_a_dry_run_context_with_the_graph_only_if_they_need_a_token() -> (
    None
):
    Checks.seen = []
    got = dh.access([_loaded(Checks())], _base({}), "http://x", "t", "graph")
    assert [(src, c.name, c.status) for src, c in got] == [
        ("checks", "evals: manage", "missing")
    ]
    assert (
        Checks.seen[0].dry_run
        and Checks.seen[0].graph == "graph"
        and Checks.seen[0].datahub.token == "t"
    )


def test_a_hook_that_does_not_say_or_cannot_check_is_unknown() -> None:
    class Silent(pl.DeployHook):
        name = "silent"
        handles = frozenset({"evals", "write_back"})

        def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
            return pl.DeployHookResult()

    class Broken(Silent):
        name = "broken"

        def access(self, ctx: pl.DeployContext) -> list[pl.AccessCheck]:
            raise RuntimeError("boom")

    class Away(Checks):
        name = "away"

        def available(self, target: pl.Target) -> str | None:
            return "not here"

    found = [_loaded(Silent()), _loaded(Broken()), _loaded(Away())]
    got = {src: c for src, c in dh.access(found, _base({}), "http://x", "t", None)}
    # evals is on by default; write_back is off unless set.
    assert got["silent"].name == "evals (silent)" and got["silent"].status == "unknown"
    assert got["broken"].status == "unknown" and "boom" in got["broken"].detail
    assert "away" not in got  # unavailable: the deploy skips it too
    assert (
        dh.access([_loaded(Silent())], _base({"evals": False}), "http://x", "t", None)
        == []
    )


# ---------------------------------------------------------------- the command


@pytest.fixture
def repo(make_repo: Any) -> Path:  # noqa: ANN401 - the fixture's factory
    return make_repo(
        {
            "ctx.yaml": "project: t\npublish:\n  targets:\n  - datahub: {okf: true}\n",
            ".ctx/datahub.yaml": f"version: 1\npublish:\n  repo: {REPO}\npages:\n  shared/guides/g.md:\n"
            f"    supersedes: [{{urn: {COPY}}}]\n",
            "shared/guides/g.md": "---\nid: guide:g\ntype: Guide\ntitle: G\n---\n\nSay x.\n",
        }
    )


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> list:
    extra: list = []
    real = pl._entry_points
    monkeypatch.setattr(
        pl,
        "_entry_points",
        lambda group: extra if group == "ctx.deploy_hooks" else real(group),
    )
    return extra


def _doctor(
    monkeypatch: pytest.MonkeyPatch, repo: Path, fake: FakeDataHub, *args: str
) -> Any:  # noqa: ANN401
    monkeypatch.setattr(datahub.DataHub, "graphql", lambda self, q, v=None: fake(q, v))
    env = {"DATAHUB_GMS_URL": "http://x", "DATAHUB_GMS_TOKEN": "t"}
    return CliRunner().invoke(main, ["doctor", "-C", str(repo), *args], env=env)


def test_doctor_says_the_token_can_deploy(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    fake = FakeDataHub()
    r = _doctor(monkeypatch, repo, fake)
    assert r.exit_code == 0, r.output
    assert (
        f"can this token deploy {REPO} to http://x (from DATAHUB_GMS_URL)?" in r.output
    )
    assert "✓ documents: edit this repo's pages: 1 pages" in r.output
    assert "✓ documents: unpublish superseded copies: 1 copies" in r.output
    assert fake.asked == [[PAGE], [COPY]]


def test_doctor_command_says_what_ci_s_token_means(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    fake = FakeDataHub(actor=JANE, service_account=False)
    r = _doctor(monkeypatch, repo, fake)
    assert r.exit_code == 0, r.output
    assert f"token: {JANE} (not marked as a DataHub service account)" in r.output
    assert (
        f"note: if this token is also CI's DATAHUB_GMS_TOKEN: CI will deploy as {JANE}"
        in r.output
    )
    assert GH_SECRET in r.output
    doc = json.loads(_doctor(monkeypatch, repo, fake, "--json").stdout)
    assert doc["personal_token"] is True and doc["account"] == "not_marked"
    unknown = FakeDataHub(actor=JANE, service_account=None)
    doc = json.loads(_doctor(monkeypatch, repo, unknown, "--json").stdout)
    assert doc["personal_token"] is None and doc["account"] is None


def test_doctor_checks_certifying_only_when_the_policy_certifies(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    # No certification.requires: ctx certifies nothing, so Certify is not asked.
    fake = FakeDataHub(certification=True, cannot_certify=(PAGE,))
    r = _doctor(monkeypatch, repo, fake)
    assert r.exit_code == 0, r.output
    assert CERTIFY not in r.output and fake.certify_asked == []
    cfg = repo / "ctx.yaml"
    base = cfg.read_text()
    for policy in ("requires: [human_verified]", "from_verified: true"):
        cfg.write_text(base + f"lifecycle:\n  certification:\n    {policy}\n")
        fake = FakeDataHub(certification=True, cannot_certify=(PAGE,))
        r = _doctor(monkeypatch, repo, fake)
        assert r.exit_code == 3, r.output
        assert f"✗ {CERTIFY}: 1 of 1 pages: {PAGE}" in r.output


def test_doctor_exits_3_with_what_to_grant(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    installed.append(
        SimpleNamespace(name="checks", value="x:Checks", dist=None, load=lambda: Checks)
    )
    r = _doctor(monkeypatch, repo, FakeDataHub(denied=(COPY,)), "--json")
    assert r.exit_code == 3, r.output
    doc = json.loads(r.stdout)
    assert not doc["ok"] and doc["actor"] == SERVICE and doc["repo"] == REPO
    missing = {c["name"]: c for c in doc["checks"] if c["status"] == "missing"}
    assert set(missing) == {"documents: unpublish superseded copies", "evals: manage"}
    assert (
        missing["evals: manage"]["source"] == "checks"
        and missing["evals: manage"]["fix"] == "Manage Evals"
    )


def test_doctor_without_credentials_or_a_target(
    monkeypatch: pytest.MonkeyPatch, make_repo: Any, tmp_path: Path
) -> None:  # noqa: ANN401
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("DATAHUB_GMS_URL", raising=False)
    plain = make_repo(
        {"ctx.yaml": "project: t\npublish:\n  targets:\n  - datahub: {okf: true}\n"},
        name="plain",
    )
    r = CliRunner().invoke(main, ["doctor", "-C", str(plain)])
    assert r.exit_code == 3 and "DataHub credentials" in r.output
    none = make_repo({"ctx.yaml": "project: t\n"}, name="none")
    assert CliRunner().invoke(main, ["doctor", "-C", str(none)]).exit_code == 2


def test_doctor_says_merges_only_dry_run_and_still_checks(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    cfg = repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text().replace("{okf: true}", "{okf: true, deploy: dry_run}")
    )
    fake = FakeDataHub()
    r = _doctor(monkeypatch, repo, fake)
    assert r.exit_code == 0, r.output
    assert (
        "deploy is dry_run in ctx.yaml: merges dry-run; set deploy: merge to publish"
        in r.output
    )
    # The privileges are asked all the same: merges need them once the repo flips to merge.
    assert "✓ documents: edit this repo's pages: 1 pages" in r.output
    assert fake.asked == [[PAGE], [COPY]]
    doc = json.loads(_doctor(monkeypatch, repo, FakeDataHub(), "--json").stdout)
    assert doc["deploy_mode"] == "dry_run"


def test_doctor_says_an_invalid_deploy_setting_is_invalid(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    cfg = repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text().replace("{okf: true}", "{okf: true, deploy: release}")
    )
    r = _doctor(monkeypatch, repo, FakeDataHub())
    assert "deploy invalid: deploy: release in ctx.yaml" in r.output
    assert "DPL002" in r.output and "merges to main publish" not in r.output
    doc = json.loads(_doctor(monkeypatch, repo, FakeDataHub(), "--json").stdout)
    assert doc["deploy_mode"] == "release"


def test_doctor_outside_a_repo_checks_the_token_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    fake = FakeDataHub()
    r = _doctor(monkeypatch, nowhere, fake)
    assert r.exit_code == 0, r.output
    assert (
        "no ctx.yaml in" in r.output
        and "only the token is checked against http://x" in r.output
    )
    assert f"token: {SERVICE} (a DataHub service account)" in r.output
    assert "✓ documents: create" in r.output and fake.asked == []
    assert "run ctx doctor in the context repo" in r.output
    doc = json.loads(_doctor(monkeypatch, nowhere, fake, "--json").stdout)
    assert doc["ok"] is True and doc["scope"] == "token"
    assert (
        doc["repo"] is None and doc["deploy_mode"] is None and doc["actor"] == SERVICE
    )
    refused = FakeDataHub(refuse=RuntimeError("401 Unauthorized"))
    r = _doctor(monkeypatch, nowhere, refused)
    assert r.exit_code == 3 and "DataHub refused the token" in r.output
    r = _doctor(monkeypatch, nowhere, FakeDataHub(create=False), "--json")
    assert r.exit_code == 3 and json.loads(r.stdout)["ok"] is False


def test_doctor_in_a_repo_says_its_scope(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    doc = json.loads(_doctor(monkeypatch, repo, FakeDataHub(), "--json").stdout)
    assert doc["scope"] == "repo" and doc["repo"] == REPO


def test_doctor_never_passes_when_datahub_could_not_be_asked(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list, tmp_path: Path
) -> None:
    """Unknown is never ok (§7.10): DataHub unreachable is a '?' verdict, exit 3, ok false, in a repo and outside."""
    down = RuntimeError("Connection refused")
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    for where in (repo, nowhere):
        r = _doctor(monkeypatch, where, FakeDataHub(refuse=down))
        assert r.exit_code == 3, r.output
        assert "✓" not in r.output.splitlines()[-1]
        assert r.output.splitlines()[-1].startswith(
            "? could not check everything, so this is not a pass (token: could not ask DataHub: Connection refused"
        )
        r = _doctor(monkeypatch, where, FakeDataHub(refuse=down), "--json")
        assert r.exit_code == 3
        doc = json.loads(r.stdout)
        assert doc["ok"] is False and doc["next"] == ["ctx doctor"]
        assert (doc["checks"][0]["name"], doc["checks"][0]["status"]) == (
            "token",
            "unknown",
        )


def test_doctor_with_one_unknown_check_in_a_repo_is_not_a_pass(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    r = _doctor(monkeypatch, repo, FakeDataHub(unanswered=(COPY,)))
    assert r.exit_code == 3, r.output
    assert "? documents: unpublish superseded copies" in r.output
    assert r.output.splitlines()[-1].startswith("? could not check everything")
    assert "this token can deploy the repo" not in r.output


class FreshTenant(Checks):
    """The evals hook on a tenant with no eval yet: its eval privileges have nothing to be checked against."""

    name = "fresh"

    def access(self, ctx: pl.DeployContext) -> list[pl.AccessCheck]:
        return [
            pl.AccessCheck("evals: manage", pl.ACCESS_OK),
            pl.AccessCheck(
                "evals: add owners",
                pl.ACCESS_PENDING,
                "can't check until the tenant has an eval; the first deploy will tell",
                "Edit Owners on evals",
            ),
        ]


def test_doctor_on_a_fresh_tenant_passes_with_a_note(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    installed.append(
        SimpleNamespace(
            name="fresh", value="x:FreshTenant", dist=None, load=lambda: FreshTenant
        )
    )
    r = _doctor(monkeypatch, repo, FakeDataHub())
    assert r.exit_code == 0, r.output
    assert (
        "note: evals: add owners [fresh]: can't check until the tenant has an eval; the first deploy will tell"
        in r.output
    )
    assert r.output.splitlines()[-1] == "✓ this token can deploy the repo"
    doc = json.loads(_doctor(monkeypatch, repo, FakeDataHub(), "--json").stdout)
    assert doc["ok"] is True
    assert {c["name"]: c["status"] for c in doc["checks"]}[
        "evals: add owners"
    ] == "pending"


CHECKPOINT = "deploy: write its checkpoint"
CHECKPOINT_URN = "urn:li:dataJob:(urn:li:dataFlow:(datahub,ctx-deploy-example-org-analytics,prod),github_stale_entity_removal)"


def test_the_checkpoint_is_the_one_the_ingestion_framework_writes() -> None:
    from datahub.ingestion.api.ingestion_job_checkpointing_provider_base import (
        IngestionCheckpointingProviderBase,
    )
    from datahub.ingestion.source.state.stale_entity_removal_handler import (
        StaleEntityRemovalHandler,
    )

    from datahub_context import deploy as dp

    rec = dp.recipe(
        repo_path=Path("."),
        prefix="",
        owner_repo=REPO,
        branch="main",
        ref="HEAD",
        target={},
        sink={"type": "console"},
    )
    platform = dp.LocalGitHubDocumentsSource.platform
    job = StaleEntityRemovalHandler.compute_job_id(platform)
    built = IngestionCheckpointingProviderBase.get_data_job_urn(
        "datahub", rec["pipeline_name"], job
    )
    assert dp.checkpoint_urn(REPO) == built == CHECKPOINT_URN


def test_a_token_that_cannot_write_the_checkpoint_is_told_what_to_grant() -> None:
    fake = FakeDataHub(checkpoint=False)
    rep = doctor.check(fake, "http://x", [PAGE], checkpoint_urn=CHECKPOINT_URN)
    assert fake.checkpoint_asked == [
        {"resourceType": "DATA_JOB", "resourceUrn": CHECKPOINT_URN}
    ]
    assert not rep.ok and statuses(rep)[CHECKPOINT] == "missing"
    text = doctor.lines(rep)
    assert f"✗ {CHECKPOINT}: {CHECKPOINT_URN}" in text
    assert f"  - {doctor.CHECKPOINT_FIX}" in text
    rep = doctor.check(FakeDataHub(), "http://x", [PAGE], checkpoint_urn=CHECKPOINT_URN)
    assert rep.ok and statuses(rep)[CHECKPOINT] == "ok"


def test_a_checkpoint_datahub_does_not_answer_for_is_unknown() -> None:
    rep = doctor.check(
        FakeDataHub(checkpoint=None), "http://x", [PAGE], checkpoint_urn=CHECKPOINT_URN
    )
    assert statuses(rep)[CHECKPOINT] == "unknown" and not rep.confirmed
    fake = FakeDataHub()
    fake.checkpoint = None

    def broken(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        if "ctxCheckpoint" in query:
            raise RuntimeError(
                "Validation error (FieldUndefined@[getGrantedPrivileges])"
            )
        return fake(query, variables)

    rep = doctor.check(broken, "http://x", [PAGE], checkpoint_urn=CHECKPOINT_URN)
    (check,) = [c for _, c in rep.checks if c.name == CHECKPOINT]
    assert check.status == "unknown" and "could not ask DataHub" in check.detail


def test_doctor_in_a_repo_checks_the_checkpoint(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    fake = FakeDataHub()
    r = _doctor(monkeypatch, repo, fake)
    assert r.exit_code == 0, r.output
    assert f"✓ {CHECKPOINT}" in r.output
    assert fake.checkpoint_asked == [
        {"resourceType": "DATA_JOB", "resourceUrn": CHECKPOINT_URN}
    ]
    r = _doctor(monkeypatch, repo, FakeDataHub(checkpoint=False))
    assert r.exit_code == 3, r.output
    assert f"✗ {CHECKPOINT}: {CHECKPOINT_URN}" in r.output
    assert doctor.CHECKPOINT_FIX in r.output


def test_a_refused_write_names_what_datahub_refused() -> None:
    from datahub_context.cli import _refused

    def refused(urn: str) -> str:
        return (
            "('Unable to emit metadata to DataHub GMS: User urn:li:corpuser:service_1 is unauthorized to modify "
            f"entity: HttpStatus: 403 Urn: {urn}', {{'status': 403}})"
        )

    said = _refused(refused(CHECKPOINT_URN), REPO)
    assert "the deploy's checkpoint" in said and doctor.CHECKPOINT_FIX in said
    assert "MANAGE_DOCUMENTS" not in said
    assert "MANAGE_DOCUMENTS" in _refused(refused(PAGE), REPO)
    # Another repo's checkpoint is not this deploy's.
    other = CHECKPOINT_URN.replace("analytics", "other")
    assert _refused(refused(other), REPO) == (
        f"the token cannot write {other} (403): grant Edit Entity on dataJob entities"
    )
    # Nothing to go on: what a 403 most often is.
    assert "MANAGE_DOCUMENTS" in _refused("{'status': 403}", REPO)


SKILL_MD = "---\nname: weekly-report\ndescription: Build the weekly report.\n---\n# Weekly report\n"
SKILL_URN = "urn:li:agentSkill:example-org.analytics.weekly-report"


def test_doctor_checks_skills_only_in_a_repo_with_skills(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    # No bundle: nothing is asked about skills (a repo without skills checks what it did before).
    fake = FakeDataHub()
    assert _doctor(monkeypatch, repo, fake).exit_code == 0
    assert fake.skills_asked == []
    bundle = repo / "skills/weekly-report"
    bundle.mkdir(parents=True)
    (bundle / "SKILL.md").write_text(SKILL_MD)
    # The Editor role: no Edit Entity or Edit Owners on agent skills.
    fake = FakeDataHub(skills=["EDIT_DOMAINS_PRIVILEGE", "VIEW_ENTITY_PAGE"])
    r = _doctor(monkeypatch, repo, fake, "--json")
    assert r.exit_code == 3, r.output
    assert fake.skills_asked == [
        {"resourceType": "AGENT_SKILL", "resourceUrn": SKILL_URN}
    ]
    (check,) = [c for c in json.loads(r.stdout)["checks"] if c["name"] == doctor.SKILLS]
    assert check["status"] == "missing" and not check["blocking"]
    assert check["fix"].startswith("Edit Entity, Edit Owners on agent skills")
    granted = ["EDIT_ENTITY", "MANAGE_ENTITY_OWNERS", "EDIT_DOMAINS_PRIVILEGE"]
    r = _doctor(monkeypatch, repo, FakeDataHub(skills=granted))
    assert r.exit_code == 0, r.output
    assert f"✓ {doctor.SKILLS}" in r.output


def test_doctor_notes_a_datahub_without_agent_skills(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    bundle = repo / "skills/weekly-report"
    bundle.mkdir(parents=True)
    (bundle / "SKILL.md").write_text(SKILL_MD)
    old = RuntimeError(
        "Validation error: invalid value 'AGENT_SKILL' for enum EntityType"
    )
    r = _doctor(monkeypatch, repo, FakeDataHub(skills=old), "--json")
    assert r.exit_code == 0, r.output
    (check,) = [c for c in json.loads(r.stdout)["checks"] if c["name"] == doctor.SKILLS]
    assert check["status"] == "pending" and "no agentSkill entity" in check["detail"]
    unknown = _doctor(monkeypatch, repo, FakeDataHub(skills=None), "--json")
    (check,) = [
        c for c in json.loads(unknown.stdout)["checks"] if c["name"] == doctor.SKILLS
    ]
    assert check["status"] == "unknown"


def test_a_server_error_naming_agent_skill_is_unknown_not_pending(
    monkeypatch: pytest.MonkeyPatch, repo: Path, installed: list
) -> None:
    bundle = repo / "skills/weekly-report"
    bundle.mkdir(parents=True)
    (bundle / "SKILL.md").write_text(SKILL_MD)
    err = RuntimeError("500 Internal Server Error for resourceType AGENT_SKILL")
    r = _doctor(monkeypatch, repo, FakeDataHub(skills=err), "--json")
    (check,) = [c for c in json.loads(r.stdout)["checks"] if c["name"] == doctor.SKILLS]
    assert check["status"] == "unknown"


def test_datahub_with_auth_off_is_no_false_alarm() -> None:
    """On a DataHub with auth off (the OSS quickstart), DataHub answers as its system user. It skips authorization
    for it, yet names no privilege for it when asked, so a 'missing' privilege would be a false alarm."""
    fake = FakeDataHub(actor=doctor.SYSTEM_ACTOR, checkpoint=False, skills=[])
    rep = doctor.check(
        fake,
        "http://localhost:8080",
        [PAGE],
        checkpoint_urn=CHECKPOINT_URN,
        skill_urns=["urn:li:agentSkill:example-org.analytics.a"],
        want_account=True,
    )
    assert rep.confirmed and not rep.missing
    assert (
        fake.account_asked == 0
    )  # the system user is no service account: nothing to ask
    by_name = {c.name: c for _, c in rep.checks}
    assert by_name[doctor.CHECKPOINT].detail == doctor.SYSTEM_GRANTED
    out = doctor.lines(rep)
    assert out[0].startswith(
        f"token: {doctor.SYSTEM_ACTOR} (DataHub's system user: auth is off"
    )
    assert not any(
        line.startswith(("✗", "grant ", "note: if this token")) for line in out
    )


def test_a_real_token_without_the_checkpoint_privilege_is_still_told() -> None:
    rep = doctor.check(
        FakeDataHub(checkpoint=False), "http://x", [PAGE], checkpoint_urn=CHECKPOINT_URN
    )
    assert [c.name for _, c in rep.missing] == [doctor.CHECKPOINT]


def test_auth_off_never_hides_a_hook_s_setup_problem() -> None:
    """Only ctx's own privilege checks are granted to the system user: a hook's missing check (e.g. a write_back
    target with no hook to handle it) still fails doctor and stops the deploy."""
    from datahub_context.plugins import ACCESS_MISSING, AccessCheck

    setup = AccessCheck(
        "deploy hooks",
        ACCESS_MISSING,
        "no installed hook handles write_back",
        blocking=True,
    )
    rep = doctor.check(
        FakeDataHub(actor=doctor.SYSTEM_ACTOR, checkpoint=False),
        "http://localhost:8080",
        [PAGE],
        checkpoint_urn=CHECKPOINT_URN,
        hooks=lambda: [("", setup)],
    )
    assert [c.name for _, c in rep.missing] == ["deploy hooks"]
    assert [c for _, c in rep.missing][0].blocking
    assert not rep.confirmed
