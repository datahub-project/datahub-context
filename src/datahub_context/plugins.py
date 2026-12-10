# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""The plugin contract (plugin API 1, under ctx/v1): eval harnesses, judges, checks, reporters, deploy hooks,
importers and telemetry sinks.

ctx owns everything that must be the same whoever answers: which evals run, both arms, retries, the verdict
rule, the results files, exit codes and the PR comment. A plugin says what came back and whether it was right.

Plugins are Python entry points, found in the environment ctx runs in:

    [project.entry-points."ctx.eval_harnesses"]
    my-agent = "my_package.harness:MyHarness"

Each entry point names a class (ctx calls it with no arguments) or an instance. Its entry-point name is its
name. A plugin that fails to load, or was built for another plugin API, is reported and left out; it never
stops the commands that do not need it.

SPEC.md §8.4 is the authoritative description; docs/plugins.md is the guide to writing one.
"""

from __future__ import annotations

import dataclasses
import importlib.metadata as md
import re
from collections.abc import AsyncIterator, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from datahub_context import deploy, deploy_evals, write_back

# Re-exported: a deploy hook that publishes evals imports them from here, so it compares evals and builds markers as
# ctx does (§5.7).
from datahub_context.deploy_evals import DeployEval as DeployEval
from datahub_context.deploy_evals import canonical as canonical
from datahub_context.deploy_evals import changes as changes
from datahub_context.deploy_evals import digest as digest
from datahub_context.deploy_evals import marker as marker
from datahub_context.importer import IMPORTER_NAME
from datahub_context.lint import Finding
from datahub_context.telemetry import (  # noqa: F401 - offered here with the other plugin bases
    TelemetrySink,
)

API = 1
GROUPS = {
    "harness": "ctx.eval_harnesses",
    "judge": "ctx.judges",
    "check": "ctx.checks",
    "reporter": "ctx.reporters",
    "deploy_hook": "ctx.deploy_hooks",
    "importer": "ctx.importers",
    "telemetry_sink": "ctx.telemetry_sinks",
}
# `ctx import` commands ctx has itself; an importer plugin cannot take their names.
BUILTIN_IMPORTS = frozenset({"guides", "datahub", "evals"})
# Options every `ctx import <importer>` has; an importer's own options cannot reuse their names.
IMPORT_OPTIONS = frozenset(
    {
        "repo",
        "root",
        "datahubenv",
        "profile",
        "type",
        "force",
        "rename_on_conflict",
        "suffix",
        "verbose",
        "json",
        "report",
        "adopt",
        "base",
        "help",
    }
)
# What a harness can see of a try. Anything it does not observe is reported as unknown, never as a pass.
OBSERVABLE = frozenset({"sql", "documents", "grade", "tool_calls", "cost", "shapes"})
# The method each kind must have.
REQUIRED = {
    "harness": "start",
    "judge": "grade",
    "check": "run",
    "reporter": "report",
    "deploy_hook": "run",
    "importer": "items",
    "telemetry_sink": "send",
}
# Datahub-target settings ctx validates but leaves to a deploy hook to provision; ctx deploy refuses a target
# that sets one no installed hook handles.
HOOK_SETTINGS = frozenset({"write_back"})
# Datahub-target settings a deploy hook provisions where it can (`evals`: hosted evals are DataHub Cloud only);
# without a hook that handles one, ctx deploy skips it and says so in one line.
OPTIONAL_HOOK_SETTINGS = frozenset({deploy_evals.KEY})


@dataclass(frozen=True)
class Target:
    """The DataHub a run is about. `token` is set only for a plugin that declares `needs_token`."""

    url: str | None = None
    token: str | None = field(default=None, repr=False)


# ---------------------------------------------------------------- what a harness is asked
@dataclass(frozen=True)
class EvalCase:
    """One eval, as ctx selected it.

    `urn`: the DataHub eval URN it is published as, or `urn:li:eval:local-<slug>` for an eval that lives only in
    the repo. `definition` is set for the latter (and for every eval with `--evals-from repo`): the question,
    reference and rubric in DataHub's EvalDefinition shape. `references`: every accepted answer, in order (§5.1).
    `reference`: the first of them (§5.1). `meta`: tier, owners,
    snapshot_date, stable_source, `guidelines` (a string: the rubrics joined by blank lines; "" under `judge: none`;
    None for ctx's standard rubric) and `judge_items` (each judge condition as `{name, rubric}`, in order).
    """

    id: str
    question: str
    urn: str
    reference: str = ""
    definition: dict[str, Any] | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    references: tuple[str, ...] = ()


@dataclass(frozen=True)
class PageVersion:
    """A changed page as one arm has it. `body` is what DataHub serves for it (a table page rendered, a guide as
    the file); None when the page does not exist on this arm. `urn` is the document it publishes to (§6.2)."""

    path: str
    id: str
    kind: str
    urn: str
    title: str
    body: str | None


@dataclass(frozen=True)
class Arm:
    """One side of the comparison: `main` (the merge base) or `pr` (the head).

    `pages`: every changed page, as it is at `ref`. The harness answers with these in place of what the tenant
    serves. `hide`: copies of these pages (identity map `supersedes`) to keep from the agent on this arm.
    `show`: copies only the other arm hides; leave them as the tenant serves them.
    """

    name: str
    ref: str
    pages: tuple[PageVersion, ...] = ()
    hide: frozenset[str] = frozenset()
    show: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Ask:
    """One try of one eval. `attempt_id` is unique within the run; `round` is 1, then 2 for retries."""

    case: EvalCase
    attempt_id: str
    round: int = 1


# ---------------------------------------------------------------- what comes back
@dataclass
class Grade:
    """`result`: PASS or FAIL; anything else (None, ERROR) is no grade: the try errored, and is not counted as one.
    `notes`: the grader's reason for each failed condition. `error`: why a judge gave no grade (the try's cause).
    `items`: one result per judge item (§5.5), `{rubric, result, note}`, one per `LLM_JUDGE` condition of the
    definition graded, in its order (an `ASSET_REFERENCE` verdict is not one); `rubric` is the condition's
    guidelines. Empty when the grader gives none. ctx names each by the eval's item with that rubric, else
    `item <n>`."""

    result: str | None
    notes: list[str] = field(default_factory=list)
    judge: str = ""
    error: str | None = None
    items: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Turn:
    """What came back for one Ask.

    `reply`: the answer as text. `sql`: the query the answer is graded on; None lets ctx take the query `reply` leads
    with (its first SQL block that reads a table). `cited_urns`: the documents the agent was handed or cited; None
    when the harness cannot see them (then whether the agent read a changed page is unknown). `grade`: set when the
    harness's own loop graded the answer; otherwise ctx asks a judge. `error`: why the try gave no answer to grade
    (the PR comment names it as the cause), such as the model gateway's status. `record`: the harness's full report of
    the try, written to runs/<attempt_id>.json beside the results (keep secrets out of it). `answered_as`: set only
    when the try was answered as another agent than the eval's own (e.g. a base runner), to that agent's URN; ctx
    then notes the eval (§8.4). None when the eval's own agent answered, or the harness cannot tell.
    """

    attempt_id: str
    reply: str = ""
    sql: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    cited_urns: list[str] | None = None
    cost: dict[str, Any] | None = None
    error: str | None = None
    grade: Grade | None = None
    record: dict[str, Any] | None = None
    answered_as: str | None = None


@dataclass
class Prepared:
    """What an arm looks like once a harness has prepared it: the URN each page is served under there (a page
    the harness had to create gets a new one), and an optional revision recorded with each try. `untested`: pages
    the harness could not put in front of the agent, each with why; the PR comment names them."""

    urns: dict[str, str]
    revision: Any = None
    untested: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------- the four kinds
@dataclass(frozen=True)
class SessionContext:
    """What a harness gets to start one arm's session.

    `workdir`: a private temporary directory (mode 700), deleted after the run; put credentials and tenant data
    here, never in `log`. `log`: a file beside the results for the harness's own diagnostics (CI uploads it).
    `cases`: every eval this session may be asked, for a harness that must load them up front.
    """

    target: Target
    arm: str
    workdir: Path
    log: Path
    cases: tuple[EvalCase, ...] = ()


class Session:
    """One arm's answering context. ctx calls prepare once, then ask (and again for retries), then shapes,
    then close. Override `answer` for one question at a time, or `ask` to run a batch your own way (start them
    all, then collect); either way yield each Turn as soon as it is done."""

    async def prepare(self, arm: Arm) -> Prepared:
        return Prepared({p.path: p.urn for p in arm.pages})

    async def answer(self, ask: Ask) -> Turn:
        raise NotImplementedError

    async def ask(self, asks: Sequence[Ask]) -> AsyncIterator[Turn]:
        for a in asks:
            yield await self.answer(a)

    async def shapes(self, attempt_ids: Sequence[str]) -> dict[str, Any] | None:
        """Optional: {"shapes": {attempt_id: query-shape signature}, "report": {...}} for the given tries."""
        return None

    async def close(self) -> None:
        return None


class EvalHarness:
    """How a question is asked: question in, Turn out.

    `observes`: what the harness can see of a try (OBSERVABLE). `grades`: its own loop grades each answer
    (Turn.grade); otherwise ctx grades with a judge. `available` returns None when the harness can run against
    this target, else the reason it cannot (shown to the user, exit 3).
    """

    name: ClassVar[str] = ""
    api: ClassVar[int] = API
    needs_token: ClassVar[bool] = False
    observes: ClassVar[frozenset[str]] = frozenset()
    grades: ClassVar[bool] = False
    # The judge to use when this harness does not grade and none is chosen (--judge).
    default_judge: ClassVar[str] = ""
    # How the PR comment describes this harness; a key left out gets ctx's plain wording. "asks": who is asked,
    # and where (it precedes ": once with main's pages ..."); "grades": one sentence, saying "the eval's reference"
    # (ctx adds which evals have a reference answer rather than a query); "queries" (optional): a sentence about how
    # an agent's query is treated, added only when query evals ran; "repo_evals": a parenthetical for evals that run
    # from the repo.
    words: ClassVar[dict[str, str]] = {}

    def available(self, target: Target) -> str | None:
        return None

    async def start(self, run: SessionContext) -> Session:
        """A session for one arm."""
        raise NotImplementedError

    def recent_results(self, target: Target, urns: list[str]) -> dict[str, list[str]]:
        """Optional: the recent results on main of the published evals at `urns` ("PASS", "FAIL", "ERROR"), newest
        first, by URN. ctx test ranks evals with them when it must cap (an eval that failed or flipped runs
        first); they never change a verdict. Leave an eval out when unknown; the default knows none."""
        return {}


class Judge:
    """Grading for answers a harness did not grade itself."""

    name: ClassVar[str] = ""
    api: ClassVar[int] = API
    needs_token: ClassVar[bool] = False

    def available(self, target: Target) -> str | None:
        return None

    async def grade(self, case: EvalCase, turn: Turn, target: Target) -> Grade:
        raise NotImplementedError


@dataclass(frozen=True)
class CheckContext:
    """`stage`: "check" (ctx check: offline, no target) or "test" (ctx test). `head`: the ref under test, None for
    the working tree. `base`: where the change started, when known."""

    repo_path: Path
    root: str
    stage: str
    head: str | None = None
    base: str | None = None
    target: Target = Target()


@dataclass
class CheckResult:
    """`skipped`: why the check did not run (reported as not checked, never as passed)."""

    findings: list[Finding] = field(default_factory=list)
    skipped: str | None = None


class Check:
    """Extra deterministic rules. Findings use ctx's Finding; an error fails the command, as a built-in one does.
    Rule ids should carry a prefix of your own so they never collide with ctx's (§7.6)."""

    name: ClassVar[str] = ""
    api: ClassVar[int] = API
    needs_token: ClassVar[bool] = False
    stages: ClassVar[frozenset[str]] = frozenset({"check", "test"})

    def run(self, ctx: CheckContext) -> CheckResult:
        raise NotImplementedError


