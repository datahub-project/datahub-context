# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The runner for the evals in ctx test: everything that must be the same whoever answers (SPEC §8).

Both arms see the changed pages as they are on their side: main = the merge base, pr = the head. Copies listed
under `supersedes` in the identity map are hidden on each arm as that arm's map says, so an agent cannot read a
stale copy instead of the page. The only difference between the arms is the change. Each affected eval is asked
on both arms through an eval harness (a plugin); an eval whose result differs between arms gets extra tries on
both before it counts. The verdict rule, the PR comment and the exit code are ctx's (report.py).

Writes to `out`: results.jsonl (one line per finished try, as it finishes), runs/<attempt>.json,
consistency.json, verdicts.json and summary.md (the PR comment). Returns the exit code: 1 when an eval that can
block got worse, 4 when a blocking eval gave no result or every eval errored, else 0.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import os
import shutil
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from datahub_context import drift_diff as dd
from datahub_context import starters
from datahub_context.answer import report
from datahub_context.answer import selection as sel
from datahub_context.datahub import DataHub
from datahub_context.eval_format import MARKER_START, split_marker
from datahub_context.pages import Layout
from datahub_context.plugins import (
    Arm,
    Ask,
    EvalCase,
    EvalHarness,
    Grade,
    Judge,
    PageVersion,
    Prepared,
    Session,
    SessionContext,
    Target,
    Turn,
)

MARKER = report.MARKER


@dataclass
class Options:
    base: str
    head: str
    root: str = ""
    max_evals: int | None = None  # None: ctx.yaml `test.max_evals`, else sel.MAX_EVALS
    all_evals: bool = False  # no cap (the ctx:all-evals label)
    evals_from: str = "datahub"
    select: Path | None = None
    parallel: bool = True
    attempts: int = 1
    flip_attempts: int = 2


@dataclass
class Plugins:
    """The harness and judge for a run, each with the target it may see (§8.4: a token only if declared)."""

    harness: EvalHarness
    harness_target: Target
    judge: Judge | None = None
    judge_target: Target = Target()


def attempt_id(side: str, rnd: int, urn: str, k: int, run: str) -> str:
    return f"{side}-{rnd}-{hashlib.sha1(urn.encode()).hexdigest()[:8]}-{k}-{run}"


def baseline_summary(rows: list[dict], evals: list[dict]) -> tuple[list[str], int]:
    """The PR comment for an eval-only change, and the exit code: 0, or 4 when no eval produced a result."""
    by: dict[Any, list] = {}
    for r in rows:
        by.setdefault(r.get("eval"), []).append(r.get("result"))
    lines = [
        MARKER,
        f"{report.TITLE} · 📋 Baseline",
        "",
        "This PR changes evals only. Each ran once on main, against the "
        "context it will test:",
        "",
    ]
    graded = 0
    for e in evals:
        results = by.get(e["id"]) or []
        res = next((x for x in results if x in ("PASS", "FAIL")), None)
        graded += res is not None
        err = next(
            (r for r in rows if r.get("eval") == e["id"] and r.get("error")), None
        )
        mark = {"PASS": "passes on main", "FAIL": "fails on main"}.get(
            res or "",
            f"errored: “{report.cause_of(err)}”" if err else "gave no result",
        )
        lines.append(f"- **{e['question']}** (`{e['id']}`): {mark}")
    lines += [
        "",
        "A new eval that fails on main is expected when the eval comes first: the context PR that follows "
        "should make it pass, and ctx test will show it as better. One that passes already holds the "
        "line against regressions.",
    ]
    return lines, 0 if graded or not evals else 4


def tally(rows: list[dict]) -> dict[str, dict[str, list[int]]]:
    t: dict[str, dict[str, list[int]]] = {}
    for r in rows:
        cell = t.setdefault(r["eval"], {"main": [0, 0, 0], "pr": [0, 0, 0]})[r["side"]]
        cell[0] += r["result"] == "PASS"
        cell[1] += r["result"] in ("PASS", "FAIL")
        cell[2] += r["result"] not in ("PASS", "FAIL")
    return t


def _words(text: Any) -> str:  # noqa: ANN401 - a YAML or plugin value
    return " ".join(str(text or "").split())


