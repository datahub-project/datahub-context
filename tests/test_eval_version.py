# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""SPEC §5.2: the eval file's version. The `apiVersion`/`kind` header, which version ctx reads a file as, the schema
it checks the file against (EVL005, SCH001), EVL006 and EVL007, the header's writers (`ctx new eval`, both imports,
`ctx check --fix`, `ctx upgrade`), and what `ctx test` and `ctx deploy` do with an eval ctx cannot read."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from conftest import git
from test_deploy_hooks import (  # noqa: F401 - hooks is a fixture
    EP,
    EvalRecorder,
    _deploy,
    _eval_repo,
    hooks,
)
from test_eval_file_import import (  # noqa: F401 - ctx_repo and evals_checkout are fixtures
    DAU,
    FIXTURES,
    QUERY,
    _deploy_evals,
    _import_from,
    _invoke,
    _write,
    ctx_repo,
    evals_checkout,
)
from test_plugins import ACCOUNTS, EVAL, EchoHarness

from datahub_context import deploy_evals, eval_version
from datahub_context import plugins as pl
from datahub_context.answer import report, runner
from datahub_context.answer.selection import Git, affected_evals, not_read_evals
from datahub_context.builtin.judges import SqlMatchJudge
from datahub_context.cli import main
from datahub_context.lint import lint
from datahub_context.migrate import write_indexes
from datahub_context.pages import Repo, parse
from datahub_context.rules import RULES, as_dict
from datahub_context.ruleset import PRESETS

HEADER = 'apiVersion: "1.0"\nkind: Eval\n'
BODY = (
    "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users on 2026-06-01?\n"
    "reference_query: dau.sql\n"
)
V2 = 'apiVersion: "2.0"\nkind: Eval\nid: eval:future\nquestion: Q?\ncovers: [table:db.s.accounts]\nnew_key: 1\n'
SELECT = "rules:\n  extends: recommended-2026.11\n  select: [EVL005, EVL006, EVL007]\n"


def _lint(text: str, path: str = "shared/evals/dau.yaml") -> list[tuple[str, str, str]]:
    p = parse(path, text)
    assert p is not None, text
    return [(f.rule, f.level, f.message) for f in lint([p])]


def _rules(found: list[tuple[str, str, str]], *rules: str) -> list[tuple[str, str]]:
    return [(r, lvl) for r, lvl, _ in found if r in rules]


def _check(root: Path, *args: str) -> dict:
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json", *args])
    assert r.exception is None or isinstance(r.exception, SystemExit), r.output
    return json.loads(r.stdout)


def _select(root: Path) -> None:
    cfg = root / "ctx.yaml"
    text = cfg.read_text()
    assert "rules:\n" in text
    cfg.write_text(text.split("rules:\n")[0] + SELECT)


# ---------------------------------------------------------------- 1. which YAML file is an eval


@pytest.mark.parametrize(
    ("doc", "is_eval"),
    [
        ({"id": "eval:x"}, True),
        ({"kind": "Eval", "id": "eval:x"}, True),
        ({"kind": "EVAL", "id": "x"}, True),
        ({"kind": "eval"}, True),
        ({"kind": "Model", "id": "eval:x"}, False),
        ({"id": "guide:x"}, False),
        ("eval:x", False),
    ],
)
def test_a_yaml_file_is_an_eval_by_its_kind_or_else_its_id(doc, is_eval):
    """§5.2: "A YAML file is an eval when its `kind` is `Eval` in any case, or when it has no `kind` and its `id`
    starts with `eval:`"."""
    assert eval_version.is_eval(doc) is is_eval
    text = yaml.safe_dump(doc)
    p = parse("shared/evals/x.yaml", text)
    assert (p is not None and p.kind == "eval") is is_eval


def test_another_kind_with_an_eval_id_is_evl006_and_not_an_eval(ctx_repo: Path):  # noqa: F811
    _select(ctx_repo)
    _write(ctx_repo, {"shared/evals/m.yaml": "kind: Model\nid: eval:m\nquestion: Q?\n"})
    assert not [p for p in Repo(ctx_repo).pages() if p.id == "eval:m"]
    (f,) = [
        f for f in _check(ctx_repo)["findings"] if f["path"] == "shared/evals/m.yaml"
    ]
    assert (f["rule"], f["level"]) == ("EVL006", "warning")
    assert "not read as an eval" in f["message"]


