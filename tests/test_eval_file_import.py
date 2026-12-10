# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""SPEC §5 and §7.3.4: evals that hold everything a DataHub eval holds, and `ctx import evals --from <folder>`.

§5 and §7.3.4 are built: every test here holds and must keep holding.

Fixtures (tests/fixtures/graders_evals):
- `repo/`: a team's eval folder in its own layout (a prompt, a list of graders, a `datahub` block holding the DataHub
  eval definition), one question per file, a subfolder, and a YAML file that is not an eval. `graders.map.yaml` is
  the map that says where each part sits (§7.3.4).
- `plain/`: files that are DataHub eval definitions at their top level (read with no map), and one that is not.
- `datahub_evals.json`: what DataHub holds for the three files with a `datahub` block, in the shape
  `DataHub.evals()` returns. DataHub's copy of `active_users_by_country` was edited there (a different accepted
  query); the file was not. Tests of what one file becomes pass `--prefer file` so that difference does not make
  the run exit 1 (§7.3.4).
- `datahub_round_trip.json`: DataHub evals in shapes the round trip must survive (§5.7).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from conftest import git
from test_deploy_hooks import EP, _deploy, _eval_repo
from test_plugins import ACCOUNTS, EchoHarness, EchoSession

from datahub_context import deploy_evals, eval_files
from datahub_context import plugins as pl
from datahub_context.answer import runner
from datahub_context.answer.selection import Git, affected_evals, changed_evals
from datahub_context.builtin.judges import SqlMatchJudge
from datahub_context.cli import main
from datahub_context.migrate import evals_default, write_indexes
from datahub_context.pages import Repo
from datahub_context.rules import RULES
from datahub_context.ruleset import PRESETS

pytest.importorskip("sqlglot")

FIXTURES = Path(__file__).parent / "fixtures" / "graders_evals"
MAP = FIXTURES / "graders.map.yaml"
DATAHUB_EVALS: list[dict[str, Any]] = json.loads(
    (FIXTURES / "datahub_evals.json").read_text()
)
ROUND_TRIP: dict[str, dict[str, Any]] = json.loads(
    (FIXTURES / "datahub_round_trip.json").read_text()
)
BY_NAME = {e["name"]: e for e in DATAHUB_EVALS}
DAU = BY_NAME[
    "Daily active users"
]  # SQL: 2 accepted queries, 2 LLM_JUDGE, an ASSET_REFERENCE with must and must not
EDITED = BY_NAME["Active users by country"]  # its accepted query was edited in DataHub
BIGQUERY = "urn:li:dataset:(urn:li:dataPlatform:bigquery,{fqn},PROD)"
EVENTS = "table:my-project.analytics.events"
SESSIONS = "table:my-project.analytics.sessions"
EVENTS_RAW = (
    "urn:li:dataset:(urn:li:dataPlatform:bigquery,my-project.staging.events_raw,PROD)"
)
QUERY = "SELECT COUNT(DISTINCT user_id) FROM `my-project.analytics.events` WHERE event_date = '2026-06-01'"


# ---------------------------------------------------------------- helpers


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def ctx_repo(tmp_path: Path) -> Path:
    """A ctx repo on a BigQuery warehouse (so names keep their case and SQL parses as BigQuery)."""
    root = tmp_path / "ctx"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    r = CliRunner().invoke(main, ["init", str(root), "--domain", "analytics"])
    assert r.exit_code == 0, r.output
    cfg = root / "ctx.yaml"
    commented = "  # table_dataset_urn: urn:li:dataset:(urn:li:dataPlatform:<platform>,{fqn},PROD)"
    assert commented in cfg.read_text()
    cfg.write_text(
        cfg.read_text().replace(commented, f"  table_dataset_urn: {BIGQUERY}")
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def evals_checkout(tmp_path: Path) -> tuple[Path, str]:
    """The team's eval folder, as a git checkout of example-org/evals: (folder, full commit sha)."""
    root = tmp_path / "evals"
    shutil.copytree(FIXTURES / "repo", root)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "remote", "add", "origin", "https://github.com/example-org/evals.git")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "evals")
    return root, _git(root, "rev-parse", "HEAD")


class FakeDataHub:
    """`DataHub.evals()` (and a by-URN read) over the fixture records."""

    def __init__(self, evals: list[dict[str, Any]]):
        self._evals = evals

    def evals(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._evals

    def eval(self, urn: str) -> dict[str, Any] | None:
        return next((e for e in self._evals if e["urn"] == urn), None)


def _invoke(monkeypatch, repo: Path, evals: list[dict[str, Any]], *args: str):
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: FakeDataHub(evals))
    return CliRunner().invoke(main, ["import", "evals", "-C", str(repo), *args])


def _import_from(monkeypatch, repo: Path, folder: Path, *args: str):
    return _invoke(
        monkeypatch,
        repo,
        DATAHUB_EVALS,
        "--from",
        str(folder),
        "--map",
        str(MAP),
        *args,
    )


def _drop_nulls(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: _drop_nulls(v) for k, v in x.items() if v not in (None, [], {})}
    if isinstance(x, list):
        return [_drop_nulls(v) for v in x]
    return x


def _published(record_or_definition: dict[str, Any]) -> dict[str, Any]:
    """The fields `ctx deploy` compares with DataHub's (§5.6), nulls dropped."""
    keys = (
        "name",
        "description",
        "question",
        "evalType",
        "referenceOutputs",
        "conditions",
    )
    return _drop_nulls({k: record_or_definition.get(k) for k in keys})


def _canonical(d: dict[str, Any]) -> dict[str, Any]:
    """§5.7's canonical form, written out here from the spec: a null evalType read as SQL; the description
    stripped; answers without trailing whitespace; the LLM_JUDGE conditions in order (null guidelines read as ""),
    then one ASSET_REFERENCE with every condition's must and must-not references."""
    d = _published(d)
    d["evalType"] = d.get("evalType") or "SQL"
    d["description"] = str(d.get("description") or "").strip()
    judges, must, must_not = [], [], []
    for c in d.get("conditions") or []:
        if c["type"] == "LLM_JUDGE":
            guidelines = (c.get("llmJudge") or {}).get("guidelines") or ""
            judges.append({"type": "LLM_JUDGE", "llmJudge": {"guidelines": guidelines}})
        else:
            ref = c.get("assetReference") or {}
            must += [u for u in ref.get("mustReference") or [] if u not in must]
            must_not += [
                u for u in ref.get("mustNotReference") or [] if u not in must_not
            ]
    assets = _drop_nulls({"mustReference": must, "mustNotReference": must_not})
    conditions = judges + (
        [{"type": "ASSET_REFERENCE", "assetReference": assets}] if assets else []
    )
    outputs = [
        {"output": o.get("output", "").rstrip()}
        for o in d.get("referenceOutputs") or []
    ]
    return {**d, "referenceOutputs": outputs, "conditions": conditions}


def _deploy_evals(repo: Path) -> dict[str, deploy_evals.DeployEval]:
    r = Repo(repo)
    found, skipped = deploy_evals.collect(r, r.config())
    assert not skipped, skipped
    return {e.path: e for e in found}


def _definition(repo: Path, path: str) -> dict[str, Any]:
    return _deploy_evals(repo)[path].definition


def _eval(repo: Path, slug: str) -> dict[str, Any]:
    path = repo / "shared" / "evals" / f"{slug}.yaml"
    assert path.exists(), f"{path.name} was not written"
    return yaml.safe_load(path.read_text())


def _items(value: Any) -> list[Any]:
    """A field §5.1 lets be a string or a list, as a list."""
    return value if isinstance(value, list) else [value]


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _datahub_target(repo: Path) -> dict[str, Any]:
    cfg = yaml.safe_load((repo / "ctx.yaml").read_text())
    return next(t["datahub"] for t in cfg["publish"]["targets"] if "datahub" in t)


# ---------------------------------------------------------------- §5.7: the round trip


@pytest.mark.parametrize(
    "case",
    [
        "two_answers_two_judges",
        "no_judge",
        "must_not_reference",
        "asset_conditions_around_a_judge",
        "a_urn_the_template_cannot_rebuild",
        "an_empty_accepted_answer",
        "null_eval_type",
        "description_with_trailing_whitespace",
        "null_judge_guidelines",
    ],
)
def test_round_trip_from_datahub(ctx_repo: Path, monkeypatch, case: str):
    """§5.7: "for any eval DataHub holds whose conditions are `LLM_JUDGE` and `ASSET_REFERENCE`, `ctx import
    evals` then `ctx deploy --dry-run` reports it unchanged; that is, the definition ctx builds from the imported
    files has DataHub's canonical form." """
    held = DAU if case == "two_answers_two_judges" else ROUND_TRIP[case]
    r = _invoke(monkeypatch, ctx_repo, [held])
    assert r.exit_code == 0, r.output
    (published,) = _deploy_evals(ctx_repo).values()
    assert _canonical(published.definition) == _canonical(held)


