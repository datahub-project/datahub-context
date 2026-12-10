# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Turn a review's findings into pull requests: guidance in the diff, evidence in review comments, provenance in
commit trailers. One PR per root cause; a proposal to change curated text is its own PR; violations go to an issue.

With `dry_run`, branches and bodies are written to `out_dir` and nothing is pushed.
"""

import json
import os
import re
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from datahub_context.pages import Repo, id_keys
from datahub_context.proposals import render as R

AGENT = "DataHub Context Maintenance Agent"
FOOTER = f"---\n<sub>Opened by the {AGENT}. It proposes; owners decide.</sub>"
PROPOSAL_MARK = re.compile(r"<!-- ctx-proposal (\{.*?\}) -->", re.DOTALL)


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def proposal_marker(page_id: str, path: str, change_kind: str, target_rule: str) -> str:
    return (
        "<!-- ctx-proposal "
        + json.dumps(
            {
                "page": page_id,
                "path": path,
                "change_kind": change_kind,
                "target_rule": target_rule,
            }
        )
        + " -->"
    )


def parse_marker(body: str) -> dict[str, str] | None:
    m = PROPOSAL_MARK.search(body or "")
    return json.loads(m.group(1)) if m else None


def sh(cwd: str, *a: str, input_text: str | None = None) -> str:
    return subprocess.run(
        list(a), cwd=cwd, check=True, capture_output=True, text=True, input=input_text
    ).stdout


def gh_api(
    cwd: str, gh_repo: str, method: str, path: str, payload: dict | None = None
) -> Any:
    args = ["gh", "api", "-X", method, f"repos/{gh_repo}/{path}"]
    if payload is None:
        return json.loads(sh(cwd, *args) or "null")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(payload, f)
    try:
        return json.loads(sh(cwd, *args, "--input", f.name) or "null")
    finally:
        os.unlink(f.name)


def trailers(findings: list[dict[str, Any]], model: str) -> list[str]:
    t = [f"Agent: {AGENT}", f"Model: {model}"]
    for f in findings:
        t.append(
            f"Finding: {f['id']} {f['path']} {f['kind']}/{f.get('line_type') or '-'}"
        )
        t.append(
            f"Evidence: {f['id']} "
            + ", ".join(
                f"{e['anchor']}#{e['pattern']} ({e['queries']} q)"
                for e in f["evidence"]
            )
        )
    return t


def evidence_line(e: dict[str, Any], link: Callable[[str], str]) -> str:
    """A cited pattern by its shape, with the query count as the size of that shape, not as support for the line.
    A pattern found in several overlapping anchors is counted once."""
    label = e.get("shape") or e.get("title") or e["pattern"][:8]
    s = f"[{label}]({link(e['anchor'])}): {plural(e['queries'], 'query', 'queries')} of this shape"
    if e.get("shape") and e.get("title"):
        s += f", e.g. “{e['title']}”"
    others = len(e.get("anchors") or [e["anchor"]]) - 1
    if others:
        s += f" (also in {plural(others, 'other anchor')}; counted once)"
    return s


def evidence_comment(f: dict[str, Any], link: Callable[[str], str]) -> str:
    rows = [
        f"- {evidence_line(e, link)}"
        + (
            f"; shows {', '.join(f'`{i}`' for i in e['shows'])}"
            if e.get("shows")
            else ""
        )
        for e in f["evidence"]
    ]
    basis = (
        f"{f['matched_queries']} of {f['queries']}"
        if f.get("matched_queries") is not None
        else str(f["queries"])
    )
    return (
        f"**Evidence** ({f['strength']}): {plural(len(f['evidence']), 'query pattern')} the line rests on, "
        f"{basis} queries in all. A count is how many queries share the pattern's shape; it is not a count of "
        "queries that make the mistake or follow the rule.\n\n"
        + "\n".join(rows)
        + f"\n\n<sub>Finding `{f['id']}` · recorded in the commit trailers.</sub>"
    )


def evals_covering(repo: Repo, tables: set) -> list[str]:
    keys = id_keys(tables)
    return [p.id for p in repo.pages({"eval"}) if id_keys(p.covers) & keys]


def _needle(f: dict[str, Any]) -> str:
    if f["kind"] == "join_key":
        return f"  references: {f['references']}"
    if f["kind"] == "depends_on":
        return f"- {f['references']}"
    return R.bullet(f)


def _line_of(f: dict[str, Any], lines: list[str]) -> int | None:
    """Where the finding's line is in the rendered file; a depends_on item sits at its list's indent."""
    needle = _needle(f)
    return next(
        (
            i
            for i, line in enumerate(lines)
            if line == needle or (f["kind"] == "depends_on" and line.strip() == needle)
        ),
        None,
    )


def _guidance(f: dict[str, Any]) -> str:
    if f["kind"] == "join_key":
        return f"join key `{f['column']}` → `{f['references']}`"
    if f["kind"] == "depends_on":
        return f"depends on `{f['references']}`: {f['text']}"
    return f["text"]


def branch_slug(scope: str, label: str, limit: int = 60) -> str:
    """`<scope>-<label>` for a branch, at most `limit` characters. The scope keeps up to 24; a long label is cut in
    the middle, keeping its start and a trailing `-<6 hex>` hash, so labels that differ only in the hash stay apart."""

    def slug(x: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", x.lower()).strip("-")

    place, name = slug(scope)[:24].strip("-"), slug(label)
    room = limit - len(place) - 1
    if len(name) > room:
        tail = name[-7:] if re.search(r"-[0-9a-f]{6}$", name) else ""
        name = name[: room - len(tail)].rstrip("-") + tail
    return f"{place}-{name}".strip("-")[:limit].rstrip("-")


def open_finding_prs(
    repo: Repo,
    gh_repo: str,
    findings: list[dict[str, Any]],
    scope: str,
    result: dict[str, Any],
    link: Callable[[str], str],
    out_dir: str,
    base_branch: str = "main",
    dry_run: bool = False,
    violations: str | None = None,
) -> list[dict[str, Any]]:
    """`violations`: where the review's violations went (an issue reference), named in each PR."""
    cwd = str(repo.path)
    model = str(result.get("model", "")).split(".")[-1]
    by_rc: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for f in findings:
        by_rc[f["root_cause"]].append(f)
    made = []
    for rc, fs in by_rc.items():
        slug = branch_slug(scope, rc)
        branch = f"agent/{slug}"
        files = R.render(fs, repo.read)
        checks = R.validate(files, repo.read)
        failed = [
            (c["file"], x["check"])
            for c in checks
            for x in c["checks"]
            if not x["pass"]
        ]
        if failed:
            made.append({"root_cause": rc, "error": f"checks failed: {failed}"})
            continue
        page_kinds = {f["page_kind"] for f in fs}
        covers = {p.id: p.covers for p in repo.pages({"guide"})}
        tables = {
            t
            for f in fs
            for t in (
                [f["page"]] if f["page_kind"] == "table" else covers.get(f["page"], [])
            )
        }
        evals = evals_covering(repo, tables)
        names = {
            p.id: p.fm.get("title") or p.fm.get("name") or p.id for p in repo.pages()
        }
        pages = sorted({f["page"] for f in fs})
        subject = (
            names.get(pages[0], pages[0]) if len(pages) == 1 else scope.split(":")[-1]
        )
        title = f"{subject}: {plural(len(fs), 'addition')} from how people query it"
        # A PR that packs several root causes names each line's own (`theme`).
        themes = list(dict.fromkeys(f.get("theme") or rc for f in fs))
        packed = len(themes) > 1
        cause = rc if packed else themes[0]
        L = [
            (
                "People's queries follow guidance this page doesn't state. DataHub's semantic anchors (patterns "
                "mined from query history) show it; without it, an agent or analyst reading the page misses what "
                "these queries already do."
            ),
            "",
            "| Adds | Where | Theme | Backed by |"
            if packed
            else "| Adds | Where | Backed by |",
            "|---|---|---|---|" if packed else "|---|---|---|",
        ]
        for f in fs:
            g = _guidance(f)
            where = f"`{f['page']}` › {f.get('section') or ('frontmatter' if f['kind'] == 'depends_on' else f['kind'])}"
            by_anchor: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for e in f["evidence"]:
                by_anchor[e["anchor"]].append(e)
            backed = "; ".join(
                f"{plural(sum(e['queries'] for e in es), 'query', 'queries')} in "
                f"{plural(len(es), 'pattern')} ([view]({link(a)}))"
                for a, es in by_anchor.items()
            )
            theme = f" {f.get('theme') or rc} |" if packed else ""
            L.append(f"| {g} | {where} |{theme} {backed} |")
        L += [
            "",
            (
                "**To decide:** merge to accept; delete a line in the diff to reject it. Each line has a review "
                "comment with its evidence. Nothing already on the page changes."
            ),
            (
                f"**Answers:** ctx test runs the {plural(len(evals), 'eval')} on these tables against this PR; "
                "its comment shows whether answers change."
            ),
        ]
        if violations:
            L.append(
                f"**Not in this PR:** queries that break rules the page already states go to their owners: {violations}."
            )
        distinct = [f for f in fs if f.get("distinct_from")]
        if distinct:
            L += ["", "Other pages cover nearby ground. What these lines add:", ""]
            L += [
                f"- {f['text'][:80] + ('…' if len(f['text']) > 80 else '')}: {f['distinct_from']}"
                for f in distinct
            ]
        L += [
            "",
            "<details><summary>How this was produced</summary>",
            "",
            f"A scheduled review of `{scope}` by the {AGENT}. "
            + (
                f"Themes: {', '.join(f'`{t}`' for t in themes)}."
                if packed
                else f"Root cause `{cause}`."
            )
            + " Nothing hand-edited.",
            "",
            "| File | Checks passed |",
            "|---|---|",
        ]
        L += [
            f"| `{c['file']}` | {sum(x['pass'] for x in c['checks'])}/{len(c['checks'])} |"
            for c in checks
        ]
        if any(f["kind"] not in ("join_key", "depends_on") for f in fs):
            L += [
                "",
                (
                    "Every added line also passed the writing lint (guidance not observation, sentence length, one "
                    "instruction, imperative and active, 'Do not' negatives, no -ing forms, the ctx.yaml vocabulary) "
                    "and the check that it does not restate the page."
                ),
            ]
        L += [
            "",
            (
                "Every line also passed the writing lint (guidance not observation, sentence length, one "
                "instruction, imperative and active, 'Do not' negatives, no -ing forms, the ctx.yaml vocabulary) "
                "and the check that it does not restate the page. Provenance: `Finding:` and `Evidence:` trailers "
                "on the commit, so `git blame` leads from any line here."
            ),
            "",
            f"Run: {model}, tools only, {result.get('turns')} turns, {result.get('seconds')} s"
            + (f", ${result['cost_usd']:.2f}" if result.get("cost_usd") else "")
            + f". Pages: {', '.join(sorted(page_kinds))}.",
            *(
                [f"Coverage: {result['coverage_line']}"]
                if result.get("coverage_line")
                else []
            ),
            "",
            "The agent's summary, verbatim:",
            "",
            result.get("summary") or "",
            "",
            "</details>",
            "",
            FOOTER,
        ]
        body = "\n".join(L)
        msg = (
            f"docs({scope.split(':')[-1]}): {cause}\n\n"
            + "\n".join(f"- {_guidance(f)}" for f in fs)
            + "\n\n"
            + "\n".join(trailers(fs, model))
        )
        comments = []
        for f in fs:
            path = f["path"]
            lines = files[path].split("\n")
            at = _line_of(f, lines)
            if at is not None:
                comments.append(
                    {
                        "path": path,
                        "line": at + 1,
                        "side": "RIGHT",
                        "body": evidence_comment(f, link),
                    }
                )
        if dry_run:
            d = os.path.join(out_dir, "prs", slug)
            os.makedirs(d, exist_ok=True)
            for path, content in files.items():
                os.makedirs(
                    os.path.dirname(os.path.join(d, "files", path)), exist_ok=True
                )
                with open(os.path.join(d, "files", path), "w") as fh:
                    fh.write(content)
            with open(os.path.join(d, "pr.md"), "w") as fh:
                fh.write(
                    f"# {title}\n\n{body}\n\n## Commit message\n\n```\n{msg}\n```\n"
                )
            with open(os.path.join(d, "comments.json"), "w") as fh:
                json.dump(comments, fh, indent=1)
            made.append({"root_cause": rc, "dry_run": d})
            continue
        sh(cwd, "git", "fetch", "-q", "origin")
        sh(cwd, "git", "checkout", "-q", "-B", branch, f"origin/{base_branch}")
        for path, content in files.items():
            with open(os.path.join(cwd, repo.prefix + path), "w") as fh:
                fh.write(content)
        sh(cwd, "git", "add", *[repo.prefix + p for p in files])
        sh(cwd, "git", "commit", "-q", "-F", "-", input_text=msg)
        sh(cwd, "git", "push", "-q", "-f", "origin", branch)
        pr = gh_api(
            cwd,
            gh_repo,
            "POST",
            "pulls",
            {"title": title, "head": branch, "base": base_branch, "body": body},
        )
        if comments:
            gh_api(
                cwd,
                gh_repo,
                "POST",
                f"pulls/{pr['number']}/reviews",
                {
                    "event": "COMMENT",
                    "comments": comments,
                    "body": "Evidence for each addition.",
                },
            )
        made.append({"root_cause": rc, "pr": pr["number"], "url": pr["html_url"]})
    return made


