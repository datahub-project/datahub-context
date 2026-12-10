# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""What differs between the repo and DataHub, page by page, for `ctx deploy --check --diff` and the drift issue.

`diffs` turns a deploy's `Drift` into plain data (the JSON `edited_in_datahub.diff`); `text_lines` renders it for a
terminal or a run log, `markdown` for a GitHub issue or job summary. The repo is the `-` side, DataHub the `+` side.
Both renderers take a size budget: a GitHub issue body holds at most 65,536 characters, so a long diff is cut per
page and overall, with a note that says how much was left out and to run `ctx deploy --check --diff` locally.

The `+` side is DataHub's, which the repo does not have, so what reaches GitHub (the run log, the issue, the job
summary) follows `drift_diff` on the datahub target: `private_only` (the default) shows the text and values only
when the GitHub repo is private, `always` shows them, `never` does not. A page's entry then keeps which fields
differ and who edited (`withhold`). Locally, `--diff` always shows everything: it is the user's own terminal.
"""

import difflib
import html
import json
import re
from typing import Any

from datahub_context.deploy import added_owners_advice
from datahub_context.deploy_evals import canonical

KEY = "drift_diff"
PRIVATE_ONLY = "private_only"
ALWAYS = "always"
NEVER = "never"
SETTINGS = (PRIVATE_ONLY, ALWAYS, NEVER)
# The drift workflow sets it to the GitHub repo's `private` (true or false); anything else is unknown.
PRIVATE_ENV = "CTX_REPO_PRIVATE"
LOCAL = "run `ctx deploy --check --diff` locally for all of it"
# What fits a GitHub issue body (65,536 characters) with room to spare.
ISSUE_BUDGET = 60_000
# The run-log budget in GitHub Actions: the drift workflow puts the log in its issue and cuts it at 60,000 bytes.
LOG_BUDGET = 40_000
PAGE_LINES = 200
PAGE_CHARS = 12_000
# Most values listed per key and side; the rest are counted.
MAX_VALUES = 20
# Indent of a page's lines in the log: four spaces or more, so no line can close a markdown fence around the log.
INDENT = "    "
FIELD_NAMES = {
    "content": "title or text",
    "glossary_terms": "glossary terms",
}
REPO_CHANGED = "this page also changed in the repo since it was deployed; copying the + lines would undo those changes"


def problems(target: dict[str, Any] | None) -> list[str]:
    """An invalid `drift_diff` setting on the datahub target, as `<where>: <what>`."""
    if not target or KEY not in target or target[KEY] in SETTINGS:
        return []
    return [
        f"publish.targets.datahub.{KEY}: must be {', '.join(SETTINGS)}, not {target[KEY]!r}"
    ]


def shown(target: dict[str, Any] | None, private: str | None) -> bool:
    """Whether GitHub may show DataHub's text and values: per `drift_diff`, and `private` ("true" when the repo is
    private; anything else, unknown included, counts as public)."""
    setting = (target or {}).get(KEY) or PRIVATE_ONLY
    if setting == ALWAYS:
        return True
    if setting == NEVER:
        return False
    return (private or "").strip().lower() == "true"


def withhold(pages: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The entries without DataHub's text, title or values: which fields differ, who edited, and why."""
    keep = (
        "fields",
        "added",
        "by",
        "at",
        "kept",
        "repo_changed",
        "eval",
        "owners_from",
    )
    return {
        p: {**{k: e[k] for k in keep if k in e}, "withheld": True}
        for p, e in pages.items()
    }


