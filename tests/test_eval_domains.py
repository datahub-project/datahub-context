# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An eval's domain (its `domain`, else its domain folder) and the DataHub Domain it links to, for the deploy."""

from datahub_context import deploy_evals as de
from datahub_context.pages import Repo

EVAL = "id: eval:{slug}\ntier: candidate\nquestion: How many?\ngrading: query\nreference_query: SELECT 1\n{extra}"
CTX = """profile: {name: context-as-code, version: '0.8'}
project: t
domains:
  revenue: {name: Revenue, path: domains/revenue}
  growth: {name: Growth, path: teams/growth}
  finance: {name: Finance}
  finance.ar: {name: Receivables}
  legacy: domains/legacy
publish:
  targets:
  - datahub: {okf: true}
"""
MAP = """version: 1
domains:
  revenue: {urn: 'urn:li:domain:revenue', match: name}
  growth: {match: name}
"""


def _evals(make_repo, files: dict[str, str]) -> dict[str, de.DeployEval]:
    root = make_repo({"ctx.yaml": CTX, ".ctx/datahub.yaml": MAP, **files})
    repo = Repo(root, ref="HEAD")
    return {e.id: e for e in de.collect(repo, repo.config())[0]}


def test_an_eval_takes_its_folders_domain_and_its_link(make_repo):
    got = _evals(
        make_repo,
        {
            "domains/revenue/evals/a.yaml": EVAL.format(slug="a", extra=""),
            "teams/growth/evals/b.yaml": EVAL.format(
                slug="b", extra=""
            ),  # a domain with its own path
            "shared/evals/c.yaml": EVAL.format(slug="c", extra=""),
        },
    )
    assert (got["eval:a"].domain, got["eval:a"].domain_urn) == (
        "revenue",
        "urn:li:domain:revenue",
    )
    assert (got["eval:b"].domain, got["eval:b"].domain_urn) == (
        "growth",
        None,
    )  # not linked yet
    assert (got["eval:c"].domain, got["eval:c"].domain_urn) == (
        None,
        None,
    )  # shared: none


def test_a_declared_domain_wins_over_the_folder(make_repo):
    got = _evals(
        make_repo,
        {
            "shared/evals/d.yaml": EVAL.format(
                slug="d", extra="domain: domain:revenue\n"
            ),
            "teams/growth/evals/e.yaml": EVAL.format(
                slug="e", extra="domain: revenue\n"
            ),
        },
    )
    assert got["eval:d"].domain_urn == "urn:li:domain:revenue"
    assert got["eval:e"].domain == "revenue"


def test_a_broken_identity_map_links_nothing(make_repo):
    root = make_repo(
        {
            "ctx.yaml": CTX,
            ".ctx/datahub.yaml": "domains: [",
            "domains/revenue/evals/a.yaml": EVAL.format(slug="a", extra=""),
        }
    )
    repo = Repo(root, ref="HEAD")
    (e,) = de.collect(repo, repo.config())[0]
    assert (e.domain, e.domain_urn) == ("revenue", None)


def test_a_nested_domain_and_an_undeclared_folder_resolve_as_for_pages(make_repo):
    got = _evals(
        make_repo,
        {
            "domains/finance/ar/evals/f.yaml": EVAL.format(
                slug="f", extra=""
            ),  # finance.ar, not finance
            "domains/finance/evals/g.yaml": EVAL.format(slug="g", extra=""),
            "domains/sales/evals/h.yaml": EVAL.format(
                slug="h", extra=""
            ),  # sales is not declared
            "domains/legacy/evals/i.yaml": EVAL.format(
                slug="i", extra=""
            ),  # a spec written as a string
        },
    )
    assert got["eval:f"].domain == "finance.ar"
    assert got["eval:g"].domain == "finance"
    assert got["eval:h"].domain == "sales"
    assert got["eval:i"].domain == "legacy"


def test_odd_domain_values(make_repo):
    got = _evals(
        make_repo,
        {
            "shared/evals/j.yaml": EVAL.format(
                slug="j", extra="domain: 'domain: revenue'\n"
            ),
            "domains/revenue/evals/k.yaml": EVAL.format(
                slug="k", extra="domain: 7\n"
            ),  # not a string: the folder
        },
    )
    assert got["eval:j"].domain_urn == "urn:li:domain:revenue"
    assert got["eval:k"].domain == "revenue"


GUID = "urn:li:domain:3f2a9c4e-7b1d-4e8a-9f60-2c1b5d7e8a90"


def test_the_urn_comes_from_the_identity_map_never_from_the_folder_name(make_repo):
    """A DataHub Domain's URN is often a GUID: the folder name is only the repo's id for it."""
    mapped = MAP.replace("urn:li:domain:revenue", GUID)
    root = make_repo(
        {
            "ctx.yaml": CTX,
            ".ctx/datahub.yaml": mapped,
            "domains/revenue/evals/a.yaml": EVAL.format(slug="a", extra=""),
        }
    )
    repo = Repo(root, ref="HEAD")
    (e,) = de.collect(repo, repo.config())[0]
    assert (e.domain, e.domain_urn) == ("revenue", GUID)
