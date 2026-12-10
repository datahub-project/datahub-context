# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Read-only DataHub access over GraphQL: documents, semantic anchors (metadata and patterns on demand), evals."""

import json
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import requests

from datahub_context.identity import Backlink, backlink

ANCHOR_SUBTYPE = "Semantic Anchor"
DATASET = re.compile(r"urn:li:dataset:\(urn:li:dataPlatform:[^,]+,([^,]+),")

_DOCS = """query($s:Int!){ searchAcrossEntities(input:{types:[DOCUMENT], query:"*", start:$s, count:200}){ total
  searchResults { entity { urn ... on Document { subType platform { urn }
  info { title status { state } source { sourceType externalUrl externalId } contents { text }
  customProperties { key value } relatedAssets { asset { urn } } lastModified { time } }EXTRA } } } } }"""
# One document by its URN, not through search: found as soon as DataHub has it, indexed or not.
_DOC = """query($u:String!){ document(urn:$u){ urn subType platform { urn }
  info { title status { state } source { sourceType externalUrl externalId } contents { text }
  customProperties { key value } relatedAssets { asset { urn } } lastModified { time } }EXTRA } }"""
_ANCHORS = (
    """query($s:Int!){ searchAcrossEntities(input:{types:[DOCUMENT], query:"*", start:$s, count:100,
  filters:[{field:"typeNames", values:["SUBTYPE"]}]}){ total searchResults { entity { urn ... on Document {
  info { title relatedAssets { asset { urn } } }
  structuredProperties { properties { structuredProperty { urn }
  values { ... on NumberValue { numberValue } } } } } } } } }"""
).replace("SUBTYPE", ANCHOR_SUBTYPE)
_ANCHOR_PATTERNS = """query($u:String!){ document(urn:$u){ structuredProperties { properties { structuredProperty { urn }
  values { ... on StringValue { stringValue } } } } } }"""
_QUERY = """query($u:String!){ entity(urn:$u){ ... on QueryEntity { properties { statement { value } } } } }"""
_EXISTS = "query($u:[String!]!){ entities(urns:$u){ urn ... on Dataset { exists } } }"
_EVAL_FIELDS = """urn name description question evalType agentUrn origin referenceOutputs { output }
  conditions { type llmJudge { guidelines } assetReference { mustReference mustNotReference } }"""
_EVALS = (
    """query($s:Int!, $a:String, $t:EvalType){ listEvals(input:{start:$s, count:50, agentUrn:$a, evalType:$t}){
  total evals { FIELDSEXTRA } } }"""
).replace("FIELDS", _EVAL_FIELDS)
_EVAL = """query($u:String!){ eval(urn:$u){ FIELDS } }""".replace(
    "FIELDS", _EVAL_FIELDS
)
# Asked for only when a filter needs them: an eval's domain came to DataHub later than listEvals did.
_DOMAIN = " domain { domain { urn properties { name } } }"


# Platforms whose DataHub connector keeps a table name's case in its dataset URN (BigQuery's has no option to
# lower-case one); the SQL connectors lower-case identifiers.
KEEP_CASE_PLATFORMS = frozenset({"bigquery"})
DATASET_PLATFORM = re.compile(r"urn:li:dataset:\(urn:li:dataPlatform:([^,]+),")


def table_of(dataset_urn: str) -> str | None:
    """The `table:` id of a dataset URN: lower-cased, but as the URN spells it on a platform that keeps case."""
    m = DATASET.match(dataset_urn)
    if not m:
        return None
    p = DATASET_PLATFORM.match(dataset_urn)
    keep = p is not None and p.group(1).lower() in KEEP_CASE_PLATFORMS
    return f"table:{m.group(1) if keep else m.group(1).lower()}"


DEFAULT_ENV = "PROD"
_TEMPLATE_PLATFORM = re.compile(r"urn:li:dataPlatform:([^,()]+)")
_TEMPLATE_ENV = re.compile(r",([^,()]+)\)\s*$")


def dataset_urn(template: str, fqn: str) -> str:
    """The dataset a `sync.table_dataset_urn` template names for `fqn`, as ctx deploy links it."""
    return str(template).replace("{fqn}", fqn)


def table_dataset_urns(
    fqn: str, platforms: Iterable[str], template: str | None = None
) -> list[str]:
    """The datasets `fqn` may be: the template's (its platform, instance and env), then each other platform's under
    the template's env (PROD without one)."""
    template = str(template or "") or None
    urns, own = [], None
    env = DEFAULT_ENV
    if template:
        urns.append(dataset_urn(template, fqn))
        m = _TEMPLATE_PLATFORM.search(template)
        own = m.group(1) if m else None
        e = _TEMPLATE_ENV.search(template)
        env = e.group(1).strip() if e else DEFAULT_ENV
    urns += [
        f"urn:li:dataset:(urn:li:dataPlatform:{p},{fqn},{env})"
        for p in platforms
        if p != own
    ]
    return list(dict.fromkeys(urns))


