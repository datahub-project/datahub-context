# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Owners from CODEOWNERS (SPEC §7.8): which entries GitHub gives a path, and each entry as the
DataHub user or group it names.

The model: owners come from CODEOWNERS, one line per folder, with `owners.map` in ctx.yaml where a GitHub handle or
team differs from its DataHub user or group; a page's own `owners` is the exception, for that page alone.

A page or eval whose `owners` names no one (absent, empty, or only `TODO(owner)` placeholders) takes its owners
from the repo's CODEOWNERS at deploy: the last rule whose pattern matches its path, as GitHub reads the file. An
entry resolves to a DataHub owner as follows: `owners.map` in ctx.yaml maps it to a URN explicitly; else
`@org/team` is the DataHub group whose id or name is `team`, `@user` the DataHub user whose id or username is
`user`, and an email the user with that id or email. Matching ignores case. An entry that resolves to nothing, or
to more than one, is listed by the deploy; it is never an error.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterable
from typing import Any

CODEOWNERS = "CODEOWNERS"
# Where GitHub looks for CODEOWNERS, in its order; it uses the first it finds.
PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

Rule = tuple[
    re.Pattern[str], bool, bool, list[str]
]  # pattern, directory only, direct children only, owners


def _translate(pattern: str) -> str:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "\\" and i + 1 < len(pattern):
            out.append(re.escape(pattern[i + 1]))
            i += 2
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return "".join(out)


def parse(text: str) -> list[Rule]:
    """The rules of a CODEOWNERS file, in order. A line is a pattern and its owners; `#` starts a comment."""
    rules: list[Rule] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        # A backslash escapes a space in a path (`docs/My\ Notes/`), as GitHub reads it.
        parts = re.split(r"(?<!\\)\s+", line)
        pattern, owners = parts[0], []
        for token in parts[1:]:
            if token.startswith("#"):
                break
            owners.append(token)
        directory = pattern.endswith("/")
        body = pattern.strip("/")
        if not body:
            body, directory = "**", False
        # gitignore's rule, which GitHub follows: a slash at the start or in the middle anchors the pattern.
        anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
        regex = ("" if anchored else "(?:.*/)?") + _translate(body)
        rules.append((re.compile(regex), directory, body.endswith("/*"), owners))
    return rules


def owners_for(rules: list[Rule], path: str) -> list[str]:
    """The owners GitHub gives `path` (from the git repo root): the last matching rule's, which may be none."""
    parts = path.strip("/").split("/")
    ancestors = ["/".join(parts[:i]) for i in range(1, len(parts))]
    for regex, directory, direct, owners in reversed(rules):
        candidates = ([] if directory else [path.strip("/")]) + (
            [] if direct else ancestors
        )
        if any(regex.fullmatch(c) for c in candidates):
            return list(owners)
    return []


# A placeholder owner (SPEC §7.8): TODO, then anything that cannot continue an identity, so `todo@example.com` and
# `todo.bot` are owners.
PLACEHOLDER = re.compile(r"(?i)todo(?![\w@]|\.\w)")


def _listed(value: Any) -> list[str]:
    if value is None:
        return []
    return [
        str(v).strip()
        for v in (value if isinstance(value, list) else [value])
        if v and str(v).strip()
    ]


# The team `ctx init` writes in CODEOWNERS for everything outside a domain; the file's header calls it a placeholder.
INIT_ADMINS = "@context-admins"
PLACEHOLDER_WHY = (
    "is a placeholder (ctx init writes it), so it names no owner and is not looked up: replace it in CODEOWNERS "
    "with a real GitHub team"
)


def placeholder_entry(entry: str) -> bool:
    """An owner entry (in `owners` or CODEOWNERS) that names no one yet: empty, a placeholder (`TODO(owner)`), a team
    in the placeholder org `ctx init` writes without --codeowners-team-prefix (`@TODO/<domain>-owners`), or init's
    `@context-admins`."""
    e = entry.strip()
    return (
        not e
        or e.casefold() == INIT_ADMINS
        or bool(PLACEHOLDER.match(e.removeprefix("@")))
    )


def names_anyone(value: Any) -> bool:
    """Whether an `owners` value names anyone: an entry that is not a placeholder (`placeholder_entry`). One that
    does not (absent, empty, only placeholders) takes its owners from CODEOWNERS."""
    return any(not placeholder_entry(e) for e in _listed(value))


def effective(value: Any, rules: list[Rule], path: str) -> tuple[list[str], bool]:
    """(the owners a page or eval at `path` (from the git repo root) has, as a deploy gives them; whether they come
    from CODEOWNERS): its `owners` without placeholders when they name anyone, else the entries CODEOWNERS gives
    `path`, placeholder teams left out. Read from the repo alone: an entry counts whether or not DataHub has it."""
    if names_anyone(value):
        return [e for e in _listed(value) if not placeholder_entry(e)], False
    return [e for e in owners_for(rules, path) if not placeholder_entry(e)], True