@dataclass
class TestReport:
    """What `ctx test` decided. `summary`: the PR comment (Markdown, starts with its marker). `envelope`: the
    ctx/v1 JSON `ctx test --json` prints."""

    __test__ = False  # not a pytest test class

    status: str
    exit_code: int
    out: Path
    summary: str
    envelope: dict[str, Any]
    head: str | None = None


class Reporter:
    """Where results go. `report` returns one line saying where they went."""

    name: ClassVar[str] = ""
    api: ClassVar[int] = API

    def available(self) -> str | None:
        return None

    def report(self, rep: TestReport) -> str:
        raise NotImplementedError


@dataclass(frozen=True)
class DeployedDocument:
    """One page of the repo as this deploy left it in DataHub.

    `path`: the file, from the repo root (with the context root's prefix, as git names it). `urn`: the document it
    publishes to (the identity map's, else the connector's). `held`: why the lifecycle policy holds it back (it is
    UNPUBLISHED: a draft), or None when it is published. A page held back but certified by a person in DataHub is
    published, so its `held` is None.
    """

    path: str
    urn: str
    held: str | None = None

    @property
    def published(self) -> bool:
        return self.held is None


@dataclass(frozen=True)
class DeployContext:
    """What `ctx deploy` knows once the pages are published (or, on a dry run, once it knows what it would publish).

    `owner_repo`: the GitHub repo (`owner/repo`). `branch`: the branch recorded on each document. `commit`: the
    commit published. `path_prefix`: the context root inside the repo ("" for a repo that is all context, else
    e.g. `context/`). `target`: the `datahub` entry of `publish.targets`, as written (`import_mode`, `okf`,
    `parent`, `write_back`, ...); validated, defaults not filled in. `dry_run`: report what would change and
    change nothing. `datahub`: the DataHub URL, and the token for a hook that declares `needs_token`. `graph`: an
    acryl-datahub `DataHubGraph` on that DataHub, for a hook that declares `needs_token` (else None); its
    `execute_graphql(query, variables=...)` is the one call a hook should rely on. `evals`: the repo's evals at
    the commit, built for publishing (§5.6), or None when the target sets `evals: false`; ctx builds them only when
    some hook handles `evals`. `evals_skipped`: evals ctx did not build, each with why. `evals_not_read`: the ids of the eval files ctx cannot
    read (a version it does not read, or an `eval:` id with another `kind`, §5.2): a hook writes nothing to their
    DataHub evals and never retires them, whatever else it does. `max_retire`: the most a
    hook may remove or retire in one run (`--max-retire`); above it, raise DeployHookError before writing.
    `documents`: every page at the commit with its document and whether it is published or held back (on a dry
    run, as the deploy would leave it), so a hook can tell which documents a commit's files publish to.
    """

    repo_path: Path
    owner_repo: str
    branch: str
    commit: str
    path_prefix: str
    target: dict[str, Any]
    dry_run: bool
    datahub: Target = Target()
    graph: Any = field(default=None, repr=False)
    evals: tuple[DeployEval, ...] | None = None
    evals_skipped: tuple[str, ...] = ()
    evals_not_read: tuple[str, ...] = ()
    max_retire: int = 25
    documents: tuple[DeployedDocument, ...] = ()

    @property
    def write_back(self) -> dict[str, Any] | None:
        """The target's `write_back` with ctx's defaults filled in (`mode`, `schedule` as a 5-field cron,
        `timezone` UTC, and `connection` when set), or None when the target does not ask for it."""
        return write_back.settings(self.target)

    @property
    def source_identity(self) -> dict[str, Any]:
        """The GitHub documents connector settings that decide the documents' URNs and hierarchy, exactly as ctx
        deploy sets them (`repository`, `branch`, `path_prefix`, `parent_document_urn`,
        `create_repo_root_document`, `document_import_mode`). A source that writes back to the same documents
        uses these, so it finds the documents ctx published."""
        return deploy.identity_config(
            self.owner_repo, self.branch, self.path_prefix, self.target
        )