# ---------------------------------------------------------------- 2. the version, and the schema for it


def test_a_file_with_no_header_is_read_as_1_0():
    r = eval_version.reading(yaml.safe_load(BODY))
    assert (r.status, r.version, r.read, r.header) == ("headerless", "1.0", True, False)
    assert eval_version.reading(yaml.safe_load(HEADER + BODY)).status == "known"


def test_an_unknown_key_is_evl005_a_warning_without_the_header_and_an_error_with_it():
    """§5.2: "In a file with the header, a key v1 does not have is an error (EVL005) ... A file without the header
    keeps today's leniency: there, EVL005 is a warning." Nested keys too."""
    typo = (
        BODY
        + "refrence_query: dau.sql\njudge:\n  guidelines: [{name: a, rubric: r, wieght: 2}]\n"
    )
    without = _lint(typo)
    assert _rules(without, "EVL005") == [("EVL005", "warning"), ("EVL005", "warning")]
    assert {m for r, _, m in without if r == "EVL005"} == {
        "eval 1.0: refrence_query: a key 1.0 does not have, so ctx would ignore it. Fix its spelling, or put a "
        "team's own data under `extra`",
        "eval 1.0: judge/guidelines/0/wieght: a key 1.0 does not have, so ctx would ignore it. Fix its spelling, "
        "or put a team's own data under `extra`",
    }
    assert _rules(_lint(HEADER + typo), "EVL005") == [
        ("EVL005", "error"),
        ("EVL005", "error"),
    ]
    # `extra` holds anything; `x-` keys are unknown keys like any other.
    assert (
        _rules(_lint(HEADER + BODY + "extra: {anything: [1, 2]}\n"), "EVL005", "SCH001")
        == []
    )
    assert _rules(_lint(HEADER + BODY + "x-team: 1\n"), "EVL005") == [
        ("EVL005", "error")
    ]


def test_any_other_schema_failure_is_sch001_with_the_version_first():
    found = _lint(HEADER + BODY + "judge:\n  guidelines:\n  - [not, a, rubric]\n")
    (msg,) = [m for r, _, m in found if r == "SCH001"]
    assert msg.startswith("eval 1.0: judge/guidelines/0: ")
    (msg,) = [m for r, _, m in _lint('apiVersion: "1.0"\n' + BODY) if r == "SCH001"]
    assert (
        msg
        == "eval 1.0: apiVersion and kind come together: write both, as the file's first two lines"
    )


def test_the_v1_schema_replaces_eval_schema_json():
    """§5.2: "`eval.schema.json` stays for tools that read it, but ctx no longer checks against it": a single
    string owner (a one-entry list) and a bare `suggested_domain` slug are valid 1.0."""
    text = (
        HEADER
        + BODY
        + "owners: '@example-org/analytics'\nsuggested_domain: {domain: sales}\n"
    )
    assert _rules(_lint(text), "SCH001", "EVL005") == []


def test_a_newer_minor_is_read_best_effort():
    """1.x newer than ctx reads: "EVL006 (warning), saying to upgrade ctx; unknown keys are not errors"."""
    found = _lint('apiVersion: "1.3"\nkind: Eval\n' + BODY + "new_in_1_3: true\n")
    assert _rules(found, "EVL005", "EVL006", "SCH001") == [("EVL006", "warning")]
    assert "upgrade ctx" in next(m for r, _, m in found if r == "EVL006")
    # Still checked against 1.x otherwise.
    found = _lint(
        'apiVersion: "1.3"\nkind: Eval\n' + BODY.replace("query\n", "sql\n", 1)
    )
    assert ("SCH001", "error") in _rules(found, "SCH001")


