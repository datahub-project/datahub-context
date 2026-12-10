# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""A table link DataHub does not have: deploy names the datasets it does have under that name, and the
sync.table_dataset_urn that would link them. A suggestion only: nothing is linked by it."""

from datahub_context.deploy import dataset_candidates

TEMPLATE = "urn:li:dataset:(urn:li:dataPlatform:snowflake,{fqn},PROD)"


def ds(platform: str, name: str, env: str = "PROD") -> str:
    return f"urn:li:dataset:(urn:li:dataPlatform:{platform},{name},{env})"


def gql(urns_by_query: dict[str, list[str]]):
    asked = []

    def run(_query, variables):
        asked.append(variables["q"])
        urns = urns_by_query.get(variables["q"], [])
        return {
            "searchAcrossEntities": {
                "searchResults": [{"entity": {"urn": u}} for u in urns]
            }
        }

    run.asked = asked  # type: ignore[attr-defined]
    return run


def test_a_platform_instance_prefix_is_found_and_suggested():
    run = gql(
        {
            "db.s.orders": [
                ds("dbt", "acme.db.s.orders"),
                ds("snowflake", "acme.db.s.orders"),
                ds("snowflake", "acme.db.s.order_items"),
            ],
            "db.s.customers": [ds("snowflake", "acme.db.s.customers")],
        }
    )
    missing = {
        "table:db.s.orders": ds("snowflake", "db.s.orders"),
        "table:db.s.customers": "x",
    }
    found, suggestion = dataset_candidates(run, missing, TEMPLATE)
    assert found == {
        "table:db.s.orders": [ds("snowflake", "acme.db.s.orders")],
        "table:db.s.customers": [ds("snowflake", "acme.db.s.customers")],
    }
    assert (
        suggestion == "urn:li:dataset:(urn:li:dataPlatform:snowflake,acme.{fqn},PROD)"
    )


def test_a_case_difference_is_shown_but_no_template_can_fix_it():
    run = gql({"DB.S.ORDERS": [ds("snowflake", "db.s.orders")]})
    found, suggestion = dataset_candidates(run, {"table:DB.S.ORDERS": "x"}, TEMPLATE)
    assert found == {"table:DB.S.ORDERS": [ds("snowflake", "db.s.orders")]}
    assert suggestion is None


def test_prefixes_that_disagree_suggest_nothing():
    run = gql(
        {
            "db.s.a": [ds("snowflake", "us.db.s.a")],
            "db.s.b": [ds("snowflake", "eu.db.s.b")],
        }
    )
    found, suggestion = dataset_candidates(
        run, {"table:db.s.a": "x", "table:db.s.b": "y"}, TEMPLATE
    )
    assert set(found) == {"table:db.s.a", "table:db.s.b"}
    assert suggestion is None


def test_other_platforms_envs_and_names_are_not_candidates():
    run = gql(
        {
            "db.s.orders": [
                ds("postgres", "db.s.orders"),
                ds("snowflake", "db.s.orders", "DEV"),
                ds("snowflake", "db.s.orders_v2"),
                ds("snowflake", "xdb.s.orders"),
            ]
        }
    )
    assert dataset_candidates(run, {"table:db.s.orders": "x"}, TEMPLATE) == ({}, None)


def test_a_table_only_some_of_the_misses_resolve_for_suggests_no_template():
    run = gql({"db.s.a": [ds("snowflake", "acme.db.s.a")]})
    found, suggestion = dataset_candidates(
        run, {"table:db.s.a": "x", "table:db.s.gone": "y"}, TEMPLATE
    )
    assert set(found) == {"table:db.s.a"}
    assert suggestion is None


def test_at_most_limit_tables_are_searched_and_a_template_without_fqn_is_skipped():
    run = gql({})
    dataset_candidates(
        run, {f"table:db.s.t{i}": "x" for i in range(9)}, TEMPLATE, limit=3
    )
    assert len(run.asked) == 3
    assert dataset_candidates(
        gql({}), {"table:db.s.t": "x"}, "urn:li:dataset:nonsense"
    ) == ({}, None)


def test_the_datasets_an_eval_requires_are_listed_for_deploy_to_check():
    from datahub_context.deploy_evals import DeployEval, dataset_references

    must = [ds("snowflake", "db.s.orders"), "urn:li:glossaryTerm:revenue"]
    evals = [
        DeployEval(
            id="eval:orders",
            path="e.yaml",
            definition={
                "conditions": [
                    {"type": "LLM_JUDGE"},
                    {
                        "type": "ASSET_REFERENCE",
                        "assetReference": {
                            "mustReference": must,
                            "mustNotReference": [ds("snowflake", "x")],
                        },
                    },
                ]
            },
        ),
        DeployEval(id="eval:none", path="f.yaml", definition={"conditions": []}),
    ]
    assert dataset_references(evals) == {f"eval:orders: {must[0]}": must[0]}


def test_no_template_is_offered_when_other_tables_link_under_the_current_one(capsys):
    from datahub_context.cli import _suggest_datasets

    run = gql({"orders": [ds("snowflake", "db.s.orders")]})
    _suggest_datasets(
        run, {"table:orders": ds("snowflake", "orders")}, TEMPLATE, linked=40
    )
    err = capsys.readouterr().err
    assert "db.s.orders" in err
    assert "set sync.table_dataset_urn" not in err
    assert "40 other table(s) link" in err
    _suggest_datasets(
        run, {"table:orders": ds("snowflake", "orders")}, TEMPLATE, linked=0
    )
    assert (
        "set sync.table_dataset_urn in ctx.yaml to: urn:li:dataset:(urn:li:dataPlatform:snowflake,db.s.{fqn},PROD)"
        in capsys.readouterr().err
    )