@dataclass
class DeployHookResult:
    """What a hook did, or on a dry run would do. `actions`: one line per change (empty: nothing to change).
    `warnings`: what the user should know but does not fail the deploy. `skipped`: why the hook did nothing on
    this DataHub (a feature the server does not have), said in one line; not a failure.

    For a hook that handles `evals` (§5.8), read by `ctx deploy --check`: `edited_in_datahub`, each repo eval edited
    in DataHub (its path) with the fields that differ from the repo's (`name`, `description`, `question`,
    `evalType`, `referenceOutputs`, `conditions`); `not_deployed`, the repo evals changed and not deployed yet;
    `edited_values`, optional, DataHub's value of each differing field in canonical form (`canonical`), per path,
    which the check shows where `drift_diff` allows; `no_baseline`, the repo evals that differ from DataHub's but
    whose marker carries no digest, so an edit there cannot be told from a change in the repo."""

    actions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skipped: str | None = None
    edited_in_datahub: dict[str, list[str]] = field(default_factory=dict)
    not_deployed: list[str] = field(default_factory=list)
    edited_values: dict[str, dict[str, Any]] = field(default_factory=dict)
    no_baseline: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.actions)


# What `ctx doctor` reports for one thing a deploy needs this token to do (§7.10).
ACCESS_OK, ACCESS_MISSING, ACCESS_UNKNOWN = "ok", "missing", "unknown"
# Nothing to check against yet (an eval privilege before the tenant has any eval): a note, never a failure, and not
# unknown either; the first deploy that needs it will say.
ACCESS_PENDING = "pending"


