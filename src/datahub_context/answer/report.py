# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Verdicts and the PR comment for the evals. Pure functions over what the runner collected; no I/O.

Each eval gets three facts, computed without a model:
  outcome   did the result change between main and this PR (from pass/fail over tries)
  relevance did the eval test this change (SQL expressions the diff adds or removes, in the eval's reference
            query and in the queries the agent wrote; did the agent read the changed page)
  health    can the eval be trusted to judge (tier, owner, snapshot, grading guidelines, how it graded this run)
The comment answers the owner's two questions in words: is it safe to merge, and does it help.
"""

import html
import os
import re

from datahub_context import codeowners
from datahub_context.answer.selection import graded_on_answer
from datahub_context.drift_diff import clean, code, fence, html_line, unlink
from datahub_context.lint import drifts_with_data

MARKER = "<!-- ctx-eval-gate -->"
# The workflow artifact ctx-test.yml uploads the run folder as (results, queries, grader notes). The comment names
# no artifact: repos on an older template upload it as ctx-test-pr<N>.
RUN_ARTIFACT = "ctx-test-run"
PASS_MAJORITY, FAIL_MAJORITY = 0.75, 0.25
LEADING = re.compile(
    r"^(select|from|where|and|or|on|having|qualify|when|then|else|,)\s+", re.I
)
FENCE = re.compile(r"```([^\n`]*)\n(.*?)```", re.S)  # (language, body)
STARTS_SQL = re.compile(r"^\s*(with|select)\b", re.I)
LEADING_COMMENTS = re.compile(r"\A(?:\s*(?:--[^\n]*|/\*.*?\*/))*", re.S)
# A fence tagged with one of these is not SQL; any other tag (sql, a dialect) or none may be.
NOT_SQL = frozenset(
    "python py text txt json yaml yml bash sh shell console js javascript ts typescript markdown md html xml csv "
    "diff output plaintext".split()
)
READS_TABLE = re.compile(r"\b(from|join)\s+", re.I)
# Functions whose argument list holds a FROM that reads no table: EXTRACT(month FROM ts).
FROM_IN_CALL = re.compile(
    r"\b(extract|trim|substring)\s*\((?:[^()]|\([^()]*\))*\)", re.I
)
# A look at one table's rows before the real query: SELECT <columns> FROM <table> [alias] and a row cap
# (LIMIT n, FETCH FIRST n ROWS ONLY, SAMPLE (...)), or SELECT TOP n <columns> FROM <table> [alias].
_TABLE = r"""(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+)(?:\.(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[\w$]+))*"""
_ALIAS = r"(?:\s+(?:as\s+)?(?!limit\b|fetch\b|sample\b|tablesample\b)\w+)?"
_COLUMNS = (
    r"(?:(?!\bfrom\b)[^;])+?"  # no FROM inside: a subquery or a union is not a peek
)
_CAP = r"(?:limit\s+\d+|fetch\s+first\s+\d+\s+rows?\s+only|(?:table)?sample(?:\s+\w+)?\s*\([^)]*\))"
PEEK = re.compile(
    rf"select\s+(?:{_COLUMNS}\s+from\s+{_TABLE}{_ALIAS}\s+{_CAP}|top\s+\d+\s+{_COLUMNS}\s+from\s+{_TABLE}{_ALIAS})\s*;?",
    re.I | re.S,
)
CALL = re.compile(r"\b[a-z_][a-z0-9_]*\((?:[^()]|\([^()]*\))*\)")
GENERIC = "evaluate the agent response against all applicable sections below"
BOTH_FAIL = "fails on main and with this PR, so it can't show whether this change works"
# A GitHub comment holds at most 65,536 characters; ctx test adds the static tests' lines under the heading.
BUDGET = 60_000
# What is ever posted: `fit` cuts anything longer.
LIMIT = 65_000
# Most of one answer shown per side; the rest is in the run's results.
ANSWER_LINES, ANSWER_CHARS = 40, 4_000


def size(text: str) -> int:
    """`text`'s length counted the costlier way: UTF-16 code units (how GitHub counts) or UTF-8 bytes."""
    return max(len(text.encode("utf-16-le")) // 2, len(text.encode("utf-8")))


def _markdown(text: str) -> str:
    """Verdict wording (raw in verdicts.json, may quote a question or an error) as safe markdown: no HTML, no
    mention or issue link; its own `**` stays."""
    return unlink(html.escape(text, quote=False))


def question(r: dict) -> str:
    """The eval's question for the comment: escaped, mentioning nobody, and safe in a table cell."""
    return html_line(r["question"]).replace("|", "&#124;")


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


# ---------------------------------------------------------------- errored tries
def graded(t: dict) -> bool:
    """A try the grader passed or failed. Any other (the harness, the session or the model gateway errored, a
    timeout, no judge) errored: it is no try at the question, so it never counts as one."""
    return t.get("result") in ("PASS", "FAIL")


def one_line(text: str, limit: int = 240) -> str:
    """An error as one line, cut within `limit`."""
    return _quote(text, limit)


# Where an exception was raised, as a harness may append it: `(gateway.py:497 in _post)`.
_WHERE = re.compile(r"\s*\([\w./\\-]+:\d+ in [\w.<>]+\)")
# Secrets an error can carry. A URL keeps only scheme://host (no credentials, path or query); a value after a
# secret-looking name, a bearer credential, an `sk-` key, a JWT, a known credential prefix (`ghp_`, `hf_`, `xoxb-`) and
# a long string that reads as a secret (anything but a snake_case or kebab-case name, a UUID or a plain word) are
# masked.
_URL = re.compile(
    r"\b([a-z][a-z0-9+.-]*://)(?:[^@/\s'\"<>]*@)?([^/\s'\"<>?#:]+(?::\d+)?)[^\s'\"<>)]*",
    re.I,
)
# A secret-looking name, also inside a longer one (`FOO_API_KEY`, `DATAHUB_GMS_TOKEN`), then `=` or `:` and its value;
# or the name, a space and a value that looks like a credential (8+ characters with a digit), as in `api-key <uuid>`.
_NAME = (
    r"(?<![A-Za-z0-9])(?:api[\s_-]?key|access[_-]?token|refresh[_-]?token|token|secret|client[_-]?secret"
    r"|password|passwd)"
)
_NAMED = re.compile(
    rf"({_NAME}[\"']?\s*[=:]\s*|(?<![A-Za-z0-9])(?:key|auth)\s*=\s*)([\"']?)[^\s\"'&,;)]+",
    re.I,
)
_NAMED_SPACE = re.compile(
    rf"({_NAME}\s+)(?=[^\s\"'&,;)]*\d)[^\s\"'&,;)]{{8,}}",
    re.I,
)
_BEARER = re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]{6,}", re.I)
_SK = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
# A known credential prefix (GitHub, GitLab, Hugging Face, Slack), at any length, and an AWS access key id.
_PREFIXED = re.compile(
    r"(?<![A-Za-z0-9])(?:(?:gh[pousr]_|github_pat_|glpat-|hf_|xox[a-z]-)[A-Za-z0-9_-]{8,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9]))"
)
_LONG = re.compile(r"(?<![\w/+-])[A-Za-z0-9+/_-]{32,}={0,2}(?![\w/+-])")
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)
# A word of a snake_case or kebab-case name: lowercase, Capitalized or UPPER letters, digits, or a short
# version-like mix (`v2`, `28d`).
_WORD = re.compile(r"[a-z]+|[A-Z][a-z]*|[A-Z]+|\d+|[a-z]{1,3}\d{1,3}|\d{1,3}[a-z]{1,3}")
# camelCase or PascalCase: words of a capital and lowercase letters.
_CAMEL = re.compile(r"[a-z]*(?:[A-Z][a-z]+)+")
MASK = "***"


def _plain_word(token: str) -> bool:
    """Letters only, read as words: all lowercase, all UPPER, or camelCase words of 4 letters on average."""
    if not token.isalpha():
        return False
    if token.islower() or token.isupper():
        return True
    if not _CAMEL.fullmatch(token):
        return False
    words = re.findall(r"[A-Z]?[a-z]+", token)
    return len(token) / len(words) >= 4


def _secret_like(token: str) -> bool:
    """A long run of token characters that reads as a secret. Only a UUID, a snake_case or kebab-case name
    (`monthly_active_users_rolling_28_day_window`) and a long plain word stay; base64, hex, digits, random letters
    and mixes of letters and digits go."""
    if "+" in token or "/" in token or token.endswith("="):
        return True
    if _UUID.fullmatch(token):
        return False
    words = re.split(r"[_-]+", token.strip("_-"))
    if len(words) > 1:
        return not (
            all(len(w) <= 24 and _WORD.fullmatch(w) for w in words)
            and any(len(w) >= 2 and w.isalpha() for w in words)
        )
    return not _plain_word(words[0])


def redact(text: str) -> str:
    """Error text with no secrets in it and no source locations, for anything ctx shows or keeps of a cause."""
    s = _URL.sub(lambda m: m[1] + m[2], text)
    s = _NAMED.sub(lambda m: f"{m[1]}{m[2]}{MASK}{m[2]}", s)
    s = _NAMED_SPACE.sub(lambda m: f"{m[1]}{MASK}", s)
    s = _BEARER.sub(lambda m: f"{m[1]} {MASK}", s)
    for pattern in (_SK, _JWT, _PREFIXED):
        s = pattern.sub(MASK, s)
    s = _LONG.sub(lambda m: MASK if _secret_like(m[0]) else m[0], s)
    return _WHERE.sub("", s)


def cause_of(t: dict) -> str:
    """Why an errored try gave no grade, as the harness said it, redacted: every place a cause is shown or kept
    (the comment, its heading, verdicts.json, --json, annotations) takes it from here."""
    return (
        one_line(redact(str(t.get("error") or "")))
        or f"no grade (result {t.get('result') or 'missing'})"
    )


_EXC = re.compile(r"^[\w.]*(?:Error|Exception|Timeout|Exit)\w*:\s*")
_STATUS = re.compile(
    r"^(?P<who>.+?) (?:returned|answered) (?:HTTP )?(?P<code>\d{3})\b(?::\s*(?P<what>.*))?$"
)


def short_cause(cause: str) -> str:
    """An error as a heading: without the exception's type and place, and a service's status in a few words
    (`GatewayError: LLM gateway returned 502: LLM gateway is unavailable` is `LLM gateway unavailable (502)`)."""
    s = _EXC.sub("", one_line(redact(cause), 300)).strip().rstrip(".")
    m = _STATUS.match(s)
    if m:
        who, code, what = m["who"], m["code"], m["what"] or ""
        down = re.match(
            rf"(?:the )?{re.escape(who)} is (?:temporarily )?([^.;:]{{1,40}})",
            what,
            re.I,
        )
        return f"{who} {down[1].strip()} ({code})" if down else f"{who} returned {code}"
    return (s if len(s) <= 80 else s[:79].rstrip() + "…") or "errored"


def causes(tries: list[dict]) -> list[dict]:
    """The errored tries' causes, most frequent first: [{"cause", "tries"}]."""
    count: dict[str, int] = {}
    for t in tries:
        if not graded(t):
            c = cause_of(t)
            count[c] = count.get(c, 0) + 1
    return [
        {"cause": c, "tries": n}
        for c, n in sorted(count.items(), key=lambda x: (-x[1], x[0]))
    ]