def proposal_title(p: dict[str, Any]) -> str:
    name = p["page"].split(":", 1)[-1].split(".")[-1]
    if p.get("aligns_with"):
        return f"eval({name[:50]}): follow {p['aligns_with']}"
    return f"proposal({name}): {p['change_kind']} {p['target_rule'][:60]}"


def proposal_body(p: dict[str, Any], link: Callable[[str], str]) -> str:
    """Why the change, what backs it, how to decide. An eval proposal is backed by the page it follows."""
    if p.get("aligns_with"):
        backing = (
            f"**Follows `{p['aligns_with']}`:**\n\n> {p['page_quote']}\n\n"
            "This changes a test, not guidance. The answer check grades with the evals as published in DataHub, so "
            "this takes effect on PRs once it is published."
        )
    else:
        backing = "**Evidence:** " + (
            "; ".join(evidence_line(e, link) for e in p["evidence"]) or "none"
        )
    return (
        f"**Proposal: {p['change_kind']} `{p['target_rule']}` on `{p['page']}`.** Merging accepts; closing "
        "rejects. When closing, say why in a comment: the agent records your decision and will not propose it "
        f"again.\n\n**Rationale:** {p['rationale']}\n\n**Data check:** {p.get('data_check') or 'none'}\n\n"
        f"{backing}\n\n{proposal_marker(p['page'], p['path'], p['change_kind'], p['target_rule'])}\n\n{FOOTER}\n"
    )


