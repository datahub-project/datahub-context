# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Writing rules for agent-written lines: guidance not observations, ASD-STE100 (adapted), the repo vocabulary,
and no restating what the page already says. Each check returns the reason a line is rejected, or None."""

import re
from collections.abc import Iterable

OBSERVATION = re.compile(
    r"\b\d+\s*(of|/|out of)\s*\d+\b|\d+(\.\d+)?\s*%|\b(observed|observation|observations|queries|query patterns?|"
    r"usually|typically|often|frequently|rarely|most (analysts|queries|users|dashboards)|today|currently|recently|"
    r"in practice|people|analysts|dashboards)\b",
    re.IGNORECASE,
)
LINE_TYPES = ("rule", "caution", "note")
COMMANDS = (
    "filter",
    "use",
    "join",
    "deduplicate",
    "remove",
    "apply",
    "add",
    "divide",
    "convert",
    "select",
    "count",
    "group",
    "do not",
    "cast",
    "compare",
    "take",
    "keep",
    "read",
    "query",
    "sum",
    "multiply",
    "order",
    "match",
    "treat",
    "check",
    "exclude",
    "include",
    "start",
    "map",
)
CONDITION = re.compile(r"^(if|when|for|to|before|after)\b[^,]*,\s*", re.IGNORECASE)
ING_OK = {
    "during",
    "string",
    "nothing",
    "something",
    "anything",
    "thing",
    "things",
    "bring",
    "missing",
    "existing",
    "pending",
    "remaining",
    "following",
    "including",
    "billing",
    "ending",
    "starting",
    "rolling",
    "routing",
    "onboarding",
    "pricing",
    "ingestion",
}
PASSIVE = re.compile(r"\b(is|are|be|been|was|were)\s+(\w+ed|\w+en)\b", re.IGNORECASE)
STOP_IDS = {
    "false",
    "true",
    "and",
    "or",
    "is",
    "not",
    "the",
    "a",
    "an",
    "to",
    "of",
    "on",
    "in",
    "for",
    "by",
    "x",
}


def vocabulary(cfg: dict) -> dict[str, str]:
    """Discouraged word -> preferred word, from ctx.yaml `vocabulary`."""
    banned: dict[str, str] = {}
    for group in ("verbs", "terms"):
        for preferred, alts in ((cfg.get("vocabulary") or {}).get(group) or {}).items():
            for a in alts or []:
                banned[a.lower()] = preferred
    return banned


def _plain(text: str) -> str:
    return re.sub(
        r"\(inferred\)", "", re.sub(r"`[^`]*`", "X", text), flags=re.IGNORECASE
    )


def sentences(text: str) -> list[str]:
    return [
        s.strip() for s in re.split(r"(?<=[.!?])\s+", _plain(text).strip()) if s.strip()
    ]


def is_command(s: str) -> bool:
    s = CONDITION.sub("", s).strip().lower()
    return any(s.startswith(c + " ") or s == c for c in COMMANDS)


def observation(text: str) -> str | None:
    m = OBSERVATION.search(text)
    if m:
        return (
            f"page text must be durable guidance (what to do, when, what goes wrong otherwise), not an "
            f"observation. Found '{m.group(0)}'. Evidence belongs in the evidence argument, not the sentence."
        )
    return None


def ste(
    text: str, line_type: str, vocab: dict[str, str], technical: Iterable[str] = ()
) -> str | None:
    if line_type not in LINE_TYPES:
        return f"line_type must be one of {LINE_TYPES}"
    plain = _plain(text)
    tech = {t.lower() for t in technical}
    if ";" in plain:
        return "STE: do not join statements with a semicolon. Write separate sentences."
    for word, preferred in vocab.items():
        if re.search(rf"\b{re.escape(word)}\b", plain, re.IGNORECASE):
            return (
                f"Vocabulary: write '{preferred}', not '{word}' (ctx.yaml vocabulary)."
            )
    m = re.search(r"\b(never|don't|dont|avoid|should|must not)\b", plain, re.IGNORECASE)
    if m and line_type != "note":
        return f"STE: write negative commands as 'Do not …', and commands in the imperative. Found '{m.group(0)}'."
    sents = sentences(text)
    if not sents:
        return "empty line"
    if len(sents) > 6:
        return "STE: at most 6 sentences in one line."
    limit = 25 if line_type == "note" else 20
    for s in sents:
        n = len(re.findall(r"[A-Za-z0-9']+", s))
        if n > limit:
            return (
                f"STE: sentence has {n} words; the limit for a {line_type} is {limit} (code spans count as one). "
                f"Split it: '{s[:80]}…'"
            )
        ing = [
            w
            for w in re.findall(r"\b([A-Za-z]+ing)\b", s)
            if w.lower() not in ING_OK and w.lower() not in tech
        ]
        if ing:
            return (
                f"STE: do not use -ing forms ('{ing[0]}'). Use a simple verb or a separate sentence. If it is a "
                "data value or a name, put it in backticks."
            )
        if re.search(
            r",\s*and\s+(" + "|".join(c for c in COMMANDS if " " not in c) + r")\b",
            s,
            re.IGNORECASE,
        ):
            return "STE: one instruction per sentence. Put the second command in its own sentence."
    if line_type in ("rule", "caution"):
        if not is_command(sents[0]):
            return (
                "STE: a rule or caution starts with a command, optionally after a condition ('If …, filter …'). "
                f"Start with one of: {', '.join(c.capitalize() for c in COMMANDS[:10])}, … or use line_type 'note'."
            )
        if PASSIVE.search(sents[0]):
            return "STE: use the active voice in commands."
    if line_type == "caution" and len(sents) < 2:
        return "STE: a caution gives the command, then a separate sentence with the wrong result it prevents."
    if line_type == "note" and is_command(sents[0]):
        return "STE: a note is descriptive. Use line_type 'rule' for a command."
    return None


def identifiers(text: str) -> set:
    """Code identifiers in a line: everything in backticks, plus ALLCAPS / snake_case words outside them."""
    ids = set()
    for span in re.findall(r"`([^`]*)`", text):
        ids |= {w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", span)}
    rest = re.sub(r"`[^`]*`", " ", text)
    ids |= {
        w.lower()
        for w in re.findall(
            r"\b(?:_?[A-Z][A-Z0-9_]{2,}|_?[a-z0-9]+_[a-z0-9_]+)\b", rest
        )
    }
    return {i for i in ids if i not in STOP_IDS and not i.isdigit()}


def statements(body: str) -> list[str]:
    """Bullets and prose sentences of a page body; what a new line must not restate."""
    out = []
    for line in body.split("\n"):
        line = line.strip()
        if not line or line.startswith(("#", "```")):
            continue
        line = re.sub(r"^([-*]|\d+\.)\s+", "", line)
        out += [s for s in re.split(r"(?<=[.!?])\s+", line) if s]
    return out


def restates(text: str, existing: Iterable[str], threshold: float = 0.75) -> str | None:
    new = identifiers(text)
    if len(new) < 2:
        return None
    for line in existing:
        if len(new & identifiers(line)) / len(new) >= threshold:
            return line
    return None