@dataclass
class Document:
    urn: str
    title: str
    text: str
    subtype: str | None
    platform: str
    state: str | None
    backlink: Backlink | None
    tables: list[str] = field(default_factory=list)
    folder: bool = False
    # The DataHub domain (urn, name), read only when asked for (`documents(domain=True)`).
    domain: tuple[str, str] | None = None


@dataclass
class Anchor:
    urn: str
    title: str
    tables: list[str]
    queries: int


def domain_of(entity: dict[str, Any]) -> tuple[str, str] | None:
    """(urn, name) of an entity's DataHub domain, from `domain { domain { urn properties { name } } }`."""
    d = (entity.get("domain") or {}).get("domain") or {}
    if not d.get("urn"):
        return None
    return str(d["urn"]), str((d.get("properties") or {}).get("name") or "")


def _document(e: dict[str, Any], domain: bool) -> Document:
    """A document as GraphQL returns it (search or `document(urn:)`), read the same way either way."""
    info = e.get("info") or {}
    props = {p["key"]: p["value"] for p in info.get("customProperties") or []}
    return Document(
        urn=e["urn"],
        title=info.get("title") or "",
        text=(info.get("contents") or {}).get("text") or "",
        subtype=e.get("subType"),
        platform=((e.get("platform") or {}).get("urn") or "").rsplit(":", 1)[-1],
        state=(info.get("status") or {}).get("state"),
        backlink=backlink(info.get("customProperties") or []),
        tables=[
            t
            for t in (
                table_of(a["asset"]["urn"]) for a in info.get("relatedAssets") or []
            )
            if t
        ],
        folder=e.get("subType") == "Folder"
        or "is_folder_document" in props
        or "is_repo_root_document" in props,
        domain=domain_of(e) if domain else None,
    )