def open_proposal_pr(
    repo: Repo,
    gh_repo: str,
    p: dict[str, Any],
    link: Callable[[str], str],
    base_branch: str = "main",
    dry_run_dir: str | None = None,
) -> int:
    """A change to curated text, alone in its PR. Closing it with a comment records a decision. With
    `dry_run_dir`, writes the changed file and the PR body there instead and returns 0. Raises ValueError when
    `current_text` no longer appears exactly once in the file."""
    old = repo.read(p["path"])
    if old is None or old.count(p["current_text"]) != 1:
        raise ValueError(
            f"proposal {p['id']}: current_text no longer appears exactly once in {p['path']}"
        )
    title, body = proposal_title(p), proposal_body(p, link)
    if dry_run_dir:
        out = Path(dry_run_dir) / f"proposal-{p['id']}"
        (out / "files" / p["path"]).parent.mkdir(parents=True, exist_ok=True)
        (out / "files" / p["path"]).write_text(
            old.replace(p["current_text"], p["proposed_text"], 1)
        )
        (out / "pr.md").write_text(f"# {title}\n\n{body}")
        return 0
    cwd = str(repo.path)
    name = p["page"].split(":", 1)[-1].split(".")[-1]
    branch = f"agent/proposal-{name}-{p['id']}"
    sh(cwd, "git", "fetch", "-q", "origin")
    sh(cwd, "git", "checkout", "-q", "-B", branch, f"origin/{base_branch}")
    full = repo.path / (repo.prefix + p["path"])
    full.write_text(full.read_text().replace(p["current_text"], p["proposed_text"], 1))
    sh(cwd, "git", "add", repo.prefix + p["path"])
    sh(cwd, "git", "commit", "-q", "-m", title)
    sh(cwd, "git", "push", "-q", "-f", "origin", branch)
    pr = gh_api(
        cwd,
        gh_repo,
        "POST",
        "pulls",
        {"title": title, "head": branch, "base": base_branch, "body": body},
    )
    return pr["number"]


