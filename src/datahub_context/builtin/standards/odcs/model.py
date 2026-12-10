# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""An ODCS contract as DataHub's `odcs` ingestion source reads it, so a contract `ctx check` passes is one
`ctx deploy` publishes: the same YAML reading, the same supported versions, the same JSON Schema for each.

The schemas in `schemas/` are the ODCS v3 JSON Schemas from the Bitol project
(github.com/bitol-io/open-data-contract-standard, Apache 2.0), as DataHub's source ships them."""

import json
import re
from functools import cache
from importlib import resources
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from datahub_context.standard import ODCS

# Each supported apiVersion and the schema it validates against; v3.2 is an additive superset, so a version with
# no schema of its own uses it (as DataHub's source does).
SCHEMA_OF = {
    "3.0.0": "odcs-v3.0.2.json",
    "3.0.1": "odcs-v3.0.2.json",
    "3.0.2": "odcs-v3.0.2.json",
    "3.1.0": "odcs-v3.1.0.json",
    "3.2.0": "odcs-v3.2.0.json",
}


class _Loader(yaml.SafeLoader):
    """YAML whose implicit integers are plain decimals and whose dates stay strings, as DataHub's source reads a
    contract: an unquoted `0777` or `12:30` (a database name, an account id) stays what was written, and the schema
    types dates as strings."""


_Loader.yaml_implicit_resolvers = {
    first: [
        (tag, rx)
        for tag, rx in resolvers
        if tag not in ("tag:yaml.org,2002:int", "tag:yaml.org,2002:timestamp")
    ]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$"),
    list("-+0123456789"),
)


def load(text: str) -> Any:
    return yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader subclass


def api_version(doc: dict[str, Any]) -> str:
    """The contract's ODCS version, without the `v` it is written with."""
    return str(doc.get("apiVersion") or "").lstrip("v")


@cache
def validator(version: str) -> Draft202012Validator:
    """The validator for a supported version (or for the newest, when the contract names none). A version
    without a schema here is a KeyError, never another version's schema."""
    name = SCHEMA_OF[version or ODCS.version]
    path = resources.files("datahub_context").joinpath(
        "builtin", "standards", "odcs", "schemas", name
    )
    return Draft202012Validator(json.loads(path.read_text(encoding="utf-8")))
