# Writing a ctx plugin

`ctx test` decides which evals run, asks each one on main and on the change, retries the ones that differ, and
decides the verdict, the PR comment and the exit code (SPEC.md §8); `ctx deploy` publishes the pages (§7.7);
`ctx import` brings existing content in as pages (§7.3). A plugin fills in one of six parts:

| Entry point | You provide | Base class in `datahub_context.plugins` |
|---|---|---|
| `ctx.eval_harnesses` | How a question is asked: question in, a `Turn` out | `EvalHarness`, `Session` |
| `ctx.judges` | Grading for answers a harness does not grade | `Judge` |
| `ctx.checks` | Deterministic rules for `ctx check` and `ctx test` | `Check` |
| `ctx.reporters` | Where results go | `Reporter` |
| `ctx.deploy_hooks` | Server-side setup that follows `ctx deploy` (`write_back`, `evals`) | `DeployHook` |
| `ctx.importers` | Documents from another system, for `ctx import <name>` | `Importer`, `SourceItem` |

A plugin says what came back and whether it was right. It never decides a verdict, an exit code or what the PR
comment says. The contract is plugin API 1 (SPEC.md §8.4); `datahub_context.plugins` is the one module of ctx
that is a public Python API.

## A minimal eval harness

Your agent answers each question twice: once reading main's version of the changed pages, once reading the
change's. ctx hands each side's pages to `prepare`, then asks.

```python
from datahub_context.plugins import Arm, Ask, EvalHarness, Prepared, Session, SessionContext, Turn


def ask_my_agent(question: str, pages: dict[str, str]) -> str:
    """Your agent: answer the question, reading these pages (document URN to text) in place of the ones it
    reads today. Return the answer as text, with the SQL in a fenced sql block."""
    raise NotImplementedError


class MySession(Session):
    async def prepare(self, arm: Arm) -> Prepared:
        # The changed pages as this side has them. A page that does not exist on this side has no body.
        self.pages = {p.urn: p.body for p in arm.pages if p.body is not None}
        return await super().prepare(arm)

    async def answer(self, ask: Ask) -> Turn:
        reply = ask_my_agent(ask.case.question, self.pages)
        # cited_urns stays None: this agent does not say what it read, so ctx reports that as unknown.
        return Turn(ask.attempt_id, reply=reply)


class MyHarness(EvalHarness):
    name = "my-agent"
    observes = frozenset({"sql"})
    default_judge = "sql-match"  # this harness does not grade; ctx grades with this judge

    async def start(self, run: SessionContext) -> Session:
        return MySession()
```

Register it in your package's `pyproject.toml`, install it next to ctx, and check:

```toml
[project.entry-points."ctx.eval_harnesses"]
my-agent = "my_plugin.harness:MyHarness"
```

```console
$ uv tool install datahub-context --with ./my-plugin
$ ctx plugins          # my-agent listed, and whether it can run here
$ ctx test             # the evals, through my-agent
```

## What to know

- **Asynchronous.** Session methods are `async`. Override `answer` for one question at a time, or `ask` to run a
  batch your own way (start them all, then yield each `Turn` as it finishes). Blocking work belongs in
  `asyncio.to_thread`.