def _pinned_digest(definition: dict[str, Any]) -> str:
    """§5.7: "the SHA-256, in hex, of the canonical form as JSON (`json.dumps` with `sort_keys=True`,
    `separators=(",", ":")`, `ensure_ascii=False`, encoded as UTF-8)"."""
    text = json.dumps(
        _canonical(definition),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_ctx_gives_the_canonical_form_and_its_digest(ctx_repo: Path):
    """§5.7: comparisons use "the canonical form `deploy_evals.canonical` gives"; `deploy_evals.digest` is pinned;
    §9: `datahub_context.plugins` re-exports `canonical`, `digest`, `changes` and `marker` for the Cloud hook."""
    canonical = getattr(deploy_evals, "canonical", None)
    digest = getattr(deploy_evals, "digest", None)
    assert canonical is not None and digest is not None, "deploy_evals.canonical/digest"
    for held in [DAU, *ROUND_TRIP.values()]:
        assert canonical(held) == _canonical(held)
        assert digest(held) == _pinned_digest(held)
    for name in ("canonical", "digest", "changes", "marker"):
        assert getattr(pl, name, None) is getattr(deploy_evals, name), name
    head = "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users?\nreference_query: dau.sql\n"
    _write(
        ctx_repo, {"shared/evals/dau.yaml": head, "shared/evals/dau.sql": QUERY + "\n"}
    )
    with_newline = _deploy_evals(ctx_repo)["shared/evals/dau.yaml"]
    _write(ctx_repo, {"shared/evals/dau.sql": QUERY})
    without = _deploy_evals(ctx_repo)["shared/evals/dau.yaml"]
    _write(ctx_repo, {"shared/evals/dau.sql": QUERY.replace("06-01", "06-02")})
    other = _deploy_evals(ctx_repo)["shared/evals/dau.yaml"]
    assert with_newline.digest == digest(with_newline.definition)
    assert with_newline.digest == without.digest != other.digest


def test_the_hook_and_ctx_agree_on_an_imported_eval_s_digest(
    ctx_repo: Path, monkeypatch
):
    """§5.7: "DataHub's eval and the repo's have the same digest exactly when they compare equal": the digest the
    hook takes of DataHub's eval is the one ctx gives the eval it imported."""
    r = _invoke(monkeypatch, ctx_repo, [DAU])
    assert r.exit_code == 0, r.output
    (imported,) = _deploy_evals(ctx_repo).values()
    assert getattr(imported, "digest", None) == _pinned_digest(DAU)


def test_a_deploy_writes_a_marker_only_update(ctx_repo: Path, monkeypatch):
    """§5.7: "A deploy writes an eval when its canonical form differs from DataHub's, or when the marker it would
    write ... differs ...: a marker-only update, reported as such (`marker`)"; the round trip "reports at most a
    marker-only update ... and a second deploy after that one reports nothing"."""
    changes = getattr(deploy_evals, "changes", None)
    marker = getattr(deploy_evals, "marker", None)
    assert changes is not None and marker is not None, "deploy_evals.changes/marker"
    r = _invoke(monkeypatch, ctx_repo, [DAU])
    assert r.exit_code == 0, r.output
    (e,) = _deploy_evals(ctx_repo).values()
    repo = "example-org/analytics"
    # Imported: DataHub's description has no marker yet. The first deploy adds it, and nothing else.
    assert changes(DAU, e, repo) == ["marker"]
    published = {**DAU, "description": f"{DAU['description']}\n\n{marker(e, repo)}"}
    assert changes(published, e, repo) == []
    # A tier change reaches DataHub only through the marker.
    assert changes(published, dataclasses.replace(e, tier="locked"), repo) == ["marker"]
    # An accepted answer edited in DataHub is a change to the definition.
    edited = {**published, "referenceOutputs": [{"output": "SELECT 1"}]}
    assert "referenceOutputs" in changes(edited, e, repo)


def test_a_sql_file_s_final_newline_is_kept_and_compares_equal(
    ctx_repo: Path, monkeypatch
):
    """§5.7: the canonical form compares answers "without trailing whitespace ... Files keep their text as it is.
    A deploy publishes a `.sql` file's text without its trailing newlines". A one-query eval imported today keeps
    the `.sql` file's final newline, publishes DataHub's query exactly, and compares equal."""
    one = {
        **DAU,
        "referenceOutputs": DAU["referenceOutputs"][:1],
        "conditions": DAU["conditions"][:1],
    }
    r = _invoke(monkeypatch, ctx_repo, [one])
    assert r.exit_code == 0, r.output
    held = DAU["referenceOutputs"][0]["output"]
    assert (ctx_repo / "shared/evals/daily_active_users.sql").read_text() == held + "\n"
    published = _published(
        _definition(ctx_repo, "shared/evals/daily_active_users.yaml")
    )
    assert published["referenceOutputs"] == [{"output": held}]
    assert _canonical(published) == _canonical(one)
    # Published before with the newline: it compares equal, so it is not rewritten for it.
    assert _canonical(
        {**published, "referenceOutputs": [{"output": held + "\n"}]}
    ) == _canonical(one)


# ---------------------------------------------------------------- §5.6: the format, as deploy publishes it


def test_two_single_strings_join_as_today(ctx_repo: Path):
    """§5.6: "Only an eval whose `reference_query` and `reference_answer` are both single strings joins them into
    one output, as §5.6 does today." """
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": (
                "id: eval:dau\ntier: candidate\ngrading: both\nquestion: Active users on 2026-06-01?\n"
                "reference_query: dau.sql\nreference_answer: '41230'\n"
            ),
            "shared/evals/dau.sql": QUERY + "\n",
        },
    )
    d = _definition(ctx_repo, "shared/evals/dau.yaml")
    assert d["referenceOutputs"] == [{"output": QUERY + "\n\n41230"}]


def test_a_one_item_list_is_a_list(ctx_repo: Path):
    """§5.6: "when either is a list, each item is one output" and "A list with one item is a list." """
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": (
                "id: eval:dau\ntier: candidate\ngrading: both\nquestion: Active users on 2026-06-01?\n"
                "reference_query: [dau.sql]\nreference_answer: '41230'\n"
            ),
            "shared/evals/dau.sql": QUERY + "\n",
        },
    )
    d = _definition(ctx_repo, "shared/evals/dau.yaml")
    assert d["referenceOutputs"] == [{"output": QUERY}, {"output": "41230"}]


def _answer_eval(judge: str = "") -> str:
    return (
        "id: eval:table\ntier: candidate\ngrading: answer\nquestion: Which table has daily activity?\n"
        "reference_answer: my-project.analytics.events\n" + judge
    )


def test_single_string_guidelines_is_one_judge_condition(ctx_repo: Path):
    """§5.6: "a single string stays one condition." """
    _write(
        ctx_repo,
        {
            "shared/evals/table.yaml": _answer_eval(
                "judge:\n  guidelines: Names the events table.\n"
            )
        },
    )
    d = _definition(ctx_repo, "shared/evals/table.yaml")
    assert d["conditions"] == [
        {"type": "LLM_JUDGE", "llmJudge": {"guidelines": "Names the events table."}}
    ]


def test_no_judge_key_keeps_the_standard_rubric(ctx_repo: Path):
    """§5.1: `judge` "Absent: ctx's standard rubric, as today." """
    _write(ctx_repo, {"shared/evals/table.yaml": _answer_eval()})
    (cond,) = _definition(ctx_repo, "shared/evals/table.yaml")["conditions"]
    assert (
        cond["type"] == "LLM_JUDGE"
        and "[EVAL_CRITERIA:v1]" in cond["llmJudge"]["guidelines"]
    )


def test_judge_none_publishes_no_judge_condition(ctx_repo: Path):
    """§5.1: `judge: none`: "the eval has no judge condition, and the deploy adds no standard rubric." """
    _write(ctx_repo, {"shared/evals/table.yaml": _answer_eval("judge: none\n")})
    assert _definition(ctx_repo, "shared/evals/table.yaml")["conditions"] == []


def test_a_named_guideline_publishes_its_rubric(ctx_repo: Path):
    """§5.1: "An item is a string (the rubric) or `{name, rubric}`" and each is "one `LLM_JUDGE` condition, in
    order, with the item's rubric as its guidelines (the name is not published)." """
    judge = (
        "judge:\n  guidelines:\n  - {name: names_the_table, rubric: Names the events table.}\n"
        "  - Says it has one row per event.\n"
    )
    _write(ctx_repo, {"shared/evals/table.yaml": _answer_eval(judge)})
    assert _definition(ctx_repo, "shared/evals/table.yaml")["conditions"] == [
        {"type": "LLM_JUDGE", "llmJudge": {"guidelines": "Names the events table."}},
        {
            "type": "LLM_JUDGE",
            "llmJudge": {"guidelines": "Says it has one row per event."},
        },
    ]


def test_must_not_reference_is_published(ctx_repo: Path):
    """§5.1: `criteria` "Gains `{must_not_reference: <urn>}`" and "`must_not_reference` [gives] its
    `mustNotReference`"."""
    criteria = (
        f"criteria:\n- {{uses: {EVENTS}}}\n- {{must_not_reference: '{EVENTS_RAW}'}}\n"
    )
    _write(ctx_repo, {"shared/evals/table.yaml": _answer_eval(criteria)})
    asset = _definition(ctx_repo, "shared/evals/table.yaml")["conditions"][-1]
    assert asset == {
        "type": "ASSET_REFERENCE",
        "assetReference": {
            "mustReference": [BIGQUERY.format(fqn=EVENTS[6:])],
            "mustNotReference": [EVENTS_RAW],
        },
    }


# ---------------------------------------------------------------- §5.1: grading, and what a plugin gets

TWO_QUERIES = (
    "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users on 2026-06-01?\n"
    "covers: [table:my-project.analytics.events]\nreference_query: [dau.sql, dau.2.sql]\n"
    "judge:\n  guidelines:\n  - {name: distinct_users, rubric: Counts distinct users.}\n  - Filters the day.\n"
    "extra:\n  graders:\n  - {name: no_select_star, type: regex, pattern: 'select \\*'}\n  runs: 5\n"
)


def _selected_case(make_repo) -> pl.EvalCase:
    """The eval with two accepted queries, as `ctx test --evals-from repo` selects it and hands it to plugins."""
    first, second = (o["output"] for o in DAU["referenceOutputs"])
    repo = make_repo(
        {
            "shared/evals/dau.yaml": TWO_QUERIES,
            "shared/evals/dau.sql": first + "\n",
            "shared/evals/dau.2.sql": second + "\n",
        }
    )
    head = git(repo, "rev-parse", "HEAD").strip()
    found, _ = affected_evals(
        Git(repo), head, head, set(), evals_from="repo", also={"eval:dau"}
    )
    (e,) = found
    return runner.case_of(e)


def test_sql_match_passes_on_the_second_accepted_query(make_repo):
    """§5.1: "ctx's built-in `sql-match` judge ... passes when the answer's query matches any accepted query." """
    case = _selected_case(make_repo)
    first, second = (o["output"] for o in DAU["referenceOutputs"])

    def grade(sql: str) -> str | None:
        return asyncio.run(
            SqlMatchJudge().grade(case, pl.Turn("t", sql=sql), pl.Target())
        ).result

    assert grade(second) == "PASS"
    assert grade(first) == "PASS"
    assert grade("SELECT COUNT(*) FROM `my-project.analytics.events`") == "FAIL"


def test_a_plugin_gets_every_accepted_answer_and_the_judge_items(make_repo):
    """§5.1: "A judge reads the accepted answers from `EvalCase.references` ... `EvalCase.meta["guidelines"]` stays
    a string ... `meta["judge_items"]` holds the list, as `{name, rubric}`." """
    case = _selected_case(make_repo)
    first, second = (o["output"] for o in DAU["referenceOutputs"])
    assert [r.rstrip() for r in getattr(case, "references", ())] == [first, second]
    assert case.meta["guidelines"] == "Counts distinct users.\n\nFilters the day."
    assert case.meta["judge_items"] == [
        {"name": "distinct_users", "rubric": "Counts distinct users."},
        {"name": None, "rubric": "Filters the day."},
    ]


