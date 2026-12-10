# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`evals` on the datahub target (SPEC §5.6, §7.7): the repo's evals, as `ctx deploy` hands them to a deploy hook.

ctx reads and validates the setting and builds each eval's definition from its YAML, in DataHub's EvalDefinition
shape (the same definition `ctx test` grades a repo eval with). Publishing them is a deploy hook's job: a hook
that declares it handles `evals` (`ctx.deploy_hooks`, §8.4). Hosted evals are a DataHub Cloud feature, so without
such a hook the evals are skipped and the deploy says so in one line; it is not an error.

    publish:
      targets:
      - datahub: {okf: true, evals: true}   # the default; `evals: false` leaves DataHub's evals alone
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

import yaml

from datahub_context import codeowners
from datahub_context import eval_format as ef
from datahub_context import eval_version as ev
from datahub_context.answer.selection import local_definition
from datahub_context.deploy import owner_entries, owner_urn
from datahub_context.pages import Layout, Repo

KEY = "evals"
NO_HOOK = (
    "evals not published: hosted evals need DataHub Cloud and its plugin for ctx (no installed deploy hook "
    "handles evals); ctx test still runs them from the repo"
)
NOT_LOADED = "evals not published: no installed deploy hook that handles evals loaded (ctx plugins lists them); failed to load"
# The same, for `ctx deploy --check` (§5.8): nothing compared the repo's evals with DataHub's.
NO_HOOK_CHECK = (
    "evals not compared: hosted evals need DataHub Cloud and its plugin for ctx (no installed deploy hook "
    "handles evals)"
)
NOT_LOADED_CHECK = "evals not compared: no installed deploy hook that handles evals loaded (ctx plugins lists them); failed to load"
NOT_ATTEMPTED = (
    "evals not attempted: publishing the pages failed, so no deploy hook ran"
)
# What `ctx upgrade` writes for a repo whose evals were imported from DataHub (provenance.datahub).
UPGRADE_OFF_COMMENT = (
    "evals imported from DataHub stay DataHub's: set true to publish them from this repo "
    "(the repo's version then replaces edits made in DataHub)"
)
# What `ctx import evals` writes when it turns evals on (§7.3.3).
IMPORT_ON_COMMENT = (
    "ctx import evals turned this on: ctx deploy publishes the evals it imported"
)
# The last paragraph of each published eval's description (§5.6), with the digest of its definition (§5.8).
MARKER = (
    "ctx: published from {repo} as {id} (tier {tier}; {path}; digest {digest}). Change it in git: an edit made "
    "here is replaced on the next ctx deploy."
)
MARKER_START = ef.MARKER_START
split_marker = ef.split_marker
# The fields a deploy compares (§5.6), in the order changes() names them.
FIELDS = (
    "name",
    "description",
    "question",
    "evalType",
    "referenceOutputs",
    "conditions",
)


