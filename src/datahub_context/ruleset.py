# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Which rules a repo runs: the `rules:` block in ctx.yaml (SPEC §7.6).

ctx mandates nothing. Every check is a rule with an id (`ctx explain <ID>`), and a repo chooses the ones it wants:

    rules:
      extends: recommended-2026.11   # a named preset (or a list of them); omit to start from none
      select: [STG002, WRD]          # add rules: an id, or a prefix for every rule in that family
      ignore: [LAY001]               # drop rules
      severity: {DPL001: error}      # report a rule as error or warning

A ctx.yaml without a `rules:` block runs DEFAULT_PRESET, which never changes, so a new ctx never adds findings to
a repo that did not ask. An empty block runs nothing. Presets are pinned by date: a new one is a new name, and
`ctx upgrade` offers it. `all` is the one floating preset, for a repo that wants every rule as ctx adds them.

Findings from a plugin's own checks carry ids ctx does not know: the plugin was installed by choice, so they run
unless ignored.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from datahub_context import standard
from datahub_context.rules import RULES

LEVELS = ("error", "warning")

# Practices and style, not format or mechanics: worth reading about, chosen per repo.
_NOT_RECOMMENDED = frozenset(
    {
        "WRD001",  # time-bound wording
        "WRD002",  # a date in guidance
        "STG001",  # a harvested page lists its sources
        "STG002",  # a canonical page has an eval
        "DEF001",  # where a domain's own concept lives
        "DEF003",  # several definitions of a name need a disambiguation page
        "CHG001",  # an existing eval edited with the context it grades: a review practice
    }
)

# Rules added after recommended-2026.11 was released: a frozen preset never gains one, so a repo opts in with
# `select:` until a newer preset includes it.
_AFTER_2026_11 = frozenset(
    {
        "OSS005",  # two datasets with one name in a semantic model
        "OSS006",  # a model's metric names a field its dataset does not declare
        "OSS007",  # a semantic model in a newer Ossie than this ctx knows: not checked
        "REF004",  # a URN in related_assets or applies_to that DataHub cannot read
        "EVL003",  # a reference_query list item naming a .sql file not beside the eval (SPEC §7.6)
        "EVL004",  # an empty item, a judge item with no rubric, or a judge item name used twice (SPEC §7.6)
        "OVL001",  # two pages of one kind that cover the same tables: a possible duplicate
        "EVL005",  # a key the eval's version does not have (SPEC §5.2)
        "EVL006",  # an eval file ctx cannot fully read: a newer version, or an eval: id with another kind
        "EVL007",  # an eval with no apiVersion/kind header, or one not written as ctx writes it
    }
)


def _rules_of(m: standard.Manifest) -> frozenset[str]:
    return frozenset(r for r in RULES if r.startswith(m.rule_prefix))


# Team skills (SPEC §11) came after recommended-2026.11. Like an opt-in standard's rules, they are in no preset and
# join any preset a rules block starts from: they find nothing in a repo without skills, so no repo sees a change
# until it adds one.
_SKILLS = frozenset(r for r in RULES if r.startswith("SKL"))

# An opt-in standard's rules (ODCS) are in no preset: naming the standard in `profile` is the repo's choice, so they
# run wherever it applies, unless ignored, as a plugin's own rules do.
_OPT_IN = frozenset(r for m in standard.manifests() if m.opt_in for r in _rules_of(m))

PRESETS: dict[str, frozenset[str]] = {
    # Format (OKF, Apache Ossie, RDF, the profile schemas), references, what deploy and ctx test need to work.
    "recommended-2026.11": frozenset(RULES)
    - _NOT_RECOMMENDED
    - _AFTER_2026_11
    - _OPT_IN
    - _SKILLS,
}
DEFAULT_PRESET = "recommended-2026.11"
FLOATING = "all"


class RulesConfigError(ValueError):
    """ctx.yaml's `rules:` block cannot be applied."""


@dataclass(frozen=True)
class RuleSet:
    active: frozenset[str]
    severity: Mapping[str, str] = field(default_factory=dict)
    ignored: frozenset[str] = frozenset()
    source: str = "default"  # "default" (no rules: block) or "ctx.yaml"
    presets: tuple[str, ...] = (DEFAULT_PRESET,)
    unknown: tuple[
        str, ...
    ] = ()  # ids in select/ignore/severity that are not ctx rules (a plugin's, or a typo)
    # The rules of opt-in standards the repo's profile does not name: they have nothing to check here.
    not_applied: frozenset[str] = frozenset()

    def runs(self, rule: str) -> bool:
        """Whether a finding with this rule id is reported. A plugin's own ids run unless ignored."""
        if not rule:
            return True
        if rule in RULES:
            return rule in self.active
        return rule not in self.ignored