# ---------------------------------------------------------------- SQL expressions
def normalize(sql: str) -> str:
    """Lowercase, no comments, no qualifiers (`db.mau` is `mau`), single spaces, no spaces around punctuation."""
    s = re.sub(r"--[^\n]*", " ", sql).lower()
    s = re.sub(r"\b[a-z_][a-z0-9_$]*\.(?=[a-z_\"])", "", s)
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"\s*([(),=<>+\-*/])\s*", r"\1", s)
    return s.strip().rstrip(";").strip()


def expressions(text: str) -> set[str]:
    """Compound SQL expressions in a line of guidance: function calls, and predicates from SQL lines. A bare
    column name is dropped: it matches every eval on the table, so it says nothing about this change."""
    spans = re.findall(r"`([^`]+)`", text)
    if (
        not spans
        and re.search(r"[=(]", text)
        and not re.search(r"[a-z]{3,} [a-z]{3,} [a-z]{3,}", text)
    ):
        spans = [text]  # a line of a SQL example, not prose
    out = set()
    for span in spans:
        n = normalize(LEADING.sub("", span.strip()))
        if not n or re.fullmatch(r"[a-z0-9_\"]+", n):
            continue
        out.add(n)
        out.update(normalize(c) for c in CALL.findall(n))
    return out


def diff_expressions(diff: str) -> tuple[set[str], set[str]]:
    """(added, removed) expressions from a unified diff of the changed pages; ones on both sides cancel."""
    added, removed = set(), set()
    for line in diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added |= expressions(line[1:])
        elif line.startswith("-"):
            removed |= expressions(line[1:])
    both = added & removed
    return added - both, removed - both


def contains(sql: str, exprs: set[str]) -> set[str]:
    n = normalize(sql)
    return {e for e in exprs if e in n}


def sql_blocks(text: str) -> list[str]:
    """The answer's SQL blocks, in the order it gives them: fences that start with WITH or SELECT, untagged or
    tagged with anything but a known non-SQL language (so `sql` and a dialect such as `snowflake` count)."""
    return [
        b.strip()
        for lang, b in FENCE.findall(text or "")
        if (lang.split() or [""])[0].lower() not in NOT_SQL
        and STARTS_SQL.match(LEADING_COMMENTS.sub("", b, 1))
    ]


def substantive(sql: str) -> bool:
    """A query that reads a table and is more than a peek at its rows (`SELECT 1` and `SELECT * FROM t LIMIT 5` are
    not)."""
    body = re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S).strip()
    return bool(READS_TABLE.search(FROM_IN_CALL.sub(" ", body))) and not PEEK.fullmatch(
        body
    )


def answer_sql(text: str) -> str:
    """The query an answer leads with, which a grader judges as its primary one: its first SQL block with substance,
    else its first SQL block. A later block is a cross-check or an optional variant, and can be longer or read
    another table."""
    blocks = sql_blocks(text)
    return next((b for b in blocks if substantive(b)), next(iter(blocks), ""))


def more_queries(t: dict) -> str:
    """A note when a try's answer holds more queries with substance than the one the comment shows (the first)."""
    blocks = [b for b in sql_blocks(str(t.get("answer") or "")) if substantive(b)]
    if len(blocks) < 2 or normalize(blocks[0]) != normalize(str(t.get("sql") or "")):
        return ""
    return (
        f"The answer has {len(blocks)} queries; the first, the one it leads with, is shown. "
        "Read the whole answer in the run's results."
    )


# ---------------------------------------------------------------- eval health
def health(meta: dict, tries: list[dict]) -> list[str]:
    flags = []
    if meta.get("tier") == "candidate":
        flags.append("candidate eval")
    # The owners a deploy gives it: its own, else CODEOWNERS' (§7.8). A meta without them (a plugin's) is read as written.
    owners = meta.get("effective_owners")
    if owners is None:
        owners = [
            o
            for o in meta.get("owners") or []
            if not codeowners.placeholder_entry(str(o))
        ]
    if not owners:
        flags.append("no owner")
    if drifts_with_data(meta):
        flags.append("no snapshot date, so answers can drift with the data")
    # None: ctx's standard rubric. "" is `judge: none` (§5.1), which has no rubric to call default.
    raw = meta.get("guidelines")
    g = re.sub(r"\s+", " ", str(raw or "").lower())
    if raw is None or (raw != "" and not g) or (GENERIC in g and len(g) < 600):
        flags.append("default grading guidelines")
    shapes = {t["shape"] for t in tries if t.get("result") == "PASS" and t.get("shape")}
    if len(shapes) >= 2:
        flags.append(
            f"{len(shapes)} different {'answers' if graded_on_answer(meta) else 'queries'} passed"
        )
    graded: dict[str, set] = {}
    for t in tries:
        if t.get("sql") and t.get("result") in ("PASS", "FAIL"):
            graded.setdefault(normalize(t["sql"]), set()).add(t["result"])
    if any(len(v) == 2 for v in graded.values()):
        flags.append("grader gave the same query different grades")
    # Listed with the eval, even when its row folds into "same as main"; it never blocks (blocks_merge).
    if agent_fields(meta, tries)["graded_with"]:
        flags.append("graded with another agent than its own")
    return flags


def blocks_merge(flags: list[str]) -> bool:
    """A candidate or ownerless eval informs; it never blocks. An owner from CODEOWNERS counts, so a locked eval
    CODEOWNERS gives an owner blocks; a candidate never does."""
    return not any(f in ("candidate eval", "no owner") for f in flags)


# Outcomes that give the PR no result for an eval; a blocking eval's makes the run inconclusive.
MISSING_OUTCOMES = ("unclear", "didn't run", "errored")
# Outcomes a blocking eval fails or holds up the PR with: the comment says why it blocks.
BLOCKING_OUTCOMES = ("got worse", *MISSING_OUTCOMES)


def blocks_why(meta: dict) -> str:
    """Why an eval blocks, for the PR comment: its tier and its owner, and where the owner came from (`owners` or
    CODEOWNERS), e.g. `locked; owner @org/team from CODEOWNERS`. Empty when it names no owner."""
    owners = list(meta.get("effective_owners") or [])
    if not owners:
        return ""
    shown = ", ".join(owners[:2]) + (
        f" and {len(owners) - 2} more" if len(owners) > 2 else ""
    )
    where = "CODEOWNERS" if meta.get("owners_from_codeowners") else "its owners"
    return f"{meta.get('tier') or 'locked'}; {'owner' if len(owners) == 1 else 'owners'} {shown} from {where}"


# ---------------------------------------------------------------- verdict per eval
def _rate(ts: list[dict]) -> tuple[int, int]:
    graded = [t for t in ts if t.get("result") in ("PASS", "FAIL")]
    return sum(t["result"] == "PASS" for t in graded), len(graded)


def _majority(p: int, n: int) -> str | None:
    if not n:
        return None
    return (
        "pass"
        if p / n >= PASS_MAJORITY
        else "fail"
        if p / n <= FAIL_MAJORITY
        else "mixed"
    )


SAME_QUERY = "same query as a passing try, graded differently"


def why_failed(t: dict, passing: list[dict]) -> str:
    """The strongest claim the evidence supports about one failed try."""
    sql = normalize(t.get("sql") or "")
    if sql and any(normalize(p.get("sql") or "") == sql for p in passing):
        return SAME_QUERY
    if t.get("shape") and any(p.get("shape") == t["shape"] for p in passing):
        return "same query shape as a passing try"
    if not sql:  # an answer in words (a metadata eval): there is no query to compare
        return "different answer from the passing tries"
    return "different query from the passing tries"


def _settle(side: list[dict], rate: str | None) -> tuple[str | None, bool]:
    """A mixed side whose failed tries all wrote a query that also passed on that side: the grader split, the answer
    didn't, so the side passes."""
    ok = [t for t in side if t.get("result") == "PASS"]
    bad = [t for t in side if t.get("result") == "FAIL"]
    if (
        rate == "mixed"
        and ok
        and bad
        and all(why_failed(t, ok) == SAME_QUERY for t in bad)
    ):
        return "pass", True
    return rate, False


def classify(
    ev: dict, tries: list[dict], added: set, removed: set, changed_in_pr: bool = False
) -> dict:
    """ev: id, question, meta (tier, owners, snapshot_date, stable_source, guidelines), reference (SQL).
    tries: side ('main'|'pr'), round, result, sql, shape, read_page (True/False/None), failed (grader notes)."""
    main = [t for t in tries if t["side"] == "main"]
    pr = [t for t in tries if t["side"] == "pr"]
    (mp, mn), (pp, pn) = _rate(main), _rate(pr)
    (m, m_split), (p, p_split) = (
        _settle(main, _majority(mp, mn)),
        _settle(pr, _majority(pp, pn)),
    )
    retried = any(t.get("round", 1) > 1 for t in tries if graded(t))

    if m is None or p is None:
        # A side with no graded try: errored when it was asked and every try errored, else never asked.
        outcome = (
            "errored"
            if any(ts and not any(graded(t) for t in ts) for ts in (main, pr))
            else "didn't run"
        )
    elif m == "pass" and p == "fail":
        outcome = "got worse"
    elif m == "fail" and p == "pass":
        outcome = "got better"
    elif "mixed" in (m, p):
        outcome = "unclear"
    elif retried:
        outcome = "flaky"
    else:
        outcome = "same"
    passing = [t for t in tries if t.get("result") == "PASS"]
    if outcome in ("got worse", "got better"):
        # Every failed try on the losing side wrote a query that also passed: the grader moved, not the answer.
        lost = [
            t
            for t in (pr if outcome == "got worse" else main)
            if t.get("result") == "FAIL"
        ]
        if lost and all(why_failed(t, passing) == SAME_QUERY for t in lost):
            outcome = "grader split"
    notes = (
        [why_failed(t, passing) for t in tries if t.get("result") == "FAIL"]
        if outcome in ("flaky", "grader split") or m_split or p_split
        else []
    )

    ref = ev.get("reference") or ""
    pr_sql = [t.get("sql") or "" for t in pr]
    main_sql = [t.get("sql") or "" for t in main]
    ref_old, ref_new = contains(ref, removed), contains(ref, added)
    pr_new = set().union(*(contains(s, added) for s in pr_sql)) if pr_sql else set()
    pr_old = set().union(*(contains(s, removed) for s in pr_sql)) if pr_sql else set()
    seen = (
        ref_old
        | ref_new
        | pr_new
        | pr_old
        | set().union(*(contains(s, added | removed) for s in main_sql or [""]))
    )
    # Only a graded try says whether the agent read the page: an errored one never got that far.
    read = [
        t.get("read_page") for t in pr if graded(t) and t.get("read_page") is not None
    ]
    main_shapes = {t.get("shape") for t in main if t.get("shape")}
    pr_shapes = {t.get("shape") for t in pr if t.get("shape")}

    if read and not any(read):
        relevance = "didn't read the page"
    elif ref_old:
        relevance = "expects the old guidance"
    elif seen:
        relevance = "tests the change"
    elif pr_shapes - main_shapes:
        relevance = "answer changed"
    elif any(read):
        # Prose changes carry no SQL expressions to match, so reading the page is the only evidence.
        relevance = "read the changed page"
    else:
        relevance = "doesn't test the change"
    followed = (
        "followed"
        if pr_new and not pr_old
        else "ignored"
        if pr_old and not pr_new
        else None
    )

    flags = health(ev.get("meta") or {}, tries)
    # Fails on both sides, by the same majority as the outcome: nothing got worse, and nothing shows the change works.
    both_fail = relevance == "tests the change" and m == "fail" and p == "fail"
    if both_fail:
        flags.append(BOTH_FAIL)
    if (
        relevance == "expects the old guidance"
        and outcome in ("same", "flaky")
        and p == "pass"
        and pr_new
    ):
        flags.append(
            "accepts both the old and the new guidance, so it can't judge this change"
        )
    return {
        "id": ev["id"],
        "question": ev.get("question") or ev["id"],
        "outcome": outcome,
        "relevance": relevance,
        "followed": followed,
        "ceiling": relevance in ("tests the change", "read the changed page")
        and m == "pass",
        "both_fail": both_fail,
        "on_answer": graded_on_answer(ev.get("meta") or {}),
        "unshown_test": relevance == "didn't read the page" and bool(ref_old | ref_new),
        "main": (mp, mn),
        "pr": (pp, pn),
        "notes": notes,
        "flags": flags,
        "blocks": blocks_merge(flags),
        "blocks_why": blocks_why(ev.get("meta") or {}),
        "changed_in_pr": changed_in_pr,
        "errors": {
            "main": sum(not graded(t) for t in main),
            "pr": sum(not graded(t) for t in pr),
            "causes": causes(tries),
        },
        "ref_old": sorted(ref_old),
        "pr_new": sorted(pr_new),
        # Each judge item's result per side, from the try that stands for the side (§5.5).
        "items": {
            side: list((representative(tries, side) or {}).get("items") or [])
            for side in ("main", "pr")
        },
        "tries": tries,
        **agent_fields(ev.get("meta") or {}, tries),
    }