@dataclass(frozen=True)
class DeployEval:
    """One eval as `ctx deploy` would publish it.

    `path`: the YAML, from the context root. `definition`: DataHub's EvalDefinition shape: `name`, `description`
    (may be empty), `question`, `evalType`, `referenceOutputs`, `conditions` (an LLM_JUDGE with the eval's rubric,
    else ctx's standard one; an ASSET_REFERENCE when `criteria` name assets). `tier`: locked, candidate or retired.
    `owners`: the entries of an `owners` list that are a user or group URN or an email (as a user), as URNs, read
    as written: what ctx sent before owners were looked up, which a hook written then adds unchecked.
    `owners_checked`: every user or group the entries name, for a hook that looks each up before adding it: each
    entry trimmed, a single string as a one-entry list, a GitHub team (`@org/team`) and a placeholder (`TODO`,
    `TODO(owner)`) skipped, and a bare id (letters, digits, `.`, `_`, `-`) as the user it would be; DataHub may not
    have them all. `owners_unnamed`: the entries that name no user or group (`Jane Doe`), as written, for the hook
    to warn about. `owners_github`: the `@user` and `@org/team` entries, as written, which the deploy looks up in
    DataHub (`deploy.eval_owners`; an eval that names no owner takes CODEOWNERS' instead). `owners_codeowners`: for
    an eval whose file names no owner, the entries CODEOWNERS gives its file (placeholders left out), as written:
    the owners the deploy looks up for it, so a hook can tell they come from CODEOWNERS. `datahub_urn`:
    `provenance.datahub`, the DataHub eval it was imported from. `not_mapped`: criteria that name nothing DataHub
    can check.
    """

    id: str
    path: str
    definition: dict[str, Any]
    tier: str = "candidate"
    owners: tuple[str, ...] = ()
    datahub_urn: str | None = None
    target_agent: str | None = None
    not_mapped: tuple[str, ...] = ()
    owners_checked: tuple[str, ...] = ()
    owners_unnamed: tuple[str, ...] = ()
    owners_github: tuple[str, ...] = ()
    owners_codeowners: tuple[str, ...] = ()
    # The repo domain the eval belongs to (its `domain`, else the domain folder that holds it), and the DataHub
    # Domain that domain links to in the identity map (None when it links to none yet). A hook sets the Domain on
    # every deploy, so evals an earlier deploy published get it too.
    domain: str | None = None
    domain_urn: str | None = None

    @property
    def digest(self) -> str:
        """The digest of its definition's canonical form (§5.7), as the marker carries it."""
        return digest(self.definition)


def _drop_empty(x: Any) -> Any:  # noqa: ANN401 - JSON
    if isinstance(x, dict):
        return {k: _drop_empty(v) for k, v in x.items() if v not in (None, [], {})}
    if isinstance(x, list):
        return [_drop_empty(v) for v in x]
    return x


def canonical(definition: dict[str, Any]) -> dict[str, Any]:
    """The form an eval is compared in (§5.7), for DataHub's eval and the repo's alike: name and question as they
    are; a null evalType read as SQL; the description without ctx's marker, stripped; each accepted answer without
    trailing whitespace; the LLM_JUDGE conditions in order (null guidelines read as ""), then one ASSET_REFERENCE
    with every condition's mustReference, then mustNotReference, in order, without repeats; then any condition of a
    type ctx does not know, as it is. Nulls and empty lists are dropped, as absent."""
    d = _drop_empty({k: definition.get(k) for k in FIELDS})
    d["evalType"] = d.get("evalType") or "SQL"
    d["description"] = split_marker(str(d.get("description") or ""))[0].strip()
    judges: list[dict[str, Any]] = []
    must: list[str] = []
    must_not: list[str] = []
    other: list[dict[str, Any]] = []
    for c in d.get("conditions") or []:
        if c.get("type") == "LLM_JUDGE":
            guidelines = (c.get("llmJudge") or {}).get("guidelines") or ""
            judges.append({"type": "LLM_JUDGE", "llmJudge": {"guidelines": guidelines}})
        elif c.get("type") == "ASSET_REFERENCE":
            ref = c.get("assetReference") or {}
            must += [u for u in ref.get("mustReference") or [] if u not in must]
            must_not += [
                u for u in ref.get("mustNotReference") or [] if u not in must_not
            ]
        else:
            other.append(c)
    assets = _drop_empty({"mustReference": must, "mustNotReference": must_not})
    conditions = judges + (
        [{"type": "ASSET_REFERENCE", "assetReference": assets}] if assets else []
    )
    # A condition type ctx does not know (one added in DataHub) is kept as it is, so it shows as a difference.
    conditions += sorted(
        other, key=lambda c: json.dumps(c, sort_keys=True, default=str)
    )
    outputs = [
        {"output": str(o.get("output", "")).rstrip()}
        for o in d.get("referenceOutputs") or []
    ]
    return {**d, "referenceOutputs": outputs, "conditions": conditions}


