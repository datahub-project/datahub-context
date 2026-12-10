# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`contract_envs` on the datahub target in ctx.yaml: the DataHub env of the table each data contract server names
(SPEC.md 4.6). DataHub's `odcs` source names that table with env PROD; a team whose dev tables are ingested under
DEV maps each `servers[].environment` its contracts use to the env DataHub has it under:

    publish:
      targets:
        - datahub:
            contract_envs:
              dev: DEV
              prod: PROD

ODCS leaves `environment` free text, so ctx reads no env from it without this mapping. With it, ctx deploy gives
DataHub's source a `server_overrides` entry per server of each contract, and ctx check reports a server whose
environment the mapping leaves out (ODC006), since its table would be linked under PROD.
"""

from typing import Any

KEY = "contract_envs"


def datahub_target(config: dict[str, Any] | None) -> dict[str, Any] | None:
    for t in ((config or {}).get("publish") or {}).get("targets") or []:
        if isinstance(t, dict) and isinstance(t.get("datahub"), dict):
            return t["datahub"]
    return None


def _env_types() -> frozenset[str] | None:
    """The envs DataHub accepts, or None without acryl-datahub (the deploy then checks them)."""
    try:
        # acryl-datahub is the optional deploy extra; imported here so ctx check loads it only for this setting.
        from datahub.emitter.mce_builder import ALL_ENV_TYPES
    except ImportError:
        return None
    return frozenset(ALL_ENV_TYPES)


def problems(target: dict[str, Any] | None) -> list[str]:
    """An invalid `contract_envs` setting on the datahub target, as `<where>: <what>`."""
    if not target or target.get(KEY) is None:
        return []
    where = f"publish.targets.datahub.{KEY}"
    value = target[KEY]
    if not isinstance(value, dict) or not value:
        return [
            f"{where}: must map each servers[].environment to a DataHub env, e.g. `dev: DEV`"
        ]
    envs = _env_types()
    out = []
    # Environments match without regard to case, so `Dev` and `dev` would map one environment two ways.
    seen: dict[str, object] = {}
    for name, env in value.items():
        key = str(name).strip().lower()
        if key in seen:
            out.append(
                f"{where}.{name}: the same environment as {seen[key]} (case is ignored); keep one"
            )
            continue
        seen[key] = name
        if not isinstance(env, str) or not env.strip():
            out.append(f"{where}.{name}: must be a DataHub env, e.g. DEV")
        elif envs is not None and env.strip().upper() not in envs:
            out.append(
                f"{where}.{name}: {env!r} is not an env DataHub has; use one of {', '.join(sorted(envs))}"
            )
    return out


def mapping(target: dict[str, Any] | None) -> dict[str, str] | None:
    """`servers[].environment` (lower case) to its DataHub env; None when the setting is absent or not a mapping."""
    value = (target or {}).get(KEY)
    if not isinstance(value, dict):
        return None
    return {
        str(k).strip().lower(): str(v).strip().upper()
        for k, v in value.items()
        if isinstance(v, str)
    }


def servers(doc: dict[str, Any]) -> list[tuple[str, str]]:
    """Each (server, environment) a contract declares with both set."""
    listed = doc.get("servers")
    if not isinstance(listed, list):
        return []  # ODC003 reports servers that are not a list
    out = []
    for s in listed:
        if isinstance(s, dict) and s.get("server") and s.get("environment"):
            out.append((str(s["server"]), str(s["environment"])))
    return out


def overrides(doc: dict[str, Any], envs: dict[str, str]) -> list[tuple[str, str]]:
    """(server, env) for DataHub's `server_overrides`, one contract's: each server whose environment `envs` maps."""
    return [
        (server, envs[environment.strip().lower()])
        for server, environment in servers(doc)
        if environment.strip().lower() in envs
    ]


def unmapped(doc: dict[str, Any], envs: dict[str, str]) -> list[tuple[str, str]]:
    """Each (server, environment) of a contract that `envs` leaves out."""
    return [(s, e) for s, e in servers(doc) if e.strip().lower() not in envs]