# The agent DataHub's eval tooling answers every eval as unless told otherwise (its Context eval runner).
EVAL_RUNNER = "urn:li:aiAgent:context-docs-eval-runner"


def agent_fields(meta: dict, tries: list[dict]) -> dict:
    """`target_agent`: the agent the eval is written for (its `target_agent`), or None. `graded_with`: the agent a
    harness says answered a try instead of the eval's own (`Turn.answered_as`, set only then), so the result does not
    measure that agent; None when no harness said so. Set even when the repo names no agent: the eval DataHub holds
    may name one the YAML does not."""
    raw = meta.get("target_agent")
    target = raw if isinstance(raw, str) and raw else None
    others = sorted(
        {
            t["answered_as"]
            for t in tries
            if isinstance(t.get("answered_as"), str)
            and t["answered_as"]
            and t["answered_as"] != target
        }
    )
    return {"target_agent": target, "graded_with": others[0] if others else None}


def agent_caveat(r: dict) -> str:
    """The note on an eval graded with another agent than its own; "" otherwise."""
    if not r.get("graded_with"):
        return ""
    who = (
        "the base eval runner"
        if r["graded_with"] == EVAL_RUNNER
        else f"`{r['graded_with']}`"
    )
    whose = (
        f"its agent `{r['target_agent']}`"
        if r.get("target_agent")
        else "the agent it is written for"
    )
    return f"graded with {who}, not {whose}: the result here can differ from runs that use that agent"


# ---------------------------------------------------------------- the PR's verdict
def verdict(rows: list[dict]) -> dict:
    """The PR's verdict over the evals that gave a result (`_decide`), and what errored (`errored`).

    An errored eval (a side's every try errored) is no evidence either way: a candidate's is left out of the
    verdict, and a blocking one's holds the run at Inconclusive, as one that didn't run does. When every eval
    errored, nothing was compared: the run is Inconclusive (exit 4) and the heading names the cause.
    """
    err = [r for r in rows if r["outcome"] == "errored"]
    if not err:
        return {**_decide(rows, len(rows)), "errored": None}
    tries = [t for r in err for t in r["tries"]]
    why = causes(tries)
    errored = {
        "evals": len(err),
        "of": len(rows),
        "tries": sum(c["tries"] for c in why),
        "causes": why,
        "heading": short_cause(why[0]["cause"]) if why else "errored",
        "all": len(err) == len(rows),
        "line": _errored_line(err, len(rows), why),
    }
    if errored["all"]:
        every = "The question" if len(rows) == 1 else f"All {len(rows)} questions"
        return {
            "status": "neutral",
            "safe": (
                "Inconclusive",
                f"**Couldn't check.** {every} errored instead of giving a graded answer, so this run says nothing "
                "about this change. Re-run ctx test once the cause is fixed.",
            ),
            "helps": (errored["heading"], errored["line"]),
            "errored": errored,
        }
    ran = [r for r in rows if r["outcome"] != "errored" or r["blocks"]]
    v = _decide(ran, len(rows), [r for r in err if not r["blocks"]])
    # What errored was not checked: the run can't call the PR safe to merge, only that nothing that ran got worse.
    if v["status"] == "success":
        v["status"] = "neutral"
        v["safe"] = (
            v["safe"][0],
            v["safe"][1].replace(
                "**Safe to merge.**", "**Nothing that ran got worse.**"
            ),
        )
    return {**v, "errored": errored}


def _errored_line(err: list[dict], total: int, why: list[dict]) -> str:
    """How many evals errored, and why: the most frequent cause, then the other causes' tries. When every eval
    errored the safe line has said so, and this is the cause alone."""
    k = len(err)
    if k == total:
        head = "**Cause:**"
    elif any(r["blocks"] for r in err):
        head = (
            f"**{k} of {plural(total, 'question')} errored**, and a blocking eval that errored makes this run "
            "inconclusive. Cause:"
        )
    else:
        head = (
            f"**{k} of {plural(total, 'question')} errored**, so {'it is' if k == 1 else 'they are'} left out of "
            "this verdict. Cause:"
        )
    if not why:
        return f"{head} the harness gave no grade and no error."
    n = sum(c["tries"] for c in why)
    top, rest = why[0], n - why[0]["tries"]
    other = (
        f"; 1 other: “{why[1]['cause']}”"
        if rest == 1
        else f"; {rest} with other errors"
        if rest
        else ""
    )
    return f"{head} “{top['cause']}” ({top['tries']} of {plural(n, 'errored try', 'errored tries')}{other})."


def _decide(rows: list[dict], total: int, errored: list[dict] | None = None) -> dict:
    """The PR's verdict: `safe` (the heading's first word and the first summary line), `helps` (the heading's second
    part and the second line) and the check's status.

    An eval *fails on both sides* when it tests the change, ran, and its majority is fail on main and with this PR.
    Such an eval shows nothing about the change, so the comment never says "Safe to merge" while one exists.
    Earlier rows win:

    | The run                                    | safe line                                  | helps heading                                |
    |--------------------------------------------|--------------------------------------------|----------------------------------------------|
    | a blocking eval got worse                  | Fail · Not safe yet                        | as below                                     |
    | a candidate eval got worse                 | Pass · Probably safe                       | as below                                     |
    | a blocking eval didn't run or was unclear  | Inconclusive · Needs a look                | as below                                     |
    | a candidate eval didn't run or was unclear | Pass · Probably safe                       | as below                                     |
    | every eval testing it fails on both sides, | Pass · Nothing got worse, but that is all  | fails with and without this change           |
    |   none got better or expects the old guide |                                            |                                              |
    | some evals testing it fail on both sides   | Pass · Nothing got worse, but “Q” fails…   | no change in results (k of n questions … (*) |
    |   (or all, beside one better or old guide) |                                            |                                              |
    | an eval got better                         | Pass · Safe to merge, no question worse    | helps                                        |
    | every eval fails on both sides, whether or | Pass · Nothing got worse, but all fail     | fails with and without this change           |
    |   not it tests the change                  |                                            |                                              |
    | otherwise                                  | Pass · Safe to merge, the same result      | tested, already correct on main, …           |

    Unless the verdict is Fail, an eval that got worse, or was unclear with no larger share of passing tries with
    this PR, then takes the heading's second part (`_moved`): “1 question unclear: fewer passing tries with this
    PR”, “1 question worse with this PR, 1 unclear”. The summary lines stay as above.

    (*) Unless an eval got better (`helps`) or expects the old guidance (`eval disagrees with this change`): those
    say more about the change, and the safe line names the evals failing on both sides (the first 3, then how many
    more). An eval that didn't run doesn't count among those testing the change (the n above). The Fail, Probably
    safe and Needs a look lines don't name them; the heading's count does, or, when the heading says helps or eval
    disagrees, the attention list.

    The status is the check run's conclusion in verdicts.json. `failure` matches exit 1; `neutral` and `success` both
    exit 0, and the Actions job's exit code is what GitHub shows, so neutral has no visible effect there.
    """
    worse = [r for r in rows if r["outcome"] == "got worse"]
    blocking = [r for r in worse if r["blocks"]]
    unsure = [r for r in rows if r["outcome"] in MISSING_OUTCOMES and r["blocks"]]
    unsure_drafts = [
        r for r in rows if r["outcome"] in MISSING_OUTCOMES and not r["blocks"]
    ]
    better = [r for r in rows if r["outcome"] == "got better"]
    old = [r for r in rows if r["relevance"] == "expects the old guidance"]
    testing = _testing(rows)
    changed = [r for r in rows if r["relevance"] == "answer changed" and r["pr"][0]]
    read = [r for r in rows if r["relevance"] == "read the changed page"]
    # Evals that test the change and failed on main and with this PR: nothing got worse, nothing was shown.
    dead = [r for r in testing if r.get("both_fail")]
    untested = bool(testing) and len(dead) == len(testing)
    # Every eval failed on both sides, whether or not it tests the change: the run shows nothing, so never "Safe".
    all_fail = bool(rows) and all(
        _majority(*_counts(r.get("main"))) == _majority(*_counts(r.get("pr"))) == "fail"
        for r in rows
    )
    q = plural(total, "question")

    # The first word of each is the verdict the guide's table lists: Pass, Fail or Inconclusive.
    if blocking:
        safe = (
            "Fail",
            f"**Not safe yet.** {len(blocking)} of {q} got worse with this PR.",
        )
        status = "failure"
    elif worse:
        safe = (
            "Pass",
            f"**Probably safe.** {plural(len(worse), 'candidate eval')} got worse; candidate evals don't block.",
        )
        status = "neutral"
    elif unsure:
        safe = (
            "Inconclusive",
            f"**Needs a look.** {_unsure(unsure, total)}; re-run or check the queries below.",
        )
        status = "neutral"
    elif unsure_drafts:
        safe = (
            "Pass",
            f"**Probably safe.** No eval got worse; {_unsure(unsure_drafts)}, and candidate evals don't block.",
        )
        status = "neutral"
    elif untested and not (better or old):
        safe = (
            "Pass",
            "**Nothing got worse,** but that is all this run shows about this change.",
        )
        status = "neutral"
    elif dead:
        one = len(dead) == 1
        safe = (
            "Pass",
            f"**Nothing got worse, but {_names(dead)} {'fails' if one else 'fail'} on main and with this PR.** "
            f"This change doesn't make {'it' if one else 'them'} pass; look at the {'eval' if one else 'evals'} "
            "or the page.",
        )
        status = "neutral"
    elif better:
        same = len(rows) - len(better)
        safe = (
            "Pass",
            "**Safe to merge.** No question got worse with this PR"
            + (f"; {same} got the same result as on main." if same else "."),
        )
        status = "success"
    elif all_fail:
        n = len(rows)
        who = (
            "the question fails"
            if n == 1
            else "both questions fail"
            if n == 2
            else f"all {n} questions fail"
        )
        safe = (
            "Pass",
            f"**Nothing got worse,** but {who} on main and with this PR, so this run can't show what the change does.",
        )
        status = "success"
    else:
        safe = (
            "Pass",
            f"**Safe to merge.** {_every(len(rows))} the same result with this PR as on main.",
        )
        status = "success"

    if better:
        helps = (
            "Helps",
            f"**Helps.** {plural(len(better), 'question')} got better with this PR.",
        )
    elif old:
        status = "neutral" if status == "success" else status
        names = ", ".join(f"“{r['question']}”" for r in old)
        helps = (
            "Eval disagrees with this change",
            f"**Can't tell if it helps.** {names} expects the guidance this PR replaces. Your call: if this PR is "
            f"right, that eval's {_reference(old)} needs the same fix.",
        )
    elif untested:
        k = len(testing)
        helps = (
            "Fails with and without this change",
            f"**Can't tell if it helps.** {'The question that tests' if k == 1 else f'All {k} questions that test'} "
            f"this change {'fails' if k == 1 else 'fail'} on main and with this PR, so {'it' if k == 1 else 'they'} "
            "can't show whether the change works. Find out why before reading this as tested: are the tables "
            f"{'it asks' if k == 1 else 'they ask'} about in DataHub, and is the eval's reference right?",
        )
    elif dead:
        k, d = len(testing), len(dead)
        # What it means for the merge first: nothing moved, or only that these fail on main too.
        still = all(r["outcome"] in ("same", "grader split", "flaky") for r in rows)
        helps = (
            ("No change in results (" if still else "")
            + f"{d} of {plural(k, 'question')} {'fails' if d == 1 else 'fail'} on main too"
            + (")" if still else ""),
            _others(testing),
        )
    elif testing and all(r["ceiling"] for r in testing):
        helps = (
            "Already correct on main",
            f"**Couldn't show a benefit.** {plural(len(testing), 'question tests', 'questions test')} this change, "
            f"and the agent already answered {'it' if len(testing) == 1 else 'them'} correctly on main.",
        )
    elif testing:
        helps = (
            "Tested",
            f"**Tested.** {plural(len(testing), 'question tests', 'questions test')} this change; see below.",
        )
    elif changed:
        helps = (
            "Changes answers",
            f"**Changes answers, still correct.** {plural(len(changed), 'question')} got a different "
            f"{_kind(changed)} that still passes.",
        )
    elif read and all(r["ceiling"] for r in read):
        helps = (
            "Already correct on main",
            f"**Couldn't show a benefit.** {plural(len(read), 'question')} read the changed page, and the agent "
            f"already answered {'it' if len(read) == 1 else 'them'} correctly on main.",
        )
    elif read:
        helps = (
            "Read the change",
            f"**No benefit shown.** {plural(len(read), 'question')} read the changed page; none got better.",
        )
    elif any(r["unshown_test"] for r in rows):
        k = sum(r["unshown_test"] for r in rows)
        helps = (
            "Benefit not measured",
            f"**Benefit not measured.** {plural(k, 'question tests', 'questions test')} this change, but the agent "
            f"was never shown the changed page for {'it' if k == 1 else 'them'}: retrieval returned other documents.",
        )
    elif lost := [
        r
        for r in rows
        if r["relevance"] == "answer changed" and r["outcome"] != "didn't run"
    ]:
        # A different query with this PR that no longer passes: the change moved the answer, the wrong way.
        helps = (
            "Changes answers",
            f"**Changes answers.** {plural(len(lost), 'question')} got a different {_kind(lost)} with this PR "
            "that doesn't pass; see below.",
        )
    elif idle := [
        r
        for r in [*rows, *(errored or [])]
        if r["relevance"] == "tests the change"
        and r["outcome"] in ("didn't run", "errored")
    ]:
        # Left out of the verdict, an errored eval that tests the change still says why the benefit is unknown.
        k = len(idle)
        did = (
            "errored" if all(r["outcome"] == "errored" for r in idle) else "didn't run"
        )
        why = next(
            (cause_of(t) for r in idle for t in r["tries"] if t.get("error")),
            "",
        )
        helps = (
            "Benefit not measured",
            f"**Benefit not measured.** {plural(k, 'question tests', 'questions test')} this change but "
            f"{did}, so this run can't show whether it helps. "
            + (f"The first error: “{why}”" if why else "The run details say why.")
            + " Fix that and re-run ctx test.",
        )
    else:
        ran = [r for r in rows if r["outcome"] != "didn't run"]
        n = len(ran)
        helps = (
            "Benefit not measured",
            f"**Benefit not measured.** {'The question' if n == 1 else f'The {n} questions'} that ran didn't use "
            f"what this PR changes, so {'it' if n == 1 else 'they'} can't show whether it helps. To measure it, "
            "add an eval in this PR whose reference needs the new guidance."
            if n
            else "**Benefit not measured.** No question gave a result.",
        )
    if all_fail and not (old or untested):
        helps = (
            "Fails with and without this change",
            "**Can't tell if it helps.** No question passes on either side, so this run can't show whether the "
            "change works. Find out why before reading this as tested: are the tables they ask about in DataHub, "
            "and is each eval's reference right?",
        )
    # The heading never reads as fine while an eval did worse on some tries: it names that movement instead.
    if safe[0] != "Fail" and (
        moved := _moved(worse, [r for r in rows if r["outcome"] == "unclear"])
    ):
        helps = (moved, helps[1])
    return {"status": status, "safe": safe, "helps": helps}


