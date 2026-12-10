# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The OKF check: every markdown file is a concept with a `type` (OKF001-OKF003), `index.md` and `log.md` are
listings without frontmatter (OKF004), the trust and lifecycle fields take OKF's shapes (OKF005-OKF008), an eval
file is YAML ctx can read (OKF002), and every listing is what `ctx check --fix` would write (IDX001, a ctx rule)."""

from collections.abc import Mapping
from typing import Any

from datahub_context.builtin.standards.okf import nodes as okf_nodes
from datahub_context.builtin.standards.okf.listing import indexes
from datahub_context.builtin.standards.okf.model import (
    ACTOR,
    RESERVED,
    STATUS,
    _events,
    okf_datetime,
    split_frontmatter,
    yaml_problem,
)
from datahub_context.ir import Node, Resolve
from datahub_context.lint import Finding
from datahub_context.pages import Repo, kind_of, reads_frontmatter, unreadable
from datahub_context.standard import OKF, Standard, bundle_files, bundle_texts


class Okf(Standard):
    manifest = OKF

    def check(self, repo: Repo, files: Mapping[str, str]) -> list[Finding]:
        return conformance(repo) + listing_findings(repo, files)

    def nodes(self, repo: Repo, at: Resolve) -> list[Node]:
        return okf_nodes.nodes(repo, at)


def _okf_fields(path: str, fm: dict[str, Any]) -> list[Finding]:
    out = []
    if "status" in fm and fm["status"] not in STATUS:
        out.append(
            Finding(
                path,
                "error",
                f"status: '{fm['status']}' is not an OKF lifecycle status ({', '.join(STATUS)})",
                rule="OKF005",
            )
        )
    if "stale_after" in fm and not okf_datetime(fm["stale_after"]):
        out.append(
            Finding(
                path,
                "error",
                f"stale_after: '{fm['stale_after']}' must be an ISO 8601 datetime with a UTC offset, "
                "like 2027-01-31T00:00:00Z (OKF §5.5)",
                rule="OKF006",
            )
        )
    actors = []
    if "generated" in fm:
        g = fm["generated"]
        if not isinstance(g, dict) or not g.get("by"):
            out.append(
                Finding(
                    path,
                    "error",
                    "generated: needs `by`, an actor (OKF §5.2)",
                    rule="OKF007",
                )
            )
        else:
            actors.append(str(g["by"]))
            if g.get("at") and not okf_datetime(g["at"]):
                out.append(
                    Finding(
                        path,
                        "error",
                        "generated.at: must be an ISO 8601 datetime with a UTC offset",
                        rule="OKF007",
                    )
                )
    if "verified" in fm:
        for ev in _events(fm["verified"]):
            if (
                not isinstance(ev, dict)
                or not ev.get("by")
                or not okf_datetime(ev.get("at", ""))
            ):
                out.append(
                    Finding(
                        path,
                        "error",
                        "verified: each event is {by: <actor>, at: <ISO datetime>} (OKF §5.2)",
                        rule="OKF007",
                    )
                )
            else:
                actors.append(str(ev["by"]))
    for a in actors:
        if not ACTOR.match(a):
            out.append(
                Finding(
                    path,
                    "warning",
                    f"actor '{a}' does not follow OKF's convention: human:<id>, process:<id> or <producer>/<version>",
                    rule="OKF008",
                )
            )
    return out


def _eval_yaml_finding(path: str, text: str) -> list[Finding]:
    """An eval file is all frontmatter: YAML ctx cannot read is OKF002, else ctx would skip the eval unseen."""
    e = unreadable(path, text)
    if e is not None:
        problem, line = yaml_problem(e, text=text)
        return [
            Finding(
                path,
                "error",
                f"eval is not valid YAML: {problem}",
                rule="OKF002",
                line=line,
            )
        ]
    return []


def conformance(repo: Repo) -> list[Finding]:
    """OKF v0.2 conformance (OKF §11), plus the shapes of the trust and lifecycle fields when present."""
    out = []
    for path in bundle_files(repo):
        if repo.in_skill(path):
            continue  # a skill bundle's files are not concepts: the skill rules check them
        if kind_of(path) == "eval":
            out.extend(_eval_yaml_finding(path, repo.read(path) or ""))
            continue
        if not path.endswith(".md"):
            continue
        text = repo.read(path) or ""
        try:
            fm, _ = split_frontmatter(text, strict=reads_frontmatter(path, text))
        except ValueError as e:
            out.append(
                Finding(
                    path,
                    "error",
                    str(e),
                    rule="OKF002",
                    line=getattr(e, "line", None),
                )
            )
            continue
        name = path.rsplit("/", 1)[-1]
        if name in RESERVED:
            if fm is not None and not (
                path == "index.md" and set(fm) <= {"okf_version"}
            ):
                where = path[: -len(name)] or "./"
                out.append(
                    Finding(
                        path,
                        "error",
                        f"{name} is reserved for a listing and takes no frontmatter (OKF §8, §9); move the "
                        f"concept to its own file in {where} (`ctx migrate okf` does this)",
                        rule="OKF004",
                    )
                )
            continue
        if fm is None:
            out.append(
                Finding(
                    path,
                    "error",
                    "no frontmatter; every concept needs at least `type` (OKF §4.1)"
                    + (
                        ": a README takes `type: Readme`; add it, then run `ctx check --fix` to refresh the listings"
                        if name == "README.md"
                        else ""
                    ),
                    rule="OKF001",
                )
            )
            continue
        if not str(fm.get("type") or "").strip():
            out.append(
                Finding(
                    path, "error", "frontmatter has no `type` (OKF §4.1)", rule="OKF003"
                )
            )
        out.extend(_okf_fields(path, fm))
    return out


def listing_findings(
    repo: Repo, files: Mapping[str, str] | None = None
) -> list[Finding]:
    """index.md listings match what `ctx check --fix` would write."""
    files = files if files is not None else bundle_texts(repo)
    out = []
    for path, text in indexes(files, repo.layout()).items():
        current = files.get(path)
        if current != text:
            out.append(
                Finding(
                    path,
                    "error",
                    "missing"
                    if current is None
                    else "out of date with the pages it lists",
                    rule="IDX001",
                )
            )
    return out