@pytest.mark.parametrize(
    ("version", "says"),
    [
        ('"2.0"', 'apiVersion "2.0" is a version this ctx does not read'),
        (
            '"openeval/1.0"',
            'apiVersion "openeval/1.0" names a format this ctx does not read',
        ),
        ('"one"', 'apiVersion "one" is not a version'),
    ],
)
def test_a_version_ctx_does_not_read_is_evl006_and_nothing_else(
    version: str, says: str
):
    """2+, unparseable, or `namespace/version`: "not read ... EVL006 (error), naming the version and saying to
    upgrade ctx"; it is not checked against any schema."""
    found = _lint(f"apiVersion: {version}\nkind: Eval\nid: eval:dau\nwhatever: [1]\n")
    assert [(r, lvl) for r, lvl, _ in found] == [("EVL006", "error")]
    assert found[0][2].startswith(says)


# ---------------------------------------------------------------- 3. the rules


def test_evl005_to_evl007_are_explained_and_not_in_the_pinned_preset():
    for rule in ("EVL005", "EVL006", "EVL007"):
        d = as_dict(RULES[rule])
        assert d["why"] and d["example"], rule
        assert rule not in PRESETS["recommended-2026.11"], rule
    assert as_dict(RULES["EVL007"])["fix"] == {"cmd": "ctx check --fix", "safe": True}


def test_evl007_names_each_problem_with_the_header():
    assert _rules(_lint(BODY), "EVL007") == [("EVL007", "warning")]
    assert _lint(HEADER + BODY) == []
    found = _lint("apiVersion: 1.0\nkind: eval\n" + BODY)
    (msg,) = [m for r, _, m in found if r == "EVL007"]
    assert (
        'apiVersion 1.0 is unquoted: write "1.0"' in msg
        and "kind eval: write it Eval" in msg
    )


def test_a_headerless_repo_reports_nothing_new_under_the_pinned_preset(ctx_repo: Path):  # noqa: F811
    """The frozen guides: a repo whose evals have no header keeps working unchanged."""
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": BODY + "refrence_query: x\n",
            "shared/evals/dau.sql": QUERY,
        },
    )
    doc = _check(ctx_repo)
    assert not [
        f for f in doc["findings"] if f["rule"] in ("EVL005", "EVL006", "EVL007")
    ]
    _select(ctx_repo)
    rules = {f["rule"] for f in _check(ctx_repo)["findings"]}
    assert {"EVL005", "EVL007"} <= rules


# ---------------------------------------------------------------- 4. ctx check --fix


COMMENTED = (
    "# Daily actives: keep in sync with the dashboard.\n"
    + BODY
    + "extra:\n  runs: 5  # nightly\n"
)


def test_check_fix_writes_the_header_as_text_where_the_repo_runs_evl007(ctx_repo: Path):  # noqa: F811
    _write(
        ctx_repo, {"shared/evals/dau.yaml": COMMENTED, "shared/evals/dau.sql": QUERY}
    )
    # Not run by the repo: --fix leaves the file alone.
    _check(ctx_repo, "--fix")
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == COMMENTED
    _select(ctx_repo)
    doc = _check(ctx_repo, "--fix")
    assert "shared/evals/dau.yaml" in doc["fixed"]
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == HEADER + COMMENTED
    assert not [f for f in doc["findings"] if f["rule"] == "EVL007"]


def test_check_fix_adds_no_header_to_a_file_with_evl005_or_sch001(ctx_repo: Path):  # noqa: F811
    _select(ctx_repo)
    typo = BODY + "refrence_query: dau.sql\n"
    _write(ctx_repo, {"shared/evals/dau.yaml": typo, "shared/evals/dau.sql": QUERY})
    doc = _check(ctx_repo, "--fix")
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == typo
    (f,) = [f for f in doc["findings"] if f["rule"] == "EVL007"]
    # The finding names the key that blocks the fix (review finding 6).
    assert (
        "fix refrence_query (EVL005) first, then ctx check --fix adds it"
        in f["message"]
    )
    # EVL005 stays a warning: the header was not added.
    assert {f["level"] for f in doc["findings"] if f["rule"] == "EVL005"} == {"warning"}


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "apiVersion: 1.10   # c\nkind: eval\n",
            'apiVersion: "1.10"   # c\nkind: Eval\n',
        ),
        ("apiVersion: 1.0\nkind: 'EVAL'\n", 'apiVersion: "1.0"\nkind: Eval\n'),
        ('apiVersion: "1.0"\nkind: eval\n', 'apiVersion: "1.0"\nkind: Eval\n'),
    ],
)
def test_the_fix_quotes_apiversion_and_writes_kind_eval(before: str, after: str):
    new, why = eval_version.fix(before + BODY)
    assert why is None and new == after + BODY


