# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Whether a change to a page can reach an agent. Shared by the gate (CI) and `ctx test --dry-run` / `ctx status`.

A page reads the same when its title, its frontmatter values and its body words are unchanged: renaming `name:` to
`title:`, reordering or requoting YAML, and reflowing whitespace do not change what DataHub serves. Anything else,
including any frontmatter value, counts as a change. Stdlib and PyYAML only: gate.py imports this from its own folder.
"""

import yaml

TITLE_KEYS = ("title", "name")  # the connector takes the title from either


def agent_view(text: str | None) -> tuple | None:
    """(title, other frontmatter, body words), or None for a missing file or one without frontmatter."""
    if not text or not text.startswith("---\n") or text.count("---\n") < 2:
        return None
    _, fm_text, body = text.split("---\n", 2)
    try:
        fm = yaml.safe_load(fm_text)
    except (yaml.YAMLError, ValueError):  # ValueError: a date YAML rejects
        return None
    if not isinstance(fm, dict):
        return None
    title = next((fm[k] for k in TITLE_KEYS if fm.get(k)), None)
    rest = {k: v for k, v in fm.items() if k not in TITLE_KEYS}
    return (title, yaml.safe_dump(rest, sort_keys=True), " ".join(body.split()))


def reads_the_same(old: str | None, new: str | None) -> bool:
    """True when both versions exist and an agent would be served the same page."""
    a, b = agent_view(old), agent_view(new)
    return a is not None and a == b


def same_yaml(old: str | None, new: str | None) -> bool:
    """True when both versions of a YAML file (an eval) parse to the same value."""
    if old is None or new is None:
        return False
    try:
        return yaml.safe_load(old) == yaml.safe_load(new)
    except (yaml.YAMLError, ValueError):
        return False
