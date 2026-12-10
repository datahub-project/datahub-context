# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""RDF's ontology as nodes: each term in a Turtle file is a Glossary Term, chosen and named as DataHub's `rdf` source
(generic dialect) chooses and names them, so DataHub keeps the one mapping. A term is a SKOS Concept or an OWL Class
named by a label of three characters or more (`skos:prefLabel`, else `rdfs:label`) that is not also an ontology
construct (an ontology, a property, an RDFS Class). Its fields are the file
and the term's IRI. The DataHub target does not publish them (SPEC §4.5); reading them needs rdflib (the `rdf`
extra), and without it RDF has no nodes, as `ctx check` says (RDF002)."""

import hashlib
import json
import urllib.parse
from collections.abc import Callable
from typing import Any

from datahub_context.ir import Node, Origin, Resolve
from datahub_context.pages import Repo
from datahub_context.standard import RDF

# As DataHub's UrnEncoder.
_RESERVED = {",", "(", ")", "␟"}


def term_urn(iri: str) -> str | None:
    """The URN DataHub's `rdf` source gives the term: the IRI's host and path segments, dot-joined. None for an IRI
    it cannot name (no segments, no scheme), which it skips."""
    parsed = urllib.parse.urlparse(iri)
    host = parsed.netloc.split(":")[0].removeprefix("www.")
    if parsed.path:
        segments = ([host] if parsed.netloc else []) + [
            s for s in parsed.path.split("/") if s.strip()
        ]
    elif parsed.netloc:
        segments = [host]
    else:
        whole = parsed.geturl()
        if "://" in whole:
            rest = whole.split("://", 1)[1]
        elif ":" in whole:
            rest = whole.split(":", 1)[1]
        else:
            return None
        segments = [s for s in rest.split("/") if s.strip()]
    if not segments:
        return None
    term_id = ".".join(s.strip() for s in segments if s.strip())
    if any(ord(c) > 127 for c in term_id):
        return f"urn:li:glossaryTerm:{_guid({'path': term_id, 'iri': iri})}"
    if set(term_id) & _RESERVED:
        term_id = "".join(
            urllib.parse.quote(c) if c in _RESERVED else c for c in term_id
        )
    if set(term_id) & (_RESERVED | {"%"}):
        return f"urn:li:glossaryTerm:{_guid({'path': term_id, 'iri': iri})}"
    return f"urn:li:glossaryTerm:{term_id}"


def _guid(obj: dict[str, str]) -> str:
    """As DataHub's datahub_guid."""
    key = json.dumps(obj, separators=(",", ":"), sort_keys=True)
    return hashlib.md5(key.encode("utf-8")).hexdigest()  # noqa: S324 - an id, as DataHub makes it


def terms(graph: Any) -> list[str]:
    """The IRIs of the graph's terms, sorted."""
    # rdflib is optional (the `rdf` extra): only a graph it parsed reaches here.
    from rdflib import RDF as R
    from rdflib import RDFS, Literal, URIRef
    from rdflib.namespace import OWL, SKOS

    constructs = {
        OWL.Ontology,
        R.Property,
        OWL.ObjectProperty,
        OWL.DatatypeProperty,
        OWL.FunctionalProperty,
        RDFS.Class,
    }
    found = set()
    for kind in (SKOS.Concept, OWL.Class):
        for s in graph.subjects(R.type, kind):
            if not isinstance(s, URIRef) or set(graph.objects(s, R.type)) & constructs:
                continue
            # As DataHub's extractor: the first non-empty literal label, skos:prefLabel before rdfs:label.
            name = next(
                (
                    str(o).strip()
                    for p in (SKOS.prefLabel, RDFS.label)
                    for o in graph.objects(s, p)
                    if isinstance(o, Literal) and str(o).strip()
                ),
                "",
            )
            if len(name) >= 3 and term_urn(str(s)):
                found.add(str(s))
    return sorted(found)


def nodes(
    repo: Repo, at: Resolve, files: list[str], parse: Callable[[str], Any] | None
) -> list[Node]:
    """`parse` reads Turtle into an rdflib Graph; None when rdflib is not installed. Terms are chosen from all the
    files as one graph, as DataHub's source loads a folder: a term's label may sit in another file than its type.
    Each term's origin is the first file, in path order, that says anything about it."""
    if parse is None:
        return []
    graphs = []
    for path in files:
        try:
            graph = parse(repo.read(path) or "")
        except Exception:  # noqa: BLE001 - not valid Turtle: RDF001 reports it
            continue
        if graph is not None:
            graphs.append((path, graph, {str(s) for s in graph.subjects()}))
    if not graphs:
        return []
    merged = type(graphs[0][1])()
    for _, graph, _ in graphs:
        merged += graph
    out = []
    layout = repo.layout()
    for iri in terms(merged):
        path = next(p for p, _, subjects in graphs if iri in subjects)
        out.append(
            Node(
                "glossaryTerm",
                str(term_urn(iri)),
                f"term:{iri}",
                {"path": repo.prefix + path, "iri": iri},
                Origin(RDF.name, path, layout.domain_at(path)),
            )
        )
    return out