@dataclass
class AccessCheck:
    """One thing the deploy needs the token to be allowed to do, as DataHub answers it, without writing anything.

    `status`: ok, missing, unknown (DataHub could not say: an older server, a failed read), or pending (nothing yet
    to check against, such as an eval privilege before the tenant has an eval: shown as a note, never a failure).
    `detail`: what was checked, or why it is unknown. `fix`: for missing, the privilege to grant, as DataHub's
    policy editor names it ("Edit Owners on evals"). `blocking`: `ctx deploy` stops before writing anything when
    this is missing; otherwise the deploy would warn, or only some runs need it.
    """

    name: str
    status: str
    detail: str = ""
    fix: str = ""
    blocking: bool = False

    def as_json(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class DeployHookError(Exception):
    """A hook could not do what the target asks. The deploy fails with this message; `environment` makes it an
    environment failure (exit 3: credentials, privileges, a missing integration) instead of exit 1."""

    def __init__(self, message: str, *, environment: bool = False):
        super().__init__(message)
        self.environment = environment


class DeployHook:
    """Server-side setup that follows a deploy: what the repo's datahub target asks DataHub to run or keep.

    `ctx deploy` runs every installed hook after the pages are published, on every run, whether or not the
    target sets anything the hook handles, so a hook can remove what it provisioned once the setting is gone.
    On `--dry-run` it runs with `ctx.dry_run` set: read what you need, write nothing, say what you would do. It
    never runs when publishing failed. `handles`: the datahub-target settings this hook provisions. A target that
    sets one in HOOK_SETTINGS (`write_back`) that no available hook handles fails the deploy before anything is
    written; one in OPTIONAL_HOOK_SETTINGS (`evals`) is skipped with a line in the report.
    Raise DeployHookError (or anything) to fail the deploy; the pages stay published.
    """

    name: ClassVar[str] = ""
    api: ClassVar[int] = API
    needs_token: ClassVar[bool] = False
    handles: ClassVar[frozenset[str]] = frozenset()

    def available(self, target: Target) -> str | None:
        return None

    def run(self, ctx: DeployContext) -> DeployHookResult:
        raise NotImplementedError

    def access(self, ctx: DeployContext) -> list[AccessCheck] | None:
        """Optional: what `run` would need this token to be allowed to do, checked without writing (`ctx doctor`,
        and `ctx deploy` before it writes). `ctx` is a dry-run context. None: the hook does not say."""
        return None


# ---------------------------------------------------------------- loading
# ---------------------------------------------------------------- importers
@dataclass(frozen=True)
class SourceItem:
    """One document an importer read from its source, for `ctx import <importer>` to turn into a page.

    `id`: stable in the source across renames and moves, with no `@` or whitespace; a later import finds the page
    by it. `path`: where it sits in the source (`/`-separated); its folders and name place the page as a file's
    path under `ctx import guides --path` does: the first folder is a domain, a folder named for a page type
    (`runbooks/`, `tables/`) gives the type, and the name (`.md` added when missing) is the page's. `body`:
    Markdown, copied byte for byte; it may start with frontmatter when `frontmatter` is empty. `frontmatter`:
    kept as written (ctx adds only id, type, domain, covers, related and `migrated_from`). `title` and `type`:
    used when the frontmatter has none. `version`: the source's revision of it, recorded in `migrated_from`.
    `url`: where a person reads it in the source (in the import's report)."""

    id: str
    path: str
    body: str
    title: str = ""
    frontmatter: dict[str, Any] = field(default_factory=dict)
    version: str = ""
    url: str = ""
    type: str = ""


@dataclass(frozen=True)
class ImportOption:
    """A command-line option of `ctx import <importer>`: `--<name>`. `multiple`: may be given more than once (a
    list). `flag`: takes no value (a bool). `envvar`: read from this environment variable when not given. A secret
    (an API key) belongs in an environment variable the importer reads itself, not in an option."""

    name: str
    help: str = ""
    multiple: bool = False
    flag: bool = False
    required: bool = False
    envvar: str | None = None


@dataclass(frozen=True)
class ImportContext:
    """What an importer is asked with. `options`: its own options by name (as `ImportOption.name`), given on the
    command line, else from ctx.yaml `import.<importer>`. `settings`: ctx.yaml `import.<importer>` as written
    ({} when absent). `repo_path` and `root`: the context repo the pages go into (read it; ctx writes)."""

    repo_path: Path
    root: str
    options: dict[str, Any] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)


