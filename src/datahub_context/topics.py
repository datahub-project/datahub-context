# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The guide `ctx explain` serves. An agent working in a repo has only the installed ctx, never its source or
specification, so what it needs to understand ships here, one markdown file per topic in `guide/`.

A topic file is `# Title`, a blank line, a one-line summary, a blank line, then the text."""

from importlib import resources

ORDER = (
    "start",
    "model",
    "layout",
    "domains",
    "owners",
    "policies",
    "skills",
    "identity-map",
    "deploy",
    "lifecycle",
    "output",
    "rules",
    "plugins",
    "import",
    "evals",
    "telemetry",
)


def _load() -> dict[str, tuple[str, str, str]]:
    out = {}
    for name in ORDER:
        raw = (resources.files("datahub_context") / "guide" / f"{name}.md").read_text()
        head, summary, body = raw.split("\n\n", 2)
        out[name] = (head.removeprefix("# ").strip(), summary.strip(), body.strip())
    return out


_GUIDE = _load()
TOPICS: dict[str, tuple[str, str]] = {k: (t, x) for k, (t, _, x) in _GUIDE.items()}
SUMMARIES: dict[str, str] = {k: s for k, (_, s, _) in _GUIDE.items()}

INTRO = (
    "ctx keeps context for analytics agents (guides, gotchas, tables, metrics, evals) as plain files in git, tests\n"
    "every change against DataHub, and publishes it there. This is its guide: read the topic for the job at hand."
)
