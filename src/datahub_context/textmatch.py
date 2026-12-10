# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Text similarity for finding copies of a page among DataHub documents."""

import re
from dataclasses import dataclass

SHINGLE = 8
NEAR = 0.6  # overlap at or above this is a copy with small edits
CONTAINS = (
    0.5  # share of the page found inside the document: an excerpt or an expansion
)
SUBSET = 0.95  # share of the document found inside the page: an older or partial copy the page now holds (0.9 let reworded guidance through)
MIN_SUBSET = 20  # shingles; a document shorter than this is too generic to call a copy


def strip_frontmatter(text: str) -> str:
    if text.startswith("---\n") and text.count("---\n") >= 2:
        return text.split("---\n", 2)[2]
    return text


def words(text: str) -> list:
    return re.findall(r"[a-z0-9_]+", strip_frontmatter(text).lower())


def shingles(text: str, k: int = SHINGLE) -> set[str]:
    ws = words(text)
    return {" ".join(ws[i : i + k]) for i in range(max(0, len(ws) - k + 1))}


@dataclass(frozen=True)
class Match:
    kind: str  # exact | near | subset | contains | same_title
    jaccard: float
    containment: float  # share of the page inside the document
    covered: float = 0.0  # share of the document inside the page


def compare(
    page_text: str, page_titles: set[str], doc_text: str, doc_title: str
) -> Match | None:
    """How a DataHub document relates to a page, or None when it is unrelated."""
    a, b = shingles(page_text), shingles(doc_text)
    inter = len(a & b)
    jac = inter / len(a | b) if a | b else 0.0
    cont = inter / len(a) if a else 0.0
    cov = inter / len(b) if b else 0.0
    if words(page_text) and words(page_text) == words(doc_text):
        return Match("exact", 1.0, 1.0, 1.0)
    scores = round(jac, 2), round(cont, 2), round(cov, 2)
    if jac >= NEAR:
        return Match("near", *scores)
    if cov >= SUBSET and len(b) >= MIN_SUBSET:
        return Match("subset", *scores)
    if cont >= CONTAINS:
        return Match("contains", *scores)
    if (doc_title or "").strip().lower() in {
        t.strip().lower() for t in page_titles if t
    }:
        return Match("same_title", *scores)
    return None