def _counts(side: object) -> tuple[int, int]:
    """A side's (passing, graded) tries; (0, 0) when the row has none."""
    return side if isinstance(side, tuple) and len(side) == 2 else (0, 0)


def _share(side: object) -> float:
    p, n = _counts(side)
    return p / n if n else 0.0


def _moved(worse: list[dict], unclear: list[dict]) -> str:
    """The heading's second part while an eval got worse, or was unclear with no more passing tries with this PR than
    on main: “1 question unclear: fewer passing tries with this PR”. Empty when none did."""
    down = [r for r in unclear if _share(r.get("pr")) <= _share(r.get("main"))]
    if worse:
        return f"{plural(len(worse), 'question')} worse with this PR" + (
            f", {len(down)} unclear" if down else ""
        )
    if not down:
        return ""
    fewer = all(_share(r.get("pr")) < _share(r.get("main")) for r in down)
    return f"{plural(len(down), 'question')} unclear: {'fewer' if fewer else 'no more'} passing tries with this PR"


def _testing(rows: list[dict]) -> list[dict]:
    """The evals that ran and test this change. Reading the changed page alone does not count."""
    return [
        r
        for r in rows
        if r["relevance"] == "tests the change"
        and r["outcome"] not in ("didn't run", "errored")
    ]


def _names(rows: list[dict], cap: int = 3) -> str:
    """The evals' questions, quoted, as a list in words: “a”, “b” and “c”; past the cap, “a”, “b”, “c” and 2 more."""
    q = [f"“{r['question']}”" for r in rows]
    if len(q) > cap:
        return f"{', '.join(q[:cap])} and {len(q) - cap} more"
    return q[0] if len(q) == 1 else f"{', '.join(q[:-1])} and {q[-1]}"


def _unsure(rows: list[dict], of: int = 0) -> str:
    """How the evals with no clear result ended: “1 of 3 questions didn't run and 1 gave mixed results”. Without
    `of`, they are candidate evals."""
    idle = sum(r["outcome"] == "didn't run" for r in rows)
    err = sum(r["outcome"] == "errored" for r in rows)
    kinds = [
        (k, word)
        for k, word in (
            (idle, "didn't run"),
            (err, "errored"),
            (len(rows) - idle - err, "gave mixed results"),
        )
        if k
    ]
    (n, first), rest = kinds[0], kinds[1:]
    head = (
        f"{n} of {plural(of, 'question')} {first}"
        if of
        else f"{plural(n, 'candidate eval')} {first}"
    )
    return head + "".join(f" and {k} {word}" for k, word in rest)


def _split(testing: list[dict]) -> tuple[int, int, int]:
    """The evals that test the change and don't fail on both sides, counted as: already correct on main with the
    same result on the PR, got worse, and the rest (those that can still show whether the change works)."""
    others = [r for r in testing if not r.get("both_fail")]
    done = sum(
        r["ceiling"] and r["outcome"] in ("same", "flaky", "grader split")
        for r in others
    )
    worse = sum(r["outcome"] == "got worse" for r in others)
    return done, worse, len(others) - done - worse


def _of_the_others(done: int, worse: int, open_: int) -> str:
    """“of the others, 1 was already correct on main and 1 got worse with this PR; only 1 can show whether it
    works”."""
    parts = (
        [f"{done} {'was' if done == 1 else 'were'} already correct on main"]
        if done
        else []
    )
    parts += [f"{worse} got worse with this PR"] if worse else []
    return f"of the others, {' and '.join(parts)}" + (
        f"; only {open_} can show whether it works" if open_ else ""
    )


def _others(testing: list[dict]) -> str:
    """What the evals that test the change and don't fail on both sides can show: a benefit, unless they were
    already correct on main and stayed so, or got worse."""
    done, worse, n_open = _split(testing)
    if not n_open and not worse:
        return (
            "**Couldn't show a benefit.** "
            + (
                "The other question tests this change and was already correct on main"
                if done == 1
                else f"The other {done} questions test this change and were already correct on main"
            )
            + ", so this run shows no benefit either."
        )
    if not done and not worse:
        who = (
            "the other question that tests this change"
            if n_open == 1
            else f"the other {n_open} questions that test this change"
        )
        return f"**Partly tested.** Only {who} can show whether it works; see below."
    text = _of_the_others(done, worse, n_open)
    return f"**Partly tested.** {text[0].upper()}{text[1:]}; see below."


def _kind(rows: list[dict]) -> str:
    """What the evals' answers are, by their kind: a query, an answer in words, or either."""
    answers = {bool(r.get("on_answer")) for r in rows}
    return (
        "query or answer"
        if len(answers) > 1
        else "answer"
        if answers == {True}
        else "query"
    )


def _reference(rows: list[dict]) -> str:
    """What the evals' reference is, by their grading: a query, an answer in words, or either."""
    answers = {bool(r.get("on_answer")) for r in rows}
    return (
        "reference"
        if len(answers) > 1
        else "reference answer"
        if answers == {True}
        else "reference query"
    )


# ---------------------------------------------------------------- the comment
def _cell(p: int, n: int, errors: int = 0) -> str:
    if not n:
        return "Errored" if errors else "Didn't run"
    word = (
        "Pass"
        if p / n >= PASS_MAJORITY
        else "Fail"
        if p / n <= FAIL_MAJORITY
        else "Mixed"
    )
    return word if n == 1 else f"{word} ({p} of {n})"


RELEVANCE = {
    "didn't read the page": "the agent was never shown the changed page",
    "expects the old guidance": "**eval expects the old guidance**",
    "tests the change": "tests this change",
    "answer changed": "different query with this PR",
    "read the changed page": "read the changed page",
    "doesn't test the change": "doesn't test this change",
}


def _side_cell(r: dict, side: str) -> str:
    p, n = r[side]
    return _cell(p, n, (r.get("errors") or {}).get(side, 0))


def _every(n: int) -> str:
    return (
        "The question gets"
        if n == 1
        else "Both questions get"
        if n == 2
        else f"All {n} questions get"
    )


