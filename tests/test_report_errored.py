# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An eval whose tries errored (the harness, the session or the model gateway failed; a timeout) is reported as
errored, with the cause: never as not shown the changed page, never counted as tries, never a pass."""

import asyncio
import json
import re

import pytest
from click.testing import CliRunner
from test_plugins import (
    EP,
    EchoHarness,
    EchoSession,
    _repo,
    installed,  # noqa: F401 - the fixture the CLI test uses
)

from datahub_context import plugins as pl
from datahub_context.answer import report, runner
from datahub_context.builtin.judges import SqlMatchJudge
from datahub_context.builtin.reporters import GitHubReporter, errored_line
from datahub_context.cli import main

SQL = "SELECT COUNT(*) FROM db.s.accounts WHERE status = 'active'"
DOWN = "GatewayError: LLM gateway returned 502: LLM gateway is unavailable (gateway.py:497 in _post)"
CUT = "GatewayError: LLM gateway stream ended before the answer finished (gateway.py:294 in read_chat_stream)"
# As shown and kept: without the source location.
SHOWN, CUT_SHOWN = DOWN.split(" (gateway.py")[0], CUT.split(" (gateway.py")[0]


def _ev(i: str, tier: str = "candidate") -> dict:
    return {
        "id": f"eval:{i}",
        "question": f"{i}?",
        "reference": SQL,
        "meta": {"tier": tier, "owners": ["ana@example.com"]},
    }


def _errored(error: str = DOWN) -> list[dict]:
    """A try per side that errored, as the curator harness reported it before: no answer, read_page False."""
    return [
        {
            "side": s,
            "round": 1,
            "result": "ERROR",
            "error": error,
            "sql": "",
            "answer": "",
            "read_page": False,
        }
        for s in ("main", "pr")
    ]


def _passed() -> list[dict]:
    return [
        {"side": s, "round": 1, "result": "PASS", "sql": SQL, "read_page": True}
        for s in ("main", "pr")
    ]


def test_the_reported_case_every_candidate_errored_at_the_gateway():
    """Three candidate evals, every try a 502 from the LLM gateway (one stream cut short): Inconclusive, the cause in
    the heading, no try counted, nothing about pages the agent never got to read."""
    rows = [
        report.classify(_ev("dau"), _errored(), set(), set()),
        report.classify(_ev("grain"), [_errored(CUT)[0], _errored()[1]], set(), set()),
        report.classify(_ev("wau"), _errored(), set(), set()),
    ]
    assert {r["outcome"] for r in rows} == {"errored"}
    assert all(r["relevance"] != "didn't read the page" for r in rows)
    assert rows[0]["errors"] == {
        "main": 1,
        "pr": 1,
        "causes": [{"cause": SHOWN, "tries": 2}],
    }
    v = report.verdict(rows)
    assert v["safe"][0] == "Inconclusive" and v["status"] == "neutral"
    assert v["errored"]["all"] and v["errored"]["tries"] == 6
    text = report.comment(rows, v, {"sha": "b52b269"})
    lines = text.splitlines()
    assert (
        lines[1] == "## ctx test report · ⚠️ Inconclusive: LLM gateway unavailable (502)"
    )
    # One line under the context says it couldn't check, and quotes the cause in full.
    assert lines[5].startswith(
        "**Couldn't check:** All 3 questions errored instead of giving a graded answer"
    )
    assert (
        f"Cause: “{SHOWN}” (5 of 6 errored tries; 1 other: “{CUT_SHOWN}”)." in lines[5]
    )
    assert (
        "| dau? | Errored | Errored | ❌ Errored: LLM gateway unavailable (502) |"
        in text
    )
    for wrong in (
        "never shown",
        "Probably safe",
        "Pass",
        "Didn't run",
        "6 tries",
        "Benefit not measured",
    ):
        assert wrong not in text
    assert "<sub>Commit `b52b269` · 3 questions · 6 errored tries</sub>" in text


def test_a_candidate_that_errored_beside_evals_that_ran_is_left_out_and_said_so():
    rows = [
        report.classify(_ev("ok", tier="locked"), _passed(), set(), set()),
        report.classify(_ev("down"), _errored(), set(), set()),
    ]
    v = report.verdict(rows)
    # The verdict is the one that ran's, but what errored was not checked: never "safe to merge".
    assert v["safe"][0] == "Pass" and v["status"] == "neutral"
    assert not v["errored"]["all"] and v["errored"]["evals"] == 1
    text = report.comment(rows, v, {})
    assert "Safe to merge" not in text and "Probably safe" not in text
    assert text.splitlines()[1] == "## ctx test report · ⚠️ Nothing that ran got worse"
    assert (
        f"**1 of 2 questions errored**, so it is left out of this verdict. Cause: “{SHOWN}” (2 of 2 errored tries)."
        in text
    )
    assert (
        "| down? | Errored | Errored | ❌ Errored: LLM gateway unavailable (502) |"
        in text
    )
    assert "· 2 questions · 2 tries · 2 errored tries</sub>" in text


def test_a_blocking_eval_that_errored_makes_the_run_inconclusive():
    rows = [
        report.classify(_ev("ok", tier="locked"), _passed(), set(), set()),
        report.classify(_ev("down", tier="locked"), _errored(), set(), set()),
    ]
    v = report.verdict(rows)
    text = report.comment(rows, v, {})
    assert v["safe"][0] == "Inconclusive"
    assert text.splitlines()[1] == "## ctx test report · ⚠️ Inconclusive"
    assert "a blocking eval that errored makes this run inconclusive" in text


def test_one_side_errored_is_errored_not_a_result():
    tries = [_passed()[0], _errored()[1]]
    row = report.classify(_ev("half", tier="locked"), tries, set(), set())
    assert (
        row["outcome"] == "errored"
        and row["errors"]["pr"] == 1
        and row["errors"]["main"] == 0
    )
    text = report.comment([row], report.verdict([row]), {})
    assert "| half? | Pass | Errored | ❌ Errored" in text


def test_a_retry_that_errored_is_not_counted_as_a_try():
    tries = [
        *_passed(),
        {
            "side": "pr",
            "round": 2,
            "result": None,
            "error": "harness timed out",
            "sql": "",
            "read_page": None,
        },
    ]
    row = report.classify(_ev("r", tier="locked"), tries, set(), set())
    assert row["outcome"] == "same" and row["pr"] == (1, 1)
    text = report.comment([row], report.verdict([row]), {})
    assert "· 1 question · 2 tries · 1 errored try</sub>" in text


@pytest.mark.parametrize(
    "cause, heading",
    [
        (DOWN, "LLM gateway unavailable (502)"),
        (
            "Error: LLM gateway returned 404: The LLM gateway is not enabled",
            "LLM gateway not enabled (404)",
        ),
        ("LLM gateway returned 500: internal error", "LLM gateway returned 500"),
        ("RuntimeError: the tenant answered HTTP 503", "the tenant returned 503"),
        ("harness timed out", "harness timed out"),
        (
            "TimeoutError: no answer within 900s (runner.py:12 in wait)",
            "no answer within 900s",
        ),
        ("word " * 40, ("word " * 16).strip() + "…"),
    ],
)
def test_a_cause_as_a_heading(cause, heading):
    assert report.short_cause(cause) == heading


# ---------------------------------------------------------------- through the runner, the CLI and the reporters
class DownSession(EchoSession):
    """Every try errors at the gateway, and reports an empty list of documents, as a harness may."""

    async def answer(self, ask: pl.Ask) -> pl.Turn:
        return pl.Turn(ask.attempt_id, cited_urns=[], error=DOWN)


class DownHarness(EchoHarness):
    name = "down"

    async def start(self, run: pl.SessionContext) -> pl.Session:
        return DownSession()


def test_a_run_whose_every_try_errored_exits_4_and_says_why(make_repo, tmp_path):
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(DownHarness(), pl.Target(), SqlMatchJudge(), pl.Target())
    out = tmp_path / "out"
    assert (
        asyncio.run(
            runner.run(repo, plugins, runner.Options(base=base, head=head), out)
        )
        == 4
    )
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    # An errored try read nothing that ctx can know of: unknown, never "did not read".
    assert {(r["result"], r["error"], r["read_page"]) for r in rows} == {
        (None, SHOWN, None)
    }
    verdicts = json.loads((out / "verdicts.json").read_text())
    assert [e["outcome"] for e in verdicts["evals"]] == ["errored"]
    assert verdicts["verdict"]["errored"]["heading"] == "LLM gateway unavailable (502)"
    assert f"[pr] eval:active None (0s): {SHOWN}\n" in (out / "gate.log").read_text()


def test_ctx_test_json_and_the_github_reporter_carry_the_error(
    make_repo,
    tmp_path,
    installed,  # noqa: F811 - the fixture
    monkeypatch,
    capsys,
):
    installed["ctx.eval_harnesses"].append(EP("down", DownHarness))
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    args = [
        "test",
        "-C",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--out",
        str(out),
        "--judge",
        "sql-match",
    ]
    run = CliRunner().invoke(main, [*args, "--json"])
    assert run.exit_code == 4, run.output
    doc = json.loads(run.stdout)
    assert doc["status"] == "inconclusive" and not doc["ok"]
    assert doc["verdict"]["errored"]["all"] and doc["evals"][0]["outcome"] == "errored"
    assert doc["todo"][0]["detail"].startswith(
        "every eval errored: LLM gateway unavailable (502)"
    )
    text = CliRunner().invoke(main, args)
    assert (
        "inconclusive: every eval errored: LLM gateway unavailable (502)" in text.output
    )

    monkeypatch.setenv("GITHUB_REPOSITORY", "example-org/analytics")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    rep = pl.TestReport("inconclusive", 4, out, "", {"verdict": doc["verdict"]})
    assert errored_line(rep) == "every eval errored: LLM gateway unavailable (502)"
    GitHubReporter().report(rep)
    assert (
        "::warning title=ctx test::inconclusive: every eval errored: LLM gateway unavailable (502)"
        in (capsys.readouterr().err)
    )
    # A run that passed on the evals that ran still says some errored.
    some = {**doc["verdict"]["errored"], "all": False, "evals": 1, "of": 3}
    GitHubReporter().report(
        pl.TestReport("pass", 0, out, "", {"verdict": {"errored": some}})
    )
    assert (
        "::warning title=ctx test::1 of 3 evals errored: LLM gateway unavailable (502)"
        in capsys.readouterr().err
    )


# ---------------------------------------------------------------- secrets in error text
SECRET_CAUSE = (
    "HTTPError: 401 Client Error: Unauthorized for url "
    "'https://user:pw123@gw.example.com/v1/chat?api_key=sk-abc123SECRET&x=1' (gateway.py:497 in _post); "
    "sent Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJlU0VDUkVU token=tok_SECRET42 "
    "key=k-SECRET7 password: hunter2SECRET blob QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5U0VDUkVU"
)
SECRETS = (
    "SECRET",
    "pw123",
    "sk-abc",
    "eyJ",
    "tok_",
    "hunter2",
    "/v1/chat",
    "api_key=sk",
    "gateway.py",
    "_post",
)


def test_a_cause_is_redacted():
    got = report.redact(SECRET_CAUSE)
    for secret in SECRETS:
        assert secret not in got, (secret, got)
    assert "https://gw.example.com" in got and "Bearer ***" in got
    assert "token=***" in got and "key=***" in got and "password: ***" in got
    # What is not a secret stays readable.
    assert (
        report.redact(DOWN)
        == "GatewayError: LLM gateway returned 502: LLM gateway is unavailable"
    )


@pytest.mark.parametrize(
    "cause, heading",
    [
        ("TimeoutError: ", "errored"),
        ("model returned 429: model is rate limited", "model rate limited (429)"),
        (
            "LLM gateway returned 503: The LLM gateway is temporarily overloaded.",
            "LLM gateway overloaded (503)",
        ),
    ],
)
def test_a_heading_is_never_empty_and_keeps_the_phrase(cause, heading):
    assert report.short_cause(cause) == heading


class LeakySession(EchoSession):
    async def answer(self, ask: pl.Ask) -> pl.Turn:
        return pl.Turn(ask.attempt_id, error=SECRET_CAUSE)


class LeakyHarness(EchoHarness):
    name = "leaky"

    async def start(self, run: pl.SessionContext) -> pl.Session:
        return LeakySession()


def test_no_secret_in_an_error_reaches_the_comment_json_or_annotation(
    make_repo,
    tmp_path,
    installed,  # noqa: F811 - the fixture
    monkeypatch,
    capsys,
):
    installed["ctx.eval_harnesses"].append(EP("leaky", LeakyHarness))
    repo, base, head = _repo(make_repo)
    out = tmp_path / "out"
    args = [
        "test",
        "-C",
        str(repo),
        "--base",
        base,
        "--head",
        head,
        "--out",
        str(out),
        "--judge",
        "sql-match",
    ]
    run = CliRunner().invoke(main, [*args, "--json"])
    assert run.exit_code == 4, run.output
    doc = json.loads(run.stdout)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example-org/analytics")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    GitHubReporter().report(
        pl.TestReport("inconclusive", 4, out, "", {"verdict": doc["verdict"]})
    )
    annotation = capsys.readouterr().err
    summary = (out / "summary.md").read_text()
    verdicts = (out / "verdicts.json").read_text()
    results = (out / "results.jsonl").read_text()
    assert "https://gw.example.com" in results  # the artifact CI uploads: redacted too
    assert (
        "## ctx test report · ⚠️ Inconclusive: " in summary
        and "::warning title=ctx test::inconclusive" in annotation
    )
    for shown in (summary, verdicts, results, run.stdout, annotation):
        for secret in SECRETS:
            assert secret not in shown, (secret, shown)


# ---------------------------------------------------------------- per side, judges, decided evals
def test_errored_or_not_run_is_decided_per_side():
    # main graded, its retry errored; this PR never asked: not run, not errored.
    tries = [
        _passed()[0],
        {"side": "main", "round": 2, "result": None, "error": "harness timed out"},
    ]
    assert report.classify(_ev("a"), tries, set(), set())["outcome"] == "didn't run"
    # this PR asked and every try errored: errored.
    assert (
        report.classify(_ev("b"), [_passed()[0], _errored()[1]], set(), set())[
            "outcome"
        ]
        == "errored"
    )


class NoGrade(SqlMatchJudge):
    async def grade(self, case, turn, target):
        return pl.Grade(result=None, judge="sql-match", error="judge model unavailable")


def test_a_judge_s_error_is_the_try_s_cause(make_repo, tmp_path):
    repo, base, head = _repo(make_repo)
    plugins = runner.Plugins(EchoHarness(), pl.Target(), NoGrade(), pl.Target())
    out = tmp_path / "out"
    assert (
        asyncio.run(
            runner.run(repo, plugins, runner.Options(base=base, head=head), out)
        )
        == 4
    )
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert {r["error"] for r in rows} == {"judge model unavailable"}


def test_a_decided_eval_with_errored_retries_says_so_in_its_details():
    tries = [
        *_passed(),
        {"side": "pr", "round": 2, "result": "ERROR", "error": DOWN, "sql": ""},
        {"side": "pr", "round": 2, "result": "ERROR", "error": DOWN, "sql": ""},
    ]
    row = report.classify(_ev("r", tier="locked"), tries, set(), set())
    text = report.comment([row], report.verdict([row]), {})
    block = text.split("#### ➖ Same: r?")[1]
    assert (
        "2 tries errored and are not counted (LLM gateway unavailable (502))." in block
    )


@pytest.mark.parametrize(
    "kept",
    [
        "KeyError: 'monthly_active_users_rolling_28_day_window'",
        "run 3f2b8c1e-9a4d-4e7f-b2c6-1d0e5a7f9b3c failed",
        "no table db.s.accounts_daily_snapshot_v2_by_region_and_segment",
        "column ORDERS_RECONCILED_AGAINST_LEDGER_MONTHLY not found",
        "unknown option supercalifragilisticexpialidociousness",
    ],
)
def test_identifiers_and_uuids_survive_redaction(kept: str):
    assert report.redact(kept) == kept


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
        "xoxb-1234567890-abcdefABCDEF",
        "a3f9c2e17b4d8e6f0a1b2c3d4e5f6a7b8c9d0e1f",  # hex
        "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIz/+==",  # base64
        "Zx8Kp2Lm9Qr4Ts7Vw1Yb3Nc6Hd0Jf5Gk",  # random letters and digits
    ],
)
def test_secrets_are_still_masked(secret: str):
    got = report.redact(f"call failed with {secret} attached")
    assert secret not in got and report.MASK in got, got


# The long-token rule before it was narrowed (48bb91a): every run of 32+ token characters was masked.
_OLD_LONG = re.compile(r"(?<![\w/+-])[A-Za-z0-9+/_-]{32,}={0,2}(?![\w/+-])")
UUID = "3f2b8c1e-9a4d-4e7f-b2c6-1d0e5a7f9b3c"
OLD_MASKED = [
    ("HEROKU_API_KEY=" + UUID, UUID),
    ("Invalid API key: " + UUID, UUID),
    ("api-key " + UUID, UUID),
    ("api key " + UUID, UUID),
    (
        "FOO_API_KEY=Zx8Kp2Lm9Qr4Ts7Vw1Yb3Nc6Hd0Jf5Gk",
        "Zx8Kp2Lm9Qr4Ts7Vw1Yb3Nc6Hd0Jf5Gk",
    ),
    (
        "DATAHUB_GMS_TOKEN=eyXkpQ2mL9rT4sV7wY1bN3cH6dJ0fG5kPq",
        "eyXkpQ2mL9rT4sV7wY1bN3cH6dJ0fG5kPq",
    ),
    ("hf_aBcDeFgHiJkLmNoPqRsTuVwXyZaBcDeFgH", "hf_aBc"),
    ("glpat-aBcDeFgHiJkLmNoPqRsTuVwXyZ", "glpat-aBc"),
    ("aBcDeFgHiJkLmNoPqRsTuVwXyZaBcDeFgHiJ", "aBcDeFgHiJ"),  # random mixed-case letters
    ("12345678901234567890123456789012", "1234567890"),  # digits
    ("a3f9c2e17b4d8e6f0a1b2c3d4e5f6a7b8c9d0e1f", "a3f9c2e17b"),  # hex
    ("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIz/+==", "QUJDREVG"),  # base64
    ("Zx8Kp2Lm9Qr4Ts7Vw1Yb3Nc6Hd0Jf5Gk", "Zx8Kp2Lm9Q"),
    ("ghp_a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8", "ghp_a1B2"),
    ("xoxb-1234567890-abcdefABCDEF1234567890", "xoxb-1234"),
    ("AKIAIOSFODNN7EXAMPLEAKIAIOSFODNN7EX", "AKIAIOSFODNN7"),
    (
        "1234567890_1234567890_1234567890_12",
        "1234567890_1234567890",
    ),  # digits with separators
]


@pytest.mark.parametrize("text, secret", OLD_MASKED)
def test_nothing_the_old_redaction_masked_leaks_now(text: str, secret: str):
    """Narrowing the long-token rule lets only snake_case/kebab-case names and UUIDs through, never after a
    secret-looking name."""
    assert secret not in _OLD_LONG.sub(report.MASK, text)  # the old rule masked it
    got = report.redact(f"call failed: {text} attached")
    assert secret not in got and report.MASK in got, got


@pytest.mark.parametrize(
    "secret",
    [
        "ASIAIOSFODNN7EXAMPLE",
        "AKIAIOSFODNN7EXAMPLE",
        "hf_abcdefgh12",
        "glpat-abcdefghij12",
    ],
)
def test_short_keys_with_a_known_prefix_are_masked(secret: str):
    assert secret not in report.redact(f"denied for {secret}")


@pytest.mark.parametrize(
    "kept",
    [
        "column monthlyActiveUsersRollingWindowCount not found",
        "password reset required; the key was rotated",
        "unknown option SUPERCALIFRAGILISTICEXPIALIDOCIOUSNESS",
    ],
)
def test_plain_words_and_camel_case_names_stay_readable(kept: str):
    assert report.redact(kept) == kept