def test_the_fix_keeps_line_endings_and_a_document_marker():
    new, _ = eval_version.fix("---\n" + BODY)
    assert new == "---\n" + HEADER + BODY
    crlf = BODY.replace("\n", "\r\n")
    new, _ = eval_version.fix(crlf)
    assert new == HEADER.replace("\n", "\r\n") + crlf
    assert eval_version.fix(HEADER + BODY) == (None, None)


# ---------------------------------------------------------------- 5. ctx upgrade


def test_upgrade_writes_the_header_and_lists_what_it_could_not_change(ctx_repo: Path):  # noqa: F811
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": COMMENTED,
            "shared/evals/dau.sql": QUERY,
            "shared/evals/typo.yaml": BODY.replace("eval:dau", "eval:typo")
            + "refrence_query: x\n",
        },
    )
    r = CliRunner().invoke(main, ["upgrade", "-C", str(ctx_repo), "--json"])
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert "shared/evals/dau.yaml" in doc["changed"]
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == HEADER + COMMENTED
    (todo,) = [t for t in doc["todo"] if t["path"] == "shared/evals/typo.yaml"]
    assert "EVL005" in todo["detail"] and "EVL007" in todo["detail"]
    assert (
        not (ctx_repo / "shared/evals/typo.yaml").read_text().startswith("apiVersion")
    )


# ---------------------------------------------------------------- 6. the writers


def test_ctx_new_eval_writes_the_header_first(ctx_repo: Path):  # noqa: F811
    r = CliRunner().invoke(
        main, ["new", "eval", "dau", "--question", "Q?", "-C", str(ctx_repo)]
    )
    assert r.exit_code == 0, r.output
    (path,) = list(ctx_repo.glob("**/evals/dau.yaml"))
    assert path.read_text().startswith(HEADER + "id: eval:dau\n")


def test_import_from_datahub_writes_the_header_first(ctx_repo: Path, monkeypatch):  # noqa: F811
    r = _invoke(monkeypatch, ctx_repo, [DAU])
    assert r.exit_code == 0, r.output
    (path,) = [p for p in (ctx_repo / "shared/evals").glob("*.yaml")]
    assert path.read_text().startswith(HEADER + "id: eval:")


def test_import_from_writes_the_header_and_skips_a_ctx_eval(
    ctx_repo: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
):
    folder = tmp_path / "plain"
    shutil.copytree(FIXTURES / "plain", folder)
    (folder / "mine.yaml").write_text(HEADER + BODY)
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    (skipped,) = [s for s in doc["skipped"] if s["path"] == "mine.yaml"]
    assert skipped["why"] == "already a ctx eval: copy it into the repo"
    assert (
        (ctx_repo / "shared/evals/weekly_signups.yaml").read_text().startswith(HEADER)
    )


# ---------------------------------------------------------------- the header changes nothing graded or published


def test_the_header_changes_neither_the_canonical_form_nor_the_digest(ctx_repo: Path):  # noqa: F811
    _write(ctx_repo, {"shared/evals/dau.yaml": BODY, "shared/evals/dau.sql": QUERY})
    without = _deploy_evals(ctx_repo)["shared/evals/dau.yaml"]
    _write(ctx_repo, {"shared/evals/dau.yaml": HEADER + BODY})
    with_it = _deploy_evals(ctx_repo)["shared/evals/dau.yaml"]
    assert with_it.definition == without.definition
    assert deploy_evals.canonical(with_it.definition) == deploy_evals.canonical(
        without.definition
    )
    assert with_it.digest == without.digest