def _quote(text: str, limit: int = 320) -> str:
    """A grader note as one line: links reduced to their text, cut at a sentence end within the limit."""
    one = re.sub(
        r"\[([^\]]+)\]\((?:[^()]|\([^()]*\))*\)", r"\1", text
    )  # URNs nest parentheses
    one = re.sub(r"\s+", " ", one.replace("**", "").replace("`", "")).strip()
    if len(one) <= limit:
        return one
    cut = one[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip() + "…"


def _sql(title: str, t: dict) -> list[str]:
    shown, note = _clip(
        clean(str(t.get("sql") or "").strip()) or "-- no SQL in the answer"
    )
    f = fence(shown)
    return [
        f"<details><summary>{title}</summary>",
        "",
        f"{f}sql",
        shown,
        f,
        *(line for n in (note, more_queries(t)) if n for line in (f"*{n}*", "")),
        "</details>",
        "",
    ]


# The outcomes whose tries the comment explains, with a failed and a passing query.
EXPLAINED = ("flaky", "grader split", "got worse", "got better", "unclear")


def _failed_first(r: dict) -> list[dict]:
    """The failed tries, the side that moved first: this PR's for an eval that got worse or is unclear, main's
    otherwise (the failures this PR fixed)."""
    first = "pr" if r["outcome"] in ("got worse", "unclear") else "main"
    failed = [t for t in r["tries"] if t.get("result") == "FAIL"]
    return sorted(failed, key=lambda t: t["side"] != first)


def _explained(r: dict) -> list[dict]:
    """The tries whose query the explanation shows: the first failed one (of the side that moved) and the first
    passing one with SQL."""
    if r["outcome"] not in EXPLAINED:
        return []
    failed = [t for t in _failed_first(r) if t.get("sql")][:1]
    passing = [t for t in r["tries"] if t.get("result") == "PASS" and t.get("sql")][:1]
    return failed + passing


def _explain(r: dict) -> list[str]:
    """The tries of an eval whose sides disagreed at some point, and what the failed tries show."""
    L = ["| Try | main | this PR |", "|---|---|---|"]
    by = {
        s: sorted(
            (t for t in r["tries"] if t["side"] == s), key=lambda t: t.get("round", 1)
        )
        for s in ("main", "pr")
    }

    def fmt(ts: list[dict]) -> str:
        return (
            " · ".join(
                "Pass"
                if t.get("result") == "PASS"
                else "Fail"
                if t.get("result") == "FAIL"
                else "Error"
                for t in ts
            )
            or "-"
        )

    first = {s: [t for t in by[s] if t.get("round", 1) == 1] for s in by}
    later = {s: [t for t in by[s] if t.get("round", 1) > 1] for s in by}
    L.append(f"| First | {fmt(first['main'])} | {fmt(first['pr'])} |")
    if later["main"] or later["pr"]:
        L.append(f"| Retries | {fmt(later['main'])} | {fmt(later['pr'])} |")
    L.append("")
    passing = [t for t in r["tries"] if t.get("result") == "PASS"]
    # Each distinct failure once (side, why, grader's notes), the side that moved first; at most two.
    seen: set[tuple] = set()
    for t in _failed_first(r):
        key = (t["side"], why_failed(t, passing), tuple(t.get("failed") or [])[:2])
        if key in seen:
            continue
        seen.add(key)
        if len(seen) > 2:
            break
        side = "this PR" if t["side"] == "pr" else "main"
        L.append(f"- Failed try ({side}): {why_failed(t, passing)}.")
        for note in (t.get("failed") or [])[:2]:
            L.append(f"  Grader: “{html_line(_quote(note))}”")
    if r["relevance"] == "doesn't test the change":
        L.append(
            "- The question doesn't use what this PR changes, so the change can't explain the difference."
        )
    L.append("")
    for t in _explained(r):
        L += _sql(
            f"{'Failed' if t.get('result') == 'FAIL' else 'Passing'} query "
            f"({'this PR' if t['side'] == 'pr' else 'main'})",
            t,
        )
    return L


def _references(rows: list[dict]) -> list[str]:
    """What the references are, when an eval graded on its answer ran: a harness's wording may assume queries."""
    answers = sum(bool(r.get("on_answer")) for r in rows)
    if not answers:
        return []
    if answers == len(rows):
        return [
            f"- {'The eval is' if answers == 1 else 'These evals are'} graded on the answer, against "
            f"{'its' if answers == 1 else 'their'} reference answer in words, not a query."
        ]
    queries = len(rows) - answers
    return [
        f"- {plural(queries, 'eval is', 'evals are')} graded against a reference query, "
        f"{plural(answers, 'eval', 'evals')} against a reference answer in words."
    ]


def _retries(n: int) -> str:
    if not n:
        return "- If the two sides disagree, neither is retried (`--flip-attempts 0`), so one try decides."
    return f"- If the two sides disagree, each side is retried {plural(n, 'more time')} and the majority decides."


# How the comment describes who asked and who graded; a harness supplies its own (plugins.EvalHarness.words).
WORDS = {
    "asks": "Asks each question twice",
    "grades": "Each answer is graded against the eval's reference.",
    "repo_evals": "same harness and grader",
}


TITLE = "## ctx test report"
# The footer's first words: `ctx test` puts the static tests' result in front of them.
FOOTER = "<sub>Commit "
# How long a question is in the table; the details give it whole.
QUESTION_CHARS = 70
# Outcomes that read the same as main: their rows fold into one line under the table.
SAME = ("same", "flaky", "grader split")
# The table's order: worse, errored (or didn't run), unclear, better, then same results worth a look, then the rest.
ROW_ORDER = {
    "got worse": 0,
    "errored": 1,
    "didn't run": 1,
    "unclear": 2,
    "got better": 3,
}
LABEL = {
    "got worse": "❌ Worse",
    "errored": "❌ Errored",
    "didn't run": "⚠️ Didn't run",
    "unclear": "⚠️ Unclear",
    "got better": "✅ Better",
    "same": "➖ Same",
    "flaky": "➖ Same after retries",
    "grader split": "➖ Grader split",
}


def headline(rows: list[dict], v: dict) -> str:
    """The heading's verdict phrase: an emoji and a few words, from the verdict word (Pass, Fail, Inconclusive) and
    the summary line under it. Unless the verdict is Fail, an eval that did worse is named after it, so the heading
    never reads as fine while the table shows one (`⚠️ Probably safe · 1 question unclear`)."""
    errored = v.get("errored") or {}
    word, line = v["safe"]
    if word == "Fail":
        return "❌ Got worse"
    if errored.get("all"):
        return f"⚠️ Inconclusive: {html_line(errored.get('heading') or 'errored')}"
    if word == "Inconclusive":
        phrase = "⚠️ Inconclusive"
    elif v["helps"][0] == "Eval disagrees with this change":
        phrase = "⚠️ An eval expects the old guidance"
    elif line.startswith("**Safe to merge.**") and v.get("status") == "success":
        phrase = "✅ Safe to merge"
    elif line.startswith("**Probably safe.**"):
        phrase = "⚠️ Probably safe"
    elif line.startswith("**Nothing that ran got worse.**"):
        phrase = "⚠️ Nothing that ran got worse"
    else:
        phrase = "⚠️ Nothing got worse"
    worse = sum(r["outcome"] == "got worse" for r in rows)
    down = [
        r
        for r in rows
        if r["outcome"] == "unclear" and _share(r.get("pr")) <= _share(r.get("main"))
    ]
    if worse:
        phrase += f" · {plural(worse, 'question')} worse" + (
            f", {len(down)} unclear" if down else ""
        )
    elif down:
        phrase += f" · {plural(len(down), 'question')} unclear"
    elif phrase == "✅ Safe to merge" and (stuck := _stuck(rows)):
        # Nothing got worse, but the table marks these: the heading counts them, so it never reads as all fine.
        k = len(stuck)
        phrase += (
            f" · {plural(k, 'question')} {'fails' if k == 1 else 'fail'} on both sides"
        )
    return phrase


def _bare(line: str) -> str:
    """A summary line without its bold lead (`**Probably safe.** No eval got worse` is `No eval got worse`)."""
    return re.sub(r"^\*\*[^*]+[.,]\*\*\s*", "", line)


def lede(rows: list[dict], v: dict, instead: str = "") -> str:
    """At most one line under the heading, when the table alone would mislead: why nothing could be checked, what
    errored, what blocks, or why a pass shows little about the change. Names no question: the table does.
    `instead` replaces only the advice to add an eval (a skill-only PR: no eval can measure
    a skill yet); every other line is kept."""
    errored = v.get("errored") or {}
    safe, helps = v["safe"][1], v["helps"]
    if errored.get("all"):
        n = errored.get("of") or len(rows)
        every = "The question" if n == 1 else f"All {n} questions"
        cause = re.sub(r"^\*\*Cause:\*\*\s*", "", errored.get("line") or "")
        return (
            f"**Couldn't check:** {every} errored instead of giving a graded answer, so "
            f"this run says nothing about this change. Cause: {cause} Re-run ctx test once it is fixed."
        )
    if v["safe"][0] == "Fail":
        return _bare(safe) + (f" {errored['line']}" if errored.get("line") else "")
    if errored:
        return errored.get("line") or ""
    testing = _testing(rows)
    dead = [r for r in testing if r.get("both_fail")]
    # Every row the table marks "Fails on both sides": the line counts them all, as the table shows them.
    stuck = _stuck(rows)
    # Those the lines below don't count: they fail on both sides but don't test the change.
    extra = [r for r in stuck if not any(r is d for d in dead)]
    if v["safe"][0] == "Inconclusive" or safe.startswith("**Probably safe.**"):
        return _join(_bare(safe), _stuck_line(rows, stuck, dead))
    old = [r for r in rows if r["relevance"] == "expects the old guidance"]
    if old:
        return _join(
            f"{'An eval expects' if len(old) == 1 else f'{len(old)} evals expect'} the guidance this PR replaces, so "
            f"a pass can't tell whether this PR is right; if it is, {'that eval' if len(old) == 1 else 'those evals'} "
            f"{'needs' if len(old) == 1 else 'need'} the same fix to {'its' if len(old) == 1 else 'their'} "
            f"{_reference(old)}.",
            _stuck_line(rows, stuck, dead),
        )
    better = [r for r in rows if r["outcome"] == "got better"]
    check = (
        "check that the tables are in DataHub and that the eval's reference is right."
    )
    if extra and better:
        # The table shows both: say both, counting every row it marks as failing on both sides.
        k = len(stuck)
        return (
            f"{plural(len(better), 'question')} got better with this PR; {k} {'fails' if k == 1 else 'fail'} on "
            f"main and with this PR{_testing_part(stuck, dead)}, so {'it' if k == 1 else 'they'} can't show "
            f"whether it works: {_check(stuck)}"
        )
    if extra and dead:
        return _stuck_line(rows, stuck, dead)
    if dead and better:
        # The table shows both: say both, in its words, rather than "all of them fail".
        d = len(dead)
        return (
            f"{plural(len(better), 'question')} got better with this PR; {d} that "
            f"{'tests' if d == 1 else 'test'} this change {'fails' if d == 1 else 'fail'} on main and with this "
            f"PR, so {'it' if d == 1 else 'they'} can't show whether it works: {check}"
        )
    if testing and len(dead) == len(testing):
        k = len(testing)
        if len(rows) > k:
            # The table lists more questions than test the change: count both, so its counts and this line agree.
            who = f"Of the {len(rows)} questions, " + (
                "the one that tests" if k == 1 else f"the {k} that test"
            )
        else:
            who = (
                "The question that tests" if k == 1 else f"All {k} questions that test"
            )
        return (
            f"{who} this change {'fails' if k == 1 else 'fail'} on main and with this PR, so this run can't show "
            f"whether it works: {check}"
        )
    if dead:
        return (
            f"{len(dead)} of the {plural(len(testing), 'question')} that test this change "
            f"{'fails' if len(dead) == 1 else 'fail'} on main and with this PR; this change doesn't make "
            f"{'it' if len(dead) == 1 else 'them'} pass, so look at the {'eval' if len(dead) == 1 else 'evals'} "
            "or the page."
        )
    if safe.startswith("**Nothing got worse,**"):
        return safe
    if helps[0] in (
        "Benefit not measured",
        "Already correct on main",
        "Changes answers",
        "Read the change",
    ):
        text = _bare(helps[1])
        m = re.match(r"(\d+) questions? ", text)
        line = _of_all(rows, int(m.group(1)), text[m.end() :]) if m else text
        if instead and "add an eval in this PR" in helps[1]:
            line = instead
        return _join(line, _stuck_line(rows, stuck, dead))
    return _stuck_line(rows, stuck, dead)


def _stuck(rows: list[dict]) -> list[dict]:
    """The rows the table marks "⚠️ Fails on both sides": an eval that expects the old guidance is marked as that."""
    return [
        r
        for r in rows
        if r["relevance"] != "expects the old guidance"
        and (r.get("both_fail") or fails_both(r))
    ]


def _join(*lines: str) -> str:
    return " ".join(x for x in lines if x)


def _check(stuck: list[dict]) -> str:
    one = len(stuck) == 1
    return f"check that the tables are in DataHub and that {'the' if one else 'each'} eval's reference is right."


def _testing_part(stuck: list[dict], dead: list[dict]) -> str:
    """“ (1 of them tests this change)”, when some of the rows failing on both sides test the change and some don't."""
    d = sum(any(r is x for x in dead) for r in stuck)
    if not d or d == len(stuck):
        return ""
    return f" ({d} of them {'tests' if d == 1 else 'test'} this change)"


def _stuck_line(rows: list[dict], stuck: list[dict], dead: list[dict]) -> str:
    """How many of the table's questions fail on main and with this PR: “2 of the 3 questions fail on main and with
    this PR, so they can't show whether this change works: …”. Empty when none does."""
    if not stuck:
        return ""
    k, n = len(stuck), len(rows)
    who = (
        ("The question" if n == 1 else f"All {n} questions")
        if k == n
        else f"{k} of the {n} questions"
    )
    return (
        f"{who} {'fails' if k == 1 else 'fail'} on main and with this PR{_testing_part(stuck, dead)}, so "
        f"{'it' if k == 1 else 'they'} can't show whether this change works: {_check(stuck)}"
    )


def _of_all(rows: list[dict], k: int, rest: str) -> str:
    """A line about `k` of the table's questions (`rest` follows the count: “tests this change, …”), saying how
    many the table has when that is more, so its counts and the table's agree: “Of the 2 questions, 1 tests this
    change, …”."""
    if k >= len(rows):
        return f"{plural(k, 'question')} {rest}"
    return f"Of the {len(rows)} questions, {k} {rest}"


def _short(r: dict) -> str:
    """The eval's question for the table: cut at a word within QUESTION_CHARS, then escaped like `question`."""
    q = " ".join(str(r["question"]).split())
    if len(q) > QUESTION_CHARS:
        cut = q[: QUESTION_CHARS - 1]
        space = cut.rfind(" ")
        q = (cut[:space] if space > QUESTION_CHARS // 2 else cut).rstrip(
            " ,;:?!."
        ) + "…"
    return html_line(q).replace("|", "&#124;")


def _tally(r: dict, side: str) -> str:
    """A side's graded tries for the table: `Pass` or `Fail` for one try, else `1 of 3` passing."""
    p, n = r[side]
    if not n:
        return "Errored" if (r.get("errors") or {}).get(side, 0) else "Didn't run"
    if n == 1:
        return "Pass" if p else "Fail"
    return f"{p} of {n}"


def fails_both(r: dict) -> bool:
    """The same result as main, failing on both sides by the majority, whether or not the eval tests the change:
    the table shows it (never folded into "same as main"), and the line under the heading counts it."""
    return (
        r["outcome"] in SAME
        and _majority(*_counts(r.get("main")))
        == _majority(*_counts(r.get("pr")))
        == "fail"
    )


def _folds(r: dict) -> bool:
    """A row the table folds into its last line: the same result as main, and nothing about it to look at. A row
    that fails on both sides, or whose answer changed with this PR, is shown."""
    return (
        r["outcome"] in SAME
        and r["relevance"] not in ("expects the old guidance", "answer changed")
        and not r.get("both_fail")
        and not fails_both(r)
    )


def _different(r: dict) -> str:
    return "different answer" if r.get("on_answer") else "different query"


def _label(r: dict) -> str:
    if not _folds(r) and r["outcome"] in SAME:
        if r["relevance"] == "expects the old guidance":
            return "⚠️ Eval expects the old guidance"
        changed = r["relevance"] == "answer changed"
        if r.get("both_fail") or fails_both(r):
            return "⚠️ Fails on both sides" + (f", {_different(r)}" if changed else "")
        if r["outcome"] == "same":
            return f"➖ {_different(r).capitalize()}, still passes"
        return f"{LABEL[r['outcome']]}, {_different(r)}"
    return LABEL[r["outcome"]]


def _cell_result(r: dict) -> str:
    """The table's result: the label, and, for an eval that blocks or would but doesn't, why."""
    s = _label(r)
    if r["outcome"] == "errored":
        why = ((r.get("errors") or {}).get("causes") or [{}])[0].get("cause")
        if why:
            s += f": {html_line(short_cause(why)).replace('|', '&#124;')}"
    if r["outcome"] == "got worse" and not r["blocks"]:
        s += " (candidate, doesn't block)"
    elif r["blocks"] and r.get("blocks_why") and r["outcome"] in BLOCKING_OUTCOMES:
        s += f" (blocks: {html_line(r['blocks_why']).replace('|', '&#124;')})"
    if r.get("graded_with"):
        s += " (graded with another agent than its own)"
    return s


def ordered(rows: list[dict]) -> list[dict]:
    """The rows as the table lists them: worse, errored or didn't run, unclear, better, then the same results
    worth a look, then the ones that fold (a grader split or a flaky first try before the plainly same). Ties keep
    the run's order."""
    return [
        r
        for _, _, r in sorted(
            (
                ROW_ORDER.get(
                    r["outcome"],
                    (6 if r["outcome"] == "same" else 5) if _folds(r) else 4,
                ),
                k,
                r,
            )
            for k, r in enumerate(rows)
        )
    ]


def _why(r: dict) -> str:
    """What the eval says about the change, and whether it blocks, as one line under its heading in the details."""
    if r["outcome"] == "errored":
        causes_ = (r.get("errors") or {}).get("causes") or []
        s = (
            f"No graded answer: “{html_line(causes_[0]['cause'])}”"
            if causes_
            else "No graded answer"
        )
    else:
        s = RELEVANCE[r["relevance"]]
        if r["relevance"] == "answer changed" and r.get("on_answer"):
            s = "different answer with this PR"
        if r["ceiling"] and r["outcome"] == "same":
            s += " (already correct on main)"
        if r["followed"] == "ignored":
            s += " · agent kept the old guidance"
    if r["outcome"] == "grader split":
        s += " · the same query got different grades: that is the grader, not this change, so it doesn't count"
    elif r["outcome"] == "flaky":
        fails = [t for t in r["tries"] if t.get("result") == "FAIL"]
        side = "with this PR" if any(t["side"] == "pr" for t in fails) else "on main"
        s += (
            f" · failed {'its first try' if len(fails) == 1 else plural(len(fails), 'try', 'tries')} {side} and "
            f"passed on retries ({r['notes'][0] if r['notes'] else 'see below'}), so it doesn't count"
        )
    if r["outcome"] == "got worse" and not r["blocks"]:
        s += " · candidate eval, doesn't block"
    elif r["blocks"] and r.get("blocks_why") and r["outcome"] in BLOCKING_OUTCOMES:
        s += f" · blocks: {html_line(r['blocks_why'])}"
    s = s[:1].upper() + s[1:]
    return f"main: {_side_cell(r, 'main')} · this PR: {_side_cell(r, 'pr')} · {s}."


def _old_guidance(r: dict) -> list[str]:
    if r["relevance"] != "expects the old guidance":
        return []
    return [
        f"Its {_reference([r])} uses {', '.join(f'`{x}`' for x in r['ref_old'])}, which this PR replaces."
        + (
            f" With this PR the agent wrote {', '.join(f'`{x}`' for x in r['pr_new'])} and still passed, so "
            "a pass looks the same whether this PR is right or wrong."
            if r["pr_new"]
            else ""
        ),
        "",
    ]


def _partly_errored(r: dict) -> list[str]:
    """A decided eval whose retries partly errored: its result stands on the graded tries, and says so."""
    if r["outcome"] in ("errored", "didn't run"):
        return []
    e = r.get("errors") or {}
    k = e.get("main", 0) + e.get("pr", 0)
    if not k or not e.get("causes"):
        return []
    return [
        f"{plural(k, 'try', 'tries')} errored and {'is' if k == 1 else 'are'} not counted "
        f"({html_line(short_cause(e['causes'][0]['cause']))}).",
        "",
    ]


def _ran(r: dict) -> bool:
    return any(graded(t) for t in r["tries"])


def block(r: dict, answers: bool = True, where: str = "the run details") -> str:
    """One eval in the details: its whole question, both sides' results and what the eval says about the change,
    then how its tries went, each judge item, and both sides' answers with the grader's reason. Without `answers`
    (no room left), only the first part and a pointer to the run details."""
    L = [f"#### {_label(r)}: {question(r)}", "", _why(r), ""]
    if caveat := agent_caveat(r):
        L += [f"*Note: {caveat}.*", ""]
    L += _old_guidance(r) + _partly_errored(r)
    if not answers:
        return "\n".join(
            L
            + [
                f"*Its tries and answers are left out to keep this comment within GitHub's size limit; read them in "
                f"{where}.*",
                "",
            ]
        )
    if r["outcome"] in EXPLAINED:
        L += _explain(r)
    if _ran(r):
        L += _items(r) + _side(r, "main") + _side(r, "pr")
    return "\n".join(L)


def _blocks(rows: list[dict], room: int, where: str) -> tuple[list[str], int]:
    """Each row's block, in order, while they fit in `room`; past it, a block without its tries and answers; past
    that, none, and a line counting the ones left out. Returns the blocks and the room left."""
    out: list[str] = []
    left = 0
    for r in rows:
        b = block(r, where=where)
        if size(b) + 1 > room:
            b = block(r, answers=False, where=where)
        if size(b) + 1 > room:
            left += 1
            continue
        out.append(b)
        room -= size(b) + 1
    if left:
        out.append(
            f"*{plural(left, 'more question')} {'is' if left == 1 else 'are'} left out here to keep this comment "
            f"within GitHub's size limit; the ones above tell the most. Read the rest in {where}.*\n"
        )
    return out, room


_KIND = {"guide": ("guide", "guides")}


def _pages(kinds: list[str]) -> str:
    """The changed pages by kind, most first: `1 guide and 1 routing page`."""
    count: dict[str, int] = {}
    for k in kinds:
        count[k] = count.get(k, 0) + 1
    parts = []
    for k, n in sorted(count.items(), key=lambda x: (-x[1], x[0])):
        one, many = _KIND.get(k, (f"{k} page", f"{k} pages"))
        parts.append(plural(n, one, many))
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


def context_line(rows: list[dict], ctx: dict) -> str:
    """What changed, counted by kind, and how many of the evals it affects were checked."""
    kinds = list(ctx.get("page_kinds") or [])
    n_tables = sum(str(t).startswith("table:") for t in ctx.get("tables") or [])
    head = (
        f"This PR changes {_pages(kinds)}"
        + (f", covering {plural(n_tables, 'table')}" if n_tables else "")
        + ". "
        if kinds
        else ""
    )
    cap = ctx.get("capped")
    n = len(rows)
    idle = sum(r["outcome"] == "didn't run" for r in rows)
    err = sum(r["outcome"] == "errored" for r in rows)
    checked = n - idle - err
    # Neither an errored eval nor one that didn't run was checked: say how many of each.
    missing = " and ".join(
        [
            *([f"{err} errored"] if err else []),
            *([f"{idle} didn't run"] if idle else []),
        ]
    )
    capped = " (**capped**)" if cap else ""
    affected = cap["affected"] if cap else n
    if not checked:
        evals = (
            "The one eval this PR affects couldn't be checked: it "
            + ("errored." if err else "didn't run.")
            if affected == 1
            else f"None of the {cap['ran'] if cap else n} evals run of the {affected} this PR affects{capped} "
            f"could be checked: {missing}."
            if cap
            else f"None of the {n} evals this PR affects could be checked: {missing}."
        )
    elif missing:
        evals = (
            f"{checked} of the {affected} evals this PR affects {'was' if checked == 1 else 'were'} "
            f"checked{capped}; {missing}."
        )
    elif cap:
        evals = f"{cap['ran']} of the {cap['affected']} evals this PR affects were checked{capped}."
    else:
        evals = (
            "The one eval this PR affects was checked."
            if n == 1
            else f"All {n} evals this PR affects were checked."
        )
    if cap:
        evals += " " + capped_hint(ctx, cap["affected"])
    untested = sum(len(p) for p in (ctx.get("untested") or {}).values())
    tail = (
        f" {plural(untested, 'page')} couldn't be put in front of the agent; see how this check works."
        if untested
        else ""
    )
    return head + evals + tail


def capped_hint(ctx: dict, affected: int) -> str:
    """How to check the evals a capped run left out, in what this repo's workflow supports: the `ctx:all-evals`
    label only when the workflow reads it (else `ctx upgrade` adds it); and what set the cap."""
    run = (
        f"To check all {affected}, add the `ctx:all-evals` label to this PR"
        if ctx.get("all_evals_label")
        else f"To check all {affected}, run `ctx test --all-evals` (`ctx upgrade` adds the `ctx:all-evals` label "
        "to this repo's workflow)"
    )
    cap = (
        "the workflow's `--max-evals` sets the cap"
        if ctx.get("cap_from") == "flag"
        else "`test.max_evals` in ctx.yaml sets the cap"
    )
    return f"{run}; {cap}."


def not_read_lines(not_read: list[dict]) -> list[str]:
    """The eval files ctx can't read (§5.2), each with why: not run, so neither a pass nor a fail."""
    return [
        f"{plural(len(not_read), 'eval')} not run: a format this ctx can't read, so neither a pass nor a fail.",
        *[f"- `{n['id'] or n['path']}` ({n['path']}): {n['why']}." for n in not_read],
    ]


# A skill-only PR whose skill evals were all left out (capped): still no eval can measure the change.
SKILL_ONLY_UNMEASURED = (
    "This PR changes only skills, and an eval can't measure a skill yet (the harness loads no skills): "
    "review the skill by reading it."
)


def skill_note(se: dict | None) -> str:
    """When evals cover a skill this PR changes: the harness loads no skill yet (SPEC §11.4), so both sides answered
    from the pages alone and the results say nothing about the skill's steps."""
    if not se or not se.get("evals"):
        return ""
    skills = ", ".join(f"`{s}`" for s in se.get("skills") or [])
    n = len(se["evals"])
    return (
        f"⚠️ {plural(n, 'question covers', 'questions cover')} a skill this PR changes ({skills}). "
        "The eval harness doesn't load skills yet, so both sides answered from the pages alone: "
        f"{'its result says' if n == 1 else 'their results say'} nothing about the skill's steps. "
        "Review the skill by reading it."
    )


def comment(rows: list[dict], v: dict, ctx: dict) -> str:
    """ctx: tables, sha, merge_base, suppressed, seconds, run_url, new_evals (ids of evals with no question), not_read
    (eval files ctx can't read, each {id, path, why}), words,
    from_repo (ids graded from the repo's YAML), new_in_pr (ids of evals this PR adds), page_kinds (each changed
    page's kind), capped, copies, flip_attempts, notes (lines for how this check works), untested (why: paths),
    skill_evals ({skills, evals, skill_only}: evals that cover a changed skill, the skills they cover, and whether the
    PR changes only skills)."""
    words = {**WORDS, **(ctx.get("words") or {})}
    # The ids evals are matched on, as written (`guide:net-revenue`, `table:db.s.orders`): one form for all.
    tables = ", ".join(f"`{t}`" for t in ctx.get("tables") or []) or "the changed pages"
    where = (
        f"[the run details]({ctx['run_url']}#artifacts)"
        if ctx.get("run_url")
        else "the run details"
    )
    L = [MARKER, f"{TITLE} · {headline(rows, v)}", "", context_line(rows, ctx)]
    se = ctx.get("skill_evals") or {}
    note = skill_note(se)
    # A PR that changes only skills: no eval can measure it yet, so the skill line replaces the advice to add one.
    # Any other lede (a failure, errors, evals failing on both sides) stays, and the skill line goes under the table.
    first = lede(
        rows,
        v,
        (note or SKILL_ONLY_UNMEASURED) if se.get("skill_only") else "",
    )
    if note and note in first:
        note = ""
    if first:
        L += ["", _markdown(first)]
    L.append("")
    other_agent = [r for r in rows if r.get("graded_with")]
    if len(other_agent) > 1:
        # Each row says so too; with several, say it once up front.
        L += [
            f"{len(other_agent)} of these evals belong to an agent and were graded with another agent (the base "
            "eval runner), not their own: their results can differ from runs that use their agent.",
            "",
        ]

    order = ordered(rows)
    shown = [r for r in order if not _folds(r)]
    folded = [r for r in order if _folds(r)]
    L += ["| Question | main | this PR | Result |", "|---|---|---|---|"]
    for r in shown:
        L.append(
            f"| {_short(r)} | {_tally(r, 'main')} | {_tally(r, 'pr')} | {_cell_result(r)} |"
        )
    if folded:
        same = (
            f"{len(folded)} more, same as main"
            if shown
            else f"{plural(len(folded), 'question')}, same as main"
        )
        L.append(f"| _{same}_ | | | |")
    L.append("")
    if note:
        L += [note, ""]
    blocks_at = len(L)

    sick = [r for r in order if r["flags"]]
    if sick:
        common = [
            f
            for f in sick[0]["flags"]
            if len(sick) > 1
            and len(sick) == len(rows)
            and all(f in r["flags"] for r in rows)
        ]
        L += [
            "<details>",
            f"<summary>{plural(len(sick), 'eval needs', 'evals need')} attention (none block this PR)</summary>",
            "",
        ]
        tests = _testing(rows)
        dead = sum(bool(r.get("both_fail")) for r in tests)
        if 0 < dead < len(tests):
            done, worse, open_ = _split(tests)
            L.append(
                f"- **{dead} of the {len(tests)} questions that test this change {'fails' if dead == 1 else 'fail'} "
                "on main and with this PR**, "
                + (
                    f"so only {'the other' if len(tests) - dead == 1 else f'the other {len(tests) - dead}'} can show "
                    "whether it works."
                    if not done and not worse
                    else f"and {'the other was' if done == 1 else f'the other {done} were'} already correct on "
                    "main, so this run shows no benefit."
                    if not open_ and not worse
                    else f"and {_of_the_others(done, worse, open_)}."
                )
            )
        if common:
            L += _common_lines(common, len(rows))
        for r in sick:
            own = [f for f in r["flags"] if f not in common]
            if own:
                L.append(f"- {_short(r)}: {'; '.join(own)}.")
        L += ["", "</details>", ""]
    changed = [r for r in order if r["changed_in_pr"]]
    if changed or ctx.get("new_evals"):
        L += ["<details>", "<summary>Evals this PR changes</summary>", ""]
        for r in changed:
            local = r.get("id") in (ctx.get("from_repo") or [])
            L.append(
                f"- {_short(r)}: graded from this PR's YAML ({words['repo_evals']}); it is not in DataHub yet."
                if local and r.get("id") in (ctx.get("new_in_pr") or [])
                else f"- {_short(r)}: graded with main's version ({words['repo_evals']}), so both sides use "
                "the same yardstick; this PR's edit applies after merge."
                if local
                else f"- {_short(r)}: graded with its published version. The change applies once it is "
                "published to DataHub."
            )
        for e in ctx.get("new_evals") or []:
            L.append(f"- `{e}` has no question yet, so it didn't run.")
        L += ["", "</details>", ""]

    if ctx.get("not_read"):
        L += [
            "<details>",
            f"<summary>{plural(len(ctx['not_read']), 'eval')} not run: a format this ctx can't read</summary>",
            "",
            *not_read_lines(ctx["not_read"])[1:],
            "",
            "</details>",
            "",
        ]

    cp = ctx.get("copies") or {}
    moved = [*(cp.get("hidden_by_pr") or []), *(cp.get("shown_by_pr") or [])]
    if moved:
        verb = "hides" if cp.get("hidden_by_pr") else "shows again"
        L += [
            "<details>",
            f"<summary>{plural(len(moved), 'DataHub copy', 'DataHub copies')} this PR {verb}</summary>",
            "",
            *[
                f"- `{u}`: {'hidden with this PR, published on main' if u in (cp.get('hidden_by_pr') or []) else 'published with this PR, hidden on main'}."
                for u in moved
            ],
            "",
            "| Question | main: tries that read it | this PR: tries that read it |",
            "|---|---|---|",
        ]
        for r in order:
            cells = []
            for side in ("main", "pr"):
                ts = [
                    t
                    for t in r["tries"]
                    if t["side"] == side and t.get("read_copies") is not None
                ]
                cells.append(
                    f"{sum(1 for t in ts if t['read_copies'])} of {len(ts)}"
                    if ts
                    else "unknown"
                )
            L.append(f"| {_short(r)} | {cells[0]} | {cells[1]} |")
        L += ["", "</details>", ""]

    cap = ctx.get("capped")
    why = ctx.get("why") or {}
    if cap and why:
        L += [
            "<details>",
            "<summary>Why these evals ran</summary>",
            "",
            *(f"- `{i}`: {'; '.join(w)}" for i, w in why.items()),
            "",
            "</details>",
            "",
        ]
    L += [
        "<details>",
        "<summary>How this check works</summary>",
        "",
        "- Picks the eval questions about the tables the changed pages cover"
        + (
            " and the skills this PR changes"
            if any(str(t).startswith("skill:") for t in ctx.get("tables") or [])
            else ""
        )
        + f" ({tables})"
        + (
            ", including pages whose DataHub copies this PR hides or shows"
            if moved
            else ""
        )
        + ".",
        *(
            [
                f"- Capped run: {cap['ran']} of the {cap['affected']} evals this change affects were checked "
                f"(at most {cap['max']}). The other {cap['affected'] - cap['ran']} did not run, so this result "
                "says nothing about them"
                + (
                    f": {', '.join(f'`{i}`' for i in cap['left_out'])}"
                    if cap.get("left_out")
                    else ""
                )
                + ". The highest ranked ran: locked evals first, then evals this PR adds or edits, then one for each "
                "changed page, then those sharing the most ids, then those that failed or flipped on main."
            ]
            if cap
            else []
        ),
        f"- {words['asks']}: once with main's pages "
        f"(merge base `{(ctx.get('merge_base') or '')[:7]}`) and once with this PR's pages."
        + (
            f" {ctx['suppressed']} copies of these pages that also exist in DataHub were hidden on both sides, so "
            "the agent read only the repo's version."
            + (
                " Each side hides the copies its own identity map lists."
                if moved
                else ""
            )
            if ctx.get("suppressed")
            else ""
        ),
        f"- {words['grades']}"
        + (
            f" {words['queries']}"
            if words.get("queries") and not all(r.get("on_answer") for r in rows)
            else ""
        ),
        *_references(rows),
        _retries(ctx.get("flip_attempts", 2)),
        "- Limit: when the sides agree, each gets one try, so a change that makes an answer fail only sometimes can slip through.",
        *(f"- {n}" for n in ctx.get("notes") or []),
        "",
        "</details>",
        "",
    ]
    # An errored try is no try at the question: counted apart, never among the tries.
    tries = sum(graded(t) for r in rows for t in r["tries"])
    failed = sum(not graded(t) for r in rows for t in r["tries"])
    foot = [
        f"Commit `{(ctx.get('sha') or '')[:7]}`",
        plural(len(rows), "question"),
        *([plural(tries, "try", "tries")] if tries or not failed else []),
        *([plural(failed, "errored try", "errored tries")] if failed else []),
    ]
    if ctx.get("seconds"):
        foot.append(f"{round(ctx['seconds'] / 60)} min")
    if ctx.get("run_url"):
        foot.append(f"[Run details]({ctx['run_url']}#artifacts) (this run's artifact)")
    L.append(f"<sub>{' · '.join(foot)}</sub>")

    # The details last: whatever room the rest leaves, the questions that moved first.
    room = BUDGET - size("\n".join(L)) - 1_000
    details: list[str] = []
    if shown:
        top, room = _blocks(shown, room, where)
        which = "the question" if len(shown) == 1 else f"the {len(shown)} questions"
        title = (
            f"{which} that moved"
            if all(
                r["outcome"] in ("got worse", "got better", "unclear") for r in shown
            )
            else f"{which} above"
        )
        details += [
            "<details>",
            f"<summary><b>Details: {title}</b></summary>",
            "",
            *top,
            "</details>",
            "",
        ]
    if folded:
        rest, room = _blocks(folded, room, where)
        details += [
            "<details>",
            f"<summary>{'The question' if len(folded) == 1 else f'The {len(folded)} questions'} with the same "
            "result as main</summary>",
            "",
            *rest,
            "</details>",
            "",
        ]
    L[blocks_at:blocks_at] = details
    return clean("\n".join(L) + "\n")


# What a flag every eval shares says of them all, as a sentence: “All 5 are candidate evals.”
SHARED = {
    "candidate eval": "are candidate evals",
    "no owner": "name no owner",
    "default grading guidelines": "use the default grading guidelines",
    "no snapshot date, so answers can drift with the data": "have no snapshot date, so answers can drift with "
    "the data",
}


def _common_lines(common: list[str], n: int) -> list[str]:
    """The attention list's line for the flags every eval shares: one sentence for those it can say so
    (“**All 5** are candidate evals and use the default grading guidelines.”), then one line per other flag."""
    who = "Both" if n == 2 else f"All {n}"
    said = [SHARED[f] for f in common if f in SHARED]
    out = []
    if said:
        joined = said[0] if len(said) == 1 else f"{', '.join(said[:-1])} and {said[-1]}"
        out.append(f"- **{who}** {joined}.")
    out += [f"- **{who}**: {f}." for f in common if f not in SHARED]
    return out


def with_static(summary: str, passed: str, below: list[str], details: list[str]) -> str:
    """The summary with the static tests' result: `passed` (`Static tests passed (2 warnings)`) leads the footer of
    a comment that has one, else is a line under the heading; `below` goes under the heading (check errors), and
    `details` (the warnings) in a collapsible block above the footer, or under the heading when there is none."""
    lines = summary.split("\n")
    head = next((i for i, x in enumerate(lines) if x.startswith("## ")), None)
    if head is None:
        return summary
    # The footer is the comment's last such line: search from the end, past any answer that quotes one.
    foot = next(
        (i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith(FOOTER)), None
    )
    if foot is None:
        lines[head + 1 : head + 1] = ["", f"{passed}.", *details, *below]
        return "\n".join(lines)
    lines[foot] = f"<sub>{passed} · " + lines[foot][len("<sub>") :]
    if details:
        n = sum(x.startswith("- ") for x in details)
        lines[foot:foot] = [
            "<details>",
            f"<summary>Static test warnings ({n})</summary>",
            "",
            *details,
            "",
            "</details>",
            "",
        ]
    if below:
        lines[head + 1 : head + 1] = ["", *below]
    return "\n".join(lines)


def checks_failed_heading(line: str) -> str:
    """The heading when a check `ctx test` runs failed: that leads, then what the evals found."""
    evals = line.removeprefix(TITLE).lstrip(" ·:").strip()
    if evals.startswith("✅ Safe to merge"):
        return f"{TITLE} · ❌ Checks failed · the evals found nothing worse"
    return f"{TITLE} · ❌ Checks failed" + (f" · evals: {evals}" if evals else "")


# ---------------------------------------------------------------- the answers
def representative(tries: list[dict], side: str) -> dict | None:
    """The try that stands for a side: the first whose grade matches the side's majority (a failed one when mixed),
    or the first try when none was graded."""
    ts = sorted(
        (t for t in tries if t["side"] == side), key=lambda t: t.get("round", 1)
    )
    if not ts:
        return None
    # Mixed by its grades (even when settled as a pass): a failed try, which carries the grader's note.
    want = {"pass": "PASS", "fail": "FAIL", "mixed": "FAIL"}.get(
        _majority(*_rate(ts)) or ""
    )
    return next((t for t in ts if t.get("result") == want), ts[0])


def _clip(text: str) -> tuple[str, str]:
    """At most ANSWER_LINES lines and ANSWER_CHARS characters of `text`, and a note when that is not all of it."""
    lines = text.strip("\n").split("\n")
    shown = "\n".join(lines[:ANSWER_LINES])
    if len(shown) > ANSWER_CHARS:
        shown = shown[:ANSWER_CHARS].rstrip()
    if shown == "\n".join(lines):
        return shown, ""
    return shown, (
        f"Shortened: {plural(len(lines), 'line')}, {len(text):,} characters in all; the run's results hold the rest."
    )


def _grader(t: dict) -> str:
    """The grader's reason for one try, on one line."""
    notes = [str(n) for n in t.get("failed") or [] if str(n).strip()]
    why = f" “{html_line(_quote(notes[0], 240))}”" if notes else ""
    if t.get("result") == "PASS":
        return f"Pass.{why}"
    if t.get("result") == "FAIL":
        return f"Fail.{why}" if why else "Fail. The grader gave no reason."
    return (
        f"Errored: “{html_line(cause_of(t))}”"
        if t.get("error")
        else "Errored: no grade."
    )


def _side(r: dict, side: str) -> list[str]:
    name = "this PR" if side == "pr" else "main"
    t = representative(r["tries"], side)
    if t is None:
        return [f"**{name}**: didn't run.", ""]
    which = {"PASS": "a passing try", "FAIL": "a failed try"}.get(
        t.get("result") or "", "a try that errored"
    )
    L = [f"**{name}**, {which}:", ""]
    answer = str(t.get("answer") or "")
    text, lang = (
        (answer, "text") if r.get("on_answer") else (str(t.get("sql") or ""), "sql")
    )
    if not r.get("on_answer") and any(t is x for x in _explained(r)) and text.strip():
        return L + [
            "*The query is shown above, under the eval's explanation.*",
            "",
            f"Grader: {_grader(t)}",
            "",
        ]
    if not text.strip() and answer.strip():
        L += ["No SQL in this answer. Its text:", ""]
        text, lang = answer, "text"
    if text.strip():
        shown, note = _clip(clean(text))
        f = fence(shown)
        L += [f"{f}{lang}", shown, f, ""]
        for n in (note, more_queries(t) if lang == "sql" else ""):
            if n:
                L += [f"*{n}*", ""]
    else:
        L += ["*The harness gave no answer text for this try.*", ""]
    L += [f"Grader: {_grader(t)}", ""]
    return L


AUTO_ITEM = re.compile(r"item \d+")
ITEM_CELL = {"PASS": "Pass", "FAIL": "**Fail**"}


def _items(r: dict) -> list[str]:
    """Each judge item's pass or fail on main and with this PR (§5.5), as a small table; nothing for an eval with
    a single unnamed item, whose result is the eval's."""
    sides = {s: list((r.get("items") or {}).get(s) or []) for s in ("main", "pr")}
    n = max(len(v) for v in sides.values())
    names = [i.get("name") or "" for v in sides.values() for i in v]
    if not n or (n == 1 and all(AUTO_ITEM.fullmatch(x) for x in names)):
        return []

    def cell(side: str, k: int) -> str:
        got = sides[side][k] if k < len(sides[side]) else None
        if got is None:
            return "–"
        return ITEM_CELL.get(str(got.get("result") or ""), "no result")

    def name(k: int) -> str:
        found = next(
            (
                v[k].get("name")
                for v in sides.values()
                if k < len(v) and v[k].get("name")
            ),
            None,
        )
        return code(str(found or f"item {k + 1}")[:120]).replace("|", "\\|")

    return [
        "Judge items, from the try shown below for each side:",
        "",
        "| Judge item | main | this PR |",
        "|---|---|---|",
        *(f"| {name(k)} | {cell('main', k)} | {cell('pr', k)} |" for k in range(n)),
        "",
    ]


def fit(text: str, limit: int = LIMIT) -> str:
    """`text` cut, if need be, to under `limit` (by `size`) at a line, with any open fence and <details> closed and a
    note pointing to the run details: what is posted to GitHub always fits a comment."""
    if size(text) < limit:
        return text
    server, repo, run = (
        os.environ.get(k)
        for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    )
    where = (
        f"[the run details]({server}/{repo}/actions/runs/{run}#artifacts) (this run's artifact)"
        if server and repo and run
        else "the run details"
    )
    note = f"*This comment was cut to fit GitHub's size limit; the rest is in {where}.*"
    kept: list[str] = []
    used = size(note) + 2_000  # room for the closers
    open_fence: str | None = None
    depth = 0
    for line in text.split("\n"):
        if used + size(line) + 1 > limit:
            break
        kept.append(line)
        used += size(line) + 1
        m = re.match(r"^(`{3,})", line)
        if open_fence is None and m:
            open_fence = m.group(1)
        elif open_fence is not None and line.strip() == open_fence:
            open_fence = None
        elif open_fence is None:
            prose = re.sub(r"(`+).*?\1", "", line)  # not what a code span shows
            depth += (
                prose.count("<details>")
                + prose.count("<details ")
                - prose.count("</details>")
            )
    if open_fence is not None:
        kept.append(open_fence)
    kept += [""] + ["</details>"] * max(depth, 0) + ["", note, ""]
    return "\n".join(kept)
