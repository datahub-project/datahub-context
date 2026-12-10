# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Reporters ctx ships: `github` (the PR comment, the job summary and an annotation) and `json` (a file)."""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path
from typing import Any

import requests

from datahub_context.answer.report import MARKER, fit
from datahub_context.plugins import Reporter, TestReport

API = "https://api.github.com"
LEVEL = {
    "fail": "error",
    "static": "error",
    "checks": "error",
    "inconclusive": "warning",
    "error": "error",
}
TITLE = {
    "pass": "nothing got worse",
    "baseline": "baseline recorded",
    "skipped": "evals not run",
    "fail": "an eval got worse",
    "static": "static tests failed; no eval ran",
    "checks": "a check failed (the evals ran)",
    "inconclusive": "inconclusive: some evals gave no result or mixed results",
}


def errored_line(rep: TestReport) -> str:
    """The evals that errored and why, in one line (`every eval errored: LLM gateway unavailable (502)`), from the
    verdict the envelope carries; empty when none did."""
    e = ((rep.envelope or {}).get("verdict") or {}).get("errored") or {}
    if not e:
        return ""
    who = "every eval" if e.get("all") else f"{e.get('evals')} of {e.get('of')} evals"
    return f"{who} errored: {e.get('heading')}"


def pull_number(event_path: str | None) -> int | None:
    """The pull request a GitHub Actions event is about, from the event payload."""
    if not event_path or not Path(event_path).exists():
        return None
    event = json.loads(Path(event_path).read_text())
    pr = event.get("pull_request") or {}
    num = pr.get("number") or event.get("number")
    return int(num) if num else None


class GitHubReporter(Reporter):
    """In GitHub Actions: posts the summary as the PR comment (one comment, found by its marker and updated in
    place), appends it to the job summary, and annotates the run when the check failed or was inconclusive.
    The job's exit code stays the check's result. Needs GITHUB_TOKEN (or GH_TOKEN) with pull-requests: write."""

    name = "github"

    def __init__(self, session: Any = None):
        self.http = session or requests.Session()

    def _token(self) -> str | None:
        return os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    def available(self) -> str | None:
        if not os.environ.get("GITHUB_REPOSITORY"):
            return "not in GitHub Actions (no GITHUB_REPOSITORY)"
        if not self._token():
            return "no GITHUB_TOKEN or GH_TOKEN"
        return None

    def _api(self, method: str, url: str, **kw: Any) -> Any:
        r = self.http.request(
            method,
            url,
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Accept": "application/vnd.github+json",
            },
            timeout=30,
            **kw,
        )
        r.raise_for_status()
        return r

    def _existing(self, repo: str, pr: int) -> int | None:
        url: str | None = f"{API}/repos/{repo}/issues/{pr}/comments?per_page=100"
        found = None
        while url:
            r = self._api("GET", url)
            for c in r.json():
                if str(c.get("body") or "").startswith(MARKER):
                    found = c["id"]
            url = (r.links.get("next") or {}).get("url")
        return found

    def report(self, rep: TestReport) -> str:
        done = []
        rep = dataclasses.replace(rep, summary=fit(rep.summary)) if rep.summary else rep
        summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_file and rep.summary:
            with open(summary_file, "a", encoding="utf-8") as f:
                f.write(rep.summary.rstrip("\n") + "\n")
            done.append("job summary")
        level = LEVEL.get(rep.status)
        errored = errored_line(rep)
        if level:
            title = TITLE.get(rep.status, f"exit {rep.exit_code}")
            if errored and rep.status == "inconclusive":
                title = f"inconclusive: {errored}"
            print(f"::{level} title=ctx test::{title}", file=sys.stderr)
            done.append("annotation")
        elif errored:
            # A run that passed on the evals that ran still says some errored, and why.
            print(f"::warning title=ctx test::{errored}", file=sys.stderr)
            done.append("annotation")
        repo = os.environ.get("GITHUB_REPOSITORY") or ""
        pr = pull_number(os.environ.get("GITHUB_EVENT_PATH"))
        if pr and rep.summary:
            body = {"body": rep.summary}
            cid = self._existing(repo, pr)
            if cid:
                self._api(
                    "PATCH", f"{API}/repos/{repo}/issues/comments/{cid}", json=body
                )
                done.append(f"PR #{pr} comment (updated)")
            else:
                self._api("POST", f"{API}/repos/{repo}/issues/{pr}/comments", json=body)
                done.append(f"PR #{pr} comment")
        return ", ".join(done) or "nothing to report (no pull request, no summary)"


class JsonReporter(Reporter):
    """Writes the ctx/v1 envelope `ctx test --json` prints to <out>/ctx-test.json, for CI to keep beside the
    results while people read the text output."""

    name = "json"

    def report(self, rep: TestReport) -> str:
        path = rep.out / "ctx-test.json"
        path.write_text(json.dumps(rep.envelope, indent=1, default=str) + "\n")
        return str(path)