def test_extra_never_reaches_a_plugin(make_repo):
    """§5.3: ctx "never hands it to a plugin (`EvalCase` has none of it)"."""
    case = _selected_case(make_repo)
    assert "no_select_star" not in repr(case)
    assert "extra" not in case.meta


# ---------------------------------------------------------------- §7.3.3: both imports turn evals on


def test_import_turns_evals_on_so_upgrade_leaves_the_repo_alone(
    ctx_repo: Path, monkeypatch
):
    """§7.3.3: "Both imports ... set `evals: true` on the datahub target when it does not set `evals`, so ... `ctx
    upgrade` ... leaves the repo alone." """
    assert "evals" not in _datahub_target(ctx_repo)
    r = _invoke(monkeypatch, ctx_repo, [DAU])
    assert r.exit_code == 0, r.output
    assert _datahub_target(ctx_repo).get("evals") is True
    assert (
        "evals" in r.output and "on" in r.output
    )  # the output says it turned evals on
    assert evals_default(ctx_repo, write=False) == ([], [])


def test_import_keeps_an_evals_setting(ctx_repo: Path, monkeypatch):
    """§7.3.3: "A target that sets `evals` keeps it." """
    cfg = ctx_repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text().replace("okf: true\n", "okf: true\n      evals: false\n", 1)
    )
    assert _datahub_target(ctx_repo)["evals"] is False
    r = _invoke(monkeypatch, ctx_repo, [DAU])
    assert r.exit_code == 0, r.output
    assert _datahub_target(ctx_repo)["evals"] is False


# ---------------------------------------------------------------- §7.3.4: ctx import evals --from


def test_import_from_writes_a_sql_eval_with_every_answer_and_judge(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: `prompt` → `question`; `referenceOutputs` → `reference_query` items, each a `.sql` file (`<slug>.sql`,
    `<slug>.2.sql`, §7.3.3); named `llm` graders → `{name, rubric}` items; `mustReference` → `criteria` and `covers`
    (with the tables the reference SQL reads); `mustNotReference` → `must_not_reference`; other graders, `runs`,
    `source` → `extra`, as written; `provenance.source` with the full commit."""
    folder, sha = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file")
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "daily_active_users")
    src = yaml.safe_load((folder / "daily_active_users.yaml").read_text())

    assert doc["id"] == "eval:daily_active_users"
    assert doc["tier"] == "candidate"
    assert doc["question"] == src["prompt"]
    assert doc["eval_type"] == "SQL"
    assert doc["grading"] == "query"
    assert doc["reference_query"] == [
        "daily_active_users.sql",
        "daily_active_users.2.sql",
    ]
    for name, query in zip(
        doc["reference_query"], src["datahub"]["referenceOutputs"], strict=True
    ):
        assert (ctx_repo / "shared/evals" / name).read_text().strip() == query
    assert doc["judge"]["guidelines"] == [
        {"name": g["name"], "rubric": g["rubric"]}
        for g in src["graders"]
        if g["type"] == "llm"
    ]
    assert doc["criteria"] == [{"uses": EVENTS}, {"must_not_reference": EVENTS_RAW}]
    # The mustReference dataset, and the backticked BigQuery tables both accepted queries read.
    assert sorted(doc["covers"]) == [EVENTS, SESSIONS]
    assert doc["provenance"]["datahub"] == src["datahub"]["urn"]
    assert doc["provenance"]["description"] == src["datahub"]["description"]
    assert (
        doc["provenance"]["name"] == DAU["name"]
    )  # DataHub's name, so the deploy does not rename it
    assert len(sha) == 40
    assert (
        doc["provenance"]["source"]
        == f"example-org/evals/daily_active_users.yaml@{sha}"
    )
    assert doc["extra"] == {
        "graders": [g for g in src["graders"] if g["type"] != "llm"],
        "runs": 5,
        "source": src["source"],
    }
    assert "extra" in r.output  # the output names what went to extra


def test_import_from_writes_a_metadata_eval_with_three_accepted_answers(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: METADATA with references → `grading: answer`, each accepted answer a `reference_answer` item; a
    `tool_used` grader goes to `extra`."""
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file")
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "daily_activity_table")
    src = yaml.safe_load((folder / "daily_activity_table.yaml").read_text())
    assert doc["eval_type"] == "METADATA"
    assert doc["grading"] == "answer"
    assert doc["reference_answer"] == src["datahub"]["referenceOutputs"]
    assert "reference_query" not in doc
    named = src["graders"][0]
    assert _items(doc["judge"]["guidelines"]) == [
        {"name": named["name"], "rubric": named["rubric"]}
    ]
    assert doc["extra"] == {"graders": [src["graders"][1]], "source": src["source"]}
    assert (
        "runs" not in doc["extra"]
    )  # not in the file: ctx does not write the format's default


def test_a_file_without_a_datahub_block_lives_only_in_the_repo(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: "A file without a `datahub` block becomes an eval that lives only in the repo (no
    `provenance.datahub`)." """
    folder, sha = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file")
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "signups_by_channel")
    src = yaml.safe_load((folder / "signups_by_channel.yaml").read_text())
    assert "datahub" not in doc["provenance"]
    # No name of its own: the deploy names it as any eval without one, by its id as words (§5.6).
    assert "name" not in doc["provenance"]
    built = deploy_evals.build(doc, "shared/evals/x.yaml", "", None)
    assert built.definition["name"] == "Signups by channel"
    assert (
        doc["provenance"]["source"]
        == f"example-org/evals/signups_by_channel.yaml@{sha}"
    )
    assert doc["grading"] == "judge_only"
    # A single llm grader without a name stays a plain string, as today.
    assert doc["judge"]["guidelines"] == src["graders"][0]["rubric"]
    assert doc["extra"]["runs"] == 2
    assert [g["type"] for g in doc["extra"]["graders"]] == ["skill_used"]


def test_only_datahub_skips_a_file_without_a_datahub_block(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: "`--only-datahub` skips such files." """
    folder, _ = evals_checkout
    r = _import_from(
        monkeypatch, ctx_repo, folder, "--prefer", "file", "--only-datahub"
    )
    assert r.exit_code == 0, r.output
    assert (ctx_repo / "shared/evals/daily_active_users.yaml").exists()
    assert not (ctx_repo / "shared/evals/signups_by_channel.yaml").exists()
    assert not (ctx_repo / "shared/evals/weekly_retention.yaml").exists()
    assert "signups_by_channel" in r.output  # listed as skipped, with why


def test_without_a_map_each_file_is_a_datahub_definition(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    """§7.3.4: "With no `--map`, the file's top level is read as a DataHub eval definition; a file that is not one is
    skipped and listed." JSON files are read too, and the definition's own name names the eval."""
    folder = tmp_path / "plain"
    shutil.copytree(FIXTURES / "plain", folder)
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder))
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "weekly_signups")
    assert doc["question"] == "How many users signed up in the week of 2026-06-01?"
    assert doc["provenance"]["name"] == "Weekly signups"
    assert doc["provenance"]["source"] == "sub/weekly_signups.yaml"
    assert doc["judge"]["guidelines"] == "The answer counts signups in that one week."
    assert doc["criteria"] == [{"uses": "table:my-project.analytics.signups"}]
    assert doc["extra"] == {"owner_team": "growth"}
    # DataHub does not hold its URN: imported to live only in the repo, with a warning.
    assert "datahub" not in doc["provenance"]
    assert "urn:li:eval:weekly-signups" in r.output
    channels = _eval(ctx_repo, "signup_channels")
    assert channels["reference_answer"] == "my-project.analytics.signups.channel"
    assert channels["judge"] == "none"
    assert "extra" not in channels
    assert not (ctx_repo / "shared/evals/notes.yaml").exists()
    assert "notes.yaml" in r.output


def test_a_map_with_an_unknown_key_is_a_usage_error(
    ctx_repo: Path, evals_checkout, tmp_path: Path, monkeypatch
):
    """§7.3.4: the map's keys are `question`, `definition`, `judges`, `judge_names` and `name`."""
    folder, _ = evals_checkout
    bad = tmp_path / "bad.map.yaml"
    bad.write_text("prompt: question\n")
    r = _invoke(
        monkeypatch, ctx_repo, DATAHUB_EVALS, "--from", str(folder), "--map", str(bad)
    )
    assert r.exit_code == 2, r.output
    assert "prompt" in r.output