def test_an_imported_eval_round_trips_with_the_header(ctx_repo: Path, monkeypatch):  # noqa: F811
    """§5.7's round trip still holds: the imported file, header and all, is a marker-only update."""
    r = _invoke(monkeypatch, ctx_repo, [DAU])
    assert r.exit_code == 0, r.output
    (e,) = _deploy_evals(ctx_repo).values()
    assert deploy_evals.changes(DAU, e, "example-org/analytics") == ["marker"]


# ---------------------------------------------------------------- 7. ctx test and ctx deploy


def _test_repo(make_repo) -> tuple[Path, str, str]:
    repo = make_repo(
        {
            "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/active.yaml": EVAL,
            "evals/future.yaml": V2,
        }
    )
    write_indexes(repo)
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "indexes")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s="live"))
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "change")
    return repo, base, git(repo, "rev-parse", "HEAD").strip()


def test_ctx_test_lists_an_eval_it_cannot_read_as_not_run(make_repo, tmp_path):
    """§5.2: `ctx test` "lists it as not run, with why: never a pass or a fail"; every other eval runs."""
    repo, base, head = _test_repo(make_repo)
    found, _ = affected_evals(Git(repo), base, head, {"table:db.s.accounts"})
    assert [e["id"] for e in found] == ["eval:active"]
    (n,) = not_read_evals(Git(repo), head)
    assert (n["id"], n["path"]) == ("eval:future", "evals/future.yaml")
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    verdicts = json.loads((out / "verdicts.json").read_text())
    assert [e["id"] for e in verdicts["evals"]] == ["eval:active"]
    assert [n["id"] for n in verdicts["not_read"]] == ["eval:future"]
    summary = (out / "summary.md").read_text()
    assert "1 eval not run: a format this ctx can't read" in summary
    assert (
        '`eval:future` (evals/future.yaml): apiVersion "2.0" is a version this ctx does not read'
        in summary
    )


def test_the_not_run_lines_name_each_eval_and_why():
    lines = report.not_read_lines(
        [{"id": "eval:f", "path": "evals/f.yaml", "why": "why"}]
    )
    assert lines == [
        "1 eval not run: a format this ctx can't read, so neither a pass nor a fail.",
        "- `eval:f` (evals/f.yaml): why.",
    ]


def _unread_repo(tmp_path: Path) -> Path:
    root = _eval_repo(tmp_path)
    (root / "shared/evals/future.yaml").write_text(V2)
    (root / "shared/evals/model.yaml").write_text("kind: Model\nid: eval:model\n")
    git(root, "add", "-A")
    git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "future")
    return root


def test_collect_lists_the_evals_ctx_cannot_read(tmp_path: Path):
    repo = Repo(_unread_repo(tmp_path))
    evals, _, not_read = deploy_evals.collect_all(repo, repo.config())
    assert "eval:future" not in [e.id for e in evals]
    assert [(n.path, n.id) for n in not_read] == [
        ("shared/evals/future.yaml", "eval:future"),
        ("shared/evals/model.yaml", "eval:model"),
    ]
    assert [n.id for n in deploy_evals.not_read(repo)] == ["eval:future", "eval:model"]


def test_deploy_hands_the_hook_the_evals_it_must_never_retire(
    monkeypatch,
    tmp_path,
    hooks,  # noqa: F811
):
    """§5.2: `ctx deploy` "writes nothing to its DataHub eval and never retires it; lists it as `not_read`". The
    hook gets the eval's id in `evals_not_read`, and the eval is not among those it publishes."""
    hooks.append(EP("eval-recorder", EvalRecorder))
    root = _unread_repo(tmp_path)
    r, _, _ = _deploy(monkeypatch, root, "--json")
    assert r.exit_code == 0, r.output
    (ctx,) = EvalRecorder.seen
    assert [e.id for e in ctx.evals] == ["eval:active"]
    assert ctx.evals_not_read == ("eval:future", "eval:model")
    doc = json.loads(r.stdout)
    assert [n["id"] for n in doc["not_read"]] == ["eval:future", "eval:model"]
    r, _, _ = _deploy(monkeypatch, _unread_repo(tmp_path / "text"))
    assert (
        "eval not read, its DataHub eval left as it is: shared/evals/future.yaml (eval:future)"
        in r.output
    )


