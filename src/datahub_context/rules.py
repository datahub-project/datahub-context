# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Every rule `ctx check` enforces: an id, a title, why it exists, and the command that fixes it.

`ctx explain <ID>` prints an entry; `--json` output carries `rule`, `fix` and `docs` on each finding, so an agent
can act on a finding without reading prose.
"""

from dataclasses import dataclass

from datahub_context import standard


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    why: str
    fix: str | None = None  # a command that fixes it
    safe: bool = False  # `ctx check --fix` applies it without review


def _catalog(m: standard.Manifest) -> list[Rule]:
    rules = []
    for e in standard.catalog(m):
        if not str(e["id"]).startswith(m.rule_prefix):
            raise ValueError(
                f"{m.name}: rule {e['id']} does not start with {m.rule_prefix}"
            )
        rules.append(
            Rule(
                str(e["id"]),
                e["title"],
                e["why"],
                e.get("fix"),
                bool(e.get("safe", False)),
            )
        )
    return rules


FIX = "ctx check --fix"
UPGRADE = "ctx upgrade"

_RULES = [
    # Open standards
    # The standards in standard.py, from their catalogs (rules.yaml), in run order.
    *(rule for m in standard.manifests() for rule in _catalog(m)),
    Rule(
        "PRF001",
        "profile.osi",
        "OSI is now Apache Ossie; ctx.yaml names it profile.ossie.",
        UPGRADE,
    ),
    Rule(
        "PRF002",
        "Standard version this ctx does not check",
        "ctx.yaml pins a version of a standard other than the one this ctx validates. Upgrade ctx, or the repo.",
        UPGRADE,
    ),
    Rule(
        "PRF003",
        "Profile older than this ctx",
        "The repo was written for an older profile; ctx upgrade moves pages, ctx.yaml, AGENTS.md and the "
        "workflows forward. Review its diff.",
        UPGRADE,
    ),
    Rule(
        "IDX001",
        "index.md out of date",
        "index.md files are listings ctx writes from frontmatter (OKF §8). They are never edited by hand.",
        FIX,
        safe=True,
    ),
    # Profile schemas and references
    Rule(
        "SCH001",
        "Frontmatter that breaks the profile schema",
        "Each page kind has a schema in schemas/. The message names the field.",
    ),
    Rule(
        "SCH002",
        "Duplicate id",
        "Every page has one id, and ids are unique: other pages, evals and DataHub refer to it.",
    ),
    Rule(
        "REF001",
        "Reference to a page that does not exist",
        "related, depends_on, decided_in, superseded_by and an eval's covers must name a page in the repo when "
        "they point at a guide, runbook, routing, decision or eval, and a skill bundle in the repo when they "
        "point at a skill (skill:<name>).",
    ),
    Rule(
        "REF003",
        "Reference listed twice",
        "Each reference appears once.",
    ),
    Rule(
        "REF002",
        "Depends on a superseded page",
        "Follow superseded_by to the page that replaced it.",
    ),
    Rule(
        "REF004",
        "A URN DataHub cannot read",
        "Each URN in related_assets and applies_to must parse as a DataHub URN: a dataset is "
        "urn:li:dataset:(urn:li:dataPlatform:<platform>,<name>,<env>), not urn:li:dataset:<name>. ctx deploy "
        "leaves such a link out of the page and lists it as unresolved. Copy the URN from DataHub, or name a "
        "table by its id (table:<db>.<schema>.<table>).",
    ),
    Rule(
        "OVL001",
        "Pages of one kind that cover the same tables",
        "Two guides (or decisions, runbooks, routing pages) whose covers name the same tables, at least two and "
        "80% of the tables either covers, are often one piece of guidance written twice: two teams' copies, or "
        "a file imported from two repos. Agents read both, and once they drift apart they contradict each other. "
        "ctx compares only covers, never the text, so read the two side by side: merge them into one page, or, "
        "when both are meant (one for analysts, one for on-call), name each other under related and the finding "
        "goes away. `ctx import guides` lists such pairs after an import. Not in recommended-2026.11.",
    ),
    # Team skills: Agent Skills bundles (SPEC §11). In no preset; they run wherever a repo has a skill.
    Rule(
        "SKL001",
        "SKILL.md that breaks the Agent Skills specification",
        "A skill is an Agent Skills bundle (agentskills.io), read by Claude Code, Codex and other hosts as it is. "
        "Its SKILL.md starts with YAML frontmatter holding name (1-64 lowercase letters, digits and hyphens, no "
        "hyphen at either end or two in a row) and description (what the skill does and when to use it, at most "
        "1024 characters), and optionally license, compatibility (at most 500 characters), allowed-tools (one "
        "string) and metadata (strings to strings). No other key: ctx adds none, and a host's validator rejects "
        "any other. Team data goes under metadata. `ctx new skill <name>` writes one that passes.",
    ),
    Rule(
        "SKL002",
        "Skill named unlike its folder, or two skills with one name",
        "A skill's id is skill:<name>, from its folder, and the specification requires the folder and name to "
        "match. Evals and pages name a skill by that id, so it is unique in the repo: two bundles with one name, "
        "even in different domains, would publish to one DataHub skill. Rename the folder or the name.",
    ),
    Rule(
        "SKL003",
        "SKILL.md references a file the bundle does not hold",
        "An agent that loads the skill follows its links and paths (references/guide.md, scripts/build.py) from "
        "the bundle's folder. A file that is missing, or outside the bundle, is a step the agent cannot take. Add "
        "the file, or fix the path.",
    ),
    Rule(
        "SKL004",
        "Binary file in a skill bundle, or a bundle over its size caps",
        "A bundle holds reviewable text: instructions, references, small scripts and templates, reviewed in the "
        "pull request that changes them. A binary (an executable, an archive, an image, a file with NUL bytes or "
        "not in UTF-8) cannot be reviewed, so it is never in the repo: the skill names it as a pinned package in "
        "compatibility. Each file is at most 256 KB and the bundle at most 2 MB, so padding cannot hide a "
        "payload from a scanner.",
    ),
    Rule(
        "SKL006",
        "Hidden characters or an encoded payload in a skill's instructions",
        "SKILL.md and references/ are what an agent reads and follows. Bidirectional controls and zero-width "
        "characters make text read differently than it runs, and a long base64 run is a payload a reviewer "
        "cannot read: both are how malicious skills got past review. Remove them; keep instructions as plain "
        "text.",
    ),
    Rule(
        "SKL008",
        "Notebook in a skill bundle with its outputs",
        "A notebook's outputs can hold query results, so customer data, and they are not part of the procedure. "
        "Clear them before committing: `jupyter nbconvert --clear-output --inplace <file>`.",
    ),
    Rule(
        "DEF001",
        "Concept defined outside its domain",
        "metric:<domain>.<slug> lives in that domain; metric:<slug> is conformed and lives in shared/ or "
        "semantic/.",
    ),
    Rule(
        "DEF002",
        "Concept with two homes",
        "A metric, segment or entity is defined by exactly one page.",
    ),
    Rule(
        "DEF003",
        "Name with several definitions and no guidance",
        "Several definitions of one name are fine when a page in shared/ lists them under disambiguates and "
        "says which to use when.",
    ),
    # Kinds, domains and layout
    Rule(
        "KND001",
        "Id prefix disagrees with type",
        "A page's kind comes from its `type`, and its id names the same kind: `type: Guide` takes `guide:<slug>`, "
        "`type: Table` takes `table:<db.schema.table>`. Other pages reference it by id, so the two must agree. "
        "Change whichever is wrong.",
    ),
    Rule(
        "DOM001",
        "Unknown domain",
        "`domain:` names a domain ctx.yaml does not declare. Declare it under `domains:` in ctx.yaml (a nested "
        "domain as `parent.child`), or fix the name.",
    ),
    Rule(
        "DOM002",
        "Page declares another domain than its folder",
        "The page sits in one domain's folder and declares another in `domain:`. The declaration wins, so the "
        "folder misleads readers. Move the file to the declared domain's folder, or fix `domain:`.",
    ),
    Rule(
        "DOM003",
        "Nested domain without a declared parent, or with a reserved name",
        "`finance.revenue` is a child of `finance`, which ctx.yaml must also declare. A child's slug cannot be a "
        "standard folder name (guides, tables, decisions, evals, policies, semantic, ontology): its folder would "
        "collide with its parent's.",
    ),
    Rule(
        "LIF001",
        "Invalid lifecycle setting",
        "ctx.yaml `lifecycle` (or a domain's) sets what a page with no status means (default_status: draft or "
        "stable), what ctx deploy publishes (publish.min_status: draft or stable; publish.require_verified), and "
        "when ctx certifies a page (certification.requires: human_verified, and optionally stable; not set, "
        "ctx certifies nothing) and what a change does to it (certification.on_content_change: keep, flag or "
        "revoke). Fix the value; `ctx explain lifecycle` describes each. The older certification.from_verified "
        "still works, with a warning to rename it (`ctx upgrade` does).",
    ),
    Rule(
        "DPL001",
        "A reference ctx deploy would leave unlinked",
        "`ctx test` computes the plan `ctx deploy` publishes from. A reference that names nothing DataHub can "
        "link (a table with no `sync.table_dataset_urn`, a domain the identity map does not link, an asset of a "
        "kind a document cannot link) is published as text, not as an edge, so agents cannot follow it. Set "
        "the template, run `ctx reconcile --write`, or drop the reference.",
    ),
    Rule(
        "DPL002",
        "Invalid write_back, evals, deploy, drift_diff or contract_envs setting",
        "`write_back` on the datahub target brings edits made in DataHub back to the repo: `mode` "
        "(pull_request, the default, direct_commit, or proposals: DataHub proposals come back as pull requests, "
        "one per page and author, and an edit made directly in DataHub is replaced on the next deploy), "
        "`schedule` (a 5-field cron, UTC; hourly by default) and "
        "optionally `connection` (the GitHub App connection URN). It needs OKF on (no `okf: false`), or a page "
        "written back loses its frontmatter. `evals` (true, the default, or false) says whether ctx deploy "
        "publishes the repo's evals as DataHub's hosted evals. A deploy hook provisions both (SPEC.md 7.5). "
        "`deploy` says what a merge to main does: dry_run (a dry run; nothing is published) or merge (publish); "
        "release is not supported yet. `drift_diff` says what the hourly drift issue may show of DataHub's text "
        "and values: private_only (the default: only in a private GitHub repo), always, or never. "
        "`contract_envs` maps each data contract `servers[].environment` to the DataHub env its tables are "
        "ingested under (`dev: DEV`). Fix the value.",
    ),
    Rule(
        "LAY001",
        "Page outside the standard folders",
        "With `layout: standard`, each kind has its folders (ctx new writes there), so people and tools find "
        "pages without searching. Move the file, or set `layout: custom` in ctx.yaml for a repo that keeps its "
        "own layout. When the message says so, `ctx check --fix --move <path>` moves that one page and keeps its "
        "DataHub document; plain `ctx check --fix` never moves files.",
    ),
    Rule(
        "STG001",
        "Harvested page without sources",
        "stage: harvested means the page follows DataHub sources; list them in derived_from.",
    ),
    Rule(
        "STG002",
        "Canonical page without an eval",
        "stage: canonical means the page leads; an eval must cover it so a regression is caught.",
    ),
    Rule(
        "NEW001",
        "Not written yet",
        "The page still holds only the sections `ctx new` wrote, or the eval has no reference query, or an Ossie "
        "metric's expression or dataset's source is still the placeholder `ctx new` wrote. Write the rules and "
        "cautions (a page), the SQL that answers the question (an eval), or the measure and the table (a metric: "
        "ctx deploy does not publish it until then). A locked eval with no query cannot grade anything, so it is "
        "an error.",
    ),
    Rule("EVL001", "snapshot_date that is not a date", "Use YYYY-MM-DD."),
    Rule(
        "EVL002",
        "Eval graded on a value with no anchor",
        "An eval graded on its answer needs snapshot_date or stable_source, or the expected value drifts with "
        "the data. Or grade the query instead. A METADATA eval (`eval_type: METADATA`) is exempt: its answer is about "
        "the catalog, which does not drift with the data.",
    ),
    Rule(
        "EVL003",
        "Accepted query names a missing .sql file",
        "Each item of a `reference_query` list is one accepted answer: inline SQL, or the name of a `.sql` file "
        "beside the eval's YAML. An item naming a file that is not there publishes an empty accepted answer. Add the "
        "file, fix its name, or remove the item. Not in recommended-2026.11: `select: [EVL003]` runs it.",
    ),
    Rule(
        "EVL004",
        "Empty or ambiguous item in an eval's list",
        "Each item of a `reference_query` or `reference_answer` list is one accepted answer, and each item of a "
        "`judge.guidelines` list is one judge condition, graded on its own. An empty item publishes an empty answer "
        "or a condition with no guidelines, which fails whatever the agent says; a `{name, rubric}` item needs its "
        "rubric; and a name labels the item's result in ctx test, so each is used once. Fill in or remove the item, "
        "or rename it. Not in recommended-2026.11: `select: [EVL004]` runs it.",
    ),
    Rule(
        "EVL005",
        "A key the eval's version does not have",
        "An eval file is in a format with a version (`apiVersion`, SPEC §5.2), and ctx checks it against that "
        "version's schema (`ctx explain evals` carries it). A key the version does not have, at the top or inside "
        "`judge`, `criteria`, `provenance` or `suggested_domain`, is one ctx ignores: a misspelled "
        "`refrence_query` is no error, just an eval with no accepted query. Fix its spelling, or put a team's own "
        "data under `extra`, which ctx neither reads nor checks. An error in a file with the header; a warning in "
        "one without, which keeps the leniency it had. Not in recommended-2026.11: `select: [EVL005]` runs it.",
    ),
    Rule(
        "EVL006",
        "An eval file ctx cannot fully read",
        "A newer minor `apiVersion` (1.1 when ctx reads 1.0) is read best effort, its new keys unchecked: a "
        "warning. A newer major (2.0), a version that does not parse, or a `namespace/version` ctx does not know "
        "is not read at all: an error, and ctx test lists the eval as not run while ctx deploy leaves its DataHub "
        "eval as it is (never retired). Upgrade ctx (pip install -U datahub-context). A YAML file with an `eval:` "
        "id and a `kind` other than Eval is not an eval at all: a warning. Not in recommended-2026.11: "
        "`select: [EVL006]` runs it.",
    ),
    Rule(
        "EVL007",
        "An eval with no header, or one not written as ctx writes it",
        'An eval file starts with `apiVersion: "1.0"` and `kind: Eval`, so every reader (ctx, an editor, a '
        "team's own harness) can tell which format it is in. A file without them is read as 1.0. `apiVersion` is "
        "quoted: unquoted, YAML reads 1.10 as 1.1. `ctx check --fix` writes the two lines at the top as a text edit "
        "(comments, key order and `extra` stay byte for byte), but only in a file with no EVL005 or SCH001 "
        "finding, since the header turns EVL005's warnings into errors. In a file with no header, a v1 schema failure "
        "the older eval.schema.json did not check is EVL007 too, naming the key: the header would make it SCH001. "
        "Adding the header changes nothing ctx test grades or ctx deploy publishes. Not in recommended-2026.11: "
        "`select: [EVL007]` runs it.",
        FIX,
        safe=True,
    ),
    Rule(
        "STL001",
        "Page past stale_after",
        "Re-verify the page (add a verified event) and move stale_after forward.",
    ),
    Rule(
        "WRD001",
        "Time-bound wording",
        "Guidance should still hold a year from now. Evidence and dates belong in the PR or a decision record.",
    ),
    Rule("WRD002", "A date in guidance", "Dates belong in decision records."),
    Rule(
        "IDN001",
        "Page moved: it would publish as a new DataHub document",
        "A document's URN follows its file's path. A moved page keeps its document only through its entry in "
        ".ctx/datahub.yaml; without it, ctx deploy publishes a new document and removes the old one, with its "
        "usage and any edits made in DataHub. `ctx check --fix` moves the entry to the new path (or pins the old "
        "path's URN). Commit it with the move.",
        fix=FIX,
        safe=True,
    ),
    Rule(
        "CHG001",
        "An existing eval edited with the context it grades",
        "A change that edits an eval and the context it covers can loosen the test it is graded by. ctx test "
        "still grades the change with the default branch's version of the eval, but the edited eval is what "
        "grades every later change. Say in the PR why the eval changed, or open the eval edit as its own PR. "
        "A new eval added with its page is fine: it has no earlier answer to loosen. Not in recommended.",
    ),
]
RULES = {r.id: r for r in _RULES}

# Before and after, for the rules people meet most.
EXAMPLES = {
    "EVL002": (
        "grading: answer\n# no anchor: the right answer changes every day",
        "grading: answer\nsnapshot_date: 2026-09-30   # or stable_source: table:db.s.snapshot\n"
        "# or grade the query instead:\ngrading: query",
    ),
    "EVL003": (
        "reference_query: [dau.sql, dau.2.sql]   # and only dau.sql beside dau.yaml",
        "reference_query: [dau.sql, dau.2.sql]   # dau.sql and dau.2.sql both beside dau.yaml",
    ),
    "EVL004": (
        "judge:\n  guidelines:\n    - {name: counts_users, rubric: Counts distinct users.}\n"
        "    - {name: counts_users}",
        "judge:\n  guidelines:\n    - {name: counts_users, rubric: Counts distinct users.}\n"
        "    - {name: one_day, rubric: Filters to the one day asked about.}",
    ),
    "EVL005": (
        'apiVersion: "1.0"\nkind: Eval\nid: eval:dau\nrefrence_query: dau.sql\nteam_notes: flaky on Mondays',
        'apiVersion: "1.0"\nkind: Eval\nid: eval:dau\nreference_query: dau.sql\nextra:\n  team_notes: flaky on '
        "Mondays",
    ),
    "EVL006": (
        'apiVersion: "2.0"   # written by a newer ctx than the one installed',
        "pip install -U datahub-context   # then ctx check reads it",
    ),
    "EVL007": (
        "id: eval:dau\ntier: candidate\nquestion: How many distinct users had an event on 2026-06-01?",
        'apiVersion: "1.0"\nkind: Eval\nid: eval:dau\ntier: candidate\nquestion: How many distinct users had an '
        "event on 2026-06-01?",
    ),
    "DEF003": (
        "metric:sales.revenue and metric:finance.revenue, and no page says which to use",
        "shared/guides/revenue.md:\ndisambiguates: [metric:sales.revenue, metric:finance.revenue]\n"
        "# and the body says which to use when",
    ),
    "OVL001": (
        "shared/guides/orders.md and shared/guides/orders-plugin.md, each covers: [table:db.s.orders, "
        "table:db.s.order_items]",
        "one shared/guides/orders.md holding what both said; or, both kept, each lists the other under related",
    ),
    "WRD001": ("Currently, use the orders_v2 table.", "Use the orders_v2 table."),
    "CHG001": (
        "one PR edits domains/sales/guides/orders.md and changes the expected answer in the existing "
        "domains/sales/evals/orders.yaml (covers: [table:db.s.orders])",
        "PR 1: the eval edit, reviewed on its own. PR 2: the guide, which ctx test grades with the merged eval.",
    ),
    "SKL001": (
        "---\nname: Weekly Report\ndescription: Builds the weekly report.\nowners: [@example-org/analytics]\n---",
        "---\nname: weekly-report\ndescription: Builds the weekly revenue report from the revenue metrics. Use "
        'when asked for the weekly report.\nmetadata:\n  version: "1.0"\n---',
    ),
    "SKL003": (
        "Run [the build script](scripts/build.py). (no scripts/build.py in the bundle)",
        "skills/weekly-report/scripts/build.py, committed with the SKILL.md that names it",
    ),
    "NEW001": (
        "## Rules\n\n<!-- What to do ... -->",
        "## Rules\n\n- Use ORDERS for order counts; never sum line items.",
    ),
}
# The standards' own, from their catalogs.
EXAMPLES.update(
    {
        str(e["id"]): (e["bad"], e["good"])
        for m in standard.manifests()
        for e in standard.catalog(m)
        if "bad" in e and "good" in e
    }
)


def as_dict(r: Rule) -> dict[str, object]:
    ex = EXAMPLES.get(r.id)
    return {
        "id": r.id,
        "title": r.title,
        "why": r.why,
        "fix": {"cmd": r.fix, "safe": r.safe} if r.fix else None,
        "example": {"bad": ex[0], "good": ex[1]} if ex else None,
    }


def fix_of(rule_id: str) -> dict[str, object] | None:
    r = RULES.get(rule_id)
    return {"cmd": r.fix, "safe": r.safe} if r and r.fix else None
