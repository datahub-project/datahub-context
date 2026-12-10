# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The checks `ctx check` runs that are not one standard's: the profile in ctx.yaml (PRF001-PRF003) and an
eval's SQL files (EVL003), then every standard in `datahub_context.standard`, in run order: OKF (every page and
the listings), Apache Ossie (semantic models and metrics), RDF (the ontology). Each standard lives in
`builtin/standards/<name>/`; the names it had here keep their import path."""

import posixpath
import re
from collections.abc import Callable
from typing import Any

from jsonschema import Draft202012Validator

from datahub_context import agent_skills, ruleset, standard

# OKF moved to builtin/standards/okf; these names keep their import path here.
from datahub_context.builtin.standards.okf.check import (  # noqa: E402
    conformance,
    listing_findings,
)
from datahub_context.builtin.standards.okf.listing import (  # noqa: E402
    TOP_INDEXED as TOP_INDEXED,
)
from datahub_context.builtin.standards.okf.listing import (  # noqa: E402
    indexed_dirs as indexed_dirs,
)
from datahub_context.builtin.standards.okf.listing import (
    indexes as indexes,  # noqa: E402
)
from datahub_context.builtin.standards.okf.listing import (  # noqa: E402
    render_index as render_index,
)
from datahub_context.builtin.standards.okf.model import ACTOR as ACTOR  # noqa: E402
from datahub_context.builtin.standards.okf.model import (  # noqa: E402
    RESERVED as RESERVED,
)
from datahub_context.builtin.standards.okf.model import STATUS as STATUS  # noqa: E402
from datahub_context.builtin.standards.okf.model import (  # noqa: E402
    FrontmatterError as FrontmatterError,
)
from datahub_context.builtin.standards.okf.model import (  # noqa: E402
    okf_datetime as okf_datetime,
)
from datahub_context.builtin.standards.okf.model import (  # noqa: E402
    split_frontmatter as split_frontmatter,
)
from datahub_context.builtin.standards.okf.model import (  # noqa: E402
    yaml_problem as yaml_problem,
)
from datahub_context.builtin.standards.ossie.check import Ossie
from datahub_context.builtin.standards.rdf.check import Rdf
from datahub_context.lint import Finding
from datahub_context.pages import Repo, classify
from datahub_context.standard import bundle_files as bundle_files
from datahub_context.standard import bundle_texts as bundle_texts

PROFILE_VERSION = "0.8"
OKF_VERSION = standard.OKF.version
OSSIE_VERSION = standard.OSSIE.version
RDF_VERSION = standard.RDF.version


def ossie_validator() -> Draft202012Validator:
    return Ossie.validator()


def ossie_findings(repo: Repo) -> list[Finding]:
    """Every semantic model validates against the Apache Ossie core schema (the Ossie standard)."""
    return Ossie().model_findings(repo)


def metric_findings(repo: Repo) -> list[Finding]:
    """Inline metrics, DATAHUB extensions and one home per metric (the Ossie standard)."""
    return Ossie().metric_findings(repo)


def rdf_findings(
    repo: Repo, parser: Callable[[str], Any] | None = None
) -> list[Finding]:
    """Every ontology file parses as RDF 1.1 Turtle (the RDF standard, `builtin/standards/rdf`)."""
    return Rdf(parser).check(repo)


def profile_findings(repo: Repo) -> list[Finding]:
    """ctx.yaml names the version of each standard the repo is written in."""
    profile = (repo.config().get("profile") or {}) if repo.read("ctx.yaml") else None
    if profile is None:
        return []
    out = []
    if "osi" in profile:
        out.append(
            Finding(
                "ctx.yaml",
                "error",
                f"profile.osi: OSI is now Apache Ossie; use `ossie: {OSSIE_VERSION}` (`ctx migrate okf` does this)",
                rule="PRF001",
            )
        )
    if profile.get("version") and _version(profile["version"]) < _version(
        PROFILE_VERSION
    ):
        out.append(
            Finding(
                "ctx.yaml",
                "warning",
                f"profile {profile['version']}; this ctx writes {PROFILE_VERSION}",
                rule="PRF003",
            )
        )
    for m in standard.manifests():
        if m.name not in profile:
            continue
        pinned = profile[m.name]
        if not standard.is_pin(pinned):
            # An opt-in standard named with no version is off; say so rather than read it either way silently.
            out.append(
                Finding(
                    "ctx.yaml",
                    "warning",
                    f"profile.{m.name}: {'false' if pinned is False else 'empty'}, so {m.name} does not apply; "
                    f"name a version ({', '.join(m.supported)}) or remove it",
                    rule="PRF002",
                )
            )
        elif str(pinned) not in m.supported:
            out.append(
                Finding(
                    "ctx.yaml",
                    "warning",
                    f"profile.{m.name}: {pinned}; this ctx checks {m.name} {', '.join(m.supported)}",
                    rule="PRF002",
                )
            )
    return out


def _version(v: object) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:2])


def missing_sql_findings(
    repo: Repo, files: dict[str, str] | None = None
) -> list[Finding]:
    """EVL003 (§7.6): a `reference_query` list item that names a `.sql` file not beside the eval's YAML (one
    that is missing, or whose path leaves the eval's folder). A single string is checked by NEW001 (§5.1)."""
    paths = set(files if files is not None else bundle_files(repo))
    out = []
    for rel in sorted(paths):
        if not rel.endswith((".yaml", ".yml")) or rel == "ctx.yaml":
            continue
        text = repo.read(rel)
        found = classify(rel, text) if text is not None else None
        if (
            text is None
            or not found
            or found[0] != "eval"
            or not isinstance(found[1].get("reference_query"), list)
        ):
            continue
        folder = posixpath.dirname(rel)
        for n, name in enumerate(found[1]["reference_query"], 1):
            if not (isinstance(name, str) and name.endswith(".sql")):
                continue
            target = posixpath.normpath(posixpath.join(folder, name))
            outside = posixpath.dirname(target) != folder
            if not outside and target in paths:
                continue
            token = re.compile(rf"(?<![\w./-]){re.escape(name)}(?![\w./-])")
            line = next(
                (i for i, x in enumerate(text.splitlines(), 1) if token.search(x)),
                None,
            )
            why = (
                "which is not in the eval's folder"
                if outside
                else "which is not beside the YAML"
            )
            out.append(
                Finding(
                    rel,
                    "error",
                    f"reference_query item {n} names {name}, {why}",
                    rule="EVL003",
                    line=line,
                )
            )
    return out


def okf_findings(repo: Repo) -> list[Finding]:
    """OKF v0.2 conformance (the OKF standard)."""
    return conformance(repo)


def index_findings(repo: Repo, files: dict[str, str] | None = None) -> list[Finding]:
    """index.md listings match what `ctx check --fix` would write (the OKF standard)."""
    return listing_findings(repo, files)


def findings(repo: Repo) -> list[Finding]:
    files = bundle_texts(repo)
    return (
        profile_findings(repo)
        # Only a repo that selects EVL003 pays for reading every eval again.
        + (
            missing_sql_findings(repo, files)
            if ruleset.resolve_or_default(repo.config())[0].runs("EVL003")
            else []
        )
        # The standards, in run order: OKF (its pages and listings), Ossie, RDF.
        + standard.findings(repo, files)
        # Team skills: Agent Skills bundles (SPEC §11).
        + agent_skills.findings(repo)
    )