class Importer:
    """Brings documents from another system into the repo as pages: `ctx import <name>`.

    An importer only reads its source: `items` yields what is there. ctx does the rest, by the rules of
    `ctx import guides`: where each page lands, its id (unique across the repo, and kept on re-import), conflicts
    with pages already there, `migrated_from`, covers, and what is left to fill in. It never writes to the source,
    and nothing it brings in is marked verified."""

    name: ClassVar[str] = ""
    api: ClassVar[int] = API
    # One line for `ctx import --help` and `ctx plugins`.
    summary: ClassVar[str] = ""
    options: ClassVar[tuple[ImportOption, ...]] = ()

    def available(self, ctx: ImportContext) -> str | None:
        """None, or why it cannot run here (a missing key, a source it cannot reach)."""
        return None

    def items(self, ctx: ImportContext) -> Iterable[SourceItem]:
        raise NotImplementedError


@dataclass
class Loaded:
    kind: str
    name: str
    obj: Any = None
    dist: str = ""
    version: str = ""
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def _entry_points(group: str) -> list[md.EntryPoint]:
    return list(md.entry_points(group=group))


def _load(kind: str, ep: md.EntryPoint) -> Loaded:
    dist = ep.dist.name if ep.dist else ""
    found = Loaded(kind, ep.name, dist=dist, version=ep.dist.version if ep.dist else "")
    try:
        target = ep.load()
        obj = target() if isinstance(target, type) else target
    except Exception as e:  # noqa: BLE001 - a broken plugin is reported, never fatal
        found.error = f"failed to load {ep.value}: {type(e).__name__}: {e}"
        return found
    api = getattr(obj, "api", None)
    if api is None:
        found.error = f"{ep.value} declares no plugin API (subclass datahub_context.plugins, or set api = {API})"
    elif api != API:
        found.error = f"built for plugin API {api!r}; this ctx speaks plugin API {API}"
    elif not callable(getattr(obj, REQUIRED[kind], None)):
        found.error = f"{ep.value} has no {REQUIRED[kind]}() method"
    elif kind == "importer" and ep.name in BUILTIN_IMPORTS:
        found.error = f"named {ep.name}, a ctx import command of ctx's own; rename the entry point"
    elif kind == "importer" and not IMPORTER_NAME.match(ep.name):
        found.error = f"named {ep.name!r}: an importer's name is lower-case letters, digits, - and _"
    elif kind == "importer" and (bad := _bad_options(obj)):
        found.error = bad
    else:
        found.obj = obj
    return found