def clean(text: str) -> str:
    """Text any output can encode: a lone surrogate becomes U+FFFD."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _one_line(text: str) -> str:
    return " ".join(clean(text).split())


def diffs(drift: Any) -> dict[str, dict[str, Any]]:
    """Per page DataHub differs on: what changed (fields, and keys added in DataHub: added), who last edited the
    text in DataHub (by, at), whether this run kept the change (kept), whether the file also changed in the repo
    since it was deployed (repo_changed), the title (repo, datahub) and the text as a unified diff when they
    differ, per key the tags, owners and terms only in the repo or only in DataHub, and, for owners added in
    DataHub, where the page's owners come from (owners_from: its frontmatter, or CODEOWNERS)."""
    added: dict[str, dict[str, list[str]]] = drift.added_in_datahub
    owners_from: dict[str, dict[str, Any]] = getattr(drift, "owners_from", {}) or {}
    paths = list(dict.fromkeys(drift.overwritten + drift.kept + list(added)))
    out: dict[str, dict[str, Any]] = {}
    for path in paths:
        d = drift.details.get(path) or {}
        fields = list(d.get("fields") or [])
        entry: dict[str, Any] = {"fields": fields, "kept": path in drift.kept}
        more = sorted(k for k in (added.get(path) or {}) if k not in fields)
        if more:
            entry["added"] = more
        if d.get("by"):
            entry["by"] = d["by"]
            if d.get("at"):
                entry["at"] = d["at"]
        if d.get("repo_changed"):
            entry["repo_changed"] = True
        if "owners" in (added.get(path) or {}) and path in owners_from:
            entry["owners_from"] = owners_from[path]
        texts = drift.texts.get(path)
        if texts:
            (repo_title, repo_text), (dh_title, dh_text) = (
                texts["repo"],
                texts["datahub"],
            )
            if repo_title != dh_title:
                entry["title"] = {
                    "repo": clean(repo_title),
                    "datahub": clean(dh_title),
                }
            offset = (getattr(drift, "offsets", None) or {}).get(path, 0)
            text = unified(path, clean(repo_text), clean(dh_text), offset)
            if text:
                entry["text"] = text
        values: dict[str, dict[str, list[str]]] = {}
        for key, v in (drift.values.get(path) or {}).items():
            if key in fields:
                values[key] = v
        for key, urns in (added.get(path) or {}).items():
            if key not in values:
                values[key] = {"only_in_repo": [], "only_in_datahub": list(urns)}
        if values:
            entry["values"] = {
                k: {side: [clean(u) for u in us] for side, us in values[k].items()}
                for k in sorted(values)
            }
        out[path] = entry
    return out


# Longest value shown for an eval's field; an accepted query can be long.
EVAL_VALUE_CHARS = 500


def _eval_raw(key: str, value: Any) -> list[str]:
    """One field of an eval in canonical form (deploy_evals.canonical), as the items to compare, newlines kept."""
    if value in (None, "", [], {}):
        return []
    items: list[str] = []
    if key == "referenceOutputs":
        items = [str((o or {}).get("output", "")) for o in value]
    elif key == "conditions":
        for c in value:
            if c.get("type") == "LLM_JUDGE":
                items.append(
                    f"LLM_JUDGE: {(c.get('llmJudge') or {}).get('guidelines') or ''}"
                )
            elif c.get("type") == "ASSET_REFERENCE":
                ref = c.get("assetReference") or {}
                items += [f"must reference {u}" for u in ref.get("mustReference") or []]
                items += [
                    f"must not reference {u}" for u in ref.get("mustNotReference") or []
                ]
            else:
                items.append(json.dumps(c, sort_keys=True, default=str))
    else:
        items = [str(value)]
    return [clean(x) for x in items]


def _eval_items(key: str, value: Any) -> list[str]:
    """One field of an eval in canonical form, as one-line items to list, each cut at EVAL_VALUE_CHARS."""
    out = []
    for x in _eval_raw(key, value):
        x = _one_line(x)
        out.append(x if len(x) <= EVAL_VALUE_CHARS else x[: EVAL_VALUE_CHARS - 1] + "…")
    return out


def _multi_line(items: list[str]) -> bool:
    return any("\n" in x.strip() for x in items)


# Fields that hold a list of items (each labelled by its position); the others hold one value.
LIST_FIELDS = ("referenceOutputs", "conditions")


def _kind(key: str, item: str) -> str:
    """What sort of item it is, so an LLM judge's guidelines are compared with an LLM judge's."""
    if key != "conditions":
        return key
    for kind in ("LLM_JUDGE:", "must not reference ", "must reference "):
        if item.startswith(kind):
            return kind
    return "other"


