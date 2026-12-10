# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""RDF 1.1 Turtle: the ontology. Every `.ttl` file under `ontology/` or `domains/<d>/ontology/` must parse
(RDF001). Parsing needs rdflib (the `rdf` extra); without it ctx says the files were not checked (RDF002)."""

from collections.abc import Callable, Mapping
from typing import Any

from datahub_context.builtin.standards.rdf import nodes as rdf_nodes
from datahub_context.ir import Node, Resolve
from datahub_context.lint import Finding
from datahub_context.pages import Repo
from datahub_context.standard import RDF, Standard


def turtle_parser() -> Callable[[str], Any] | None:
    """Turtle into an rdflib Graph; None without rdflib."""
    try:
        import rdflib  # optional: the `rdf` extra
    except ImportError:
        return None
    return lambda text: rdflib.Graph().parse(data=text, format="turtle")


class Rdf(Standard):
    manifest = RDF

    def __init__(self, parser: Callable[[str], Any] | None = None):
        self.parser = parser  # tests pass their own; None uses rdflib

    def nodes(self, repo: Repo, at: Resolve) -> list[Node]:
        return rdf_nodes.nodes(
            repo, at, self.files(repo), self.parser or turtle_parser()
        )

    def check(
        self, repo: Repo, files: Mapping[str, str] | None = None
    ) -> list[Finding]:
        """Every ontology file parses as RDF 1.1 Turtle."""
        paths = self.files(repo)
        if not paths:
            return []
        parse = self.parser or turtle_parser()
        if parse is None:
            return [
                Finding(
                    paths[0],
                    "warning",
                    f"{len(paths)} Turtle file(s) not checked; install datahub-context[rdf] to parse them",
                    rule="RDF002",
                )
            ]
        out = []
        for path in paths:
            try:
                parse(repo.read(path) or "")
            except Exception as e:  # noqa: BLE001 - rdflib raises many parser types; each is a finding
                out.append(
                    Finding(
                        path,
                        "error",
                        f"not valid Turtle: {str(e).splitlines()[0][:200]}",
                        rule="RDF001",
                    )
                )
        return out