def test_a_yaml_file_not_in_the_format_is_listed_as_skipped(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: "A YAML file in the folder that is not in the format is listed as skipped, with why." """
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file")
    assert r.exit_code == 0, r.output
    assert not (ctx_repo / "shared/evals/settings.yaml").exists()
    assert "settings.yaml" in r.output


def test_import_json_lists_imported_skipped_differences_and_evals_turned_on(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: "With `--json` (`ctx/v1`), both imports give `imported` ..., `skipped` (each with `name`, `path` and
    `why`), `differences` ... and `evals_turned_on`"."""
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--json")
    assert r.exit_code == 1, r.output
    doc = json.loads(r.stdout)
    assert doc["schema"] == "ctx/v1"
    assert {i["path"] for i in doc["imported"]} >= {
        "shared/evals/daily_active_users.yaml"
    }
    assert any(s["path"].endswith("settings.yaml") and s["why"] for s in doc["skipped"])
    (diff,) = doc["differences"]
    assert diff["urn"] == EDITED["urn"] and "referenceOutputs" in diff["fields"]
    assert doc["evals_turned_on"] is True


def test_import_from_datahub_json_has_the_same_keys(ctx_repo: Path, monkeypatch):
    """§7.3.4: "With `--json` (`ctx/v1`), both imports give `imported` ..., `skipped` ..., `differences` ... and
    `evals_turned_on`"."""
    r = _invoke(monkeypatch, ctx_repo, [DAU], "--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    assert [i["urn"] for i in doc["imported"]] == [DAU["urn"]]
    assert doc["skipped"] == [] and doc["differences"] == []
    assert doc["evals_turned_on"] is True
    again = json.loads(_invoke(monkeypatch, ctx_repo, [DAU], "--json").stdout)
    assert again["imported"] == [] and again["skipped"][0]["why"]


def test_import_from_reads_subfolders(ctx_repo: Path, evals_checkout, monkeypatch):
    """§7.3.4: "Reads eval files from a folder and its subfolders"."""
    folder, sha = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file")
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "weekly_retention")
    assert (
        doc["provenance"]["source"]
        == f"example-org/evals/retention/weekly_retention.yaml@{sha}"
    )
    assert doc["judge"]["guidelines"] == [
        {
            "name": "week_over_week",
            "rubric": "The answer compares the same users across two consecutive weeks.",
        }
    ]
    assert [g["type"] for g in doc["extra"]["graders"]] == ["regex"]


def test_a_folder_that_is_not_a_git_checkout_gives_the_path_alone(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    """§7.3.4: `provenance.source` is, "when the folder is not a git checkout or has no remote, the path relative to
    the folder, with no commit"."""
    folder = tmp_path / "plain"
    shutil.copytree(FIXTURES / "repo", folder)
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file")
    assert r.exit_code == 0, r.output
    assert (
        _eval(ctx_repo, "daily_active_users")["provenance"]["source"]
        == "daily_active_users.yaml"
    )
    assert (
        _eval(ctx_repo, "weekly_retention")["provenance"]["source"]
        == "retention/weekly_retention.yaml"
    )


def test_a_urn_datahub_does_not_hold_imports_as_repo_only_with_a_warning(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: "A file whose `datahub.urn` DataHub does not hold is imported the same way [no `provenance.datahub`],
    with a warning that names the URN." """
    folder, _ = evals_checkout
    gone = BY_NAME["Daily activity table"]
    held = [e for e in DATAHUB_EVALS if e is not gone]
    r = _invoke(
        monkeypatch,
        ctx_repo,
        held,
        "--from",
        str(folder),
        "--map",
        str(MAP),
        "--prefer",
        "file",
    )
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "daily_activity_table")
    assert "datahub" not in doc["provenance"]
    assert gone["urn"] in r.output
    assert "warning" in r.output.lower()


class LaggingDataHub(FakeDataHub):
    """listEvals is search-backed: right after an eval is created it can be readable by URN but not yet listed."""

    def __init__(self, evals: list[dict[str, Any]], listed: list[dict[str, Any]]):
        super().__init__(evals)
        self._listed = listed

    def evals(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._listed


def test_an_eval_listevals_has_not_caught_up_with_keeps_its_urn(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """An eval DataHub holds but hasn't listed yet is read by URN, so the import keeps its URN and the next deploy
    updates it instead of creating a duplicate."""
    folder, _ = evals_checkout
    late = BY_NAME["Daily activity table"]
    fake = LaggingDataHub(DATAHUB_EVALS, [e for e in DATAHUB_EVALS if e is not late])
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: fake)
    r = CliRunner().invoke(
        main,
        [
            "import",
            "evals",
            "-C",
            str(ctx_repo),
            "--from",
            str(folder),
            "--map",
            str(MAP),
            "--prefer",
            "file",
        ],
    )
    assert r.exit_code == 0, r.output
    assert (
        _eval(ctx_repo, "daily_activity_table")["provenance"]["datahub"] == late["urn"]
    )
    assert "does not hold" not in r.output


def test_an_eval_that_cannot_be_read_by_urn_is_never_made_repo_only(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """A failed read by URN can't tell a lagging list from a deleted eval, so the URN is never dropped: the file is
    handled as when DataHub is unreachable (this one leaves out its name, so it is skipped)."""
    folder, _ = evals_checkout
    late = BY_NAME["Daily activity table"]

    class Unreadable(LaggingDataHub):
        def eval(self, urn: str) -> dict[str, Any] | None:
            raise RuntimeError("Unauthorized to perform this action")

    fake = Unreadable(DATAHUB_EVALS, [e for e in DATAHUB_EVALS if e is not late])
    monkeypatch.setattr("datahub_context.cli._datahub", lambda env: fake)
    r = CliRunner().invoke(
        main,
        [
            "import",
            "evals",
            "-C",
            str(ctx_repo),
            "--from",
            str(folder),
            "--map",
            str(MAP),
            "--prefer",
            "file",
        ],
    )
    assert r.exit_code == 0, r.output
    assert "could not read" in r.output and late["urn"] in r.output
    assert "daily_activity_table.yaml: needs DataHub to read its name" in r.output
    assert not (ctx_repo / "shared/evals/daily_activity_table.yaml").exists()
    assert "does not hold" not in r.output


def test_a_refused_read_by_urn_raises_rather_than_reading_as_no_such_eval(monkeypatch):
    """Without the permission to manage evals, DataHub answers `eval(urn:)` with a null eval and an error. That must
    raise, or the import would read it as "DataHub does not hold it" and drop the URN."""
    from datahub_context.datahub import DataHub

    body = {
        "data": {"eval": None},
        "errors": [{"message": "Unauthorized to perform this action."}],
    }
    monkeypatch.setattr(
        "datahub_context.datahub.requests.post",
        lambda *a, **k: SimpleNamespace(
            status_code=200, raise_for_status=lambda: None, json=lambda: body
        ),
    )
    with pytest.raises(RuntimeError, match="Unauthorized"):
        DataHub("http://gms.example.com", "t").eval("urn:li:eval:a")
    body = {"data": {"eval": None}}
    assert DataHub("http://gms.example.com", "t").eval("urn:li:eval:gone") is None


def test_after_one_refused_read_the_rest_are_not_tried(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """A token that can't read evals by URN fails every read alike, so one failure stops the reads."""
    folder, _ = evals_checkout
    tried = []

    class Refusing(LaggingDataHub):
        def eval(self, urn: str) -> dict[str, Any] | None:
            tried.append(urn)
            raise RuntimeError("Unauthorized to perform this action")

    monkeypatch.setattr(
        "datahub_context.cli._datahub", lambda env: Refusing(DATAHUB_EVALS, [])
    )
    r = CliRunner().invoke(
        main,
        [
            "import",
            "evals",
            "-C",
            str(ctx_repo),
            "--from",
            str(folder),
            "--map",
            str(MAP),
            "--prefer",
            "file",
        ],
    )
    assert r.exit_code == 0, r.output
    assert len(tried) == 1
    assert "does not hold" not in r.output
    assert "needs the Manage Evals privilege" in r.output


def test_datahub_reads_one_eval_by_urn():
    from datahub_context.datahub import DataHub

    dh = DataHub("http://gms.example.com", "t")
    sent = []

    def graphql(query, variables=None, strict=False):
        assert strict  # a refused read must raise, not read as "no such eval"
        sent.append((query, variables))
        return {
            "eval": {"urn": variables["u"], "name": "n"}
            if variables["u"] == "urn:li:eval:a"
            else None
        }

    dh.graphql = graphql  # type: ignore[method-assign]
    assert dh.eval("urn:li:eval:a") == {"urn": "urn:li:eval:a", "name": "n"}
    assert dh.eval("urn:li:eval:gone") is None
    assert all(
        "eval(urn:$u)" in q and "question" in q and "conditions" in q for q, _ in sent
    )


# ---------------------------------------------------------------- §7.3.4: when DataHub and the file disagree


def test_a_difference_with_datahub_is_listed_and_not_imported(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: "A difference is listed per field and the eval is not imported unless `--prefer datahub` or `--prefer
    file` says which wins. Nothing is written for an eval with an unsettled difference; the rest import, and the run
    then exits 1." """
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder)
    evals = ctx_repo / "shared/evals"
    assert (evals / "daily_active_users.yaml").exists(), r.output
    assert (evals / "daily_activity_table.yaml").exists()
    assert (evals / "signups_by_channel.yaml").exists()
    assert not list(evals.glob("active_users_by_country*"))
    assert "active_users_by_country" in r.output
    assert "--prefer" in r.output
    assert r.exit_code == 1


@pytest.mark.parametrize("prefer", ["datahub", "file"])
def test_prefer_settles_a_difference(
    ctx_repo: Path, evals_checkout, monkeypatch, prefer: str
):
    """§7.3.4: "`--prefer datahub` takes DataHub's values and keeps the file's `extra`, and the file's judge item
    names by position"; `--prefer file` takes the file's."""
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", prefer)
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "active_users_by_country")
    query = (
        (ctx_repo / "shared/evals" / _items(doc["reference_query"])[0])
        .read_text()
        .strip()
    )
    src = yaml.safe_load((folder / "active_users_by_country.yaml").read_text())
    wanted = (
        EDITED["referenceOutputs"][0]["output"]
        if prefer == "datahub"
        else src["datahub"]["referenceOutputs"][0]
    )
    assert query == wanted
    assert doc["provenance"]["datahub"] == EDITED["urn"]
    assert _items(doc["judge"]["guidelines"]) == [
        {"name": "groups_by_country", "rubric": src["graders"][0]["rubric"]}
    ]


def test_running_again_after_a_difference_writes_only_what_is_missing(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: an eval already in the repo is skipped "by `provenance.datahub` ... or by `provenance.source` ... So
    running the import again, as after an unsettled difference, writes only what is not there yet." """
    folder, _ = evals_checkout
    first = _import_from(monkeypatch, ctx_repo, folder)
    assert first.exit_code == 1, first.output
    before = {p.name for p in (ctx_repo / "shared/evals").iterdir()}
    again = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "datahub")
    assert again.exit_code == 0, again.output
    after = {p.name for p in (ctx_repo / "shared/evals").iterdir()}
    assert after - before == {
        "active_users_by_country.yaml",
        "active_users_by_country.sql",
    }


# ---------------------------------------------------------------- §7.3.4: the map, and what it leaves alone


def _plain(tmp_path: Path, files: dict[str, str]) -> Path:
    folder = tmp_path / "files"
    _write(folder, files)
    return folder


def _map(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "evals.map.yaml"
    path.write_text(text)
    return path


def test_two_files_with_one_urn_import_the_first(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: two files naming one DataHub eval: the first, in path order, is imported; the others are skipped."""
    folder, _ = evals_checkout
    _write(
        folder,
        {"zz/copy.yaml": (folder / "daily_active_users.yaml").read_text()},
    )
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "file", "--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)
    (copy,) = [s for s in doc["skipped"] if s["path"] == "zz/copy.yaml"]
    assert copy["why"] == "same DataHub eval as daily_active_users.yaml"
    assert not (ctx_repo / "shared/evals/copy.yaml").exists()


def test_prefer_datahub_lists_what_it_replaced(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: `--prefer datahub` lists, per eval, each file value DataHub's replaced (`differences[].replaced`)."""
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "datahub", "--json")
    assert r.exit_code == 0, r.output
    (diff,) = json.loads(r.stdout)["differences"]
    assert diff["settled"] == "datahub"
    (replaced,) = diff["replaced"]  # DataHub's judge item is the file's: not listed
    assert replaced["field"] == "referenceOutputs"
    assert "GROUP BY country" in replaced["file"][0]["output"]
    assert replaced["datahub"] and replaced["datahub"] != replaced["file"]
    text = _import_from(
        monkeypatch, ctx_repo, folder, "--prefer", "datahub", "--dry-run"
    )
    assert "already in the repo" in text.output


def test_prefer_datahub_names_which_value_is_which(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """A rehearsal read "DataHub's referenceOutputs replaced the file's: [<the file's old SQL>]" as DataHub's
    value. Both are printed, each named."""
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "datahub")
    assert r.exit_code == 0, r.output
    lines = r.output.splitlines()
    file_line = next(
        x for x in lines if "referenceOutputs, the file's, replaced: " in x
    )
    kept_line = next(x for x in lines if "referenceOutputs, DataHub's, kept: " in x)
    assert lines.index(kept_line) == lines.index(file_line) + 1
    assert "GROUP BY country" in file_line
    assert "replaced the file's" not in r.output


def test_prefer_datahub_keeps_the_file_s_judges_when_datahub_has_none(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: the file's judge items are replaced only when DataHub has LLM_JUDGE conditions of its own; a field
    DataHub leaves empty keeps the file's value."""
    folder, _ = evals_checkout
    bare = {**EDITED, "conditions": [], "description": None}
    held = [e for e in DATAHUB_EVALS if e is not EDITED] + [bare]
    r = _invoke(
        monkeypatch,
        ctx_repo,
        held,
        "--from",
        str(folder),
        "--map",
        str(MAP),
        "--prefer",
        "datahub",
        "--urn",
        EDITED["urn"],
    )
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "active_users_by_country")
    src = yaml.safe_load((folder / "active_users_by_country.yaml").read_text())
    assert _items(doc["judge"]["guidelines"]) == [
        {"name": "groups_by_country", "rubric": src["graders"][0]["rubric"]}
    ]
    assert doc["provenance"]["description"] == src["datahub"]["description"]


def test_prefer_datahub_drops_judge_names_when_the_counts_differ(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: judge names apply by position only when the counts match."""
    folder, _ = evals_checkout
    two = {**EDITED, "conditions": EDITED["conditions"] * 2}
    held = [e for e in DATAHUB_EVALS if e is not EDITED] + [two]
    r = _invoke(
        monkeypatch,
        ctx_repo,
        held,
        "--from",
        str(folder),
        "--map",
        str(MAP),
        "--prefer",
        "datahub",
        "--urn",
        EDITED["urn"],
    )
    assert r.exit_code == 0, r.output
    guidelines = _eval(ctx_repo, "active_users_by_country")["judge"]["guidelines"]
    assert all(isinstance(g, str) for g in guidelines) and len(guidelines) == 2


def test_replaced_lists_judges_and_assets_apart(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: `replaced` lists `conditions (LLM_JUDGE)` and `conditions (ASSET_REFERENCE)` apart, each only when
    DataHub's replaced the file's; the text output lists it under its own header."""
    folder, _ = evals_checkout
    judged = {
        **EDITED,
        "conditions": [{"type": "LLM_JUDGE", "llmJudge": {"guidelines": "Other."}}],
    }
    held = [e for e in DATAHUB_EVALS if e is not EDITED] + [judged]
    args = ("--from", str(folder), "--map", str(MAP), "--prefer", "datahub")
    r = _invoke(
        monkeypatch,
        ctx_repo,
        held,
        *args,
        "--urn",
        EDITED["urn"],
        "--dry-run",
        "--json",
    )
    assert r.exit_code == 0, r.output
    (diff,) = json.loads(r.stdout)["differences"]
    assert [x["field"] for x in diff["replaced"]] == [
        "referenceOutputs",
        "conditions (LLM_JUDGE)",
    ]
    text = _invoke(
        monkeypatch, ctx_repo, held, *args, "--urn", EDITED["urn"], "--dry-run"
    )
    assert "Settled with --prefer datahub (1):" in text.output


def test_without_credentials_a_file_with_a_urn_must_give_what_datahub_holds(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: without DataHub credentials, a file with a `urn` is skipped unless it gives its name, description and
    evalType (a deploy would overwrite them); one that gives all three, or has no `urn`, imports as written."""
    folder, _ = evals_checkout
    whole = (
        (folder / "daily_active_users.yaml")
        .read_text()
        .replace(
            'urn: "urn:li:eval:daily-active-users"',
            'urn: "urn:li:eval:whole"\n  name: Whole',
        )
    )
    _write(folder, {"whole.yaml": whole})
    _write(
        folder,
        {
            "no_type.yaml": whole.replace("urn:li:eval:whole", "urn:li:eval:no-type")
            .replace("  evalType: SQL\n", "")
            .replace("  description: |-\n    Daily active users for one day.\n", "")
        },
    )

    def no_credentials(env):
        raise RuntimeError("No DataHub credentials.")

    monkeypatch.setattr("datahub_context.cli._datahub", no_credentials)
    r = CliRunner().invoke(
        main,
        [
            "import",
            "evals",
            "-C",
            str(ctx_repo),
            "--from",
            str(folder),
            "--map",
            str(MAP),
        ],
    )
    assert r.exit_code == 0, r.output
    assert (
        "daily_active_users.yaml: needs DataHub to read its name (a deploy would overwrite them)"
        in r.output
    )
    assert (
        "no_type.yaml: needs DataHub to read its description, evalType (a deploy would overwrite them)"
        in r.output
    )
    assert _eval(ctx_repo, "whole")["provenance"]["datahub"] == "urn:li:eval:whole"
    assert "warning" in r.output.lower()
    assert not (ctx_repo / "shared/evals/daily_active_users.yaml").exists()
    assert (ctx_repo / "shared/evals/signups_by_channel.yaml").exists()


def test_a_consumed_item_keeps_its_other_keys_in_extra(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    """§7.3.4: consuming a matched item removes only the keys the map's paths used; the item stays in `extra`, in
    place, unless only the filter's keys are left."""
    folder = _plain(
        tmp_path,
        {
            "q.yaml": (
                "prompt: Which table has daily activity?\n"
                "graders:\n"
                "- {type: regex, pattern: events}\n"
                "- {type: llm, name: a, rubric: Names the table., weight: 2}\n"
                "- {type: llm, rubric: Says why.}\n"
            )
        },
    )
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--map", str(MAP))
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "q")
    assert doc["extra"] == {
        "graders": [
            {"type": "regex", "pattern": "events"},
            {"type": "llm", "weight": 2},
        ]
    }
    assert doc["judge"]["guidelines"] == [
        {"name": "a", "rubric": "Names the table."},
        "Says why.",
    ]


@pytest.mark.parametrize(
    "names, wanted",
    [
        ("[A, B]", [{"name": "A", "rubric": "a"}, {"name": "B", "rubric": "b"}]),
        ("A", [{"name": "A", "rubric": "a"}, "b"]),
    ],
    ids=["a_list_of_names", "one_name"],
)
def test_judges_and_names_stay_aligned_when_a_path_gives_a_list(
    ctx_repo: Path, tmp_path: Path, monkeypatch, names: str, wanted: list
):
    """§7.3.4: `judges` and `judge_names` pair before either expands: a list of rubrics is named item by item by a
    list of names, or by a single name on its first item only; later pairs keep their names."""
    folder = _plain(
        tmp_path,
        {
            "q.yaml": (
                "prompt: Which table?\n"
                f"graders:\n- {{type: llm, rubric: [a, b], name: {names}}}\n"
                "- {type: llm, rubric: c, name: C}\n"
            )
        },
    )
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--map", str(MAP))
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "q")
    assert doc["judge"]["guidelines"] == [*wanted, {"name": "C", "rubric": "c"}]


def test_an_llm_grader_without_a_rubric_is_no_judge(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    """§7.3.4: a match with no rubric is no judge item; it stays in `extra`, its name included."""
    folder = _plain(
        tmp_path,
        {
            "q.yaml": (
                "prompt: Which table?\ngraders:\n- {type: llm, name: empty}\n"
                "- {type: llm, rubric: Names it., name: named}\n"
            )
        },
    )
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--map", str(MAP))
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "q")
    assert doc["judge"]["guidelines"] == [{"name": "named", "rubric": "Names it."}]
    assert doc["extra"] == {"graders": [{"type": "llm", "name": "empty"}]}


def test_judge_names_without_judges_is_a_usage_error(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    folder = _plain(tmp_path, {"q.yaml": "question: Which table?\n"})
    m = _map(tmp_path, "judge_names: graders[type=llm].name\n")
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--map", str(m))
    assert r.exit_code == 2, r.output
    assert "judge_names" in r.output


def test_filters_compare_scalars_as_yaml_prints_them():
    """§7.3.4: `[match=false]` and `[w=1]` match YAML's false and 1."""
    doc = yaml.safe_load(
        "graders:\n- {match: false, w: 1, p: a}\n- {match: true, w: 1.5, p: b}\n"
    )
    hits = eval_files.resolve(doc, eval_files.parse_path("graders[match=false].p"))
    assert [v for v, _ in hits] == ["a"]
    hits = eval_files.resolve(doc, eval_files.parse_path("graders[w=1].p"))
    assert [v for v, _ in hits] == ["a"]


def test_a_judges_path_to_a_list_gives_one_item_per_rubric(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    folder = _plain(
        tmp_path,
        {"q.yaml": "question: Which table?\nrubrics: [Names the table., Says why.]\n"},
    )
    m = _map(tmp_path, "judges: rubrics\n")
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--map", str(m))
    assert r.exit_code == 0, r.output
    doc = _eval(ctx_repo, "q")
    assert doc["judge"]["guidelines"] == ["Names the table.", "Says why."]
    assert "extra" not in doc


def test_a_different_description_is_a_difference(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.4: the import compares name, description and evalType too."""
    folder, _ = evals_checkout
    path = folder / "daily_activity_table.yaml"
    path.write_text(path.read_text().replace("Where daily user", "Where all user"))
    r = _import_from(monkeypatch, ctx_repo, folder, "--json")
    assert r.exit_code == 1
    fields = {d["path"]: d["fields"] for d in json.loads(r.stdout)["differences"]}
    assert fields["daily_activity_table.yaml"] == ["description"]


def test_a_clash_under_json_is_an_error_envelope(
    ctx_repo: Path, tmp_path: Path, monkeypatch
):
    """Under `--json`, a run that stops on files already there is a ctx/v1 error envelope."""
    folder = _plain(
        tmp_path,
        {
            "q.yaml": (
                "question: Active users?\nevalType: SQL\n"
                "referenceOutputs: [SELECT 1, SELECT 2]\n"
            )
        },
    )
    _write(ctx_repo, {"shared/evals/q.2.sql": "SELECT 3\n"})
    r = _invoke(monkeypatch, ctx_repo, [], "--from", str(folder), "--json")
    doc = json.loads(r.stdout)
    assert doc["ok"] is False and "q.2.sql" in doc["error"]
    assert r.exit_code == 1


# ---------------------------------------------------------------- §5.1: every file a reference_query item names belongs to its eval


def _second_query_edited(ctx_repo: Path) -> tuple[str, str]:
    """An eval with two accepted queries on main; the PR edits only `dau.2.sql`. (base, head)"""
    first, second = (o["output"] for o in DAU["referenceOutputs"])
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": TWO_QUERIES,
            "shared/evals/dau.sql": first + "\n",
            "shared/evals/dau.2.sql": second + "\n",
        },
    )
    _git(ctx_repo, "add", "-A")
    _git(ctx_repo, "commit", "-qm", "eval")
    base = _git(ctx_repo, "rev-parse", "HEAD")
    _write(
        ctx_repo, {"shared/evals/dau.2.sql": second.replace("06-01", "06-02") + "\n"}
    )
    _git(ctx_repo, "commit", "-qam", "edit the second accepted query")
    return base, _git(ctx_repo, "rev-parse", "HEAD")


def test_a_second_sql_file_counts_as_its_eval_for_chg001(ctx_repo: Path):
    """§5.1: "Every file a `reference_query` item names belongs to its eval ... for CHG001"."""
    base, _ = _second_query_edited(ctx_repo)
    repo = Repo(ctx_repo)
    assert repo.change_kind(base)("shared/evals/dau.2.sql") == "eval"
    scope = repo.change_scope(base)
    assert scope("shared/evals/dau.2.sql") == scope("shared/evals/dau.yaml")


def test_a_pr_that_edits_only_a_second_sql_file_is_an_eval_change(ctx_repo: Path):
    """§5.1: a change to any `reference_query` file is a change to the eval "for a change that touches only evals
    (the §8.2 baseline: the eval runs once on main)"."""
    base, head = _second_query_edited(ctx_repo)
    found = changed_evals(Git(ctx_repo), base, head)
    assert [e["id"] for e in found] == ["eval:dau"]


def test_a_selected_eval_whose_second_sql_file_changed_is_changed_in_pr(ctx_repo: Path):
    """§5.1: a change to any `reference_query` file is a change to the eval "for selecting evals and
    `changed_in_pr` (§8.1)"."""
    base, head = _second_query_edited(ctx_repo)
    found, _ = affected_evals(Git(ctx_repo), base, head, {EVENTS})
    (e,) = [x for x in found if x["id"] == "eval:dau"]
    assert e["changed_in_pr"] is True


# ---------------------------------------------------------------- §5.3: extra

EXTRA_EVAL = """\
id: eval:dau
tier: candidate
grading: query
question: Active users on 2026-06-01?
reference_query: dau.sql
owners: [jane@example.com]
extra:
  # the team's own harness reads these
  graders:
  - {name: no_select_star, type: regex, pattern: '(?i)select\\s+\\*', match: false}
  - name: looked_it_up
    type: tool_used
    tool:   search
  runs: 5
  source: "analytics help channel"
  unknown_to_ctx: [1, 'two', {three: 3}]
"""


def _extra_repo(ctx_repo: Path, with_extra: bool) -> str:
    text = EXTRA_EVAL if with_extra else EXTRA_EVAL.split("extra:")[0]
    _write(
        ctx_repo, {"shared/evals/dau.yaml": text, "shared/evals/dau.sql": QUERY + "\n"}
    )
    return text


def _findings(root: Path, *args: str) -> list[dict]:
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json", *args])
    assert r.exception is None or isinstance(r.exception, SystemExit), r.output
    return [
        f
        for f in json.loads(r.stdout)["findings"]
        if f["path"].startswith("shared/evals/dau")
    ]


def test_extra_survives_check_fix_byte_for_byte(ctx_repo: Path):
    """§5.3: ctx "keeps it byte for byte through `ctx check --fix`"."""
    text = _extra_repo(ctx_repo, with_extra=True)
    _findings(ctx_repo, "--fix")
    assert (ctx_repo / "shared/evals/dau.yaml").read_text() == text


def test_extra_survives_upgrade_byte_for_byte(ctx_repo: Path):
    """§5.3: ctx keeps it byte for byte through "`ctx upgrade`", which adds only the header at the top (§5.2)."""
    text = _extra_repo(ctx_repo, with_extra=True)
    r = CliRunner().invoke(main, ["upgrade", "-C", str(ctx_repo)])
    assert r.exit_code == 0, r.output
    assert (
        ctx_repo / "shared/evals/dau.yaml"
    ).read_text() == 'apiVersion: "1.0"\nkind: Eval\n' + text


def test_extra_is_not_published(ctx_repo: Path):
    """§5.3: ctx "never publishes it to DataHub"."""
    _extra_repo(ctx_repo, with_extra=True)
    with_it = _definition(ctx_repo, "shared/evals/dau.yaml")
    _extra_repo(ctx_repo, with_extra=False)
    assert with_it == _definition(ctx_repo, "shared/evals/dau.yaml")
    assert "select_star" not in json.dumps(with_it)


def test_extra_produces_no_finding(ctx_repo: Path):
    """§5.3: ctx "never reports a finding about its content"."""
    _extra_repo(ctx_repo, with_extra=False)
    without = _findings(ctx_repo)
    _extra_repo(ctx_repo, with_extra=True)
    assert _findings(ctx_repo) == without


# ---------------------------------------------------------------- §5.8: edits made in DataHub


@pytest.fixture
def eval_hooks(monkeypatch):
    """Deploy hooks to install, as test_deploy_hooks' `hooks`."""
    extra: list = []
    real = pl._entry_points
    monkeypatch.setattr(
        pl,
        "_entry_points",
        lambda group: extra if group == "ctx.deploy_hooks" else real(group),
    )
    return extra


class EvalsHook(pl.DeployHook):
    """Handles evals. On a dry run it reports what the test sets: `edited` (path to fields), `not_deployed`, or
    `fails`."""

    name = "evals-check"
    needs_token = True
    handles = frozenset({"evals"})
    edited: dict = {}
    not_deployed: list = []
    fails = False

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        res = pl.DeployHookResult()
        if ctx.dry_run:
            if EvalsHook.fails:
                raise pl.DeployHookError("listEvals failed")
            # Set as attributes so this hook loads on today's DeployHookResult too.
            res.edited_in_datahub = dict(EvalsHook.edited)  # type: ignore[attr-defined]
            res.not_deployed = list(EvalsHook.not_deployed)  # type: ignore[attr-defined]
        return res


@pytest.fixture(autouse=True)
def _reset_hook():
    EvalsHook.edited, EvalsHook.not_deployed, EvalsHook.fails = {}, [], False


class _KeepActions:
    """monkeypatch, except that `_deploy` cannot unset GITHUB_ACTIONS: the drift issue is written in Actions."""

    def __init__(self, mp):
        self._mp = mp

    def delenv(self, name, raising=True):
        if name != "GITHUB_ACTIONS":
            self._mp.delenv(name, raising=raising)

    def __getattr__(self, name):
        return getattr(self._mp, name)


def test_deploy_check_reports_an_eval_edited_in_datahub(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: "`--check` runs each deploy hook that handles `evals` as a dry run ... puts them in the JSON as
    `edited_in_datahub.evals` (eval path to fields) ... counts the edited ones toward exit 1"."""
    EvalsHook.edited = {"shared/evals/active.yaml": ["referenceOutputs"]}
    eval_hooks.append(EP("evals-check", EvalsHook))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--json")
    doc = json.loads(r.stdout)
    assert doc["edited_in_datahub"].get("evals") == {
        "shared/evals/active.yaml": ["referenceOutputs"]
    }
    assert r.exit_code == 1


@pytest.mark.parametrize(
    "target", ["{okf: true, evals: false}", "{okf: true, deploy: dry_run}"]
)
def test_deploy_check_compares_no_evals_when_the_target_publishes_none(
    monkeypatch, tmp_path, eval_hooks, target: str
):
    """§5.8: "`--check` compares the evals only when the target publishes them: with `evals: false`, or under
    `deploy: dry_run` ..., it compares none"."""
    EvalsHook.edited = {"shared/evals/active.yaml": ["referenceOutputs"]}
    eval_hooks.append(EP("evals-check", EvalsHook))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path, target), "--check", "--json")
    doc = json.loads(r.stdout)
    assert not (doc.get("edited_in_datahub") or {}).get("evals")
    assert r.exit_code == 0, r.output


def test_deploy_check_lists_an_eval_not_deployed_without_counting_it(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: "A repo eval whose definition no longer has [the marker's digest], while DataHub's still does,
    changed in the repo and is not deployed yet: listed (`not_deployed_evals`), not counted, as for pages." """
    EvalsHook.not_deployed = ["shared/evals/active.yaml"]
    eval_hooks.append(EP("evals-check", EvalsHook))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--json")
    doc = json.loads(r.stdout)
    assert doc["edited_in_datahub"].get("not_deployed_evals") == [
        "shared/evals/active.yaml"
    ]
    assert "shared/evals/active.yaml" not in doc["edited_in_datahub"]["not_deployed"]
    assert not doc["edited_in_datahub"].get("evals")
    assert r.exit_code == 0


def test_a_hook_that_fails_during_check_exits_3(monkeypatch, tmp_path, eval_hooks):
    """§5.8: "A hook that fails during `--check` is a check that could not finish: exit 3." """
    EvalsHook.fails = True
    eval_hooks.append(EP("evals-check", EvalsHook))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check")
    assert r.exit_code == 3, r.output


def test_the_drift_issue_lists_an_eval_edited_in_datahub(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: `--check` "writes them in the drift issue, one line per eval with its fields"."""
    EvalsHook.edited = {"shared/evals/active.yaml": ["referenceOutputs"]}
    eval_hooks.append(EP("evals-check", EvalsHook))
    issue = tmp_path / "issue.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("CTX_DRIFT_ISSUE", str(issue))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    r, _, _ = _deploy(_KeepActions(monkeypatch), _eval_repo(tmp_path), "--check")
    text = issue.read_text() if issue.exists() else ""
    line = next(
        (ln for ln in text.splitlines() if "shared/evals/active.yaml" in ln), ""
    )
    assert "referenceOutputs" in line, r.output
    assert r.exit_code == 1


class _Seen(EvalsHook):
    seen: list = []

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        _Seen.seen.append(ctx)
        return super().run(ctx)


class _WriteBackHook(pl.DeployHook):
    name = "write-back-check"
    handles = frozenset({"write_back"})
    ran: list = []

    def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
        _WriteBackHook.ran.append(ctx)
        return pl.DeployHookResult()


def test_deploy_check_runs_only_the_evals_hook_as_a_dry_run_that_retires_nothing(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: "`--check` runs each deploy hook that handles `evals` as a dry run, which reads DataHub and writes
    nothing"; a check retires nothing, so --max-retire never stops it (§7.7)."""
    _Seen.seen, _WriteBackHook.ran = [], []
    eval_hooks += [EP("evals-check", _Seen), EP("write-back-check", _WriteBackHook)]
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--json")
    assert r.exit_code == 0, r.output
    (ctx,) = _Seen.seen
    assert ctx.dry_run and ctx.max_retire > 10**6
    assert [e.path for e in ctx.evals or ()] == ["shared/evals/active.yaml"]
    assert not _WriteBackHook.ran
    doc = json.loads(r.stdout)
    assert doc["edited_in_datahub"]["evals"] == {}
    assert doc["edited_in_datahub"]["not_deployed_evals"] == []
    assert doc["report"]["evals_edited_in_datahub"] == 0


def test_deploy_check_lists_an_eval_edited_in_datahub_under_the_pages(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: "`--check` lists them under the pages"; and the evals not deployed, not counted."""
    EvalsHook.edited = {"shared/evals/active.yaml": ["question", "conditions"]}
    EvalsHook.not_deployed = ["shared/evals/other.yaml"]
    eval_hooks.append(EP("evals-check", EvalsHook))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check")
    assert r.exit_code == 1
    assert "DataHub differs from example-org/analytics@" in r.output
    assert "on 1 evals:" in r.output
    assert "shared/evals/active.yaml (eval: question, conditions)" in r.output
    assert "1 evals changed in the repo are not in DataHub yet" in r.output


def test_deploy_check_shows_datahub_s_eval_values_with_diff(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: DataHub's values follow `drift_diff`, as a page's do: locally, --diff shows them."""
    EvalsHook.edited = {"shared/evals/active.yaml": ["question"]}

    class WithValues(EvalsHook):
        def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
            res = super().run(ctx)
            res.edited_values = {  # type: ignore[attr-defined]
                "shared/evals/active.yaml": {
                    "question": "How many accounts, active or not?"
                }
            }
            return res

    eval_hooks.append(EP("evals-check", WithValues))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--diff", "--json")
    assert r.exit_code == 1
    entry = json.loads(r.stdout)["edited_in_datahub"]["diff"][
        "shared/evals/active.yaml"
    ]
    assert entry["eval"] and entry["values"]["question"] == {
        "only_in_repo": ["How many active accounts?"],
        "only_in_datahub": ["How many accounts, active or not?"],
    }


def test_a_deploy_hook_built_before_13_5_is_compared_as_reporting_nothing(
    monkeypatch, tmp_path, eval_hooks
):
    """A hook whose result has none of §5.8's fields (an older Cloud plugin): the check finds no eval edited."""

    class Old(pl.DeployHook):
        name = "old-evals"
        needs_token = True
        handles = frozenset({"evals"})

        def run(self, ctx: pl.DeployContext):
            return SimpleNamespace(actions=[], warnings=[], skipped=None)

    eval_hooks.append(EP("old-evals", Old))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--json")
    assert r.exit_code == 0, r.output
    assert json.loads(r.stdout)["edited_in_datahub"]["evals"] == {}


def test_deploy_check_lists_evals_it_cannot_tell_without_counting_them(
    monkeypatch, tmp_path, eval_hooks
):
    """§5.8: an eval whose marker carries no digest and that differs is listed (`unknown_evals`), not counted."""

    class NoDigest(EvalsHook):
        def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
            res = super().run(ctx)
            res.no_baseline = ["shared/evals/active.yaml"]  # type: ignore[attr-defined]
            return res

    eval_hooks.append(EP("evals-check", NoDigest))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--json")
    assert r.exit_code == 0, r.output
    doc = json.loads(r.stdout)["edited_in_datahub"]
    assert doc["unknown_evals"] == ["shared/evals/active.yaml"] and doc["evals"] == {}
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path / "t"), "--check")
    assert (
        r.exit_code == 0
        and "1 evals differ from DataHub but can't be compared" in r.output
    )


def test_deploy_check_says_the_evals_were_not_compared_without_a_hook(
    monkeypatch, tmp_path, eval_hooks
):
    """With evals on and no hook that handles them, --check says so; its exit is what the pages decide."""
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check")
    assert r.exit_code == 0, r.output
    assert "evals not compared: hosted evals need DataHub Cloud" in r.output


def test_deploy_check_says_why_a_skipped_hook_compared_nothing(
    monkeypatch, tmp_path, eval_hooks
):
    class Skips(EvalsHook):
        def run(self, ctx: pl.DeployContext) -> pl.DeployHookResult:
            return pl.DeployHookResult(skipped="the deploy token cannot manage evals")

    eval_hooks.append(EP("evals-check", Skips))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check")
    assert r.exit_code == 0, r.output
    assert "evals not compared: the deploy token cannot manage evals" in r.output


def test_deploy_check_hands_the_hook_evals_without_owners(
    monkeypatch, tmp_path, eval_hooks
):
    """The check compares definitions: the hook looks no owner up and warns of none each hour."""
    _Seen.seen = []
    eval_hooks.append(EP("evals-check", _Seen))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check")
    assert r.exit_code == 0, r.output
    (e,) = _Seen.seen[0].evals
    assert not (e.owners or e.owners_checked or e.owners_github or e.owners_unnamed)
    assert _Seen.seen[0].evals_skipped == ()


# ---------------------------------------------------------------- §5.5: results per judge item

PER_ITEM_EVAL = """\
id: eval:active
question: How many active accounts?
covers: [table:db.s.accounts]
tier: locked
owners: [human:ana]
grading: query
snapshot_date: 2026-01-01
reference_query: select count(*) from db.s.accounts where status = 'active'
judge:
  guidelines:
  - {name: counts_accounts, rubric: Counts accounts.}
  - {name: filters_status, rubric: Filters on status.}
"""


class ItemSession(EchoSession):
    """Grades its own answers, one result per judge item: counts_accounts passes; filters_status passes only when
    the filter is `active`."""

    async def answer(self, ask: pl.Ask) -> pl.Turn:
        turn = await super().answer(ask)
        ok = "'active'" in turn.reply
        grade = pl.Grade(
            "PASS" if ok else "FAIL", [] if ok else ["wrong status"], "self"
        )
        # Set as an attribute so this harness runs on today's Grade too.
        # As DataHub grades: by the condition's guidelines (the rubric), in DataHub's order.
        grade.items = [  # type: ignore[attr-defined]
            {"rubric": "Counts accounts.", "result": "PASS", "note": ""},
            {
                "rubric": "Filters on status.",
                "result": "PASS" if ok else "FAIL",
                "note": "" if ok else "wrong status",
            },
        ]
        turn.grade = grade
        return turn


class ItemHarness(EchoHarness):
    name = "items"

    async def start(self, run: pl.SessionContext) -> pl.Session:
        return ItemSession()


def _per_item_repo(make_repo) -> tuple[Path, str, str]:
    """The eval with two named judge items on main; the PR changes the accounts page so filters_status fails."""
    repo = make_repo(
        {
            "ctx.yaml": "layout: custom\nsync:\n  table_document_urn: 'urn:li:document:t-{fqn_dashed}'\n",
            "tables/accounts.md": ACCOUNTS.format(s="active"),
            "evals/active.yaml": PER_ITEM_EVAL,
        }
    )
    write_indexes(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "indexes")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "tables/accounts.md").write_text(ACCOUNTS.format(s="live"))
    _git(repo, "commit", "-qam", "change")
    return repo, base, _git(repo, "rev-parse", "HEAD")


def test_each_judge_item_s_result_is_reported(make_repo, tmp_path):
    """§5.5: "`results.jsonl` writes the items on each try as `items`; `verdicts.json` and `ctx test --json` carry
    each eval's items per side ...; and the summary's block for each eval lists each item's pass or fail"."""
    repo, base, head = _per_item_repo(make_repo)
    plugins = runner.Plugins(ItemHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert {r["side"] for r in rows} == {"main", "pr"}
    by_side = {r["side"]: r.get("items") for r in rows}
    assert by_side["main"] == [
        {"name": "counts_accounts", "result": "PASS", "note": ""},
        {"name": "filters_status", "result": "PASS", "note": ""},
    ]
    assert [i["result"] for i in by_side["pr"] or []] == ["PASS", "FAIL"]
    (verdict,) = json.loads((out / "verdicts.json").read_text())["evals"]
    assert [i["result"] for i in verdict["items"]["pr"]] == ["PASS", "FAIL"]
    summary = (out / "summary.md").read_text()
    assert "counts_accounts" in summary and "filters_status" in summary


# ---------------------------------------------------------------- §7.6: rules


def _all_rules(ctx_repo: Path) -> None:
    cfg = ctx_repo / "ctx.yaml"
    cfg.write_text(
        cfg.read_text().replace("extends: recommended-2026.11", "extends: all")
    )


def _evl(ctx_repo: Path) -> list[tuple[str, str]]:
    return [
        (f["rule"], f["level"])
        for f in _findings(ctx_repo)
        if f["rule"] in ("EVL003", "EVL004")
    ]


def test_evl003_a_missing_sql_item(ctx_repo: Path):
    """§7.6 EVL003: "A `reference_query` list item that names a `.sql` file not beside the YAML" (error)."""
    _all_rules(ctx_repo)
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": (
                "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users on 2026-06-01?\n"
                "reference_query: [dau.sql, dau.2.sql]\n"
            ),
            "shared/evals/dau.sql": QUERY + "\n",
        },
    )
    assert _evl(ctx_repo) == [("EVL003", "error")]


@pytest.mark.parametrize(
    "field",
    [
        "reference_answer: [my-project.analytics.events, '']",
        "reference_query: ['SELECT 1 FROM `my-project.analytics.events`', '  ']",
        "judge: {guidelines: [Names the events table., '']}",
        "judge: {guidelines: [{name: names_the_table}]}",
        "judge: {guidelines: [{name: a, rubric: Names the table.}, {name: a, rubric: Says why.}]}",
    ],
    ids=["empty_answer", "blank_query", "empty_guideline", "no_rubric", "name_twice"],
)
def test_evl004_an_empty_or_unnamed_item(ctx_repo: Path, field: str):
    """§7.6 EVL004: "In a `reference_query`, `reference_answer` or `judge.guidelines` list: an empty item, a
    `{name, rubric}` item with no rubric, or a name used twice" (error)."""
    _all_rules(ctx_repo)
    grading = "query" if field.startswith("reference_query") else "answer"
    text = f"id: eval:dau\ntier: candidate\ngrading: {grading}\nquestion: Which table has daily activity?\n{field}\n"
    if field.startswith("judge"):
        text += "reference_answer: my-project.analytics.events\n"
    _write(ctx_repo, {"shared/evals/dau.yaml": text})
    assert _evl(ctx_repo) == [("EVL004", "error")]


def test_evl003_and_evl004_are_not_in_recommended_2026_11():
    """§7.6: "Neither is in `recommended-2026.11`." (They exist, and a frozen preset never gains a rule.)"""
    assert {"EVL003", "EVL004"} <= set(RULES)
    assert not {"EVL003", "EVL004"} & PRESETS["recommended-2026.11"]


def _check_rules(root: Path) -> list[tuple[str, str]]:
    r = CliRunner().invoke(main, ["check", "-C", str(root), "--json"])
    assert r.exception is None or isinstance(r.exception, SystemExit), r.output
    return sorted((f["rule"], f["path"]) for f in json.loads(r.stdout)["findings"])


def test_evl003_and_evl004_leave_ctx_check_unchanged_under_the_default_preset(
    ctx_repo: Path, monkeypatch, evals_checkout
):
    """§7.6: neither rule is in `recommended-2026.11`, so `ctx check` on imported evals reports what it reported
    before them, even where an imported item is empty (§7.3.3: "EVL004 then reports it"). Opting in reports those."""
    r = _invoke(monkeypatch, ctx_repo, [DAU, *ROUND_TRIP.values()])
    assert r.exit_code == 0, r.output
    r = _import_from(monkeypatch, ctx_repo, evals_checkout[0], "--prefer", "file")
    assert r.exit_code == 0, r.output
    default = _check_rules(ctx_repo)
    assert not [f for f in default if f[0] in ("EVL003", "EVL004")]
    _all_rules(ctx_repo)
    opted = _check_rules(ctx_repo)
    assert {f for f in opted if f[0] not in ("EVL003", "EVL004")} >= set(default)
    assert not [f for f in opted if f[0] == "EVL003"]
    empty = sorted(p for rule, p in opted if rule == "EVL004")
    assert empty and all(p.startswith("shared/evals/") for p in empty), opted


def test_evl003_and_evl004_explain_themselves():
    for rule in ("EVL003", "EVL004"):
        r = CliRunner().invoke(main, ["explain", rule])
        assert r.exit_code == 0, r.output
        assert RULES[rule].why.split(".")[0] in " ".join(r.output.split())


def test_a_single_string_stays_new001_s(ctx_repo: Path):
    """§5.1: "A list with one item is a list. EVL003 and EVL004 check list items; a single string is checked as
    today (NEW001)." """
    _all_rules(ctx_repo)
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": (
                "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users on 2026-06-01?\n"
                "reference_query: dau.sql\njudge: {guidelines: ''}\n"
            ),
        },
    )
    assert _evl(ctx_repo) == []
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": (
                "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users on 2026-06-01?\n"
                "reference_query: [dau.sql]\n"
                "judge: {guidelines: [{name: a, rubric: Counts users.}, {rubric: One day.}, {rubric: Says why.}]}\n"
            ),
            "shared/evals/dau.sql": QUERY + "\n",
        },
    )
    assert _evl(ctx_repo) == []  # unnamed items share no name


YAML_ITEMS = [
    {"name": "counts", "rubric": "Counts distinct users."},
    {"name": "one_day", "rubric": "Filters to\n the one day."},
]


def _labels(items: list[dict], judge_items: list[dict] = YAML_ITEMS) -> list[str]:
    return [i["name"] for i in runner.label_items(items, judge_items)]


def test_items_are_named_by_rubric_not_position():
    """§5.5: DataHub's definition can list the items in another order than the YAML (an edit made there): each
    result keeps the name of the item whose rubric it was graded on, whitespace aside."""
    got = runner.label_items(
        [
            {"rubric": "Filters to the one day.", "result": "fail", "note": "a month"},
            {"rubric": "Counts  distinct users.", "result": "PASS", "note": None},
        ],
        YAML_ITEMS,
    )
    assert got == [
        {"name": "one_day", "result": "FAIL", "note": "a month"},
        {"name": "counts", "result": "PASS", "note": ""},
    ]


def test_an_item_the_yaml_lacks_is_numbered_and_the_others_keep_their_names():
    """An item inserted in DataHub (or on main after the merge base) has no YAML name: `item <n>`, n its place in
    DataHub's definition; the others are still named by rubric, not shifted by position."""
    items = [
        {"rubric": "Counts distinct users.", "result": "PASS"},
        {"rubric": "Says which table.", "result": "FAIL"},
        {"rubric": "Filters to the one day.", "result": "PASS"},
    ]
    assert _labels(items) == ["counts", "item 2", "one_day"]


def test_a_joined_pre_list_guideline_gets_no_name():
    """An eval published before judge lists has one condition holding every rubric joined: it matches no item."""
    items = [
        {
            "rubric": "Counts distinct users.\n\nFilters to the one day.",
            "result": "PASS",
        }
    ]
    assert _labels(items) == ["item 1"]


def test_a_duplicate_rubric_is_never_named():
    twice = [{"name": "a", "rubric": "Same."}, {"name": "b", "rubric": "Same."}]
    assert _labels([{"rubric": "Same.", "result": "PASS"}], twice) == ["item 1"]
    once = [{"name": "a", "rubric": "Same."}]
    both = [
        {"rubric": "Same.", "result": "PASS"},
        {"rubric": "Same.", "result": "FAIL"},
    ]
    assert _labels(both, once) == ["item 1", "item 2"]


def test_an_item_without_a_rubric_is_never_named_by_position():
    assert _labels([{"name": "counts", "result": "PASS"}, {"result": "FAIL"}]) == [
        "item 1",
        "item 2",
    ]
    assert runner.label_items(None, YAML_ITEMS) == []
    assert runner.label_items([{"result": "PASS"}, "PASS"], YAML_ITEMS) == []


class ErroredItemSession(EchoSession):
    """A harness whose grade is no grade, yet lists items: an errored try carries none (§5.5)."""

    async def answer(self, ask: pl.Ask) -> pl.Turn:
        turn = await super().answer(ask)
        grade = pl.Grade(None, [], "self", error="gateway returned 502")
        grade.items = [{"name": None, "result": "PASS", "note": "token=abc"}]
        turn.grade = grade
        return turn


class ErroredItemHarness(EchoHarness):
    name = "errored-items"

    async def start(self, run: pl.SessionContext) -> pl.Session:
        return ErroredItemSession()


def test_an_errored_try_carries_no_items(make_repo, tmp_path):
    repo, base, head = _per_item_repo(make_repo)
    plugins = runner.Plugins(
        ErroredItemHarness(), pl.Target(), SqlMatchJudge(), pl.Target()
    )
    out = tmp_path / "out"
    asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out))
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert rows and all(r["items"] == [] and r["result"] is None for r in rows)
    (verdict,) = json.loads((out / "verdicts.json").read_text())["evals"]
    assert verdict["items"] == {"main": [], "pr": []}
    assert "Judge item" not in (out / "summary.md").read_text()


def _evl003(ctx_repo: Path) -> list[dict]:
    return [f for f in _findings(ctx_repo) if f["rule"] == "EVL003"]


def test_evl003_reads_paths_as_paths_and_points_at_the_item_s_line(ctx_repo: Path):
    """`./dau.sql` is beside the YAML; `../dau.sql` leaves the eval's folder, even when such a file exists; the
    finding's line is the one naming the item, not one that merely contains its name."""
    _all_rules(ctx_repo)
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": (
                "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Active users on 2026-06-01?\n"
                "description: see old_dau.sql\n"
                "reference_query:\n- ./dau.sql\n- ../dau.sql\n- dau.sql\n"
            ),
            "shared/evals/dau.sql": QUERY + "\n",
            "shared/dau.sql": QUERY + "\n",
        },
    )
    (found,) = _evl003(ctx_repo)
    assert (
        "item 2 names ../dau.sql" in found["message"]
        and "not in the eval's folder" in found["message"]
    )
    assert found["line"] == 8


def test_evl003_reads_no_eval_unless_selected(ctx_repo: Path, monkeypatch):
    """§7.6: not in the default preset, so a repo that does not select it does not pay for it."""
    from datahub_context import standards

    def boom(*a, **k):
        raise AssertionError("EVL003 ran without being selected")

    monkeypatch.setattr(standards, "missing_sql_findings", boom)
    _write(
        ctx_repo,
        {
            "shared/evals/dau.yaml": "id: eval:dau\ntier: candidate\ngrading: query\nquestion: Q?\nreference_query: [x.sql]\n"
        },
    )
    assert _evl003(ctx_repo) == []


def test_deploy_check_json_is_not_ok_when_an_eval_differs(
    monkeypatch, tmp_path, eval_hooks
):
    """§7.4/§7.5: `ok` follows the exit code; a check that finds DataHub differs exits 1, so it is not ok."""
    EvalsHook.edited = {"shared/evals/active.yaml": ["referenceOutputs"]}
    eval_hooks.append(EP("evals-check", EvalsHook))
    r, _, _ = _deploy(monkeypatch, _eval_repo(tmp_path), "--check", "--json")
    doc = json.loads(r.stdout)
    assert r.exit_code == 1 and doc["ok"] is False and doc["error"] is None


# ---------------------------------------------------------------- §7.3.4 end to end: import with a map, then deploy


def test_import_from_then_deploy_is_marker_only_for_every_datahub_eval(
    ctx_repo: Path, evals_checkout, monkeypatch
):
    """§7.3.3–§7.3.4: a team's folder imported with `--from` and a map, keeping DataHub's version where the two differ,
    deploys as a marker-only update to every eval DataHub holds, and a second deploy changes nothing."""
    folder, _ = evals_checkout
    r = _import_from(monkeypatch, ctx_repo, folder, "--prefer", "datahub")
    assert r.exit_code == 0, r.output
    held = {e["urn"]: e for e in DATAHUB_EVALS}
    repo = "example-org/analytics"
    imported = {
        e.datahub_urn: e
        for e in _deploy_evals(ctx_repo).values()
        if e.datahub_urn in held
    }
    assert sorted(imported) == sorted(held)
    for urn, e in imported.items():
        dh = held[urn]
        assert _canonical(e.definition) == _canonical(dh), urn
        assert deploy_evals.changes(dh, e, repo) == ["marker"], urn
        published = {
            **dh,
            "description": f"{dh['description']}\n\n{deploy_evals.marker(e, repo)}",
        }
        assert deploy_evals.changes(published, e, repo) == [], urn