# ---------------------------------------------------------------- 8. ctx explain evals


def test_explain_evals_carries_the_schema():
    r = CliRunner().invoke(main, ["explain", "evals", "--json"])
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert doc["schema"] == eval_version.schema(1)
    text = doc["topic"]["text"]
    for word in (
        "apiVersion",
        "kind: Eval",
        "extra",
        "eval-v1.schema.json",
        "reference_query",
        "EVL005",
    ):
        assert word in text, word
    r = CliRunner().invoke(main, ["explain", "evals"])
    assert r.exit_code == 0 and "The header" in r.output


# ---------------------------------------------------------------- 9. the repo's copy of the schema


def test_init_and_upgrade_copy_the_v1_schema(ctx_repo: Path):  # noqa: F811
    path = ctx_repo / "schemas/eval-v1.schema.json"
    assert path.read_text() == eval_version.schema_text(1)
    path.unlink()
    r = CliRunner().invoke(main, ["upgrade", "-C", str(ctx_repo)])
    assert r.exit_code == 0, r.output
    assert path.read_text() == eval_version.schema_text(1)


# ---------------------------------------------------------------- review round 1


STRICTER = (
    "id: eval:dau\ntier: candidate\ngrading: query\nquestion: 2026\ntitle: 7\n"
    'judge: "Be strict about dates"\nreference_query: {sql: dau.sql}\neval_type: sql_v2\n'
    "owners: '@example-org/analytics'\nsuggested_domain: {domain: sales}\n"
)


def test_a_headerless_eval_valid_before_gets_no_sch001():
    """SPEC §5.2: "every eval that is valid today stays valid". A v1 failure `eval.schema.json` did not check is an
    EVL007 warning naming the key in a file with no header; with the header it is SCH001. A failure only
    `eval.schema.json` reported (a string owner, a bare suggested_domain slug) is no failure."""
    found = _lint(STRICTER)
    assert not [f for f in found if f[0] == "SCH001"], found
    flagged = sorted(
        m.split(":")[1].strip()
        for r, lvl, m in found
        if r == "EVL007" and m.startswith("eval 1.0")
    )
    assert flagged == ["eval_type", "judge", "question", "reference_query", "title"]
    assert {lvl for r, lvl, _ in found if r == "EVL007"} == {"warning"}
    header = _rules(_lint(HEADER + STRICTER), "SCH001")
    assert header == [("SCH001", "error")] * 5


def test_a_headerless_eval_keeps_the_sch001_it_had_with_its_message():
    found = _lint("id: eval:dau\ntier: someday\ngrading: query\n")
    sch = sorted(m for r, _, m in found if r == "SCH001")
    assert sch == [
        "an eval page needs `question:`; add it to the frontmatter",
        "tier: 'someday' is not one of ['locked', 'candidate', 'retired']",
    ]


def test_a_headerless_repo_with_stricter_evals_passes_check_under_the_pinned_preset(
    ctx_repo: Path,  # noqa: F811
):
    _write(ctx_repo, {"shared/evals/dau.yaml": STRICTER})
    write_indexes(ctx_repo)
    r = CliRunner().invoke(main, ["check", "-C", str(ctx_repo), "--json"])
    doc = json.loads(r.stdout)
    assert r.exit_code == 0, doc["findings"]
    assert not [
        f
        for f in doc["findings"]
        if f["path"] == "shared/evals/dau.yaml" and f["level"] == "error"
    ]


def test_a_change_that_fixes_an_unreadable_version_runs_the_eval_as_new(make_repo):
    """Review finding 2: the change decides. Main's `apiVersion: 1` is unreadable; the change writes "1.0"."""
    unreadable = EVAL.replace(
        "id: eval:active", "apiVersion: 1\nkind: Eval\nid: eval:active"
    )
    repo = make_repo(
        {
            "ctx.yaml": "layout: custom\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/active.yaml": unreadable,
        }
    )
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "evals/active.yaml").write_text(HEADER + EVAL)
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s="live"))
    git(
        repo,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qam",
        "fix the version",
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    assert [n["id"] for n in not_read_evals(Git(repo), base)] == ["eval:active"]
    assert not_read_evals(Git(repo), head) == []
    (e,) = affected_evals(Git(repo), base, head, {"table:db.s.accounts"})[0]
    assert e["id"] == "eval:active" and e["new_in_pr"]
    # And the other way round: unreadable at the head is not run, whatever main had.
    (repo / "evals/active.yaml").write_text(V2.replace("eval:future", "eval:active"))
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "v2")
    head2 = git(repo, "rev-parse", "HEAD").strip()
    assert affected_evals(Git(repo), head, head2, {"table:db.s.accounts"})[0] == []
    assert [n["id"] for n in not_read_evals(Git(repo), head2)] == ["eval:active"]