def label_items(items: Any, judge_items: Sequence[dict]) -> list[dict]:  # noqa: ANN401 - a plugin's value
    """A grade's results per judge item (§5.5), each `{name, result, note}`. A result is named by the eval's item
    whose rubric is the one it was graded on (whitespace aside): the grader follows the definition DataHub holds,
    whose order (or wording) can differ from the YAML's. A result whose rubric matches no item, or several, or
    that another result shares, is `item <n>`, n its position among the grader's items; position alone never
    names one. Anything but a list of mappings is no items."""
    if not isinstance(items, (list, tuple)) or not all(
        isinstance(i, dict) for i in items
    ):
        return []
    named: dict[str, list[str | None]] = {}
    for j in judge_items:
        named.setdefault(_words(j.get("rubric")), []).append(j.get("name"))
    graded = [_words(i.get("rubric")) for i in items]
    out = []
    for n, (item, rubric) in enumerate(zip(items, graded, strict=True), 1):
        names = (named.get(rubric) or []) if rubric else []
        own = names[0] if len(names) == 1 and graded.count(rubric) == 1 else None
        result = item.get("result")
        out.append(
            {
                "name": str(own) if own is not None else f"item {n}",
                "result": str(result).upper() if result is not None else None,
                "note": str(item.get("note") or ""),
            }
        )
    return out


def case_of(e: dict) -> EvalCase:
    return EvalCase(
        id=e["id"],
        question=e.get("question") or "",
        urn=e["urn"],
        reference=e.get("reference") or "",
        definition=e.get("local"),
        meta=dict(e.get("meta") or {}),
        references=tuple(
            e["references"]
            if e.get("references") is not None
            else [e["reference"]]
            if e.get("reference")
            else []
        ),
    )


def arm_pages(
    git: sel.Git, ref: str, pages: dict[str, dict], urns: dict[str, str]
) -> tuple[PageVersion, ...]:
    out = []
    for path, info in pages.items():
        text = git.show(ref, path)
        try:
            fm = (
                yaml.safe_load(text.split("---\n")[1])
                if text and text.startswith("---\n")
                else None
            ) or {}
        except (yaml.YAMLError, ValueError):  # ctx check reports it (OKF002)
            fm = {}
        if not isinstance(fm, dict):
            fm = {}
        if text is not None and starters.placeholder(fm, text.split("---\n", 2)[-1]):
            text = None  # init's starter text: deploy holds it back (UNPUBLISHED), so agents are served none
        out.append(
            PageVersion(
                path=path,
                id=str(info.get("id") or ""),
                kind=info["kind"],
                urn=urns[path],
                title=str(fm.get("title") or info.get("id") or path),
                body=sel.body_for(info, text) if text is not None else None,
            )
        )
    return tuple(out)


class _Log:
    def __init__(self, path: Path, echo: Callable[[str], None] | None):
        self.path, self.echo = path, echo

    def __call__(self, msg: str) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
        if self.echo:
            self.echo(msg)


def write_summary(out: Path, lines: list[str], log: Callable[[str], None]) -> None:
    (out / "summary.md").write_text(
        report.fit("\n".join(lines) + "\n"), encoding="utf-8"
    )
    log("\n".join(lines))