def digest(definition: dict[str, Any]) -> str:
    """SHA-256, in hex, of the canonical form as JSON (§5.7): equal digests exactly when the evals compare equal."""
    text = json.dumps(
        canonical(definition), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def marker(e: DeployEval, owner_repo: str) -> str:
    """The marker a deploy writes as the last paragraph of the eval's description (§5.6), with its digest."""
    return MARKER.format(
        repo=owner_repo, id=e.id, tier=e.tier, path=e.path, digest=e.digest
    )


def changes(current: dict[str, Any], e: DeployEval, owner_repo: str) -> list[str]:
    """The fields a deploy writes to DataHub's eval `current` (§5.7): those whose canonical form differs, then
    `marker` when the marker it would write differs from the one the description ends with."""
    have, want = canonical(current), canonical(e.definition)
    out = [k for k in FIELDS if have.get(k) != want.get(k)]
    if split_marker(str(current.get("description") or ""))[1] != marker(e, owner_repo):
        out.append("marker")
    return out


def dataset_references(evals: Sequence[DeployEval]) -> dict[str, str]:
    """Each dataset an eval's answer must reference, as {"<eval id>: <URN>": URN}, for deploy to check that
    DataHub has it: an answer cannot reference a dataset DataHub does not have."""
    out: dict[str, str] = {}
    for one in evals:
        for c in one.definition.get("conditions") or []:
            if c.get("type") != "ASSET_REFERENCE":
                continue
            for urn in (c.get("assetReference") or {}).get("mustReference") or []:
                if str(urn).startswith("urn:li:dataset:"):
                    out[f"{one.id}: {urn}"] = str(urn)
    return out


def enabled(target: dict[str, Any] | None) -> bool:
    """On unless the datahub target sets `evals: false`."""
    return (target or {}).get(KEY) is not False


def imported(repo: Repo) -> int:
    """How many evals in the repo were imported from DataHub (they carry `provenance.datahub`)."""
    count = 0
    for path in repo.files():
        if not path.endswith((".yaml", ".yml")) or path == "ctx.yaml":
            continue
        try:
            e = yaml.safe_load(repo.read(path) or "")
        except (yaml.YAMLError, ValueError):  # ValueError: a date YAML rejects
            continue
        if (
            ev.is_eval(e)
            and isinstance(e.get("provenance"), dict)
            and e["provenance"].get("datahub")
        ):
            count += 1
    return count


def problems(target: dict[str, Any] | None) -> list[str]:
    """An invalid `evals` setting on the datahub target, as `<where>: <what>`."""
    if not target or KEY not in target or isinstance(target[KEY], bool):
        return []
    return [
        f"publish.targets.datahub.{KEY}: must be true or false, not {target[KEY]!r}"
    ]


def _assets(
    criterion: Any, table_template: str | None
) -> list[tuple[str, str | None, str | None]]:  # noqa: ANN401
    """Each (`mustReference` or `mustNotReference`, the DataHub URN, or why there is none) a `criteria` entry
    names. An entry with both `references` (or `uses`) and `must_not_reference` gives both."""
    if not isinstance(criterion, dict):
        return [
            ("mustReference", None, f"criteria entry {criterion!r} is not a mapping")
        ]
    out: list[tuple[str, str | None, str | None]] = []
    for key, value in (
        ("mustReference", criterion.get("references") or criterion.get("uses")),
        ("mustNotReference", criterion.get("must_not_reference")),
    ):
        if value is None:
            continue
        text = str(value)
        if text.startswith("urn:li:"):
            out.append((key, text, None))
        elif text.startswith("table:") and table_template:
            out.append(
                (key, str(table_template).replace("{fqn}", text.split(":", 1)[1]), None)
            )
        elif text.startswith("table:"):
            out.append(
                (
                    key,
                    None,
                    f"criteria uses {text}: ctx.yaml has no sync.table_dataset_urn",
                )
            )
        else:
            out.append(
                (key, None, f"criteria entry {criterion!r} names no DataHub asset")
            )
    return out or [
        ("mustReference", None, f"criteria entry {criterion!r} names no DataHub asset")
    ]


def build(
    e: dict[str, Any],
    path: str,
    reference: str | Sequence[str],
    table_template: str | None,
) -> DeployEval:
    """One eval's YAML (`e`; `reference`: its accepted answers, or the single reference query and/or answer (§5.1))
    as `ctx deploy` publishes it."""
    outputs = (
        ([reference] if reference else [])
        if isinstance(reference, str)
        else list(reference)
    )
    # Without trailing newlines: a `.sql` file ends with one and an accepted answer in DataHub does not, so an
    # imported answer is published exactly as it came (§5.7). The canonical form ignores them, so an answer
    # published with one before compares equal and is not rewritten.
    outputs = [o.rstrip("\r\n") for o in outputs]
    definition = local_definition(
        {**e, "_reference": outputs[0] if outputs else "", "_references": outputs}, path
    )
    definition.pop("urn", None)
    raw = e.get("provenance")
    provenance: dict[str, Any] = raw if isinstance(raw, dict) else {}
    # An eval `ctx new eval` wrote has no name of its own: DataHub lists it by its id as words, which a person
    # reads, rather than as `eval:...`. Not its question: that can repeat, span lines, and change. One imported
    # from DataHub keeps the name it had there.
    definition["name"] = str(
        provenance.get("name") or e.get("title") or display_name(str(e["id"]))
    )
    # Without a marker: one an import copied from DataHub (older builds kept it) must not be published twice.
    definition["description"] = split_marker(
        str(e.get("description") or provenance.get("description") or "")
    )[0].strip()
    assets: dict[str, list[str]] = {"mustReference": [], "mustNotReference": []}
    not_mapped = []
    for c in e.get("criteria") or []:
        for key, urn, why in _assets(c, table_template):
            if urn and urn not in assets[key]:
                assets[key].append(urn)
            if why:
                not_mapped.append(why)
    if any(assets.values()):
        definition["conditions"].append(
            {
                "type": "ASSET_REFERENCE",
                "assetReference": {k: v for k, v in assets.items() if v},
            }
        )
    raw = e.get("owners")
    # Exactly what ctx put here before owners were looked up: a hook written then adds these unchecked.
    owners = (
        [u for o in raw if (u := owner_urn(str(o)))] if isinstance(raw, list) else []
    )
    # The same reading as a page's owners (deploy.owner_entries): a GitHub team or a placeholder is in neither.
    named, unnamed = owner_entries(raw)
    checked = [u for _, u in named]
    github = [
        str(o).strip()
        for o in (raw if isinstance(raw, list) else [raw] if raw else [])
        if str(o).strip().startswith("@") and not codeowners.placeholder_entry(str(o))
    ]
    return DeployEval(
        id=str(e["id"]),
        path=path,
        definition=definition,
        tier=str(e.get("tier") or "candidate"),
        owners=tuple(dict.fromkeys(owners)),
        datahub_urn=provenance.get("datahub") or None,
        target_agent=e.get("target_agent") or None,
        not_mapped=tuple(not_mapped),
        owners_checked=tuple(dict.fromkeys(checked)),
        owners_unnamed=tuple(dict.fromkeys(unnamed)),
        owners_github=tuple(dict.fromkeys(github)),
    )


def _beside(repo: Repo, path: str) -> ef.ReadSql:
    """Reads a file beside the eval at `path`."""
    folder = os.path.dirname(path)
    return lambda name: repo.read(os.path.join(folder, name))


def display_name(eval_id: str) -> str:
    """An eval's id as a name a person reads: `eval:weekly-active-users` is `Weekly active users`."""
    words = eval_id.removeprefix("eval:").replace("-", " ").replace("_", " ").split()
    return " ".join(words).capitalize() if words else eval_id


@dataclass(frozen=True)
class NotRead:
    """An eval file ctx cannot read (SPEC §5.2): a version it does not read, or an `eval:` id with a `kind` other
    than Eval. The deploy writes nothing to its DataHub eval and never retires it."""

    path: str
    id: str
    why: str

    def as_json(self) -> dict[str, str]:
        return {"path": self.path, "id": self.id, "why": self.why}


def _not_read(path: str, e: Any) -> NotRead | None:  # noqa: ANN401 - YAML
    why = ev.unread_why(e)
    return (
        None
        if why is None
        else NotRead(path, str(e.get("id") or ""), f"{why} (EVL006)")
    )


def _yaml_docs(repo: Repo) -> list[tuple[str, Any]]:
    out = []
    for path in repo.files():
        if (
            not path.endswith((".yaml", ".yml"))
            or path == "ctx.yaml"
            or path.startswith(".ctx/")
        ):
            continue
        try:
            out.append((path, yaml.safe_load(repo.read(path) or "")))
        except (yaml.YAMLError, ValueError):
            continue  # ctx check reports it
    return out


def not_read(repo: Repo) -> list[NotRead]:
    """The eval files in the repo ctx cannot read (§5.2): `ctx test` lists them as not run, never as a pass or a
    fail, and `ctx deploy` as `not_read`."""
    return [n for path, e in _yaml_docs(repo) if (n := _not_read(path, e)) is not None]


def eval_domain(e: dict[str, Any], path: str, layout: Layout) -> str | None:
    """The repo domain an eval belongs to: its `domain` (`domain:<slug>` or the slug), else the domain whose folder
    holds the file, as for a page (`Layout.domain_at`: nested domains and undeclared `domains/<d>/` folders
    included); None for a shared eval."""
    declared = e.get("domain")
    if isinstance(declared, str) and declared.strip():
        return declared.strip().removeprefix("domain:").strip() or None
    return layout.domain_at(path)


def domain_links(repo: Repo) -> dict[str, str]:
    """Each repo domain's DataHub Domain URN, from the identity map (`ctx reconcile --write` links them)."""
    try:
        identity = yaml.safe_load(repo.read(".ctx/datahub.yaml") or "") or {}
    except yaml.YAMLError:
        return {}
    domains = identity.get("domains") if isinstance(identity, dict) else None
    return {
        str(slug): str(e["urn"])
        for slug, e in (domains or {}).items()
        if isinstance(e, dict) and e.get("urn")
    }


def collect(repo: Repo, cfg: dict[str, Any]) -> tuple[list[DeployEval], list[str]]:
    """Every eval in the repo (`kind: Eval`, or no kind and an `eval:` id), and the ones not published, each with
    why: an eval with no question is unwritten (NEW001)."""
    evals, skipped, _ = collect_all(repo, cfg)
    return evals, skipped


def collect_all(
    repo: Repo, cfg: dict[str, Any]
) -> tuple[list[DeployEval], list[str], list[NotRead]]:
    """`collect`, and the eval files ctx cannot read (§5.2): a hook neither publishes nor retires their evals."""
    template = (cfg.get("sync") or {}).get("table_dataset_urn")
    rules = codeowners.load(repo)[1]
    linked = domain_links(repo)
    layout = Layout.from_config(cfg)
    out: list[DeployEval] = []
    skipped: list[str] = []
    not_read: list[NotRead] = []
    seen: set[str] = set()
    for path, e in _yaml_docs(repo):
        unread = _not_read(path, e)
        if unread is not None:
            not_read.append(unread)
            continue
        if not ev.is_eval(e):
            continue
        if not str(e.get("id") or "").startswith("eval:"):
            continue  # kind: Eval with no eval: id: SCH001; nothing to publish it as
        if e["id"] in seen:
            skipped.append(f"{path}: {e['id']} is also defined elsewhere (SCH002)")
            continue
        seen.add(e["id"])
        if not e.get("question"):
            skipped.append(f"{path}: {e['id']} has no question")
            continue
        built = build(e, path, ef.accepted(e, _beside(repo, path)), template)
        entries, inherited = codeowners.effective(
            e.get("owners"), rules, repo.prefix + path
        )
        if inherited and entries:
            built = replace(built, owners_codeowners=tuple(dict.fromkeys(entries)))
        domain = eval_domain(e, path, layout)
        if domain:
            built = replace(built, domain=domain, domain_urn=linked.get(domain))
        out.append(built)
    return out, skipped, not_read