def _bad_options(obj: Any) -> str | None:  # noqa: ANN401 - any importer
    """Why an importer's options cannot be offered, or None."""
    for opt in getattr(obj, "options", ()) or ():
        name = getattr(opt, "name", None)
        if not isinstance(opt, ImportOption) or not isinstance(name, str):
            return "its options must be datahub_context.plugins.ImportOption"
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            return f"option {name!r}: a name is lower-case letters, digits and _"
        if name in IMPORT_OPTIONS or name.replace("_", "-") in IMPORT_OPTIONS:
            return f"option {name!r}: every ctx import command has --{name.replace('_', '-')} already"
    return None


def discover(kind: str) -> list[Loaded]:
    """Every installed plugin of a kind, loaded or with the reason it could not be, sorted by name."""
    seen: dict[str, Loaded] = {}
    for ep in _entry_points(GROUPS[kind]):
        got = _load(kind, ep)
        if ep.name in seen and seen[ep.name].ok and got.ok:
            got = Loaded(
                kind,
                ep.name,
                dist=got.dist,
                version=got.version,
                error=f"two plugins are named {ep.name} ({seen[ep.name].dist}, {got.dist})",
            )
        seen[ep.name] = got
    return sorted(seen.values(), key=lambda x: x.name)


def target_for(plugin: Any, url: str | None, token: str | None) -> Target:
    """The target a plugin sees: the token only if it declares it needs one."""
    return Target(url, token if getattr(plugin, "needs_token", False) else None)


def describe(found: Loaded) -> str:
    where = f" ({found.dist} {found.version})" if found.dist else ""
    return f"{found.name}{where}" + (f": {found.error}" if found.error else "")