def _as_list(value: Any, key: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return list(value)
    raise RulesConfigError(f"rules.{key}: a rule id, a prefix, or a list of them")


def _expand(patterns: Iterable[str]) -> tuple[set[str], list[str]]:
    """Ids for each pattern: an exact id, or a prefix (`WRD` is every WRD rule). Unmatched patterns are returned."""
    ids: set[str] = set()
    unknown = []
    for p in patterns:
        hit = {r for r in RULES if r == p or (len(p) < 6 and r.startswith(p))}
        if hit:
            ids |= hit
        else:
            ids.add(p)
            unknown.append(p)
    return ids, unknown


def _opt_in(cfg: Mapping[str, Any]) -> tuple[frozenset[str], frozenset[str]]:
    """(the rules of the opt-in standards the profile names, those of the ones it does not)."""
    on = frozenset(
        r
        for m in standard.manifests()
        if m.opt_in and standard.named(m, cfg)
        for r in _rules_of(m)
    )
    return on, _OPT_IN - on


def resolve(cfg: Mapping[str, Any] | None) -> RuleSet:
    """The rules ctx.yaml asks for. Raises RulesConfigError for a block ctx cannot apply."""
    cfg = cfg or {}
    on, off = _opt_in(cfg)
    if "rules" not in cfg:
        return RuleSet(active=PRESETS[DEFAULT_PRESET] | on | _SKILLS, not_applied=off)
    block = cfg.get("rules")
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise RulesConfigError("rules: a map with extends, select, ignore and severity")
    extra = set(block) - {"extends", "select", "ignore", "severity"}
    if extra:
        raise RulesConfigError(
            f"rules: unknown key {', '.join(sorted(extra))} (extends, select, ignore, severity)"
        )
    presets = _as_list(block.get("extends"), "extends")
    active: set[str] = set()
    for name in presets:
        if name == FLOATING:
            active |= set(RULES)
        elif name in PRESETS:
            active |= PRESETS[name]
        else:
            known = ", ".join([*sorted(PRESETS), FLOATING])
            raise RulesConfigError(
                f"rules.extends: no preset {name!r} in this ctx ({known})"
            )
    selected, unknown_sel = _expand(_as_list(block.get("select"), "select"))
    ignored, unknown_ign = _expand(_as_list(block.get("ignore"), "ignore"))
    severity = block.get("severity") or {}
    if not isinstance(severity, dict):
        raise RulesConfigError(
            "rules.severity: a map of rule id (or prefix) to error or warning"
        )
    levels: dict[str, str] = {}
    unknown_sev = []
    for pattern, level in severity.items():
        if level not in LEVELS:
            raise RulesConfigError(
                f"rules.severity.{pattern}: error or warning, not {level!r}"
            )
        ids, miss = _expand([str(pattern)])
        unknown_sev += miss
        levels.update({i: str(level) for i in ids})
    known_sel = {r for r in selected if r in RULES}
    # An applied opt-in standard's rules, and the skill rules, join the presets the block starts from; `rules: {}`
    # still runs none.
    if presets:
        active |= on | _SKILLS
    return RuleSet(
        active=frozenset((active | known_sel) - ignored - off),
        severity=levels,
        ignored=frozenset(ignored),
        source="ctx.yaml",
        presets=tuple(presets),
        unknown=tuple(dict.fromkeys(unknown_sel + unknown_ign + unknown_sev)),
        not_applied=off,
    )


def resolve_or_default(cfg: Mapping[str, Any] | None) -> tuple[RuleSet, str | None]:
    """For a reader that must not stop on a bad block (ctx status): the default preset, and what is wrong."""
    try:
        return resolve(cfg), None
    except RulesConfigError as e:
        on, off = _opt_in(cfg or {})
        return (
            RuleSet(active=PRESETS[DEFAULT_PRESET] | on | _SKILLS, not_applied=off),
            str(e),
        )


def apply(findings: Iterable[Any], rules: RuleSet) -> list[Any]:
    """The findings the repo's rules report, each at its chosen severity."""
    out = []
    for f in findings:
        rule = getattr(f, "rule", "") or ""
        if not rules.runs(rule):
            continue
        level = rules.severity.get(rule)
        out.append(replace(f, level=level) if level and level != f.level else f)
    return out


def describe(rules: RuleSet) -> str:
    """One line: where the rules come from and how many run."""
    where = (
        f"no rules: block in ctx.yaml, so the default preset {DEFAULT_PRESET}"
        if rules.source == "default"
        else "ctx.yaml rules: "
        + (", ".join(rules.presets) if rules.presets else "no preset")
    )
    return f"{len(rules.active)} of {len(RULES) - len(rules.not_applied)} ctx rules run ({where})"