- **Report only what you saw.** Set `observes` to what your harness can see of a try (`sql`, `documents`,
  `grade`, `tool_calls`, `cost`, `shapes`). Leave `cited_urns` None when you cannot see what the agent read: ctx
  then reports whether it read the changed page as unknown, never as yes or no. A try with no grade errored: it
  is not counted as a try, and an eval with no graded try on a side is *errored*, with your `Turn.error` as the
  cause. A broken judge or gateway makes a run inconclusive, never green, so put the real cause in `error` (the
  status and message, not just the exception's type).
- **Recent results (optional).** When more evals are affected than the cap, ctx ranks them, and an eval that
  failed or flipped on main runs before one that always passes. Override `recent_results(target, urns)` to return
  each published eval's recent results (`"PASS"`, `"FAIL"`, `"ERROR"`), newest first, by URN. It only reorders
  evals, never changes a verdict. Make it a plain function (not `async`); leave out what you don't know. An exception or an answer that is not a dict just drops this signal.
- **Grading.** If your agent's own loop grades the answer, set `grades = True` and return `Turn.grade`. Otherwise
  ctx grades each answer with a judge: `--judge`, else your `default_judge`, else the only one installed.
- **Credentials.** `run.target.url` is the DataHub the run is about. Set `needs_token = True` to receive the token;
  without it you get none. Keep secrets in `run.workdir` (private, deleted after the run), never in `run.log` or
  `Turn.record`, which are kept with the results and uploaded by CI.
- **Saying no.** `available(target)` returns None, or a sentence saying why the harness cannot run here (no
  credentials, a DataHub that does not serve what it needs). ctx shows it and exits 3.
- **The PR comment.** `words` (optional) says in your terms who asks and who grades; ctx writes the rest. Say "the
  eval's reference", not "reference query": an eval graded on its answer has a reference answer, and ctx says which.
  Anything only true of queries goes under `words["queries"]`, which ctx adds only when query evals ran.
- **Errors.** An exception from a harness stops the run as inconclusive (exit 4) with the cause; one from a check
  marks that check not checked; one from a reporter is a warning. None of them reads as a pass.

## Judges, checks and reporters

```python
from datahub_context.lint import Finding
from datahub_context.plugins import Check, CheckContext, CheckResult, Grade, Judge, Reporter


class ExactAnswer(Judge):
    name = "exact-answer"

    async def grade(self, case, turn, target) -> Grade:
        ok = turn.reply.strip() == case.reference.strip()
        return Grade("PASS" if ok else "FAIL", [] if ok else ["not the reference answer"], self.name)


# A judge that grades each judge item on its own may say how each did: `Grade(..., items=[{"rubric": <the
# guidelines graded>, "result": "PASS", "note": ""}, ...])`, one per judge condition. ctx names each by the eval's
# item with that rubric and shows each item's pass or fail in the PR comment (SPEC §5.5).


class NoTodo(Check):
    name = "no-todo"
    stages = frozenset({"check", "test"})

    def run(self, ctx: CheckContext) -> CheckResult:
        found = [
            Finding(str(p.relative_to(ctx.repo_path)), "error", "TODO left in a page", rule="EXA001")
            for p in ctx.repo_path.rglob("*.md")
            if "TODO" in p.read_text()
        ]
        return CheckResult(found)


class Stdout(Reporter):
    name = "stdout"

    def report(self, rep) -> str:
        print(rep.summary)
        return "standard output"
```

Give a check's rules ids with a prefix of your own, so they never collide with ctx's. A check with
`stages = {"check"}` runs offline in `ctx check`, with no token; with `"test"` it runs in `ctx test`.

## Deploy hooks

A deploy hook keeps what a repo's datahub target asks the server to run in step with `ctx.yaml`. `ctx deploy` runs
every installed hook after the pages are published, on every run, so the hook decides from `ctx.target` whether to
create, update or remove what it owns. Write nothing when `ctx.dry_run` is set; say what you would do.

```python
from datahub_context.plugins import DeployContext, DeployHook, DeployHookError, DeployHookResult


class WriteBack(DeployHook):
    name = "my-write-back"
    needs_token = True                      # to get ctx.graph
    handles = frozenset({"write_back"})     # ctx deploy refuses write_back when no hook handles it

    def run(self, ctx: DeployContext) -> DeployHookResult:
        wanted = ctx.target.get("write_back")
        have = find_my_job(ctx.graph, ctx.owner_repo)
        if not wanted and not have:
            return DeployHookResult()       # nothing to do, nothing written
        verb = "would " if ctx.dry_run else ""
        if not wanted:
            if not ctx.dry_run:
                delete_my_job(ctx.graph, have)
            return DeployHookResult([f"{verb}remove the write-back job for {ctx.owner_repo}"])
        if not can_manage_jobs(ctx.graph):
            raise DeployHookError("the deploy token cannot manage jobs", environment=True)  # exit 3
        if have == wanted:
            return DeployHookResult()       # unchanged: no write
        if not ctx.dry_run:
            save_my_job(ctx.graph, ctx.owner_repo, ctx.branch, ctx.path_prefix, wanted)
        return DeployHookResult([f"{verb}schedule write-back for {ctx.owner_repo}"])
```

A hook that raises fails the deploy with its message; the pages it followed stay published. Make it idempotent: a
deploy that changes nothing for the hook should write nothing. `ctx plugins` lists deploy hooks and what they
handle.

Say what `run` needs the token to be allowed to do with `access`, so `ctx doctor` can check it before the first
deploy and `ctx deploy` before it writes. Ask DataHub; never write. Return one `AccessCheck` per privilege:

```python
from datahub_context.plugins import ACCESS_MISSING, ACCESS_OK, ACCESS_UNKNOWN, AccessCheck

    def access(self, ctx: DeployContext) -> list[AccessCheck] | None:
        if not ctx.target.get("write_back"):
            return []                       # nothing to provision: nothing to check
        me = ctx.graph.execute_graphql("{ me { platformPrivileges { manageIngestion } } }")["me"]
        can = (me.get("platformPrivileges") or {}).get("manageIngestion")
        if can is None:
            return [AccessCheck("write-back: schedule", ACCESS_UNKNOWN, "DataHub did not say")]
        if can:
            return [AccessCheck("write-back: schedule", ACCESS_OK)]
        return [AccessCheck("write-back: schedule", ACCESS_MISSING, "", "the Manage Ingestion platform privilege",
                            blocking=True)]   # run would fail: ctx deploy stops before writing anything
```

Set `blocking` only where `run` would fail without the privilege; otherwise the deploy warns. Return None (the
default) when the hook cannot say; ctx then lists a setting it handles that the target turns on as unknown.

A hook that publishes the repo's evals declares `handles = frozenset({"evals"})`. ctx then builds them and passes
them as `ctx.evals`: one `DeployEval` per eval (`id`, `path`, `definition` in DataHub's EvalDefinition shape,
`tier`, `owners` as URNs, `datahub_urn` from `provenance.datahub`, `target_agent`, `not_mapped`), or None when the
target sets `evals: false`. `ctx.evals_skipped` lists the evals ctx did not build. `ctx.evals_not_read` lists the
ids of eval files ctx cannot read (a format version it does not read, SPEC §5.2): write nothing to their DataHub
evals and never retire them. `ctx.max_retire` is the
most the hook may remove in one run. `ctx.documents` names every page at the commit, its document and whether
the lifecycle policy holds it back (`DeployedDocument`: `path` from the repo root, `urn`, `held`), so a hook can
tell which documents a commit's files publish to and whether they are live. `evals` is optional: with no hook that handles it, `ctx deploy` skips the
evals with one line instead of failing. A server that lacks the feature is not a failure either: return
`DeployHookResult(skipped="why")`.

`ctx deploy --check` (and the hourly drift check) runs such a hook as a dry run to find evals edited in DataHub
(SPEC §5.8). Compare each DataHub eval with the repo's using the digest in ctx's marker (`digest`, `canonical`
and `changes` from `datahub_context.plugins`), and return: `edited_in_datahub`, eval path to the fields that differ,
for each eval whose DataHub definition no longer has the marker's digest; `not_deployed`, the paths of evals that
changed in the repo while DataHub's still has the digest; and optionally `edited_values`, eval path to field to
DataHub's canonical value, which the check shows where `drift_diff` allows; and `no_baseline`, the evals that
differ but whose marker carries no digest (or that have no marker), which the check lists without counting. A
difference only in the marker is neither. An exception during the check exits 3; `skipped` says why nothing was
compared.

## Importers

An importer adds `ctx import <name>`, where `<name>` is its entry point's name (lower-case letters, digits, `-`
and `_`; not `guides`, `datahub` or `evals`, which ctx has). It only reads its source: `items(ctx)` yields one
`SourceItem` per document. ctx does everything else, by the rules of `ctx import guides`:
- where each page lands, from the item's `path`: the first folder is a domain, and a folder named for a page type
  (`runbooks/`, `tables/`) gives the type;
- its id, unique across the repo and kept when it is imported again;
- conflicts with pages already in the repo (`--rename-on-conflict`);
- `covers`, and the fields left to fill in;
- `migrated_from: <name>:<id>@<version>`, which is how a later import finds the page, wherever it has moved.
- running it again: ctx commits the whole source as a snapshot to the branch `ctx-import/<name>`, and git merges it
  into the team's branch through a pull request, so edits made in git are kept (`ctx explain import`). Give each
  item an `id` that stays the same when the document is renamed or moved, and a `version` that changes when it
  does. Raise an error when the source cannot be read in full rather than yield part of it: a short listing deletes
  the pages it leaves out in the snapshot.

It never writes to the source, and nothing it brings in is marked verified: a person does that in review.

```python
import os
from typing import ClassVar
from datahub_context.plugins import ImportContext, ImportOption, Importer, SourceItem


class WikiImporter(Importer):
    summary = "Pages from our wiki"
    options: ClassVar[tuple[ImportOption, ...]] = (
        ImportOption("space", "Only this wiki space", multiple=True),
    )

    def available(self, ctx: ImportContext) -> str | None:
        return None if os.environ.get("WIKI_TOKEN") else "set WIKI_TOKEN"

    def items(self, ctx: ImportContext):
        for doc in wiki_client().pages(spaces=ctx.options["space"]):
            yield SourceItem(
                id=doc.id,  # stable across renames; no @ or spaces
                path=f"{doc.space}/{doc.slug}.md",
                body=doc.markdown,
                title=doc.title,
                version=str(doc.revision),
                url=doc.link,
            )
```

```toml
[project.entry-points."ctx.importers"]
wiki = "my_package.wiki:WikiImporter"
```

`ctx import wiki --space sales` then runs it. Each option is also read from ctx.yaml `import.wiki` when the flag is
not given, and `import.wiki.domains` maps a source folder to a domain (`{sales: finance}`). Keep credentials in
environment variables your importer reads; ctx passes it only its options and settings. An item that cannot be a
page (no id, a path with `..`, an empty body, frontmatter that is not YAML) is skipped with why; `available` says
why the importer cannot run, and an exception in `items` is reported as the source being unreadable (exit 3).

## Telemetry sinks

A telemetry sink decides where ctx's anonymous telemetry goes (`ctx explain telemetry`, SPEC.md §12). ctx ships
one, `datahub`; any sink you install replaces it. ctx has already applied the user's switches, so a sink only
sends:

```python
from datahub_context.plugins import TelemetrySink

class MySink(TelemetrySink):
    def enabled(self) -> str | None:
        return None  # or why this sink sends nothing here

    def send(self, events) -> None:
        ...  # each {"event": name, "properties": {...}}; keep it fast: ctx waits for it once, at exit
```

```toml
[project.entry-points."ctx.telemetry_sinks"]
my-sink = "my_package.telemetry:MySink"
```

A sink that raises is ignored; it never changes a command's output or exit code.

## Testing a plugin

Run ctx's runner on a small git repo with your harness, no tenant needed:

```python
import asyncio
from datahub_context.answer import runner
from datahub_context.builtin.judges import SqlMatchJudge
from datahub_context.plugins import Target

plugins = runner.Plugins(MyHarness(), Target(), SqlMatchJudge(), Target())
code = asyncio.run(runner.run(repo, plugins, runner.Options(base=base, head=head), out_dir))
```

`out_dir` then holds `results.jsonl`, `verdicts.json` and `summary.md`, as in CI. The runner is internal while
ctx is 0.x, so pin the ctx version your tests run against. For a harness that talks to a
service, test against a fake of that service and keep the summaries it produces as goldens.