def test_when_no_eval_runs_verdicts_json_still_lists_the_evals_not_read(
    make_repo, tmp_path
):
    """Review finding 3: the early return (no eval covers the change) carries `not_read` too."""
    repo = make_repo(
        {
            "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/future.yaml": V2,
        }
    )
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s="live"))
    git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "change")
    head = git(repo, "rev-parse", "HEAD").strip()
    plugins = runner.Plugins(EchoHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    assert (
        asyncio.run(
            runner.run(repo, plugins, runner.Options(base=base, head=head), out)
        )
        == 0
    )
    verdicts = json.loads((out / "verdicts.json").read_text())
    assert verdicts["ran"] == 0 and [n["id"] for n in verdicts["not_read"]] == [
        "eval:future"
    ]
    assert "1 eval not run" in (out / "summary.md").read_text()


def test_check_fix_and_upgrade_respect_a_file_s_ctx_ignore(ctx_repo: Path):  # noqa: F811
    """Review finding 4: `ctx_ignore: [EVL007]` keeps the header out of that file."""
    _select(ctx_repo)
    quiet = BODY + "ctx_ignore: [EVL007]\n"
    _write(ctx_repo, {"shared/evals/dau.yaml": quiet, "shared/evals/dau.sql": QUERY})
    doc = _check(ctx_repo, "--fix")
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == quiet
    assert not [f for f in doc["findings"] if f["rule"] == "EVL007"]
    r = CliRunner().invoke(main, ["upgrade", "-C", str(ctx_repo)])
    assert r.exit_code == 0, r.output
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == quiet


def test_import_from_reads_a_team_file_whose_kind_is_eval_in_lower_case(
    ctx_repo: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch,
):
    """Review finding 5: only `kind: Eval` as ctx writes it, with an apiVersion or an `eval:` id, is skipped as a
    ctx eval; a team's `kind: eval` is a definition to import."""
    folder = tmp_path / "plain"
    shutil.copytree(FIXTURES / "plain", folder)
    signups = folder / "sub/weekly_signups.yaml"
    signups.write_text("kind: eval\n" + signups.read_text())
    (folder / "ours.yaml").write_text("kind: Eval\nid: eval:ours\nquestion: Q?\n")
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert [
        s["path"] for s in doc["skipped"] if s["why"].startswith("already a ctx eval")
    ] == ["ours.yaml"]
    assert (ctx_repo / "shared/evals/weekly_signups.yaml").exists()


def test_an_unreadable_eval_reports_nothing_from_the_checks_across_pages():
    """Review finding 7: no REF001 for its covers, no LAY001 for where it sits: only EVL006."""
    text = V2.replace(
        "covers: [table:db.s.accounts]",
        "covers: [guide:nope]\nrelated: [decision:gone]",
    )
    found = [(f.rule, f.level) for f in lint([parse("misc/future.yaml", text)])]
    assert found == [("EVL006", "error")]


def test_the_fix_finds_a_document_marker_after_leading_comments():
    """Review finding 8: comments and blank lines before `---` stay above it; the header goes below."""
    text = "# Owned by analytics.\n\n---\n" + BODY
    new, why = eval_version.fix(text)
    assert why is None and new == "# Owned by analytics.\n\n---\n" + HEADER + BODY
    # Without a marker, the header still goes at the very top.
    new, _ = eval_version.fix("# Owned by analytics.\n" + BODY)
    assert new == HEADER + "# Owned by analytics.\n" + BODY