async def run(
    repo: Path,
    plugins: Plugins,
    opts: Options,
    out: Path,
    echo: Callable[[str], None] | None = None,
) -> int:
    out.mkdir(parents=True, exist_ok=True)
    log = _Log(out / "gate.log", echo)
    results = out / "results.jsonl"
    git = sel.Git(repo)
    run_tag = format(int(time.time()), "x")[-6:]  # attempt ids are per run
    base = git("merge-base", opts.base, opts.head).strip()
    prefix = "" if opts.root in ("", ".") else opts.root.strip("/") + "/"
    # Config comes from the merge base, so a change cannot alter how it is checked.
    cfg = git.yaml_at(base, f"{prefix}ctx.yaml") or {}
    template = (cfg.get("sync") or {}).get("table_document_urn")
    identity = git.yaml_at(base, f"{prefix}.ctx/datahub.yaml") or {}
    # Which copies each arm hides is content, reviewed by the page owners: main's map for main, the change's for it.
    head_text = git.show(opts.head, f"{prefix}.ctx/datahub.yaml")
    head_identity = (
        identity
        if head_text is None
        else (git.yaml_at(opts.head, f"{prefix}.ctx/datahub.yaml") or {})
    )
    hide_main, hide_pr = set(sel.copies_of(identity)), set(sel.copies_of(head_identity))
    repo_name = (
        os.environ.get("GITHUB_REPOSITORY")
        or (identity.get("publish") or {}).get("repo")
        or sel.origin_repo(git)
    )
    layout = Layout.from_config(cfg)
    pages = sel.touched_pages(git, base, opts.head, prefix, layout)
    unseen = sel.unseen_changes(git, base, opts.head, pages)
    for p in unseen:
        del pages[p]
    if unseen:
        log(f"{len(unseen)} touched page(s) read the same to an agent; not staged")
    map_pages = {
        p: i
        for p, i in sel.map_changed_pages(
            git, identity, head_identity, opts.head, prefix, layout
        ).items()
        if p not in pages
    }
    pages.update(map_pages)
    changed_copies = sorted(hide_main ^ hide_pr)
    urns = {
        path: sel.document_urn(path, info, identity, template, repo_name, prefix)
        for path, info in pages.items()
    }
    tables = {t for info in pages.values() for t in info["tables"]}
    # A change to a skill bundle selects the evals that cover the skill. This slice serves no skill to the harness
    # (SPEC §11.4): both sides answer with the same skills, and only the pages differ.
    skills = sel.touched_skills(git, base, opts.head, prefix, layout)
    tables |= skills
    evals, new_evals = sel.affected_evals(
        git,
        base,
        opts.head,
        tables,
        prefix,
        opts.evals_from,
        sel.selected(opts.select, log),
        layout,
    )
    # §5.2: eval files ctx cannot read are listed as not run, with why; never graded.
    not_read = sel.not_read_evals(git, opts.head, prefix)
    affected = len(evals)
    # When capped, the evals most likely to matter run first (§8.1 step 2); each says why it ranks where it does.
    cap = max_evals_for(opts, cfg)
    # History only matters when some evals will be left out.
    recent = (
        recent_results(plugins, evals, log)
        if cap is not None and len(evals) > cap
        else {}
    )
    evals = sel.ranked(evals, pages, recent)
    left_out = [e["id"] for e in evals[cap:]] if cap is not None else []
    evals = evals[:cap] if cap is not None else evals
    summary = [MARKER, f"{report.TITLE} · ➖ Not checked", ""]
    changed_context = bool(pages or skills)
    baseline = (
        [] if changed_context else sel.changed_evals(git, base, opts.head, prefix)
    )
    if baseline:
        evals, affected, left_out = baseline, len(baseline), []
    elif not changed_context and unseen:
        summary.append(
            f"The {len(unseen)} changed page(s) read the same to an agent. Only their YAML "
            "formatting, a title key rename or whitespace changed, so no answer can change."
        )
    elif not changed_context:
        summary.append("This PR changes no context page, so no eval ran.")
    elif not evals:
        what = ", ".join(
            x
            for x in (
                report.plural(len(pages), "context page") if pages else "",
                report.plural(len(skills), "skill") if skills else "",
            )
            if x
        )
        summary.append(
            f"This PR changes {what} no eval covers, so no eval ran "
            f"(they name {', '.join(sorted(str(t) for t in tables if t)) or 'no id'}). "
            + (
                "Add one in this PR to measure the change."
                if pages
                # No eval can measure a skill yet: the harness loads no skills (SPEC §11.4).
                else "An eval can't measure a skill yet (the harness loads no skills): review the skill by reading it."
            )
            + (
                f" Evals with no question can't run: {', '.join(new_evals)}."
                if new_evals
                else ""
            )
        )
    if summary[-1] != "":
        if not_read:
            summary += ["", *report.not_read_lines(not_read)]
            # No eval ran, so there is no verdict; the evals not run are still listed, as on a run.
            (out / "verdicts.json").write_text(
                json.dumps(
                    {
                        "verdict": None,
                        "affected": affected,
                        "ran": 0,
                        "evals": [],
                        "not_read": not_read,
                    }
                )
            )
        write_summary(out, summary, log)
        return 0

    t_start = time.time()
    cases = {e["id"]: case_of(e) for e in evals}
    arms = {
        "main": Arm(
            "main",
            base,
            arm_pages(git, base, pages, urns),
            frozenset(hide_main),
            frozenset(hide_pr - hide_main),
        ),
        "pr": Arm(
            "pr",
            opts.head,
            arm_pages(git, opts.head, pages, urns),
            frozenset(hide_pr),
            frozenset(hide_main - hide_pr),
        ),
    }
    harness = plugins.harness
    judge = plugins.judge

    async def grade_of(case: EvalCase, turn: Turn) -> Grade | None:
        if turn.grade is not None:
            return turn.grade
        if turn.error or judge is None:
            return None
        return await judge.grade(case, turn, plugins.judge_target)

    async def attempts(
        s: Session,
        side: str,
        prepared: Prepared,
        chosen: Sequence[dict],
        n: int,
        rnd: int,
        copy_urns: Sequence[str],
    ) -> list[dict]:
        asks = {
            a.attempt_id: a
            for e in chosen
            for k in range(1, n + 1)
            for a in [
                Ask(cases[e["id"]], attempt_id(side, rnd, e["urn"], k, run_tag), rnd)
            ]
        }
        page_urns = set(prepared.urns.values())
        rows, t0 = [], time.time()
        async for turn in s.ask(list(asks.values())):
            ask = asks[turn.attempt_id]
            grade = await grade_of(ask.case, turn)
            if turn.record is not None:
                (out / "runs").mkdir(exist_ok=True)
                (out / "runs" / f"{turn.attempt_id}.json").write_text(
                    json.dumps(turn.record, indent=1, default=str)
                )
            # A try with no grade errored: it gave no answer to read pages for, so whether it did is unknown.
            cited = (
                turn.cited_urns if grade and grade.result in ("PASS", "FAIL") else None
            )
            # Kept redacted: CI uploads results.jsonl, and an error can carry a credential (report.redact).
            error = turn.error or (
                "not graded: no judge for this harness"
                if grade is None
                else None
                if grade.result in ("PASS", "FAIL")
                else grade.error
                or f"not graded: the {grade.judge or 'judge'} gave no grade "
                f"(result {grade.result or 'missing'})"
            )
            row = {
                "side": side,
                "round": rnd,
                "revision": prepared.revision,
                "run_id": turn.attempt_id,
                "eval": ask.case.id,
                "eval_urn": ask.case.urn,
                "result": grade.result if grade else None,
                # The agent that answered, when the harness says (older plugins don't).
                "answered_as": getattr(turn, "answered_as", None),
                "error": report.redact(error) if error else None,
                "sql": turn.sql
                if turn.sql is not None
                else report.answer_sql(turn.reply),
                "answer": turn.reply,
                "failed": list(grade.notes) if grade else [],
                # An errored try has no items: it was not graded, so no item passed or failed (§5.5).
                "items": label_items(
                    getattr(grade, "items", None),
                    ask.case.meta.get("judge_items") or [],
                )
                if grade and grade.result in ("PASS", "FAIL")
                else [],
                # No changed page staged (a skill-only PR): there was none to read, so unknown, not "never shown".
                "read_page": None
                if cited is None or not page_urns
                else any(u in cited for u in page_urns),
                "read_copies": None
                if cited is None
                else [u for u in copy_urns if u in cited],
            }
            with open(results, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
                f.flush()
            rows.append(row)
            log(
                f"[{side}] {ask.case.id} {row['result']} ({round(time.time() - t0)}s)"
                + (
                    ""
                    if row["result"] in ("PASS", "FAIL")
                    else f": {report.cause_of(row)}"
                )
            )
        return rows

    # Sessions hold tenant documents: a private temporary directory, never `out` (CI uploads it).
    work = Path(tempfile.mkdtemp(prefix="ctx-arms-"))
    prep: dict[str, Prepared] = {}
    try:
        async with contextlib.AsyncExitStack() as stack:

            async def start(side: str) -> Session:
                (work / side).mkdir(mode=0o700)
                s = await harness.start(
                    SessionContext(
                        target=plugins.harness_target,
                        arm=side,
                        workdir=work / side,
                        log=out / "gate.log",
                        cases=tuple(cases.values()),
                    )
                )
                stack.push_async_callback(s.close)
                return s

            if baseline:
                s = await start("main")
                prepared = await s.prepare(arms["main"])
                rows = await attempts(s, "main", prepared, evals, 1, 1, [])
                lines, code = baseline_summary(rows, evals)
                (out / "verdicts.json").write_text(
                    json.dumps(
                        {
                            "verdict": {"status": "baseline"},
                            "affected": len(evals),
                            "ran": len(evals),
                            "from_repo": [e["id"] for e in evals],
                            "baseline": [
                                {"id": r.get("eval"), "result": r.get("result")}
                                for r in rows
                            ],
                            "evals": [],
                        },
                        indent=1,
                    )
                )
                write_summary(out, lines, log)
                return code

            sessions = {side: await start(side) for side in ("main", "pr")}

            async def run_arm(side: str) -> list[dict]:
                prep[side] = await sessions[side].prepare(arms[side])
                return await attempts(
                    sessions[side],
                    side,
                    prep[side],
                    evals,
                    opts.attempts,
                    1,
                    changed_copies,
                )

            async def both(fn) -> list[dict]:
                if opts.parallel:
                    got = list(await asyncio.gather(fn("main"), fn("pr")))
                else:
                    got = [await fn("main"), await fn("pr")]
                return got[0] + got[1]

            rows = await both(run_arm)
            t = tally(rows)
            flipped = [e for e in evals if t[e["id"]]["main"][0] != t[e["id"]]["pr"][0]]
            if flipped and opts.flip_attempts:
                log(
                    f"{len(flipped)} eval(s) differ between main and this PR; {opts.flip_attempts} retries each"
                )

                async def retry(side: str) -> list[dict]:
                    # Each arm still holds its pages: no preparing again.
                    return await attempts(
                        sessions[side],
                        side,
                        prep[side],
                        flipped,
                        opts.flip_attempts,
                        2,
                        changed_copies,
                    )

                rows += await both(retry)
            shape: dict[str, str] = {}
            consistency: dict[str, Any] = {}
            for side, s in sessions.items():
                ids = [r["run_id"] for r in rows if r["side"] == side]
                part = await s.shapes(ids)
                if isinstance(part, dict):
                    shape.update(part.get("shapes") or {})
                    consistency[side] = part.get("report")
            (out / "consistency.json").write_text(
                json.dumps(consistency, indent=1, default=str)
            )
    finally:
        shutil.rmtree(work, ignore_errors=True)

    for r in rows:
        r["shape"] = shape.get(r["run_id"])
    # No changed page (a skill-only PR): no pathspec would diff the whole tree, SKILL.md and eval YAML included.
    added, removed = (
        report.diff_expressions(
            git("diff", "-U0", f"{base}...{opts.head}", "--", *pages.keys())
        )
        if pages
        else (set(), set())
    )
    verdicts = [
        report.classify(
            e,
            [r for r in rows if r["eval"] == e["id"]],
            added,
            removed,
            e["changed_in_pr"],
        )
        for e in evals
    ]
    v = report.verdict(verdicts)
    # Pages a harness could not put in front of the agent on either side, by why.
    # A path both arms skip for different reasons is listed under each reason.
    untested: dict[str, list[str]] = {}
    for pr in prep.values():
        for path, why in (getattr(pr, "untested", None) or {}).items():
            paths = untested.setdefault(str(why)[:200], [])
            if path not in paths:
                paths.append(path)
    untested = {why: sorted(paths) for why, paths in sorted(untested.items())}
    server, gh_repo, gh_run = (
        os.environ.get(k)
        for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    )
    from_repo = [e["id"] for e in evals if e.get("local")]
    context: dict[str, Any] = {
        "tables": sorted(tables),
        "page_kinds": sorted(
            str(info.get("kind") or "context") for info in pages.values()
        ),
        "sha": git("rev-parse", opts.head).strip(),
        "merge_base": base,
        "suppressed": len(hide_main & hide_pr),
        "copies": {
            "hidden_by_pr": sorted(hide_pr - hide_main),
            "shown_by_pr": sorted(hide_main - hide_pr),
            "pages": sorted(map_pages),
        },
        "seconds": time.time() - t_start,
        "run_url": f"{server}/{gh_repo}/actions/runs/{gh_run}"
        if server and gh_repo and gh_run
        else None,
        "new_evals": new_evals,
        "not_read": not_read,
        "capped": {
            "ran": len(evals),
            "affected": affected,
            "max": cap,
            "left_out": left_out,
        }
        if affected > len(evals)
        else None,
        "from_repo": from_repo,
        "new_in_pr": [e["id"] for e in evals if e.get("new_in_pr")],
        "why": {e["id"]: e["why"] for e in evals if e.get("why")},
        # How a capped run's comment says to run the rest: the label only when this workflow reads it.
        "all_evals_label": os.environ.get("CTX_ALL_EVALS_LABEL") == "1",
        "cap_from": "flag" if opts.max_evals is not None else "ctx.yaml",
        "flip_attempts": opts.flip_attempts,
        "words": words_for(harness, judge),
    }
    # Their results can't show the skill's change: the harness answers without skills (SPEC §11.4).
    flagged = [e for e in evals if set(e.get("covers") or ()) & skills]
    context["skill_evals"] = {
        # Only the skills the flagged evals cover: a changed skill no eval covers isn't "covered".
        "skills": sorted(
            str(s) for s in skills & {c for e in flagged for c in e.get("covers") or ()}
        ),
        "evals": [e["id"] for e in flagged],
        # The PR changes skills and no page: nothing that ran can show anything about the change.
        "skill_only": bool(skills) and not pages,
    }
    (out / "verdicts.json").write_text(
        json.dumps(
            {
                "verdict": v,
                "affected": affected,
                "ran": len(evals),
                **({"left_out": left_out} if left_out else {}),
                "from_repo": from_repo,
                **({"not_read": not_read} if not_read else {}),
                "expressions": {"added": sorted(added), "removed": sorted(removed)},
                **({"untested": untested} if untested else {}),
                **(
                    {"skill_evals": context["skill_evals"]}
                    if context["skill_evals"]["evals"]
                    else {}
                ),
                "evals": [
                    {k: x for k, x in r.items() if k != "tries"} for r in verdicts
                ],
            },
            indent=1,
        )
    )
    # Graded from the YAML is all `local` says: a deployed eval with no provenance runs from it too. DataHub says
    # which of them ctx deploy has published (its marker names this repo); without an answer, only the evals this
    # PR adds or edits are known not to be in DataHub yet.
    pending = [e["id"] for e in evals if e.get("local") and e.get("changed_in_pr")]
    published = published_ids(plugins.harness_target, repo_name) if from_repo else None
    context["notes"] = repo_eval_notes(
        from_repo, pending, published, context["words"]["repo_evals"]
    ) + [
        f"{len(paths)} page(s) couldn't be tested ({why}): {_listed(paths)}."
        for why, paths in untested.items()
    ]
    context["untested"] = untested
    write_summary(out, [report.comment(verdicts, v, context)], log)
    if v["status"] == "failure":
        return 1
    # A blocking eval with no result, or mixed results, is missing evidence; it must not read as a pass, and nor
    # must a run whose every eval errored. Drafts never block, so theirs can't change the outcome otherwise.
    if (v.get("errored") or {}).get("all") or any(
        r["outcome"] in report.MISSING_OUTCOMES and r["blocks"] for r in verdicts
    ):
        return 4
    return 0


# Most repo-only evals the comment names; the rest are counted.
MAX_LISTED = 20


def published_ids(target: Target, repo_name: str | None) -> set[str] | None:
    """The ids of the evals ctx deploy published to DataHub from this repo (their marker names it, SPEC §5.6), or
    None when DataHub can't say (no token for the harness, no repo name, DataHub unreachable)."""
    if not (target.url and target.token and repo_name):
        return None
    lead = f"{MARKER_START}{repo_name} as "
    try:
        # One short try: a note's wording must not hold the run up.
        found = DataHub(target.url, target.token, timeout=15, tries=1).evals()
    except Exception:  # noqa: BLE001 - only the wording of a note depends on it
        return None
    out = set()
    for e in found:
        mark = split_marker(str(e.get("description") or ""))[1]
        if mark and mark.startswith(lead):
            out.add(mark[len(lead) :].split(" ", 1)[0])
    return out


def repo_eval_notes(
    from_repo: list[str],
    pending: list[str],
    published: set[str] | None,
    words: str,
) -> list[str]:
    """The note on the evals graded from the repo's YAML: which ctx deploy has published to DataHub (graded from
    the same YAML it publishes) and which are not there yet. `published` None: DataHub was not asked, so only the
    ones this PR adds or edits are named as not in DataHub yet."""
    if not from_repo:
        return []
    if published is None:
        return [
            f"Graded from the repo's YAML ({words}): {_listed(from_repo)}."
            + (
                f" This PR adds or edits {_listed(pending)}, not in DataHub yet."
                if pending
                else ""
            )
        ]
    there = [i for i in from_repo if i in published]
    not_yet = [i for i in from_repo if i not in published]
    out = []
    if there:
        out.append(
            f"Graded from the repo's YAML ({words}), the version ctx deploy published to DataHub: {_listed(there)}."
            + (
                f" This PR edits {_listed(edited)}: DataHub keeps the published version until it merges."
                if (edited := [i for i in pending if i in published])
                else ""
            )
        )
    if not_yet:
        out.append(
            f"Graded from the repo's YAML ({words}); not in DataHub yet: {_listed(not_yet)}."
        )
    return out


def _listed(ids: list[str]) -> str:
    """Eval ids as code, the first MAX_LISTED of them, then how many more."""
    more = len(ids) - MAX_LISTED
    return ", ".join(dd.code(e[:200]) for e in ids[:MAX_LISTED]) + (
        f" and {more} more" if more > 0 else ""
    )


def max_evals_for(opts: Options, cfg: dict) -> int | None:
    """How many affected evals run: none left out with `all_evals`, else `--max-evals`, else ctx.yaml
    `test.max_evals` (read at the merge base, so a change cannot raise its own cap), else sel.MAX_EVALS."""
    if opts.all_evals:
        return None
    if opts.max_evals is not None:
        return max(1, opts.max_evals)
    return sel.config_max_evals(cfg)


def recent_results(
    plugins: Plugins, evals: list[dict], log: Callable[[str], None]
) -> dict[str, list[str]]:
    """Each published eval's recent results on main, newest first, by eval id, when the harness can say
    (`EvalHarness.recent_results`). Ranking only: a harness that cannot say, answers in another shape, or fails,
    leaves the order to the repo's own signals; it never stops the run."""
    fn = getattr(plugins.harness, "recent_results", None)
    urns = {e["urn"]: e["id"] for e in evals if not e.get("local")}
    if fn is None or not urns:
        return {}
    try:
        got = fn(plugins.harness_target, sorted(urns))
        if inspect.isawaitable(got):
            if close := getattr(got, "close", None):
                close()
            raise TypeError("recent_results must be a plain function, not async")
        if not isinstance(got, dict):
            raise TypeError(f"recent_results returned {type(got).__name__}, not a dict")
        return {
            urns[u]: [str(r) for r in rs]
            for u, rs in got.items()
            if u in urns and isinstance(rs, list)
        }
    except Exception as e:  # noqa: BLE001 - history only orders evals; without it ranking uses the repo alone
        log(
            f"recent eval results unavailable ({type(e).__name__}: {e}); ranking without them"
        )
        return {}


def words_for(harness: EvalHarness, judge: Judge | None) -> dict[str, str]:
    """How the PR comment names who asked and who graded: the harness's own words, else plain ones."""
    grader = f" by the `{judge.name}` judge" if judge and not harness.grades else ""
    return {
        "asks": f"Asks each question twice through the `{harness.name}` harness",
        "grades": f"Each answer is graded against the eval's reference{grader}.",
        "repo_evals": "same harness and grader",
        **(getattr(harness, "words", None) or {}),
    }