def _line_diffs(path: str, key: str, repo: list[str], datahub: list[str]) -> list[str]:
    """Each item only in the repo against the most alike item of its kind only in DataHub (a missing one is empty),
    as a unified line diff, so an edit inside a long answer shows as the lines it changed. Each side is labelled by
    the item's own position in its list (a condition: among the conditions of its kind)."""
    only_a = [(i, x) for i, x in enumerate(repo, 1) if x not in datahub]
    only_b = [(j, y) for j, y in enumerate(datahub, 1) if y not in repo]
    pairs: list[tuple[tuple[int, str] | None, tuple[int, str] | None]] = []
    free = list(only_a)
    for j, y in only_b:
        same = [(i, x) for i, x in free if _kind(key, x) == _kind(key, y)]
        best = max(
            same,
            key=lambda ix: difflib.SequenceMatcher(None, ix[1], y).ratio(),
            default=None,
        )
        if best is not None:
            free.remove(best)
        pairs.append((best, (j, y)))
    pairs += [((i, x), None) for i, x in free]
    pairs.sort(key=lambda p: (p[0] or (10**9, ""))[0])

    def label(side: str, item: tuple[int, str] | None, items: list[str]) -> str:
        if key not in LIST_FIELDS:
            return f"{side}/{path} {key}"
        if item is None:
            return f"{side}/{path} {key} (none)"
        if key != "conditions":
            return f"{side}/{path} {key}[{item[0]}]"
        # ctx groups conditions by kind (deploy_evals.canonical), so a condition is numbered among its kind.
        kind = _kind(key, item[1])
        n = sum(1 for x in items[: item[0]] if _kind(key, x) == kind)
        return f"{side}/{path} {key} {kind.rstrip(': ')}[{n}]"

    out: list[str] = []
    for a, b in pairs:
        out += difflib.unified_diff(
            (a[1] if a else "").strip("\n").splitlines(),
            (b[1] if b else "").strip("\n").splitlines(),
            fromfile=label("repo", a, repo),
            tofile=label("DataHub", b, datahub),
            lineterm="",
        )
    return out