def violations_issue(
    violations: list[dict[str, Any]], scope: str, link: Callable[[str], str]
) -> tuple[str, str]:
    """The issue's title and body. The rule is quoted as text: a rule with its own code spans breaks inside one."""
    L = [
        (
            f"Queries that skip rules the context repo states, found in the review of `{scope}`. These are fixes "
            "for the queries (dashboards, notebooks, agents), not for the pages."
        ),
        "",
    ]
    for v in violations:
        ev = "; ".join(evidence_line(e, link) for e in v["evidence"])
        L += [
            (
                f"- **`{v['page']}`** says: {v['rule'].rstrip('.')}."
                f"{' (Settled by an owner decision.)' if v.get('settled') else ''} {v['note']} Evidence: {ev}"
            )
        ]
    L += ["", FOOTER]
    return f"Queries skip stated rules ({scope})", "\n".join(L)


def file_violations(
    repo: Repo,
    gh_repo: str,
    violations: list[dict[str, Any]],
    scope: str,
    link: Callable[[str], str],
    dry_run_dir: str | None = None,
) -> int | str | None:
    """Queries that skip a stated rule go to the owners of those queries as one issue, not onto the page. With
    `dry_run_dir`, the issue is written there and its path returned."""
    if not violations:
        return None
    title, body = violations_issue(violations, scope, link)
    if dry_run_dir:
        path = os.path.join(dry_run_dir, "violations-issue.md")
        os.makedirs(dry_run_dir, exist_ok=True)
        with open(path, "w") as fh:
            fh.write(f"# {title}\n\n{body}\n")
        return path
    issue = gh_api(
        str(repo.path), gh_repo, "POST", "issues", {"title": title, "body": body}
    )
    return issue["number"]
