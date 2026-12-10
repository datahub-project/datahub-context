# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""OKF's pages as nodes: each published page is a Document. Its text and frontmatter stay in its file, which
DataHub's documents source builds the document from; the node holds what the page links. Assets outside the repo
(URNs, tables) are resolved as it is read; a link to another page or a metric stays its ctx id, for the target to
link once every standard has read its files."""

from datahub_context.ir import Node, Origin, Resolve, as_list
from datahub_context.pages import Repo
from datahub_context.standard import OKF

# Page references that point at other pages of the repo; each becomes a related document.
DOC_REFS = (
    "related",
    "depends_on",
    "decided_in",
    "superseded_by",
    "disambiguates",
    "covers",
    "applies_to",
)


def nodes(repo: Repo, at: Resolve) -> list[Node]:
    out = []
    for page in at.pages():
        fm = page.fm
        assets = [
            u
            for u in as_list(fm.get("related_assets")) + as_list(fm.get("applies_to"))
            if u.startswith("urn:li:")
        ] + at.page_tables(fm)
        own = (
            at.table(page.id.split(":", 1)[1]) if page.id.startswith("table:") else None
        )
        if own:
            assets.append(own)
        out.append(
            Node(
                "document",
                at.document(page),
                page.id,
                {
                    # The file, from the git repo root: the documents source's key for it.
                    "path": repo.prefix + page.path,
                    # As written, less a table that names nothing (`at.table` reports it): the target keeps the kinds it can link.
                    "related_assets": assets,
                    # Each [key, ctx id] the page links, `defines` last (what it defines, not a related page).
                    "links": [
                        [key, link]
                        for key in (*DOC_REFS, "defines")
                        for link in as_list(fm.get(key))
                    ],
                    "terms": at.terms(fm.get("glossary_terms")),
                    "owners": at.owners(fm.get("owners")),
                    "domain": at.domain(page.domain),
                },
                Origin(OKF.name, page.path, page.domain),
            )
        )
    return out
