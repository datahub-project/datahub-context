# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""ctx's intermediate representation: what a repo's standards say, as entities in DataHub's metadata model.

Standards read their files into nodes; a target writes nodes out. Today the one target is DataHub (`ctx deploy`).
OKF reads each published page into a Document, Ossie each semantic model and its metrics, ODCS (opt-in) each
contract's `schema[]` entry into a logical Dataset, and RDF each ontology term into a Glossary Term, which the DataHub
target does not publish yet.

A node is one entity. `kind` is its DataHub entity type (`document`, `semanticModel`, `metric`, `dataset`,
`glossaryTerm`) and `urn` its URN;
`fields` is what DataHub's own code builds that entity from, as plain JSON-safe data: the SDK's Metric and Semantic
Model take theirs as arguments, DataHub's documents source builds a Document from its file (`path`) with the links
the node holds, and its `odcs` source builds a contract's datasets, assertions and data contract from its file. ctx never builds an aspect, and reading nodes needs no acryl-datahub. Around the entity,
ctx's own wrapper: `id`, the repo's id for it (`metric:sales.arr`; "" for a page whose frontmatter names none), and
`origin`, the standard, file and domain it was read from.

What a reference outside the repo names in DataHub (a table, a domain, an owner) depends on the target's settings
and the repo's identity map, so a standard asks the target while it reads (`Resolve`). A link to another node (a
page, a metric) stays its ctx id: the target links ids to URNs once every standard has read its files, since the
node it names may come from another standard.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Origin:
    # The standard that read it (its manifest's name).
    standard: str
    # Its file, from the context root.
    path: str
    # The repo domain it belongs to; None at the root.
    domain: str | None = None


@dataclass(frozen=True)
class Node:
    kind: str
    urn: str
    id: str
    fields: dict[str, Any]
    origin: Origin


@dataclass(frozen=True)
class Resolve:
    """What a standard asks the target while it reads its files."""

    # The data platform ctx's own entities (semantic models, metrics) are published under.
    platform: str
    # `owner/name` of the git repo.
    owner_repo: str
    # The repo's domains, as ctx.yaml lists them.
    domains: Mapping[str, Any]
    # The link back to a file, as [[url, label]].
    link: Callable[[str], list[list[str]]]
    # The DataHub domain a repo domain is linked to.
    domain: Callable[[str | None], str | None]
    # The dataset a table's fully qualified name names.
    table: Callable[[str], str | None]
    # The owner and glossary term URNs a frontmatter value names.
    owners: Callable[[Any], list[str]]
    terms: Callable[[Any], list[str]]
    # The datasets a page's frontmatter names.
    page_tables: Callable[[dict[str, Any]], list[str]]
    # The published pages with frontmatter: each has `path`, `fm`, `body`, `id` and `domain`.
    pages: Callable[[], list[Any]]
    # The document a page is written to (the identity map's, else the one its file names).
    document: Callable[[Any], str]
    # A file names these owners: the target looks them up before anything is published.
    owners_written: Callable[[str, Any], None]
    # A reference that names nothing, with why.
    unresolved: Callable[[str], None]


# A tuple URN's separators, which DataHub's UrnEncoder percent-encodes inside a part.
URN_RESERVED = frozenset({",", "(", ")", "\u241f"})


def urn_part(text: str) -> str:
    """One part of a tuple URN, as DataHub's UrnEncoder encodes it, so ctx names the URN the SDK writes."""
    return "".join(urllib.parse.quote(c) if c in URN_RESERVED else c for c in text)


def metric_urn(platform: str, path: str, name: str) -> str:
    return f"urn:li:metric:(urn:li:dataPlatform:{platform},{urn_part(path)},{urn_part(name)})"


def model_urn(platform: str, path: str, name: str) -> str:
    return f"urn:li:semanticModel:(urn:li:dataPlatform:{platform},{urn_part(path)},{urn_part(name)})"


def as_list(value: Any) -> list[str]:
    """A frontmatter value that takes one item or a list, as its non-empty items."""
    if value is None:
        return []
    return [str(v) for v in (value if isinstance(value, list) else [value]) if v]