def eval_diffs(
    edited: dict[str, list[str]],
    repo: dict[str, dict[str, Any]],
    datahub: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Per eval edited in DataHub (SPEC §5.8), an entry in `diffs`' shape: the fields that differ and, where the
    deploy hook gave DataHub's values (`datahub`: path to field to its canonical value) and the repo has the eval
    (`repo`: path to its definition), each field's items only in the repo and only in DataHub. A field with a
    multi-line item (an accepted query, guidelines, a question) is a unified line diff in `text`, as a page's is."""
    out: dict[str, dict[str, Any]] = {}
    for path, fields in edited.items():
        entry: dict[str, Any] = {"fields": list(fields), "kept": False, "eval": True}
        theirs, ours = datahub.get(path), repo.get(path)
        values: dict[str, dict[str, list[str]]] = {}
        text: list[str] = []
        if isinstance(theirs, dict) and ours is not None:
            mine = canonical(ours)
            for key in fields:
                if key not in theirs:
                    continue
                raw_a, raw_b = (
                    _eval_raw(key, mine.get(key)),
                    _eval_raw(key, theirs[key]),
                )
                if _multi_line(raw_a + raw_b):
                    lines = _line_diffs(path, key, raw_a, raw_b)
                    if lines:
                        text += lines
                        continue
                a, b = _eval_items(key, mine.get(key)), _eval_items(key, theirs[key])
                only_a, only_b = (
                    [x for x in a if x not in b],
                    [x for x in b if x not in a],
                )
                if not (only_a or only_b):  # the same items in another order
                    only_a, only_b = a, b
                values[key] = {"only_in_repo": only_a, "only_in_datahub": only_b}
        if values:
            entry["values"] = {k: values[k] for k in sorted(values)}
        if text:
            entry["text"] = "\n".join(text)
        out[path] = entry
    return out


_HUNK = re.compile(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@")


def unified(path: str, repo_text: str, datahub_text: str, offset: int = 0) -> str:
    """The page's text as a unified diff, repo (-) to DataHub (+); empty when they match. Leading blank lines do
    not count, as for the published hash. `offset`: the lines of the file before `repo_text` (its frontmatter), so
    hunk line numbers are the file's; DataHub's side is numbered where its lines would go in the file."""
    a, b = repo_text.lstrip("\n"), datahub_text.lstrip("\n")
    if a == b:
        return ""
    shift = offset + len(repo_text) - len(a)

    def renumber(line: str) -> str:
        m = _HUNK.match(line) if shift else None
        if not m:
            return line
        old, new = int(m.group(1)) + shift, int(m.group(3)) + shift
        return (
            f"@@ -{old}{m.group(2) or ''} +{new}{m.group(4) or ''} @@" + line[m.end() :]
        )

    return "\n".join(
        renumber(line)
        for line in difflib.unified_diff(
            a.splitlines(),
            b.splitlines(),
            fromfile=f"repo/{path}",
            tofile=f"DataHub/{path}",
            lineterm="",
        )
    )


def _who(entry: dict[str, Any]) -> str:
    if not entry.get("by"):
        return ""
    by = re.sub(r"^urn:li:corpuser:", "", entry["by"])
    return f"last edited in DataHub by {by}" + (
        f" at {entry['at']}" if entry.get("at") else ""
    )


def _what(entry: dict[str, Any]) -> str:
    fields = [FIELD_NAMES.get(f, f) for f in entry["fields"]]
    added = [FIELD_NAMES.get(k, k) for k in entry.get("added") or []]
    parts = ["eval"] if entry.get("eval") else []
    if fields:
        parts.append("changed: " + ", ".join(fields))
    if added:
        parts.append("added in DataHub: " + ", ".join(added))
    if entry.get("kept"):
        parts.append("kept this run (--keep)")
    return "; ".join(parts)


def _head(entry: dict[str, Any]) -> str:
    return _one_line("; ".join(x for x in (_what(entry), _who(entry)) if x))


def _chars(line: str) -> int:
    return len(line) + 1


def _bytes(line: str) -> int:
    return len(line.encode("utf-8")) + 1


def _cut(
    text: str, max_lines: int | None, room: int | None, size: Any = _chars
) -> tuple[str, int]:
    """The first lines of `text` within both limits (`room` measured by `size`), and how many were left out."""
    lines = text.split("\n")
    kept: list[str] = []
    used = 0
    for line in lines:
        if max_lines is not None and len(kept) >= max_lines:
            break
        if room is not None and used + size(line) > room:
            break
        kept.append(line)
        used += size(line)
    return "\n".join(kept), len(lines) - len(kept)


def _value_rows(entry: dict[str, Any]) -> list[tuple[str, str, list[str], int]]:
    """(field, side, values, how many more) for each side of each key that has values."""
    rows = []
    for key, v in (entry.get("values") or {}).items():
        for side, label in (
            ("only_in_repo", "in the repo, not in DataHub"),
            ("only_in_datahub", "in DataHub, not in the repo"),
        ):
            if v[side]:
                rows.append(
                    (
                        FIELD_NAMES.get(key, key),
                        label,
                        [_one_line(x) for x in v[side][:MAX_VALUES]],
                        max(len(v[side]) - MAX_VALUES, 0),
                    )
                )
    return rows


def _owners_note(entry: dict[str, Any]) -> str | None:
    """For owners added in DataHub: where the page's owners come from, so the fix goes there."""
    if "owners_from" not in entry:
        return None
    return "owners added in DataHub: " + added_owners_advice(entry["owners_from"])


def _withheld_note(entry: dict[str, Any]) -> str | None:
    if not entry.get("withheld"):
        return None
    return (
        "the text and values are left out (drift_diff on the datahub target; this repo may be public): "
        "run `ctx deploy --check --diff` locally"
    )


def text_lines(
    pages: dict[str, dict[str, Any]], budget: int | None = None
) -> list[str]:
    """The diff for a terminal or a run log. Each page's lines are indented four spaces or more, so none can close a
    markdown fence the log is put in. With `budget` (bytes), each page's text is cut at PAGE_LINES lines and the
    whole stops before `budget`, saying what was left out."""
    if not pages:
        return []
    out = ["What differs, page by page (- the repo, + DataHub):"]
    cap_lines = PAGE_LINES if budget is not None else None
    for n, (path, entry) in enumerate(pages.items()):
        head = _head(entry)
        block = ["", INDENT + _one_line(path) + (f" ({head})" if head else "")]
        sub = INDENT + "  "
        for note in (
            _withheld_note(entry),
            REPO_CHANGED if entry.get("repo_changed") else None,
            _owners_note(entry),
        ):
            if note:
                block.append(f"{sub}note: {_one_line(note)}")
        if "title" in entry:
            block.append(f"{sub}title: - {_one_line(entry['title']['repo'])}")
            block.append(f"{sub}       + {_one_line(entry['title']['datahub'])}")
        for name, label, values, more in _value_rows(entry):
            block.append(
                f"{sub}{name} {label}: {', '.join(values)}"
                + (f" and {more} more" if more else "")
            )
        if entry.get("text"):
            room = (
                None
                if budget is None
                else max(budget - _size(out) - _size(block) - 400, 0)
            )
            # Each line is printed with `sub` before it.
            text, cut = _cut(
                entry["text"],
                cap_lines,
                room,
                size=lambda x, sub=sub: _bytes(sub + x),
            )
            block += [sub + x for x in text.split("\n")] if text else []
            if cut:
                block.append(f"{sub}... {cut} more lines: {LOCAL}")
        if budget is not None and _size(out + block) > budget - 200:
            out.append("")
            out.append(f"... {len(pages) - n} more pages: {LOCAL}")
            return out
        out += block
    return out


def _size(lines: list[str]) -> int:
    return sum(_bytes(x) for x in lines)


def fence(text: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def code(value: str) -> str:
    """`value` on one line as inline code: nothing in it is markup or a mention."""
    value = _one_line(value)
    longest = max((len(m) for m in re.findall(r"`+", value)), default=0)
    tick = "`" * (longest + 1)
    pad = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{tick}{pad}{value}{pad}{tick}"


# What GitHub links outside code: @someone (a mention, even written &#64;; not an email), #123 at a word's start,
# owner/repo#123 and GH-123 (issues). A zero-width space after the sign reads the same and links nothing. URLs are
# left whole: a fragment (`page#sec`) is part of the link.
ZWSP = "\u200b"
URL = re.compile(r"https?://\S+")
LINKS = re.compile(
    r"(?<![\w.+-])@(?=[\w-])"  # a mention, not the @ of an email
    r"|(?<!\w)#(?=\d)"  # #123
    r"|(?<=\w/)[\w.-]+#(?=\d)"  # owner/repo#123
    r"|(?<![\w-])GH-(?=\d)",
    re.I,
)


def unlink(text: str) -> str:
    """`text` with no @mention or issue reference GitHub would link; URLs untouched."""
    out, at = [], 0
    for m in URL.finditer(text):
        out += [
            LINKS.sub(lambda x: x.group(0) + ZWSP, text[at : m.start()]),
            m.group(0),
        ]
        at = m.end()
    out.append(LINKS.sub(lambda x: x.group(0) + ZWSP, text[at:]))
    return "".join(out)


def html_line(text: str) -> str:
    """`text` on one line for HTML outside code: escaped, mentioning nobody and linking no issue."""
    return unlink(html.escape(_one_line(text), quote=False))


def _md_page(path: str, entry: dict[str, Any], max_chars: int) -> str:
    head = _head(entry)
    summary = f"<code>{html.escape(_one_line(path), quote=False)}</code>" + (
        f": {html_line(head)}" if head else ""
    )
    parts = [f"<details><summary>{summary}</summary>", ""]
    for note in (
        _withheld_note(entry),
        REPO_CHANGED if entry.get("repo_changed") else None,
    ):
        if note:
            parts += [f"*Note: {note}.*", ""]
    owners = _owners_note(entry)
    if owners:
        # Entries are GitHub handles: as text outside code they would mention people.
        parts += [f"*Note: {html_line(owners)}.*", ""]
    if "title" in entry:
        parts += [
            f"- title in the repo: {code(entry['title']['repo'])}",
            f"- title in DataHub: {code(entry['title']['datahub'])}",
        ]
    for name, label, values, more in _value_rows(entry):
        parts.append(
            f"- {name} {label}: "
            + ", ".join(code(v) for v in values)
            + (f" and {more} more" if more else "")
        )
    if parts[-1] != "":
        parts.append("")
    if entry.get("text"):
        room = max_chars - len("\n".join(parts)) - 300
        text, more_lines = _cut(entry["text"], PAGE_LINES, max(room, 0))
        if text:
            f = fence(text)
            parts += [f"{f}diff", text, f, ""]
        if more_lines:
            parts += [f"*{more_lines} more lines: {LOCAL}.*", ""]
    parts.append("</details>")
    return "\n".join(parts)


def markdown(
    pages: dict[str, dict[str, Any]],
    *,
    intro: list[str],
    footer: list[str],
    budget: int = ISSUE_BUDGET,
) -> str:
    """The diff as GitHub markdown: `intro`, one collapsible block per page (the text fenced as diff, the title,
    tags, owners and terms as short lists), then `footer`. Never longer than `budget` characters: a page that does
    not fit is left out and counted, and the later ones that fit are still shown."""
    head = "\n".join(
        intro
        + [
            "",
            "Each page or eval below shows the repo's version as `-` and DataHub's as `+`.",
            "",
            "",
        ]
    )
    tail = "\n".join(["", *footer]) if footer else ""
    body: list[str] = []
    room = budget - len(head) - len(tail) - 300
    left_out = 0
    for path, entry in pages.items():
        cap = min(PAGE_CHARS, room - sum(len(b) + 2 for b in body))
        block = _md_page(path, entry, cap) if cap >= 1_000 else None
        if block is None or len(block) > cap:
            left_out += 1
            continue
        body.append(block)
    if left_out:
        body.append(f"*{left_out} more pages: {LOCAL}.*")
    return clean(head + "\n\n".join(body) + "\n" + tail + "\n")