class DataHub:
    def __init__(self, gms_url: str, token: str, timeout: int = 90, tries: int = 4):
        """`tries`: how many times a request is sent when DataHub is unreachable or busy (with backoff)."""
        self.tries = max(1, tries)
        base = gms_url.rstrip("/")
        self.endpoint = (base.removesuffix("/gms")) + "/api/graphql"
        self.ui = self.endpoint[: -len("/api/graphql")]
        # No header without a token: a DataHub with auth off needs none.
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.timeout = timeout
        self._patterns: dict[str, list[dict[str, Any]]] = {}

    def graphql(
        self, query: str, variables: dict[str, Any] | None = None, strict: bool = False
    ) -> dict[str, Any]:
        """The response's data. Errors raise when there is no data, or with `strict` whenever there are any: a
        nullable field the server refused comes back as null data plus an error."""
        for attempt in range(self.tries):
            try:
                r = requests.post(
                    self.endpoint,
                    json={"query": query, "variables": variables or {}},
                    headers=self.headers,
                    timeout=self.timeout,
                )
                if r.status_code in (429, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {r.status_code}")
                r.raise_for_status()
                body = r.json()
                if body.get("errors") and (strict or not body.get("data")):
                    raise RuntimeError(body["errors"][0].get("message"))
                return body["data"]
            except (requests.ConnectionError, requests.Timeout, requests.HTTPError):
                if attempt == self.tries - 1:
                    raise
                time.sleep(2**attempt)
        raise AssertionError("unreachable")

    def _search(self, query: str, page_size: int) -> Iterable[dict[str, Any]]:
        start = 0
        while True:
            page = self.graphql(query, {"s": start})["searchAcrossEntities"]
            yield from (r["entity"] for r in page["searchResults"])
            start += page_size
            if start >= page["total"] or not page["searchResults"]:
                return

    def domains(self, parent: str | None = None) -> list[tuple[str, str]]:
        """(urn, name) of the domains directly under `parent`; the top-level ones (no parent domain) when it is
        None. A DataHub without `parentDomains` is asked without it (its listing of the top level is trusted)."""
        query = """query($s:Int!, $p:String){ listDomains(input:{start:$s, count:100, parentDomain:$p}){
          total domains { urn properties { name } PARENTS } } }"""
        with_parents = query.replace("PARENTS", "parentDomains { count }")
        try:
            return self._domains(with_parents, parent)
        except Exception:  # noqa: BLE001 - an older DataHub refuses the field: list without it
            return self._domains(query.replace("PARENTS", ""), parent)

    def _domains(self, query: str, parent: str | None) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        start = 0
        while True:
            page = self.graphql(query, {"s": start, "p": parent})["listDomains"]
            for d in page["domains"]:
                if parent is None and (d.get("parentDomains") or {}).get("count"):
                    continue  # nested: not a top-level domain
                out.append((d["urn"], (d.get("properties") or {}).get("name") or ""))
            start += 100
            if start >= page["total"] or not page["domains"]:
                return out

    def documents(self, domain: bool = False) -> list[Document]:
        """Every document except semantic anchors, with full text (curated content only). `domain` also reads each
        one's DataHub domain."""
        query = _DOCS.replace("EXTRA", _DOMAIN if domain else "")
        return [
            _document(e, domain)
            for e in self._search(query, 200)
            if e.get("subType") != ANCHOR_SUBTYPE
        ]

    def document(self, urn: str, domain: bool = False) -> Document | None:
        """One document, read by its URN rather than found through search, so one search has not indexed yet is
        found too; None when DataHub has no such document (or the token may not read it). A semantic anchor is
        returned as one (its subtype says so)."""
        query = _DOC.replace("EXTRA", _DOMAIN if domain else "")
        e = (self.graphql(query, {"u": urn}) or {}).get("document")
        # DataHub answers a URN it has nothing for with the URN alone (its key aspect): no info, no document.
        return _document(e, domain) if e and e.get("urn") and e.get("info") else None

    def anchors(self) -> list[Anchor]:
        """Anchor metadata only: title, tables, query count. Patterns stay on the server until asked for."""
        out = []
        for e in self._search(_ANCHORS, 100):
            info = e.get("info") or {}
            queries = 0
            for p in (e.get("structuredProperties") or {}).get("properties") or []:
                if (
                    p["structuredProperty"]["urn"].endswith("totalQueryCount")
                    and p["values"]
                ):
                    queries = int(p["values"][0].get("numberValue") or 0)
            tables = sorted(
                {
                    t
                    for t in (
                        table_of(a["asset"]["urn"])
                        for a in info.get("relatedAssets") or []
                    )
                    if t
                }
            )
            out.append(
                Anchor(
                    urn=e["urn"],
                    title=info.get("title") or "",
                    tables=tables,
                    queries=queries,
                )
            )
        return out

    def patterns(self, anchor_urn: str) -> list[dict[str, Any]]:
        if anchor_urn not in self._patterns:
            d = self.graphql(_ANCHOR_PATTERNS, {"u": anchor_urn}).get("document") or {}
            pats = []
            for p in (d.get("structuredProperties") or {}).get("properties") or []:
                if p["structuredProperty"]["urn"].endswith(".patterns"):
                    for v in p["values"]:
                        try:
                            pats.append(json.loads(v.get("stringValue") or "{}"))
                        except json.JSONDecodeError:
                            continue
            self._patterns[anchor_urn] = pats
        return self._patterns[anchor_urn]

    def pattern(self, anchor_urn: str, pattern_id: str) -> dict[str, Any] | None:
        return next(
            (p for p in self.patterns(anchor_urn) if p.get("pattern_id") == pattern_id),
            None,
        )

    def query_sql(self, query_urn: str) -> str:
        e = self.graphql(_QUERY, {"u": query_urn}).get("entity") or {}
        return ((e.get("properties") or {}).get("statement") or {}).get("value") or ""

    def existing_tables(
        self,
        fqns: Iterable[str],
        platforms: Iterable[str] = ("snowflake", "dbt"),
        template: str | None = None,
    ) -> set:
        """Which `db.schema.table` names exist as datasets: the `sync.table_dataset_urn` template's (platform
        instance and env included), or on any of the platforms. A name is tried as written, then lower-cased; each
        is returned as DataHub spells it (the first spelling that exists)."""
        platforms = tuple(platforms)
        tries: dict[str, list[str]] = {}  # name asked -> its spellings, in order
        wanted: dict[str, str] = {}  # urn -> the spelling it was built from
        for n in sorted(set(fqns)):
            tries[n] = list(dict.fromkeys((n, n.lower())))
            for v in tries[n]:
                for u in table_dataset_urns(v, platforms, template):
                    wanted.setdefault(u, v)
        urns, hits = list(wanted), set()
        for i in range(0, len(urns), 100):
            batch = urns[i : i + 100]
            for e in self.graphql(_EXISTS, {"u": batch}).get("entities") or []:
                if e and e.get("exists") and e.get("urn") in wanted:
                    hits.add(wanted[e["urn"]])
        return {
            next(v for v in spellings if v in hits)
            for spellings in tries.values()
            if hits.intersection(spellings)
        }

    def evals(
        self,
        agent: str | None = None,
        eval_type: str | None = None,
        domain: bool = False,
    ) -> list[dict[str, Any]]:
        """The tenant's evals. `agent` and `eval_type` (METADATA, SQL) filter on the server; `domain` adds each
        eval's domain, for a filter ctx applies itself (`ctx import evals --domain`). listEvals reads no ownership
        aspect, so an eval's owners cannot be filtered on."""
        query = _EVALS.replace("EXTRA", _DOMAIN if domain else "")
        out, start = [], 0
        while True:
            page = self.graphql(query, {"s": start, "a": agent, "t": eval_type})[
                "listEvals"
            ]
            out += page["evals"]
            start += 50
            if start >= page["total"] or not page["evals"]:
                return out

    def eval(self, urn: str) -> dict[str, Any] | None:
        """One eval, read by its URN, or None when DataHub holds no such eval. listEvals is search-backed and can
        miss an eval created moments ago; this read is not."""
        # strict: without the permission to manage evals, DataHub answers a null eval plus an error, which must not
        # read as "no such eval".
        e = self.graphql(_EVAL, {"u": urn}, strict=True).get("eval")
        return e if e and e.get("urn") else None

    def link(self, urn: str) -> str:
        return f"{self.ui}/document/{quote(urn, safe='')}"
