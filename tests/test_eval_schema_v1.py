# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""SPEC §5.2: `eval-v1.schema.json` describes the eval format ctx reads and writes.

v1 is today's format, so every eval ctx writes (`ctx new eval`, both imports) and every eval in the fixtures must
validate, with or without the `apiVersion`/`kind` header. `ctx check` validates each eval against it
(tests/test_eval_version.py); these tests keep the schema itself honest."""

from __future__ import annotations

import json
from importlib import resources
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from jsonschema import Draft202012Validator
from test_eval_file_import import (  # noqa: F401 - ctx_repo and evals_checkout are fixtures
    DAU,
    ROUND_TRIP,
    _import_from,
    _invoke,
    ctx_repo,
    evals_checkout,
)

from datahub_context.cli import main

HEADER = {"apiVersion": "1.0", "kind": "Eval"}
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def v1() -> Draft202012Validator:
    schema = json.loads(
        (
            resources.files("datahub_context")
            / "templates"
            / "schemas"
            / "eval-v1.schema.json"
        ).read_text()
    )
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _errors(v: Draft202012Validator, doc: dict[str, Any]) -> list[str]:
    return [
        f"{'/'.join(map(str, e.absolute_path))}: {e.message}"
        for e in v.iter_errors(doc)
    ]


def _evals_under(root: Path) -> dict[str, dict[str, Any]]:
    out = {}
    for p in sorted([*root.rglob("*.yaml"), *root.rglob("*.yml")]):
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and str(doc.get("id") or "").startswith("eval:"):
            out[str(p.relative_to(root))] = doc
    return out


def _assert_v1(v: Draft202012Validator, evals: dict[str, dict[str, Any]]) -> None:
    assert evals
    for path, doc in evals.items():
        assert not _errors(v, doc), (path, _errors(v, doc))
        assert not _errors(v, {**HEADER, **doc}), (path, "with the header")


def test_fixture_evals_are_v1(v1):
    _assert_v1(v1, _evals_under(FIXTURES))


@pytest.mark.parametrize("grading", ["query", "answer"])
def test_ctx_new_eval_writes_v1(v1, ctx_repo: Path, grading: str):  # noqa: F811
    r = CliRunner().invoke(
        main,
        [
            "new",
            "eval",
            "weekly-signups",
            "-C",
            str(ctx_repo),
            "--question",
            "How many accounts signed up last week?",
            "--covers",
            "table:db.s.accounts",
            "--grading",
            grading,
        ],
    )
    assert r.exit_code == 0, r.output
    _assert_v1(v1, _evals_under(ctx_repo))


def test_imports_write_v1(v1, ctx_repo: Path, monkeypatch, evals_checkout):  # noqa: F811
    """Both imports: DataHub's evals in every shape the round trip covers, and a team's folder through a map, whose
    leftovers go to `extra`."""
    r = _invoke(monkeypatch, ctx_repo, [DAU, *ROUND_TRIP.values()])
    assert r.exit_code == 0, r.output
    r = _import_from(monkeypatch, ctx_repo, evals_checkout[0], "--prefer", "file")
    assert r.exit_code == 0, r.output
    evals = _evals_under(ctx_repo)
    assert any("extra" in e for e in evals.values())
    assert any(isinstance((e.get("judge") or {}), str) for e in evals.values())
    _assert_v1(v1, evals)


BASE = {
    **HEADER,
    "id": "eval:weekly-signups",
    "tier": "candidate",
    "question": "How many accounts signed up last week?",
    "grading": "query",
    "reference_query": "SELECT COUNT(*) FROM db.s.accounts",
}


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"refrence_query": "SELECT 1"}, "a misspelled key (EVL005)"),
        ({"x-weight": 2}, "an x- key: team data goes under extra"),
        ({"apiVersion": "2.0"}, "a newer major (EVL006)"),
        (
            {"apiVersion": "context-as-code/v1"},
            "a namespaced version ctx does not know",
        ),
        ({"kind": "Guide"}, "another kind"),
        (
            {"judge": {"guidelines": [{"name": "a", "rubrc": "typo"}]}},
            "a misspelled judge item key",
        ),
        ({"criteria": [{"use": "table:db.s.accounts"}]}, "a misspelled criteria key"),
        ({"id": "eval:"}, "an id with no name"),
    ],
)
def test_v1_rejects(v1, change: dict[str, Any], why: str):
    assert not _errors(v1, BASE)
    assert _errors(v1, {**BASE, **change}), why


def test_header_comes_as_a_pair(v1):
    without_kind = {k: v for k, v in BASE.items() if k != "kind"}
    assert _errors(v1, without_kind)
    unversioned = {k: v for k, v in BASE.items() if k not in HEADER}
    assert not _errors(v1, unversioned)


def test_a_newer_minor_meets_the_schema(v1):
    assert not _errors(v1, {**BASE, "apiVersion": "1.1"})


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (
            {"apiVersion": 1.0},
            "an unquoted version: EVL007 quotes it, not a schema error",
        ),
        ({"kind": "eval"}, "kind in another case: EVL007 rewrites it"),
        (
            {"reference_answer": 1532, "grading": "number"},
            "a number answer, read as its text",
        ),
        (
            {"reference_answer": [1532, "1,532"], "grading": "number"},
            "number items in a list",
        ),
        ({"reference_query": None}, "an empty answer key"),
        ({"judge": None}, "an empty judge: the standard rubric"),
        ({"id": "eval:DAU"}, "an id that is not a slug: ctx reads it today"),
        ({"domain": "finance"}, "a bare domain slug"),
    ],
)
def test_v1_accepts_what_ctx_reads_today(v1, change: dict[str, Any], why: str):
    assert not _errors(v1, {**BASE, **change}), why


def test_extra_holds_anything(v1):
    doc = {
        **BASE,
        "extra": {
            "runs": 5,
            "graders": [{"name": "no_select_star", "type": "regex", "match": False}],
        },
    }
    assert not _errors(v1, doc)
