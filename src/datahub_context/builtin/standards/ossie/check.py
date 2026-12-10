# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The Ossie check. Every YAML or JSON file under `semantic/` or `domains/<d>/semantic/` is a semantic model that
validates against the Ossie core schema (OSS001, OSS002); an inline `metric:` is one Ossie Metric (OSS003); DATAHUB
extensions parse (OSS004); a model's datasets have distinct names (OSS005). It also reports two checks ctx shares
with pages: a metric has one home (DEF002), and placeholders `ctx new` wrote (NEW001)."""

import json
from collections.abc import Mapping

import yaml
from jsonschema import Draft202012Validator

from datahub_context import ruleset
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.builtin.standards.ossie import nodes as ossie_nodes
from datahub_context.ir import Node, Resolve
from datahub_context.lint import Finding
from datahub_context.pages import Repo
from datahub_context.standard import OSSIE, Standard, bundle_files

OSSIE_VERSION = OSSIE.version


class Ossie(Standard):
    manifest = OSSIE

    def check(
        self, repo: Repo, files: Mapping[str, str] | None = None
    ) -> list[Finding]:
        return self.model_findings(repo) + self.metric_findings(repo)

    def nodes(self, repo: Repo, at: Resolve) -> list[Node]:
        return ossie_nodes.nodes(repo, at)

    @staticmethod
    def validator(version: str = OSSIE_VERSION) -> Draft202012Validator:
        """The Ossie core schema of `version` (this ctx's newest by default)."""
        return ossie.validator(version)

    def model_findings(self, repo: Repo) -> list[Finding]:
        """Every semantic model validates against the Apache Ossie core schema of the version it declares (the
        repo's pinned one when it declares none ctx supports, so the schema reports that)."""
        pinned = ossie.pinned(repo.config())
        # OSS007 is not in the frozen preset: where it does not run, a newer model is checked as before (OSS002),
        # so no repo's model passes unchecked without a word.
        skip_newer = ruleset.resolve_or_default(repo.config())[0].runs("OSS007")
        out = []
        for path in self.files(repo):
            text = repo.read(path) or ""
            try:
                doc = (
                    json.loads(text) if path.endswith(".json") else yaml.safe_load(text)
                )
            except (json.JSONDecodeError, yaml.YAMLError) as e:
                out.append(
                    Finding(
                        path,
                        "error",
                        f"not valid {'JSON' if path.endswith('.json') else 'YAML'}: {e}",
                        rule="OSS001",
                    )
                )
                continue
            newer = ossie.newer_than_supported(doc)
            if newer and skip_newer:
                # A newer Ossie than this ctx vendors: checking it against an older schema would report errors
                # in a valid file, so say it was not checked.
                out.append(
                    Finding(
                        path,
                        "warning",
                        f"declares Ossie {newer}, newer than this ctx knows ({OSSIE.supported[-1]}): not checked;"
                        " upgrade datahub-context to check it",
                        rule="OSS007",
                    )
                )
                continue
            version = ossie.version_of(doc, pinned)
            for err in sorted(
                self.validator(version).iter_errors(doc),
                key=lambda x: list(x.absolute_path),
            ):
                where = "/".join(str(x) for x in err.absolute_path)
                out.append(
                    Finding(
                        path,
                        "error",
                        f"Ossie {version}: {where + ': ' if where else ''}{err.message}",
                        rule="OSS002",
                    )
                )
        return out

    def metric_findings(self, repo: Repo) -> list[Finding]:
        """Inline metrics are Ossie Metrics (OSS003), DATAHUB extensions parse (OSS004), and a metric has one home
        across semantic models and inline blocks (DEF002; pages that only `define` a metric are checked in lint)."""
        out: list[Finding] = []
        homes: dict[str, str] = {}

        def home(mid: str, path: str) -> None:
            if mid in homes and homes[mid] != path:
                out.append(
                    Finding(
                        path,
                        "error",
                        f"{mid} is already defined in {homes[mid]}; a metric has one home",
                        rule="DEF002",
                    )
                )
            homes.setdefault(mid, path)

        def ext(path: str, obj: dict, level: str, where: str) -> None:
            if ossie.extension(obj, level)[1]:
                out.append(
                    Finding(
                        path,
                        "error",
                        f"{where}: {ossie.extension(obj, level)[1]}",
                        rule="OSS004",
                    )
                )

        def placeholder(path: str, text: str, needle: str, message: str) -> None:
            """NEW001 for a placeholder `ctx new` wrote, at the line that holds it (the next one not yet reported)."""
            lines = [i + 1 for i, ln in enumerate(text.splitlines()) if needle in ln]
            taken = sum(
                f.path == path and f.rule == "NEW001" and needle in f.message
                for f in out
            )
            line = lines[taken] if taken < len(lines) else None
            out.append(Finding(path, "warning", message, rule="NEW001", line=line))

        layout = repo.layout()
        pinned = ossie.pinned(repo.config())
        for model in ossie.models(bundle_files(repo), repo.read, layout):
            ext(model.path, model.doc, "model", "model")
            named = ossie.declared_domain(model.doc)
            if named and layout.domains and named not in layout.domains:
                # The domain names its metrics globally (`<domain>.<name>`), so a typo would rename them all.
                out.append(
                    Finding(
                        model.path,
                        "error",
                        f"DATAHUB extension domain: {named} is not declared in ctx.yaml "
                        f"({', '.join(sorted(layout.domains))})",
                        rule="DOM001",
                    )
                )
            folder = layout.under(model.path, "semantic")[1]
            if named and folder and named != folder:
                # The declaration wins (§4.5), so every metric in the domain's folder is named for another domain.
                out.append(
                    Finding(
                        model.path,
                        "warning",
                        f"in {folder}'s folder but its DATAHUB extension declares domain {named}, so its metrics "
                        f"are {named}'s: move the file to {layout.path_of(named)}/semantic/, or fix domain:",
                        rule="DOM002",
                    )
                )
            names = [
                str(d.get("name"))
                for d in model.doc.get("datasets") or []
                if isinstance(d, dict)
            ]
            for name in sorted({n for n in names if names.count(n) > 1}):
                # Ossie names a dataset uniquely in its model; the JSON schema cannot say so (deploy links one).
                out.append(
                    Finding(
                        model.path,
                        "warning",
                        f"Ossie {ossie.version_of(model.doc, pinned)}: datasets: {names.count(name)} datasets are named {name}; "
                        "a dataset's name is unique in its model",
                        rule="OSS005",
                    )
                )
            datasets = model.doc.get("datasets") or []
            for metric, at, name in ossie.undeclared_fields(model.doc):
                ds = datasets[at]["name"]
                out.append(
                    Finding(
                        model.path,
                        "warning",
                        f"metric {metric}: {ds}.{name} is not a field of dataset {ds}; a model's metrics read the "
                        f"fields its datasets declare, so declare {name} under {ds}'s fields: (or make the metric "
                        f"{ds}'s, reading source.{name})",
                        rule="OSS006",
                    )
                )
            for d in model.doc.get("datasets") or []:
                if isinstance(d, dict):
                    ext(model.path, d, "dataset", f"dataset {d.get('name')}")
                    if d.get("source") == ossie.SOURCE_PLACEHOLDER:
                        placeholder(
                            model.path,
                            model.text,
                            ossie.SOURCE_PLACEHOLDER,
                            f"dataset {d.get('name')}: source is still {ossie.SOURCE_PLACEHOLDER}",
                        )
            # A dataset's metric shares the id of a model's (or another dataset's) metric of its name, and deploy
            # would publish only one of them: one home within a file too.
            scoped_here: dict[str, bool] = {}
            for m, scope in ossie.metrics_of(model.doc):
                if m.get("name"):
                    ext(model.path, m, "metric", f"metric {m['name']}")
                    mid = ossie.metric_id(model.domain, str(m["name"]))
                    if mid in scoped_here and (scope is not None or scoped_here[mid]):
                        out.append(
                            Finding(
                                model.path,
                                "error",
                                f"{mid} is defined twice in {model.path} (its name is also another metric's, on "
                                "the model or a dataset); a metric has one home: rename one",
                                rule="DEF002",
                            )
                        )
                    scoped_here.setdefault(mid, scope is not None)
                    home(mid, model.path)
                    if ossie.unwritten(m):
                        placeholder(
                            model.path,
                            model.text,
                            ossie.EXPRESSION_PLACEHOLDER,
                            f"metric {m['name']}: expression is still {ossie.EXPRESSION_PLACEHOLDER}",
                        )
        for page in repo.pages():
            block = page.fm.get("metric")
            if block is None or page.kind == "eval":
                continue
            errors = sorted(
                ossie.metric_validator(pinned).iter_errors(block),
                key=lambda e: list(e.absolute_path),
            )
            for err in errors:
                where = "/".join(str(x) for x in err.absolute_path)
                out.append(
                    Finding(
                        page.path,
                        "error",
                        f"metric is not an Ossie {pinned} Metric: {where + ': ' if where else ''}{err.message}",
                        rule="OSS003",
                    )
                )
            if errors:
                continue
            defined = [
                d for d in page.fm.get("defines") or [] if str(d).startswith("metric:")
            ]
            mid = ossie.metric_id(page.domain, str(block["name"]))
            if defined != [mid]:
                out.append(
                    Finding(
                        page.path,
                        "error",
                        f"metric {block['name']!r} must be the one metric the page defines: defines: [{mid}]",
                        rule="OSS003",
                    )
                )
            ext(page.path, block, "metric", "metric")
            home(mid, page.path)
            if ossie.unwritten(block):
                placeholder(
                    page.path,
                    repo.read(page.path) or "",
                    ossie.EXPRESSION_PLACEHOLDER,
                    f"metric {block['name']}: expression is still {ossie.EXPRESSION_PLACEHOLDER}",
                )
        return out
