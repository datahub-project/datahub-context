# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The open standards a context repo is written in, as plugins: the contract each one implements, and the ones
ctx ships.

A standard has two halves, as a build tool's plugin has a descriptor and an implementation:

- Its manifest (`Manifest`) is plain data: its key in ctx.yaml's `profile`, the version this ctx checks, the
  prefix of its rule ids, the folders it reads (at the context root and in each domain) and the file suffixes it
  reads there. Any module can import it; the layout, the listings and `ctx status` read their folder and version
  lists from here. Every standard but OKF is the repo's choice: `ctx init --standard` and `ctx standards add` name
  it in `profile`, and only then do its folders exist and its files get read. A standard added after repos were
  using ctx is opt-in: it reads files only in a repo whose
  `profile` names it, and its folders stay ordinary folders everywhere else, so no existing repo sees a change.
- Its implementation (a `Standard` subclass, named by the manifest) checks its files. It is imported only when a
  command runs it, so it can use the rest of ctx without import cycles. Its rule catalog is `rules.yaml` beside
  it; `rules.py` merges every catalog into the one list `ctx check` and `ctx explain` use.

ctx runs the standards in BUILTIN's order, after the checks it makes itself. The contract is internal for now:
the next standards move onto it one at a time (docs: the design in the PR that added this), and it becomes a
plugin group (`ctx.standards`) once a standard written against it from the start has shipped.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import TYPE_CHECKING, Any, ClassVar

import yaml

if TYPE_CHECKING:
    from datahub_context.ir import Node, Resolve
    from datahub_context.lint import Finding
    from datahub_context.pages import Repo


@dataclass(frozen=True)
class Manifest:
    # Its key in ctx.yaml's profile.
    name: str
    # The version this ctx checks.
    version: str
    # Every rule id in its catalog starts with it.
    rule_prefix: str
    # Where its files live: `<folder>/` at the root and in each domain. None for OKF, whose pages are everywhere.
    folders: tuple[str, ...]
    # The files it reads there.
    suffixes: tuple[str, ...]
    # "package.module:Class"; the standard's package holds its rules.yaml.
    implementation: str
    # Applied only where ctx.yaml's `profile` names it, and its rules are in no preset (ODCS).
    opt_in: bool = False
    # Applied where `profile` names it, or where ctx.yaml has no `profile` (repos from before it was a choice); its
    # rules stay in the presets (Ossie, RDF).
    optional: bool = False
    # Every version a `profile` pin may name, newest last; empty means `version` alone.
    versions: tuple[str, ...] = ()
    # What the repo writes in it, for `ctx standards list`.
    about: str = ""

    @property
    def supported(self) -> tuple[str, ...]:
        return self.versions or (self.version,)

    @property
    def package(self) -> str:
        """The standard's package: the one that holds the implementation's module."""
        return self.implementation.partition(":")[0].rpartition(".")[0]


OKF = Manifest(
    name="okf",
    version="0.2",
    rule_prefix="OKF",
    folders=(),
    suffixes=(".md",),
    implementation="datahub_context.builtin.standards.okf.check:Okf",
    about="every page: markdown with YAML frontmatter (Open Knowledge Format)",
)

OSSIE = Manifest(
    name="ossie",
    version="0.3.0.dev0",
    rule_prefix="OSS",
    folders=("semantic",),
    suffixes=(".yaml", ".yml", ".json"),
    implementation="datahub_context.builtin.standards.ossie.check:Ossie",
    optional=True,
    about="semantic models and metrics (Apache Ossie YAML)",
    # 0.2.0.dev0 is what repos from earlier ctx pin: each model is checked against the version it declares.
    versions=("0.2.0.dev0", "0.3.0.dev0"),
)

RDF = Manifest(
    name="rdf",
    version="1.1",
    rule_prefix="RDF",
    folders=("ontology",),
    suffixes=(".ttl",),
    implementation="datahub_context.builtin.standards.rdf.check:Rdf",
    optional=True,
    about="ontologies: shared classes and relations (RDF 1.1 Turtle)",
)

ODCS = Manifest(
    name="odcs",
    version="3.2.0",
    rule_prefix="ODC",
    folders=("contracts",),
    suffixes=(".yaml", ".yml"),
    implementation="datahub_context.builtin.standards.odcs.check:Odcs",
    opt_in=True,
    about="data contracts (Open Data Contract Standard YAML)",
    # The versions DataHub's `odcs` source reads; each contract names its own in `apiVersion`.
    versions=("3.0.0", "3.0.1", "3.0.2", "3.1.0", "3.2.0"),
)

# OKF first: it is the base every page is written in, and its findings came first. Opt-in standards last.
BUILTIN: tuple[Manifest, ...] = (OKF, OSSIE, RDF, ODCS)


def manifests() -> tuple[Manifest, ...]:
    return BUILTIN


def get(name: str) -> Manifest:
    for m in BUILTIN:
        if m.name == name:
            return m
    raise KeyError(name)


def choosable() -> tuple[Manifest, ...]:
    """The standards a repo chooses (`ctx init --standard`, `ctx standards add`): every one but OKF."""
    return tuple(m for m in BUILTIN if m.opt_in or m.optional)


def pins(names: Iterable[str] = ()) -> dict[str, str]:
    """{profile key: the version this ctx checks} for OKF and the chosen standards, in run order: what `ctx init`
    writes. Raises KeyError for a name that is not a standard."""
    chosen = {get(n).name for n in names}
    return {m.name: m.version for m in BUILTIN if m is OKF or m.name in chosen}


