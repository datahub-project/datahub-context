# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""RDF on the IR: an ontology's terms are Glossary Term nodes, chosen and named as DataHub's `rdf` source does, and
`ctx deploy` publishes none of them (the behavior lock's `standard` fixture has terms, and its deploy is unchanged)."""

from pathlib import Path

import pytest

from datahub_context import deploy as dp
from datahub_context import ir, standard
from datahub_context.builtin.standards.rdf import nodes as rdf_nodes
from datahub_context.builtin.standards.rdf.check import Rdf
from datahub_context.pages import Repo

rdflib = pytest.importorskip("rdflib")  # optional: the `rdf` extra

FIXTURE = Path(__file__).parent / "fixtures" / "lock" / "repos" / "standard"

TRICKY = """\
@prefix ex: <https://example.org/ontology#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .

<https://www.example.org/terms/sales/ARR> a skos:Concept ; skos:prefLabel "ARR" .
<https://example.org/terms/sales/Order> a owl:Class ; rdfs:label "Order" .
<https://example.org/terms/sales/Unlabelled> a owl:Class .
<https://example.org/terms/sales/AlsoRdfsClass> a skos:Concept, rdfs:Class ; skos:prefLabel "Also" .
<https://example.org/terms/sales/Person> a owl:NamedIndividual ; rdfs:label "Person" .
<https://example.org/terms/sales/owns> a skos:Concept, owl:ObjectProperty ; skos:prefLabel "owns" .
<https://example.org/terms/sales/Rate(net)> a skos:Concept ; skos:prefLabel "Net rate" .
<https://example.org/terms/ventes/Chiffre_d_affaires_é> a skos:Concept ; skos:prefLabel "Chiffre" .
<https://example.org/terms/sales/CA> a skos:Concept ; skos:prefLabel "CA" .
<urn:example:terms/Margin> a skos:Concept ; skos:prefLabel "Margin" .
<https://example.org/terms/sales/Odd> a owl:Class ; rdfs:label ex:OddLabel .
<urn:> a skos:Concept ; skos:prefLabel "Nothing" .
ex:Account a owl:Class ; rdfs:label "Account" .
"""


def _at(unresolved: list[str]) -> ir.Resolve:
    return ir.Resolve(
        platform="datahub",
        owner_repo="example-org/analytics",
        domains={},
        link=lambda p: [],
        domain=lambda d: None,
        table=lambda fqn: None,
        owners=lambda v: [],
        terms=lambda v: [],
        page_tables=lambda fm: [],
        pages=lambda: [],
        document=lambda page: "",
        owners_written=lambda path, v: None,
        unresolved=unresolved.append,
    )


def test_an_ontologys_terms_are_glossary_term_nodes():
    got = standard.implementation("rdf").nodes(Repo(FIXTURE), _at([]))
    assert [(n.kind, n.urn, n.id, n.origin) for n in got] == [
        (
            "glossaryTerm",
            "urn:li:glossaryTerm:example.org.terms.sales.ARR",
            "term:https://example.org/terms/sales/ARR",
            ir.Origin("rdf", "ontology/core.ttl", None),
        ),
        (
            "glossaryTerm",
            "urn:li:glossaryTerm:example.org.terms.sales.Order",
            "term:https://example.org/terms/sales/Order",
            ir.Origin("rdf", "ontology/core.ttl", None),
        ),
    ]
    assert got[0].fields == {
        "path": "ontology/core.ttl",
        "iri": "https://example.org/terms/sales/ARR",
    }


def test_without_rdflib_rdf_has_no_nodes():
    repo = Repo(FIXTURE)
    assert rdf_nodes.nodes(repo, _at([]), ["ontology/core.ttl"], None) == []


def test_deploy_plans_the_same_with_or_without_ontology_terms(monkeypatch):
    repo = Repo(FIXTURE)
    assert standard.implementation("rdf").nodes(repo, _at([]))
    with_terms = dp.plan(repo, "example-org/analytics", repo.config(), {})
    monkeypatch.setattr(Rdf, "nodes", lambda self, repo, at: [])
    assert dp.plan(repo, "example-org/analytics", repo.config(), {}) == with_terms


def test_ctx_chooses_and_names_terms_as_datahubs_rdf_source_does(tmp_path):
    source = pytest.importorskip("datahub.ingestion.source.rdf.ingestion.rdf_source")
    # acryl-datahub is the optional deploy extra.
    from datahub.ingestion.api.common import PipelineContext
    from datahub.ingestion.source.rdf.entities.glossary_term.urn_generator import (
        GlossaryTermUrnGenerator,
    )
    from datahub.ingestion.source.rdf.rdf_config import RDFSourceConfig

    ttl = tmp_path / "t.ttl"
    ttl.write_text(TRICKY, encoding="utf-8")
    src = source.RDFSource(
        RDFSourceConfig(source=str(ttl)), PipelineContext(run_id="rdf-equivalence")
    )
    theirs = {
        wu.metadata.entityUrn
        for wu in src.get_workunits()
        if str(getattr(wu.metadata, "entityUrn", "")).startswith("urn:li:glossaryTerm:")
    }
    graph = rdflib.Graph().parse(data=TRICKY, format="turtle")
    iris = rdf_nodes.terms(graph)
    assert {rdf_nodes.term_urn(i) for i in iris} == theirs
    naming = GlossaryTermUrnGenerator()
    for iri in iris:
        assert rdf_nodes.term_urn(iri) == naming.generate_glossary_term_urn(iri), iri
    # The reason ctx does not publish them yet: two terms of one `#` namespace get one URN.
    assert rdf_nodes.term_urn("https://example.org/ontology#Account") == (
        rdf_nodes.term_urn("https://example.org/ontology#User")
    )


PREFIX = (
    "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n"
    "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
)


def test_terms_are_chosen_from_all_files_as_one_graph(tmp_path):
    """As DataHub's source loads a folder: a label in one file names a class typed in another, and a term in two files
    is one node, from the first file that says anything about it."""
    (tmp_path / "ctx.yaml").write_text("profile:\n  okf: '0.2'\n")
    (tmp_path / "ontology").mkdir()
    order = "<https://example.org/terms/sales/Order>"
    (tmp_path / "ontology/a-classes.ttl").write_text(
        PREFIX + f"{order} a owl:Class .\n"
    )
    (tmp_path / "ontology/b-labels.ttl").write_text(
        PREFIX + f'{order} rdfs:label "Order" .\n'
    )
    (tmp_path / "ontology/c-again.ttl").write_text(
        PREFIX + f'{order} a owl:Class ; rdfs:label "Order" .\n'
    )
    got = standard.implementation("rdf").nodes(Repo(tmp_path), _at([]))
    assert [(n.id, n.origin.path) for n in got] == [
        ("term:https://example.org/terms/sales/Order", "ontology/a-classes.ttl")
    ]


@pytest.mark.parametrize("iri", ["urn:", "http://", "no-scheme", "tag:a/ b /c"])
def test_an_iri_is_named_as_datahub_names_it_or_not_at_all(iri):
    pytest.importorskip(
        "datahub.ingestion.source.rdf.entities.glossary_term.urn_generator"
    )
    # acryl-datahub is the optional deploy extra.
    from datahub.ingestion.source.rdf.entities.glossary_term.urn_generator import (
        GlossaryTermUrnGenerator,
    )

    try:
        theirs = GlossaryTermUrnGenerator().generate_glossary_term_urn(iri)
    except ValueError:
        theirs = None  # DataHub's extractor skips the term
    assert rdf_nodes.term_urn(iri) == theirs