def rules_from(show: Callable[[str], str | None]) -> list[Rule]:
    """The rules of the CODEOWNERS file GitHub reads, given `show` (a path from the git root to its text, or
    None); [] when there is none."""
    for rel in PATHS:
        text = show(rel)
        if text is not None:
            return parse(text)
    return []


def load(repo: Any) -> tuple[str | None, list[Rule]]:
    """(the CODEOWNERS file GitHub reads in `repo`, from the git root; its rules), or (None, []) when it has none.
    Read at the repo's ref when it has one, else from the working tree."""
    for rel in PATHS:
        try:
            if repo.ref:
                text = repo.git("show", f"{repo.ref}:{rel}")
            else:
                f = repo.path / rel
                text = f.read_text(encoding="utf-8") if f.is_file() else None
        except (subprocess.CalledProcessError, OSError, UnicodeDecodeError):
            text = None
        if text is not None:
            return rel, parse(text)
    return None, []


# ------------------------------------------------------------------------------------------- resolution

_SEARCH = (
    "query ctxOwnerSearch($types: [EntityType!], $q: String!) { searchAcrossEntities(input: "
    "{types: $types, query: $q, start: 0, count: 50}) { searchResults { entity { urn "
    "... on CorpGroup { name properties { displayName email } } "
    "... on CorpUser { username properties { email } } } } } }"
)
_EXISTS = (
    "query ctxOwnerExists($urns: [String!]!) { entities(urns: $urns) { urn "
    "... on CorpUser { exists } ... on CorpGroup { exists } } }"
)


def mapping(cfg: dict[str, Any]) -> dict[str, str]:
    """`owners.map` in ctx.yaml: each CODEOWNERS entry (case ignored) to the DataHub URN it names. A value that is
    no user or group URN is left out (`map_problems` says why)."""
    raw = (
        (cfg.get("owners") or {}).get("map")
        if isinstance(cfg.get("owners"), dict)
        else None
    )
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip().casefold(): str(v).strip()
        for k, v in raw.items()
        if k
        and str(v or "").strip().startswith(("urn:li:corpuser:", "urn:li:corpGroup:"))
    }


def map_problems(cfg: dict[str, Any]) -> list[str]:
    """An invalid `owners` block in ctx.yaml, as `<where>: <what>`."""
    block = cfg.get("owners")
    if block is None:
        return []
    if not isinstance(block, dict) or set(block) - {"map"}:
        return ["owners: must be a mapping with one key, map"]
    raw = block.get("map")
    if raw is None:
        return []
    if not isinstance(raw, dict):
        return [
            "owners.map: must map each CODEOWNERS entry to a DataHub user or group URN"
        ]
    return [
        f"owners.map: {k}: {v!r} is not a urn:li:corpuser: or urn:li:corpGroup: URN"
        for k, v in raw.items()
        if not str(v or "").startswith(("urn:li:corpuser:", "urn:li:corpGroup:"))
    ]


# entry -> (the URN it names or None, why it names none, whether the lookup failed): shared by one deploy's
# lookups, so an entry named by pages and evals is asked once.
Cache = dict[str, tuple[str | None, str, bool]]


def resolve(
    entries: Iterable[str],
    run_gql: Callable[[str, dict[str, Any]], Any],
    explicit: dict[str, str] | None = None,
    cache: Cache | None = None,
) -> tuple[dict[str, str], dict[str, str], set[str]]:
    """({entry: the DataHub user or group URN it names}, {entry: why it names none}, {each entry whose lookup
    failed}) for each CODEOWNERS entry. A failed lookup is not "no one": the caller never removes an owner for it.
    When every lookup this call makes fails (DataHub answers none: an older DataHub, a token refused reading
    users), this raises with the first error, so the caller says it once. `cache` is shared across calls."""
    explicit = explicit or {}
    cache = {} if cache is None else cache
    found: dict[str, str] = {}
    why: dict[str, str] = {}
    errored: set[str] = set()
    errors: list[str] = []
    asked = 0
    for entry in sorted(set(entries)):
        mapped = explicit.get(entry.casefold())
        if mapped:
            found[entry] = mapped
            continue
        if placeholder_entry(entry):
            why[entry] = PLACEHOLDER_WHY
            continue
        if not entry.startswith("@") and not EMAIL.fullmatch(entry):
            why[entry] = "is not a GitHub user, team or email"
            continue
        if entry not in cache:
            asked += 1
            try:
                urn, problem = _one(entry, run_gql)
                cache[entry] = (urn, problem, False)
            except Exception as e:  # noqa: BLE001 - one entry's lookup is that entry's warning
                errors.append(str(e)[:200])
                cache[entry] = (
                    None,
                    f"could not be looked up in DataHub: {errors[-1]}",
                    True,
                )
        urn, problem, failed = cache[entry]
        if urn:
            found[entry] = urn
        else:
            why[entry] = problem
            if failed:
                errored.add(entry)
    if asked and len(errors) == asked:
        for entry in [e for e, v in cache.items() if v[2]]:
            del cache[entry]  # never cached as an answer
        raise RuntimeError(errors[0])
    return found, why, errored