def chosen(cfg: Mapping[str, Any]) -> tuple[str, ...]:
    """The choosable standards ctx.yaml applies, in run order."""
    return tuple(m.name for m in choosable() if named(m, cfg))


def folders(repo: Repo | None = None) -> tuple[str, ...]:
    """The folders of the standards every repo is written in, and of the opt-in ones `repo` applies, in run order.
    An opt-in standard's folders are ordinary folders in a repo that does not apply it."""
    cfg = repo.config() if repo is not None else {}
    return tuple(f for m in BUILTIN if named(m, cfg) for f in m.folders)


# The profile version that made Ossie and RDF the repo's choice. An older profile (or none, or one without a
# version) predates it: there they apply as they always did, and `ctx upgrade` pins them.
CHOICE_SINCE = (0, 8)


def legacy(cfg: Mapping[str, Any]) -> bool:
    """Whether ctx.yaml's profile predates choosing standards: none, no version, or a version before 0.8."""
    profile = cfg.get("profile")
    if not isinstance(profile, dict) or not profile.get("version"):
        return True
    parts = tuple(int(x) for x in re.findall(r"\d+", str(profile["version"]))[:2])
    return parts < CHOICE_SINCE


def is_pin(value: object) -> bool:
    """Whether a `profile` value names a version: anything but absent, empty (`~`, `''`) or false (`false`, `no`)."""
    return value not in (None, False, "")


def named(m: Manifest, cfg: Mapping[str, Any]) -> bool:
    """Whether ctx.yaml applies the standard. OKF: always. An optional one (Ossie, RDF): always under a legacy
    profile, else where `profile` names a version of it. An opt-in one (ODCS): where `profile` names a version of
    it. Absent, empty or false is off (PRF002 reports an empty or false one)."""
    if not (m.opt_in or m.optional):
        return True
    if m.optional and legacy(cfg):
        return True
    profile = cfg.get("profile")
    return isinstance(profile, dict) and is_pin(profile.get(m.name))


def applies(m: Manifest, repo: Repo) -> bool:
    """Whether the repo is written in the standard (`named`)."""
    return named(m, repo.config())


def catalog(m: Manifest) -> list[dict[str, Any]]:
    """The rules in the standard's rules.yaml: `id`, `title`, `why`, and optionally `fix`, `safe`, `bad`, `good`.
    Read through the top package, so the implementation is not imported."""
    path = resources.files("datahub_context").joinpath(
        *m.package.split(".")[1:], "rules.yaml"
    )
    entries = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    if not isinstance(entries, list):
        raise ValueError(f"{m.name}: rules.yaml is not a list of rules")
    return entries


def bundle_files(repo: Repo) -> list[str]:
    """Files in the bundle: the context root, without hidden directories (.github, .ctx)."""
    return [
        f
        for f in repo.files()
        if not any(part.startswith(".") for part in f.split("/")[:-1])
    ]


def bundle_texts(repo: Repo) -> dict[str, str]:
    """{path: text} for the bundle; only markdown is read (listings are built from frontmatter)."""
    return {
        p: (repo.read(p) or "") if p.endswith(".md") else "" for p in bundle_files(repo)
    }


class Standard:
    """What a standard does with its files. Subclasses set `manifest` and implement `check`."""

    manifest: ClassVar[Manifest]

    def files(self, repo: Repo) -> list[str]:
        """The bundle's files this standard reads: its suffixes, under one of its folders. None in a repo that
        does not apply it."""
        if not applies(self.manifest, repo):
            return []
        layout = repo.layout()
        return [
            p
            for p in bundle_files(repo)
            if p.endswith(self.manifest.suffixes)
            and any(layout.under(p, f)[0] for f in self.manifest.folders)
        ]

    def check(self, repo: Repo, files: Mapping[str, str]) -> list[Finding]:
        """Findings for its files: rule ids from its catalog, or from ctx's own rules where a standard shares a
        concern with pages (a metric's one home, DEF002; a placeholder `ctx new` wrote, NEW001; a listing, IDX001).
        `files` is the bundle as `bundle_texts` reads it, once per run: markdown text, other files empty."""
        raise NotImplementedError

    def nodes(self, repo: Repo, at: Resolve) -> list[Node]:
        """What its files say, as entities in DataHub's model (`ir`), for the targets to write. None by default:
        a standard whose files only ctx reads has nothing to publish."""
        return []


@cache
def implementation(name: str) -> Standard:
    module, _, cls = get(name).implementation.partition(":")
    made = getattr(importlib.import_module(module), cls)()
    if not isinstance(made, Standard):
        raise TypeError(f"{get(name).implementation} is not a Standard")
    return made


def nodes(repo: Repo, at: Resolve) -> list[Node]:
    """Every standard's nodes, in run order."""
    return [
        n
        for m in BUILTIN
        if applies(m, repo)
        for n in implementation(m.name).nodes(repo, at)
    ]


def findings(repo: Repo, files: Mapping[str, str] | None = None) -> list[Finding]:
    """Every standard's findings, in run order."""
    texts = files if files is not None else bundle_texts(repo)
    return [
        f
        for m in BUILTIN
        if applies(m, repo)
        for f in implementation(m.name).check(repo, texts)
    ]
