# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx upgrade`: bring a repo to the current profile (0.8: OKF 0.2, Apache Ossie, RDF; kinds and domains from
frontmatter; ctx check and ctx test).

Edits are textual, line by line inside each frontmatter block, so a migrated file differs only where it must:
- a domain's `index.md` (frontmatter and body) moves to `domain.md`; OKF reserves `index.md` for listings;
- a markdown file without frontmatter gets `type` and `title` (README.md, AGENTS.md, folder READMEs);
- guides and routing pages: `name:` becomes `title:` (OKF's display name);
- decisions: an ADR `status` (accepted, proposed, ...) becomes `decision_status`; `status` is OKF's lifecycle;
- table pages: `status: curated` becomes `status: stable`;
- ctx.yaml: `profile.osi` becomes `profile.ossie`, and the profile names okf, ossie and rdf;
- profile 0.8: ctx.yaml gets `layout: standard` and each domain's `path`; a page under `domains/<d>/` without
  `domain:` gets it, so the page keeps its domain when it moves (its kind and domain now come from frontmatter);
- every index.md is regenerated as an OKF listing;
- CLAUDE.md (importing AGENTS.md) is written when absent, and the shipped skills are refreshed;
- AGENTS.md and the two workflows are replaced with the current ones, and the copied eval workflow
  (.github/ctx-gate/) is removed: CI runs `ctx test` now;
- ctx.yaml: `lifecycle.certification.from_verified` (and a domain's) becomes `requires`: true is
  `[human_verified]`, false is `[]`; a block that sets both keeps `requires`;
- a repo with evals imported from DataHub (`provenance.datahub`) whose datahub target does not set `evals` gets
  `evals: false`: `ctx deploy` publishes evals by default, and publishing would make the repo's version replace
  edits made to those evals in DataHub. The repo turns it on when it means to;
- a datahub target without `deploy` gets `deploy: merge`, which it already meant (absent is merge), so the repo
  sees what a merge to main does;
- each eval gets the `apiVersion: "1.0"` / `kind: Eval` header at its top (SPEC §5.2), as a text edit, unless it
  has an EVL005 or SCH001 finding (a `todo` then); `schemas/eval-v1.schema.json` is refreshed;
- Ossie 0.2.0.dev0 semantic models and inline metrics move to 0.3.0.dev0 (`custom_extensions` becomes
  `nonportable_extensions`, its data a mapping; the fields a model's metric reads are declared), and so does
  `profile.ossie`; when one cannot be rewritten in
  place, none moves and the pin stays.
"""

import json
import re
from collections.abc import Callable, Collection
from pathlib import Path

import yaml

from datahub_context import deploy_evals as de
from datahub_context import deploy_mode as dm
from datahub_context import eval_version as ev
from datahub_context import lifecycle as lc
from datahub_context import standard, telemetry
from datahub_context import standards as st
from datahub_context.builtin.standards.ossie import model as ossie
from datahub_context.builtin.standards.ossie import upgrade as ossie_upgrade
from datahub_context.deploy import datahub_target, drift_check_on
from datahub_context.pages import AGENT_FILES, Repo, classify, kind_of

PROFILE_VERSION = st.PROFILE_VERSION
TYPE_FOR = {"README.md": "Readme", "AGENTS.md": "Agent Instructions"}


def _frontmatter_span(lines: list[str]) -> tuple[int, int] | None:
    if not lines or lines[0].strip() != "---":
        return None
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    return (1, end) if end else None


def _edit_frontmatter(path: str, text: str) -> str:
    lines = text.split("\n")
    span = _frontmatter_span(lines)
    if not span:
        return text
    a, b = span
    keys = {ln.split(":", 1)[0] for ln in lines[a:b] if re.match(r"^[A-Za-z_]\w*:", ln)}
    kind = kind_of(path)
    for i in range(a, b):
        ln = lines[i]
        if (
            kind in ("guide", "routing")
            and ln.startswith("name:")
            and "title" not in keys
        ):
            lines[i] = "title:" + ln[len("name:") :]
        elif kind == "decision" and ln.startswith("status:"):
            value = ln.split(":", 1)[1].strip().strip("'\"")
            if value not in st.STATUS:
                lines[i] = "decision_status:" + ln[len("status:") :]
        elif kind == "table" and re.match(r"^status:\s*['\"]?curated['\"]?\s*$", ln):
            lines[i] = "status: stable"
    return "\n".join(lines)


def _title_of(name: str, text: str) -> str:
    m = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    return (
        m.group(1)
        if m
        else name.rsplit(".", 1)[0].replace("-", " ").replace("_", " ").title()
    )


def _with_frontmatter(name: str, text: str) -> str:
    # A YAML double-quoted string: a `\` starts an escape, so it is doubled (`C:\Users` is not `\U` + 8 hex digits).
    title = _title_of(name, text).replace("\\", "\\\\").replace('"', "'")
    return (
        f'---\ntype: {TYPE_FOR.get(name, "Reference")}\ntitle: "{title}"\n---\n\n{text}'
    )


def _profile(text: str, keep: dict[str, str] | None = None) -> str:
    """Rewrite the profile block of ctx.yaml in place. `keep`: standards whose pin stays as it is. A ctx.yaml with
    no profile gets one; a profile ctx cannot edit in place (flow style) is left as it is."""
    lines = text.split("\n")
    start = next(
        (i for i, ln in enumerate(lines) if re.match(r"^profile:[ \t]*(#.*)?$", ln)),
        None,
    )
    if start is None:
        if any(re.match(r"^profile:", ln) for ln in lines):
            return text
        # No profile at all: it predates the choice, so it applied Ossie and RDF (`standard.legacy`).
        pins = standard.pins([m.name for m in standard.choosable() if m.optional])
        head = yaml.safe_dump(
            {
                "profile": {
                    "name": "context-as-code",
                    "version": PROFILE_VERSION,
                    **pins,
                }
            },
            default_flow_style=False,
            sort_keys=False,
        )
        # After a leading document marker, directives and comments, so ctx.yaml stays one YAML document.
        at = next(
            (
                i
                for i, ln in enumerate(lines)
                if ln.strip() and not ln.startswith(("#", "%", "---"))
            ),
            len(lines),
        )
        return "\n".join(lines[:at] + head.rstrip("\n").split("\n") + lines[at:])
    end = next(
        (
            i
            for i in range(start + 1, len(lines))
            if lines[i] and not lines[i].startswith((" ", "#"))
        ),
        len(lines),
    )
    body = lines[start + 1 : end]
    try:
        was = yaml.safe_load("\n".join(lines[start:end])) or {}
    except yaml.YAMLError:
        return text
    prof = was.get("profile") if isinstance(was, dict) else None
    prof = prof if isinstance(prof, dict) else {}
    # The pins ctx rewrites: OKF, and Ossie (`osi` before 0.7) and RDF where the profile names a version of them, read
    # as `standard.named` reads them. An empty or false one (the repo turned it off) stays as it is, and a standard
    # the repo does not name stays out.
    named = (
        {"okf"}
        | {k for k in ("ossie", "rdf") if standard.is_pin(prof.get(k))}
        | ({"ossie"} if standard.is_pin(prof.get("osi")) else set())
    )
    # A profile from before standards were a choice applied Ossie and RDF whatever it named: pin them, so upgrading
    # turns nothing off.
    if standard.legacy({"profile": prof}):
        named |= {m.name for m in standard.choosable() if m.optional}
    # Every line of a standard being pinned is replaced, an off one of a legacy profile included.
    pinned = re.compile(r"^\s+(okf|osi|ossie|rdf):")
    standards = [
        i
        for i, ln in enumerate(body)
        if (m := pinned.match(ln))
        and ("ossie" if m.group(1) == "osi" else m.group(1)) in named
    ]
    version = yaml.safe_dump({"version": PROFILE_VERSION}).strip()
    lead = next((re.match(r"^(\s+)", ln) for ln in body if ln.strip()), None)
    indent = lead.group(1) if lead else "  "
    if any(re.match(r"^\s+version:", ln) for ln in body):
        block = [re.sub(r"^(\s+)version:.*$", rf"\g<1>{version}", ln) for ln in body]
    else:
        # A profile without a version is legacy until it has one: it goes after `name:`, else first.
        at = next((i + 1 for i, ln in enumerate(body) if re.match(r"^\s+name:", ln)), 0)
        block = body[:at] + [indent + version] + body[at:]
        standards = [i + 1 if i >= at else i for i in standards]
    # Same YAML scalar style as `ctx init` writes, so init and upgrade agree. The standards ctx writes go where the
    # first of them was (else last); every other line, an opt-in standard's pin among them, stays where it is.
    written = [
        indent + yaml.safe_dump({k: v}, default_flow_style=False).strip()
        for k, v in {
            **standard.pins(named - {"okf"}),
            **{k: v for k, v in (keep or {}).items() if k in named},
        }.items()
    ]
    kept = [ln for i, ln in enumerate(block) if i not in standards]
    at = standards[0] if standards else len(kept)
    block = kept[:at] + written + kept[at:]
    return "\n".join(lines[: start + 1] + block + lines[end:])


# Keys ctx init used to write that nothing reads: settings in name only.
UNUSED_KEYS = ("id_scheme", "data_repos", "gates", "agent", "style")


def _drop_unused(text: str) -> str:
    """Remove the top-level blocks of UNUSED_KEYS, with the comment lines directly above them."""
    lines = text.split("\n")
    out: list[str] = []
    skipping = False
    for ln in lines:
        top = bool(ln) and not ln.startswith((" ", "#", "\t"))
        if top:
            skipping = ln.split(":", 1)[0].strip() in UNUSED_KEYS
            if skipping:
                while out and out[-1].startswith("#"):
                    out.pop()
        if not skipping:
            out.append(ln)
    return "\n".join(out)


def unused_key_notes(text: str) -> list[dict[str, str]]:
    """`todo` items for the unused keys `ctx upgrade` removes: a team may have kept notes in them."""
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return []
    if not isinstance(cfg, dict):
        return []
    out = []
    for key in UNUSED_KEYS:
        if key not in cfg:
            continue
        value = cfg[key]
        held = (
            ", ".join(map(str, value))
            if isinstance(value, dict) and value
            else json.dumps(value, default=str)
        )
        out.append(
            {
                "kind": "review",
                "path": "ctx.yaml",
                "detail": f"`{key}` removed: ctx never read it (it held: {held[:200]}). If the team kept notes "
                "there, move them to the README.",
            }
        )
    return out


def _rules_block(text: str) -> str:
    """Write the rules ctx ran before the block existed, so the repo sees and owns its choice."""
    from datahub_context import scaffold
    from datahub_context.ruleset import DEFAULT_PRESET

    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return text
    if not isinstance(cfg, dict) or "rules" in cfg:
        return text
    return (
        text.rstrip("\n")
        + "\nrules:\n"
        + scaffold.RULES_COMMENT
        + f"  extends: {DEFAULT_PRESET}\n"
    )


def upgraded_ctx_yaml(text: str, keep: dict[str, str] | None = None) -> str:
    """ctx.yaml as `ctx upgrade` leaves it. `keep`: standards whose pin stays (files it could not move)."""
    return _deploy_setting(
        _rules_block(_drop_unused(_layout(_profile(_requires(text), keep))))
    )


def ctx_yaml_changes(text: str, keep: dict[str, str] | None = None) -> list[str]:
    """What `ctx upgrade` would change in ctx.yaml (`upgraded_ctx_yaml`), one phrase per step that changes it, so
    `ctx status` can say why the file is out of date: `profile: ossie 0.2.0.dev0 → 0.3.0.dev0`."""
    steps: list[tuple[str, Callable[[str], str]]] = [
        ("certification.from_verified becomes requires", _requires),
        ("profile", lambda t: _profile(t, keep)),
        ("layout: standard and each domain's path written out", _layout),
        ("unused keys removed", _drop_unused),
        ("the rules: block written", _rules_block),
        ("deploy: merge written on the datahub target", _deploy_setting),
    ]
    out: list[str] = []
    for what, step in steps:
        new = step(text)
        if new != text:
            out.append(_profile_change(text, new) if what == "profile" else what)
            if what == "unused keys removed":
                out[-1] = f"unused keys removed ({', '.join(_unused_in(text))})"
        text = new
    return out


def _unused_in(text: str) -> list[str]:
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return []
    return [k for k in UNUSED_KEYS if isinstance(cfg, dict) and k in cfg]


def _profile_change(before: str, after: str) -> str:
    """`profile: ossie 0.2.0.dev0 → 0.3.0.dev0, version 0.7 → 0.8`: the profile pins `_profile` moves."""
    try:
        old = (yaml.safe_load(before) or {}).get("profile") or {}
        new = (yaml.safe_load(after) or {}).get("profile") or {}
    except (yaml.YAMLError, AttributeError):
        return "profile"
    if not isinstance(old, dict) or not isinstance(new, dict):
        return "profile"

    def pin(v: object) -> str:
        return (
            str(v.get("version")) if isinstance(v, dict) and "version" in v else str(v)
        )

    moved = [
        f"{k} {pin(new[k])} added"
        if old.get(k) is None
        else f"{k} {pin(old[k])} → {pin(new[k])}"
        for k in new
        if pin(old.get(k)) != pin(new[k])
    ]
    return f"profile: {', '.join(moved)}" if moved else "profile"


def _target(cfg: object) -> dict | None:
    """The datahub target of a parsed ctx.yaml, or None when there is none or it is not a mapping ctx can read
    (`ctx check` reports that; upgrade leaves it alone)."""
    if not isinstance(cfg, dict):
        return None
    try:
        return datahub_target(cfg)
    except (AttributeError, TypeError, ValueError):
        return None


def _deploy_setting(text: str) -> str:
    """`deploy: merge` written on a datahub target that does not set `deploy`, so the repo sees what a merge does:
    absent already means merge. Left as it is when the edit would change anything else ctx reads."""
    try:
        before = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return text
    target = _target(before)
    if target is None or dm.KEY in target:
        return text
    new = _with_target_setting(text, dm.KEY, dm.MERGE, dm.UPGRADE_COMMENT)
    if new is None:
        return text
    try:
        after = yaml.safe_load(new) or {}
    except yaml.YAMLError:
        return text
    if _target(after) != {
        **target,
        dm.KEY: dm.MERGE,
    }:
        return text
    assert isinstance(after, dict)  # _target found a target in it
    rest = {k: v for k, v in after.items() if k != "publish"}
    if rest != {k: v for k, v in before.items() if k != "publish"}:
        return text
    return new


_FROM_VERIFIED = re.compile(
    r"^(?P<indent>\s+)from_verified:\s*(?P<value>true|false|True|False)\s*(?P<comment>#.*)?$"
)


def _sibling(lines: list[str], i: int, indent: str, key: str) -> bool:
    """Whether the mapping line `i` sits in also sets `key` (a line at the same indent, in the same block)."""
    for step in (-1, 1):
        j = i + step
        while 0 <= j < len(lines):
            ln = lines[j]
            if ln.strip() and not ln.lstrip().startswith("#"):
                if len(ln) - len(ln.lstrip()) < len(indent):
                    break
                if ln.startswith(indent + key + ":"):
                    return True
            j += step
    return False


def _requires(text: str) -> str:
    """`certification.from_verified` written as `requires`, line by line, so the line's comment stays. Left as it
    is when the rewrite would change what ctx reads (a flow mapping, say); ctx check then says what to write."""
    lines = text.split("\n")
    out = []
    for i, ln in enumerate(lines):
        m = _FROM_VERIFIED.match(ln)
        if not m:
            out.append(ln)
        elif not _sibling(lines, i, m["indent"], "requires"):
            value = f"[{lc.HUMAN_VERIFIED}]" if m["value"].lower() == "true" else "[]"
            comment = f"  {m['comment']}" if m["comment"] else ""
            out.append(f"{m['indent']}requires: {value}{comment}")
        # else: `requires` is set beside it and wins; the line goes.
    new = "\n".join(out)
    if new == text:
        return text
    try:
        before, after = yaml.safe_load(text) or {}, yaml.safe_load(new) or {}
    except yaml.YAMLError:
        return text
    if not isinstance(before, dict) or not isinstance(after, dict):
        return text
    domains = [None, *(before.get("domains") or {})]
    if any(lc.settings(before, d) != lc.settings(after, d) for d in domains):
        return text
    return new


def _layout(text: str) -> str:
    """Profile 0.8: `layout: standard`, and each domain's `path` written out (its default until now)."""
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return text
    if not isinstance(cfg, dict):
        return text
    lines = text.split("\n")
    specs = cfg.get("domains") or {}
    if isinstance(specs, dict):
        for d, spec in specs.items():
            if not isinstance(spec, dict) or "path" in spec:
                continue
            head = next(
                (
                    i
                    for i, ln in enumerate(lines)
                    if re.match(rf"^\s+{re.escape(str(d))}:\s*$", ln)
                ),
                None,
            )
            if head is None or head + 1 >= len(lines):
                continue
            indent = lines[head + 1][
                : len(lines[head + 1]) - len(lines[head + 1].lstrip())
            ]
            if len(indent) <= len(lines[head]) - len(lines[head].lstrip()):
                continue
            lines.insert(head + 1, f"{indent}path: domains/{d}")
    if "layout" not in cfg:
        while lines and lines[-1] == "":
            lines.pop()
        lines += ["layout: standard", ""]
    return "\n".join(lines)


def _with_domain(
    path: str,
    text: str,
    domain: str | None = None,
    declared: Collection[str] | None = None,
) -> str:
    """A page that does not say its domain gets `domain: domain:<d>` after its id. `domain`: the domain whose
    folder holds it, when the caller read the layout; else a page under `domains/<d>/` gets `<d>`. A page whose
    frontmatter has the key, even empty, is left as it is, unless `declared` (ctx.yaml's domains) is given and the
    key names a domain not in it (DOM001): that line is replaced, as a page moved into a declared domain's folder
    belongs to it. A page naming another declared domain keeps it (DOM002 is a warning, and may be deliberate)."""
    if not path.endswith(".md"):
        return text
    if domain is None:
        m = re.match(r"^domains/([^/]+)/", path)
        if m is None:
            return text
        domain = m.group(1)
    found = classify(path, text)
    if not found:
        return text
    lines = text.split("\n")
    span = _frontmatter_span(lines)
    if span is None:
        return text
    start, end = span
    if "domain" in found[1]:
        named = str(found[1].get("domain") or "").removeprefix("domain:")
        value = found[1].get("domain")
        if (
            declared is None
            or not isinstance(value, str)
            or not named
            or named in declared
        ):
            return text  # a list or mapping is not a domain to replace: ctx check reports it
        at = next(
            (i for i in range(start, end) if re.match(r"^domain:", lines[i])), None
        )
        if at is None or (at + 1 < end and lines[at + 1][:1] in (" ", "\t")):
            return text  # a value over several lines: leave it to the author
        lines[at] = f"domain: domain:{domain}"
        return "\n".join(lines)
    at = next(
        (i for i in range(start + 1, end) if re.match(r"^(id|type):", lines[i])),
        start,
    )
    lines.insert(at + 1, f"domain: domain:{domain}")
    return "\n".join(lines)


def write_domains(base: Path) -> list[str]:
    """`ctx check --fix`, across the whole repo: each page under a declared domain's folder (its `path`, default
    `domains/<d>`) whose frontmatter has no `domain` key gets `domain: domain:<d>`, the line `ctx upgrade` writes,
    `<d>` being the domain whose folder holds it (the one deploy gives it). So a page moved into a domain's folder
    says its domain in its frontmatter, and `ctx upgrade` has nothing to add. A page whose key names a domain
    ctx.yaml doesn't declare (DOM001) gets the folder's instead; one naming a declared domain is left as it is.
    A file keeps its line endings. Returns the paths it wrote, from `base`."""
    repo = Repo(base)  # lists what ctx check lists: no agent files or `exclude` paths
    layout = repo.layout()
    out = []
    for path in repo.files():
        if not path.endswith(".md"):
            continue
        if path.rsplit("/", 1)[-1] in ("index.md", "log.md", *AGENT_FILES):
            continue
        if repo.in_skill(path):
            continue  # SKILL.md takes the Agent Skills keys alone, and a bundle's other files are not pages
        domain = layout.domain_at(path)
        # Only a domain ctx.yaml declares: naming an undeclared one would be DOM001, where the folder alone is not.
        if domain not in layout.domains:
            continue
        try:
            raw = (base / path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        crlf = "\r\n" in raw
        text = raw.replace("\r\n", "\n") if crlf else raw
        try:
            new = _with_domain(path, text, domain, layout.domains)
        except (yaml.YAMLError, ValueError):
            continue  # ctx check reports a block it cannot read
        if new != text:
            (base / path).write_bytes(
                (new.replace("\n", "\r\n") if crlf else new).encode("utf-8")
            )
            out.append(path)
    return out


def kind_changes(repo: Path, root: str = "") -> list[dict[str, str]]:
    """Files profile 0.7 classified by folder that 0.8 classifies differently by `type`: `todo` items for a
    person, never rewritten."""
    r = Repo(repo, root=root)
    out = []
    for rel in r.files():
        was = kind_of(rel)
        if not was:
            continue
        text = r.read(rel) or ""
        try:
            found = classify(rel, text)
        except yaml.YAMLError:
            continue
        now = found[0] if found else None
        if now != was:
            out.append(
                {
                    "kind": "review",
                    "path": r.prefix + rel,
                    "detail": f"was a {was} by its folder; its type makes it "
                    + (f"a {now}" if now else "no page")
                    + ": fix `type`, or move the file",
                }
            )
    return out


def okf(
    repo: Path,
    root: str = "",
    keep: dict[str, str] | None = None,
    history: Path | None = None,
) -> list[str]:
    """Migrate the working tree at `repo` (context root `root`). Returns the paths it wrote or moved. `keep`:
    standards whose pin in ctx.yaml stays as it is. `history`: the git checkout the telemetry id comes from, when
    `repo` is a copy without one (a dry run)."""
    base = repo / root.strip("/. ") if root.strip("/. ") else repo
    changed: list[str] = []

    def rel(p: Path) -> str:
        return p.relative_to(base).as_posix()

    cfg = base / "ctx.yaml"
    if cfg.exists():
        # The telemetry id is added here, not in upgraded_ctx_yaml: a repo without one is not out of date.
        new = telemetry.with_repo_id(
            upgraded_ctx_yaml(cfg.read_text(encoding="utf-8"), keep), history or base
        )
        if new != cfg.read_text(encoding="utf-8"):
            cfg.write_text(new, encoding="utf-8")
            changed.append("ctx.yaml")

    bundles = Repo(base)
    mds = sorted(
        p
        for p in base.rglob("*.md")
        if not any(part.startswith(".") for part in p.relative_to(base).parts[:-1])
        # A skill bundle's files are not concepts: SKILL.md keeps the Agent Skills frontmatter alone.
        and not bundles.in_skill(p.relative_to(base).as_posix())
    )
    for p in mds:
        path, text = rel(p), p.read_text(encoding="utf-8")
        if p.name in AGENT_FILES:
            continue  # a coding agent's file (CLAUDE.md imports AGENTS.md), not a concept
        try:
            fm, _ = st.split_frontmatter(text)
        except ValueError:
            continue  # ctx test reports it; a broken block is not ours to guess at
        if p.name == "index.md":
            if fm is not None and not (
                path == "index.md" and set(fm) <= {"okf_version"}
            ):
                in_domain = re.match(r"^domains/[^/]+/index\.md$", path)
                target = p.with_name("domain.md" if in_domain else "overview.md")
                if not target.exists():
                    target.write_text(text, encoding="utf-8")
                    changed.append(rel(target))
                p.unlink()
                changed.append(path)
            continue
        if p.name == "log.md":
            continue
        if fm is None and kind_of(path):
            continue  # a page with no frontmatter needs its fields written, not guessed; ctx check reports it
        new = (
            _with_frontmatter(p.name, text)
            if fm is None
            else _with_domain(path, _edit_frontmatter(path, text))
        )
        if new != text:
            p.write_text(new, encoding="utf-8")
            changed.append(path)

    changed += write_indexes(base)
    return sorted(set(changed))


def listings(base: Path) -> dict[str, str]:
    """The OKF index.md files the pages under `base` make, path -> text (what write_indexes writes)."""
    repo = Repo(base)  # lists what ctx check lists: no agent files or `exclude` paths
    # Only markdown is read, as `standard.bundle_texts` reads it: a skill bundle may hold a file that is not text.
    files = {
        p.relative_to(base).as_posix(): (
            p.read_text(encoding="utf-8", errors="replace") if p.suffix == ".md" else ""
        )
        for p in base.rglob("*")
        if p.is_file()
        and not any(part.startswith(".") for part in p.relative_to(base).parts)
        and not repo.excluded(p.relative_to(base).as_posix())
    }
    return st.indexes(files, repo.layout())


def write_eval_headers(base: Path) -> tuple[list[str], list[dict[str, str]]]:
    """EVL007's fix across the evals under `base` (SPEC §5.2): the `apiVersion`/`kind` header written at the top
    of each eval that has none, an unquoted `apiVersion` quoted, `kind` written `Eval`; as text, so the rest of the
    file stays byte for byte. Returns (the files written, a `todo` item for each it could not change)."""
    changed: list[str] = []
    todo: list[dict[str, str]] = []
    for page in Repo(base).pages(kinds={"eval"}):
        if "EVL007" in map(str, page.fm.get("ctx_ignore") or []):
            continue  # the file silences the rule for itself
        f = base / page.path
        try:
            text = f.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        new, why = ev.fix(text)
        if new is not None:
            f.write_bytes(new.encode("utf-8"))
            changed.append(page.path)
        elif why:
            todo.append({"kind": "fix", "path": page.path, "detail": f"{why} (EVL007)"})
    return changed, todo


def write_eval_schema(base: Path) -> list[str]:
    """The eval format's schema (`schemas/eval-v1.schema.json`, SPEC §5.2) as this ctx ships it, for editors and
    other tools; ctx checks against its own copy."""
    rel = f"schemas/{ev.SCHEMA_FILE[1]}"
    target, text = base / rel, ev.schema_text(1)
    if target.exists() and target.read_text(encoding="utf-8") == text:
        return []
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return [rel]


def write_indexes(base: Path) -> list[str]:
    """Regenerate the OKF index.md files under `base`; returns the ones whose text changed."""
    out = []
    for path, text in listings(base).items():
        target = base / path
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            out.append(path)
    return out


def _carry_eval_cap(workflow: Path, ctx_yaml: Path) -> str | None:
    """A team that capped its evals by editing `--max-evals N` into ctx-test.yml keeps that cap when the workflow is
    rewritten: it moves to ctx.yaml `test.max_evals` (SPEC §3), unless ctx.yaml already sets a `test` key."""
    m = re.search(r"--max-evals[ =](\d+)", workflow.read_text(encoding="utf-8"))
    if not m or not ctx_yaml.exists():
        return None
    text = ctx_yaml.read_text(encoding="utf-8")
    try:
        cfg = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(cfg, dict) or "test" in cfg:
        return None
    ctx_yaml.write_text(
        text
        + ("" if text.endswith("\n") else "\n")
        + f"test:\n  max_evals: {int(m.group(1))}\n",
        encoding="utf-8",
    )
    return f"{ctx_yaml.name} (test.max_evals: {m.group(1)}, moved from the ctx-test workflow's --max-evals)"


def _tooling(repo: Path, root: str, drop_gate_alias: bool = False) -> list[str]:
    """AGENTS.md and the workflows as this ctx writes them; the old copied gate removed.

    The evals workflow was eval-gate.yml (job eval-gate) and ctx check's was ctx-test.yml (job ctx-test); they are
    now ctx-test.yml (job ctx-test) and ctx-check.yml (job ctx-check). Branch protection names required checks by
    job, so a repo coming from the old layout keeps a temporary eval-gate job that mirrors ctx-test, until
    `ctx upgrade --github` has switched protection (drop_gate_alias)."""
    from datahub_context import scaffold

    embedded = bool(root.strip("/. "))
    prefix = "context/" if embedded else ""
    fresh = scaffold.build(
        scaffold.InitOptions(
            project="",
            domains=[],
            embedded=embedded,
            standards=scaffold.chosen_in(repo / prefix),
        )
    )
    changed = []
    agents = repo / prefix / "AGENTS.md"
    agents_text = agents.read_text(encoding="utf-8") if agents.exists() else ""
    if (
        "Context-as-Code profile" in agents_text
        or scaffold.AGENTS_MD_MARK in agents_text
    ):
        targets = {f"{prefix}AGENTS.md": fresh[f"{prefix}AGENTS.md"]}
    else:
        targets = {}
    # The shipped skills are written whether or not they were there: they only guide agents.
    targets.update(scaffold.skill_files())
    # CLAUDE.md only when absent: it is the team's file once it exists.
    targets.update(
        {
            rel: text
            for rel, text in scaffold.claude_md(embedded).items()
            if not (repo / rel).exists()
        }
    )
    wf_dir = ".github/workflows/"
    legacy_gate = repo / f"{wf_dir}eval-gate.yml"
    test_wf = repo / f"{wf_dir}ctx-test.yml"
    has_alias = test_wf.exists() and scaffold.GATE_ALIAS_MARKER in test_wf.read_text(
        encoding="utf-8"
    )
    if (
        legacy_gate.exists()
        or test_wf.exists()
        or (repo / f"{wf_dir}ctx-check.yml").exists()
    ):
        targets[f"{wf_dir}ctx-check.yml"] = fresh[f"{wf_dir}ctx-check.yml"]
        test_text = fresh[f"{wf_dir}ctx-test.yml"]
        if (legacy_gate.exists() or has_alias) and not drop_gate_alias:
            test_text = scaffold.with_gate_alias(test_text)
        targets[f"{wf_dir}ctx-test.yml"] = test_text
        if test_wf.exists() and (
            moved := _carry_eval_cap(test_wf, repo / root.strip("/. ") / "ctx.yaml")
        ):
            changed.append(moved)
    # Refreshed only where present: upgrading never starts publishing a repo.
    if (repo / f"{wf_dir}ctx-deploy.yml").exists():
        targets[f"{wf_dir}ctx-deploy.yml"] = fresh[f"{wf_dir}ctx-deploy.yml"]
    # A repo that publishes gets the hourly drift check with it, unless ctx.yaml turns it off.
    drift_wf = ".github/workflows/ctx-drift.yml"
    if (repo / ".github/workflows/ctx-deploy.yml").exists() and drift_check_on(
        repo / root.strip("/. ") / "ctx.yaml"
    ):
        targets[drift_wf] = fresh[drift_wf]
    for rel, text in targets.items():
        f = repo / rel
        if not f.exists() or f.read_text(encoding="utf-8") != text:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
            changed.append(rel)
    if legacy_gate.exists():
        legacy_gate.unlink()
        changed.append(f"{wf_dir}eval-gate.yml (removed)")
    gate = repo / ".github" / "ctx-gate"
    if gate.exists():
        for f in sorted(gate.rglob("*")):
            if f.is_file():
                changed.append(f.relative_to(repo).as_posix() + " (removed)")
        import shutil

        shutil.rmtree(gate)
    return changed


_DATAHUB_ITEM = re.compile(r"^(?P<indent>\s*)- datahub\s*(?P<rest>:.*)?$")
# A flow mapping, optionally followed by a comment: `{okf: true}  # why`. No `#` inside, so no quoted one.
_FLOW = re.compile(r"^\{(?P<inner>[^#]*)\}(?:\s+#(?P<comment>.*))?$")


def _with_evals_off(text: str) -> str | None:
    """ctx.yaml with `evals: false` on the datahub target, written where the target is, or None when the target
    is not in a form ctx can edit by line (the caller then asks the user to add it)."""
    return _with_target_setting(text, de.KEY, "false", de.UPGRADE_OFF_COMMENT)


def _with_target_setting(text: str, key: str, value: str, why: str) -> str | None:
    """ctx.yaml with `<key>: <value>  # <why>` on the datahub target, written where the target is, or None when
    the target is not in a form ctx can edit by line."""
    lines = text.split("\n")
    comment = f"  # {why}"
    setting = f"{key}: {value}"
    for i, ln in enumerate(lines):
        m = _DATAHUB_ITEM.match(ln)
        if not m:
            continue
        indent, rest = m["indent"], (m["rest"] or "").strip()
        given = rest[1:].strip() if rest.startswith(":") else ""
        head = f"{indent}- datahub"
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        deeper = len(nxt) - len(nxt.lstrip())
        if given in ("", "#") or given.startswith("#"):
            if (
                nxt.strip()
                and deeper > len(indent)
                and not nxt.lstrip().startswith("-")
            ):
                # A block mapping: the target's keys follow, indented deeper than the item.
                lines.insert(i + 1, " " * deeper + f"{setting}{comment}")
                return "\n".join(lines)
            if given:
                return None  # a comment ctx would drop
            lines[i] = f"{head}: {{{setting}}}{comment}"
        elif given in ("null", "~", "{}"):
            lines[i] = f"{head}: {{{setting}}}{comment}"
        elif flow := _FLOW.match(given):
            inner = flow["inner"].strip()
            # A comment already on the line (one ctx wrote, say) stays, followed by this setting's.
            was = (
                f"  # {flow['comment'].strip()}; {why}" if flow["comment"] else comment
            )
            lines[i] = f"{head}: {{{inner + ', ' if inner else ''}{setting}}}{was}"
        else:
            return None
        return "\n".join(lines)
    return None


def evals_default(
    repo: Path, root: str = "", write: bool = True
) -> tuple[list[str], list[dict[str, str]]]:
    """Keep imported evals DataHub's on upgrade: `evals: false` on a datahub target that does not set `evals`,
    in a repo with evals imported from DataHub. Returns the paths changed (or, without `write`, that would change)
    and the `review` items."""
    base = repo / root.strip("/. ") if root.strip("/. ") else repo
    cfg_file = base / "ctx.yaml"
    if not cfg_file.exists():
        return [], []
    text = cfg_file.read_text(encoding="utf-8")
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return [], []
    target = _target(cfg)
    if target is None or de.KEY in target:
        return [], []
    imported = de.imported(Repo(repo, root=root))
    if not imported:
        return [], []
    what = f"{imported} evals were imported from DataHub (provenance.datahub)"
    new = _with_evals_off(text)
    parsed = yaml.safe_load(new) if new else None
    if new is None or (_target(parsed) or {}).get(de.KEY) is not False:
        return [], [
            {
                "kind": "review",
                "path": "ctx.yaml",
                "detail": f"{what}, and ctx deploy now publishes evals by default: add `evals: false` to the "
                "datahub target to keep them DataHub's, or `evals: true` to publish them from this repo",
            }
        ]
    if write:
        cfg_file.write_text(new, encoding="utf-8")
    return ["ctx.yaml"], [
        {
            "kind": "review",
            "path": "ctx.yaml",
            "detail": f"{what}: set `evals: false` on the datahub target, so ctx deploy leaves DataHub's evals "
            "alone. Set it to true to publish them from this repo; the repo's version then replaces edits made "
            "to them in DataHub (ctx explain deploy)",
        }
    ]


def evals_on(repo: Path, root: str = "", write: bool = True) -> bool:
    """Set `evals: true` on a datahub target that does not set `evals` (§7.3.3: an import turns evals on, so the
    deploy publishes what it imported). True when it set it (or, without `write`, would)."""
    base = repo / root.strip("/. ") if root.strip("/. ") else repo
    cfg_file = base / "ctx.yaml"
    if not cfg_file.exists():
        return False
    text = cfg_file.read_text(encoding="utf-8")
    try:
        target = _target(yaml.safe_load(text) or {})
    except yaml.YAMLError:
        return False
    if target is None or de.KEY in target:
        return False
    new = _with_target_setting(text, de.KEY, "true", de.IMPORT_ON_COMMENT)
    try:
        parsed = yaml.safe_load(new) if new else None
    except yaml.YAMLError:
        return False
    if new is None or (_target(parsed) or {}).get(de.KEY) is not True:
        return False
    if write:
        cfg_file.write_text(new, encoding="utf-8")
    return True


def kept_pins(
    repo: Path, root: str = "", refused: list[str] | None = None
) -> dict[str, str]:
    """The standards whose pin `ctx upgrade` leaves as it is: Ossie's, while a file it would move cannot be
    (`refused`, else asked of the repo without writing)."""
    cfg = Repo(repo, root=root).config()
    pin = ossie.pinned(cfg)
    if pin == st.OSSIE_VERSION or not standard.named(standard.OSSIE, cfg):
        return {}
    if refused is None:
        refused = ossie_upgrade.upgrade_repo(repo, root, write=False)[1]
    return {"ossie": pin} if refused else {}


def upgrade(
    repo: Path,
    root: str = "",
    drop_gate_alias: bool = False,
    notes: list[dict[str, str]] | None = None,
    history: Path | None = None,
) -> list[str]:
    """Everything `ctx upgrade` changes, as paths relative to the git repo. `notes` gets the review items for what
    it wrote (or could not write) in ctx.yaml, decided on the text it actually edits."""
    prefix = root.strip("/. ") + "/" if root.strip("/. ") else ""
    # Ossie first: its pin moves only when every model and inline metric moved with it.
    # Only where the repo uses Ossie: elsewhere semantic/ is an ordinary folder, and its files are the team's.
    if standard.applies(standard.OSSIE, Repo(repo, root=root)):
        moved, refused = ossie_upgrade.upgrade_repo(repo, root)
    else:
        moved, refused = [], []
    keep = kept_pins(repo, root, refused)
    if refused:
        pin = ossie.pinned(Repo(repo, root=root).config())
        if notes is not None:
            notes.append(
                {
                    "kind": "review",
                    "path": "ctx.yaml",
                    "detail": f"Ossie stays {pin}: ctx could not rewrite these as {st.OSSIE_VERSION} in place "
                    "(rename custom_extensions to nonportable_extensions and write each data string as a "
                    "mapping by hand, then run ctx upgrade again): "
                    + "; ".join(refused),
                }
            )
    changed = [prefix + p for p in moved + okf(repo, root, keep, history)]
    evals_changed, evals_notes = evals_default(repo, root)
    changed += [prefix + p for p in evals_changed]
    if notes is not None:
        notes += evals_notes
    base = repo / prefix if prefix else repo
    headers, header_todo = write_eval_headers(base)
    changed += [prefix + p for p in headers + write_eval_schema(base)]
    if notes is not None:
        notes += [{**t, "path": prefix + t["path"]} for t in header_todo]
    return sorted(set(changed + _tooling(repo, root, drop_gate_alias)))