def ownerless(
    governed: dict[str, list[str]],
    found: dict[str, str],
    errored: Iterable[str] = (),
) -> tuple[list[str], list[str]]:
    """(the files of `governed` that publish with no owner because no entry CODEOWNERS gives them names a DataHub
    user or group; the entries of those files that are not placeholders, which `owners.map` can map). `governed`:
    each file whose owners come from CODEOWNERS, with the entries CODEOWNERS gives it; `found`, `errored`: what
    `resolve` returned for them. A file whose lookup failed is not one: what its owners are is unknown. A file
    whose entries are all placeholders is not one either: it names no one to map (ctx check lists those)."""
    failed = set(errored)
    files: list[str] = []
    entries: set[str] = set()
    for path, listed in governed.items():
        real = [e for e in listed if not placeholder_entry(e)]
        if real and not any(e in found or e in failed for e in listed):
            files.append(path)
            entries.update(real)
    return sorted(files), sorted(entries)


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}{'' if n == 1 else 's'}"


def ownerless_line(pages: int, evals: int, entries: list[str]) -> str:
    """One line for `ownerless`: how many pages and evals publish with no owners, and the CODEOWNERS entries to
    map under `owners.map`."""
    what = " and ".join(
        x
        for x in (
            _count(pages, "page") if pages else "",
            _count(evals, "eval") if evals else "",
        )
        if x
    )
    one = pages + evals == 1
    return (
        f"{what} publish{'es' if one else ''} with no owners: CODEOWNERS "
        f"entr{'y' if len(entries) == 1 else 'ies'} {', '.join(entries)} "
        f"name{'s' if len(entries) == 1 else ''} no DataHub user or group; map "
        f"{'it' if len(entries) == 1 else 'them'} under owners.map in ctx.yaml"
    )


def map_lines(entries: Iterable[str]) -> list[str]:
    """`owners.map` lines for ctx.yaml, ready to fill: each entry to the DataHub user (`@user`, an email) or group
    (`@org/team`) it should name, its id left as `<?>`."""
    out = ["owners:", "  map:"]
    for entry in sorted(set(entries)):
        kind = "corpGroup" if entry.startswith("@") and "/" in entry else "corpuser"
        out.append(f'    "{entry}": urn:li:{kind}:<?>')
    return out


def _exists(run_gql: Callable[[str, dict[str, Any]], Any], urn: str) -> bool:
    data = run_gql(_EXISTS, {"urns": [urn]}) or {}
    return any(
        e and e.get("urn") == urn and e.get("exists")
        for e in data.get("entities") or []
    )


def _search(
    run_gql: Callable[[str, dict[str, Any]], Any], kind: str, query: str
) -> list[dict[str, Any]]:
    data = run_gql(_SEARCH, {"types": [kind], "q": query}) or {}
    results = (data.get("searchAcrossEntities") or {}).get("searchResults") or []
    return [r["entity"] for r in results if r and r.get("entity")]


def _one(
    entry: str, run_gql: Callable[[str, dict[str, Any]], Any]
) -> tuple[str | None, str]:
    key = entry.casefold()
    if entry.startswith("@") and "/" in entry:
        team = entry.split("/", 1)[1]
        kind, label, names = "CORP_GROUP", "group", (team.casefold(),)
        direct = f"urn:li:corpGroup:{team}"
    elif entry.startswith("@"):
        user = entry[1:]
        kind, label, names = "CORP_USER", "user", (user.casefold(),)
        direct = f"urn:li:corpuser:{user}"
    elif EMAIL.fullmatch(entry):
        kind, label, names = "CORP_USER", "user", (key,)
        direct = f"urn:li:corpuser:{entry}"
    else:
        return None, "is not a GitHub user, team or email"
    if _exists(run_gql, direct):
        return direct, ""
    target = names[0]

    def ids(e: dict[str, Any]) -> set[str]:
        props = e.get("properties") or {}
        values = {
            e["urn"].split(":", 3)[-1],
            e.get("username"),
            e.get("name"),
            props.get("displayName"),
        }
        if kind == "CORP_USER" or EMAIL.fullmatch(entry):
            values.add(props.get("email"))
        return {str(v).strip().casefold() for v in values if v}

    hits = sorted(
        {e["urn"] for e in _search(run_gql, kind, target) if target in ids(e)}
    )
    if len(hits) == 1:
        return hits[0], ""
    if hits:
        return None, (
            f"names {len(hits)} DataHub {label}s ({', '.join(hits)}): map it to one under owners.map in ctx.yaml"
        )
    return None, (
        f"names no DataHub {label} (none has the id or name {target}): create it in DataHub, or map the entry "
        "under owners.map in ctx.yaml"
    )
