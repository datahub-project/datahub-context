# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx`: author, test and maintain a Context-as-Code repository."""

import collections
import contextlib
import dataclasses
import functools
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import click

if TYPE_CHECKING:
    from datahub_context import output

from datahub_context import (
    codeowners,
    deploy_evals,
    eval_version,
    ir,
    ruleset,
    standard,
    starters,
    telemetry,
)
from datahub_context import deploy_token as dt
from datahub_context import integrations as gh
from datahub_context import lifecycle as lc
from datahub_context import snapshot as sn
from datahub_context import write_back as wb
from datahub_context.pages import TYPE_KIND, Repo
from datahub_context.scaffold import (
    CTX_KEYS,
    DEFAULT_DOCUMENT_URN,
    OKF_LOSES,
    OKF_SERVERS,
    InitOptions,
    build,
    chosen_in,
    okf_enabled,
    okf_off,
    parse_domain,
    team_file_todos,
    write,
)

SECTIONS = (
    ("Author", ("new", "check", "test")),
    ("Inspect", ("status", "explain", "plugins")),
    ("Adopt", ("init", "import", "reconcile", "cutover")),
    ("Publish", ("doctor", "deploy")),
    ("Maintain", ("upgrade", "standards")),
)
PAGE_TYPES = tuple(TYPE_KIND)


class _Command(click.Command):
    def invoke(self, ctx: click.Context) -> Any:
        """Runs the command once its options are read; telemetry starts finding its sinks meanwhile."""
        telemetry.prepare()
        return super().invoke(ctx)


class _Group(click.Group):
    """A group whose commands, and subgroups' commands, start telemetry's sink lookup."""

    command_class = _Command
    group_class: type[click.Group] | type[type] | None = type


class _Sections(_Group):
    """`ctx --help` lists commands by when you use them."""

    group_class = _Group

    def format_commands(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        cmds = {
            n: c
            for n in self.list_commands(ctx)
            if (c := self.get_command(ctx, n)) and not c.hidden
        }
        for title, names in SECTIONS:
            rows = [(n, cmds.pop(n).get_short_help_str(70)) for n in names if n in cmds]
            if rows:
                with formatter.section(title):
                    formatter.write_dl(rows)
        if cmds:
            with formatter.section("Other"):
                formatter.write_dl(
                    [(n, c.get_short_help_str(70)) for n, c in cmds.items()]
                )

    def invoke(self, ctx: click.Context) -> Any:
        """Runs the command, then sends its telemetry (ctx explain telemetry), which never changes the result."""
        telemetry.start()
        code: int | None = 0
        interrupted = False
        try:
            return super().invoke(ctx)
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            raise
        except click.exceptions.Exit as e:
            code = e.exit_code
            raise
        except click.ClickException as e:
            code = e.exit_code
            raise
        except (click.Abort, KeyboardInterrupt):
            code, interrupted = 1, True
            raise
        except BaseException as e:
            code = 1
            telemetry.crashed(e)
            raise
        finally:
            with contextlib.suppress(BaseException):
                telemetry.finish(code, interrupted)
            gh.PROFILE.set(
                None
            )  # a --profile lasts one command, also when commands run in one process (tests)


def _remember_profile(
    _ctx: click.Context, _param: click.Parameter, value: str | None
) -> None:
    """--profile: kept for the length of the command (cleared in _Sections.invoke)."""
    if value:
        gh.PROFILE.set(value)


@click.group(cls=_Sections, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(package_name="datahub-context", prog_name="ctx")
@click.pass_context
def main(ctx: click.Context) -> None:
    """ctx: context as code for analytics agents. Plain open files (OKF, Apache Ossie, RDF), tested on every
    change, served by DataHub.

    Start here: ctx status. Agents: ctx explain is the guide (how ctx works, what each command does and stops on).
    """
    telemetry.command(ctx.invoked_subcommand or "")


@main.command(short_help="Create a context repo (or context/ in your data repo)")
@click.argument("path", type=click.Path(file_okay=False, path_type=Path), default=".")
@click.option(
    "--name",
    "project",
    help="Project name shown in README (default: the directory name).",
)
@click.option(
    "--domain",
    "domains",
    multiple=True,
    help="Domain as slug or slug:Display Name. Repeatable.",
)
@click.option(
    "--from-datahub",
    is_flag=True,
    help="Create a folder for each top-level DataHub domain.",
)
@click.option(
    "--datahubenv",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Credentials file (default: the datahub CLI's order: --profile, DATAHUB_PROFILE, DATAHUB_GMS_URL/"
    "DATAHUB_GMS_TOKEN, the current profile, ~/.datahubenv).",
)
@click.option(
    "--profile",
    expose_value=False,
    callback=_remember_profile,
    help="The datahub CLI profile to use (`datahub profile list`); else DATAHUB_PROFILE, else as the datahub CLI.",
)
@click.option(
    "--document-urn-template",
    default=DEFAULT_DOCUMENT_URN,
    show_default=True,
    help="Document each table page publishes to; {fqn} and {fqn_dashed} are filled in.",
)
@click.option(
    "--table-platform",
    help="The DataHub platform your table ids name (snowflake, bigquery, databricks, ...). Pages then link "
    "to those tables' datasets. Without it, set sync.table_dataset_urn in ctx.yaml later.",
)
@click.option(
    "--codeowners-team-prefix",
    help="e.g. '@acme/' gives '@acme/<domain>-owners' in CODEOWNERS.",
)
@click.option(
    "--standard",
    "chosen_standards",
    multiple=True,
    type=click.Choice([m.name for m in standard.choosable()]),
    help="A standard the repo is written in besides OKF, with its folders: ossie (semantic models and metrics, "
    "semantic/), rdf (ontologies, ontology/), odcs (data contracts, contracts/). Repeatable. Without it, OKF only; "
    "`ctx standards add` turns one on later. Running init again keeps the standards ctx.yaml already names.",
)
@click.option(
    "--embedded",
    is_flag=True,
    help="Put the context under context/ inside an existing data repo.",
)
@click.option(
    "--github",
    "github_repo",
    help="Put the repo on GitHub as owner/name. With no origin, ctx creates it as a private repo and pushes. When "
    "origin already is that repo, ctx pushes only if it has no commits yet, and skips the push if its main already "
    "is this commit; otherwise it pushes nothing and says what to push. --embedded never pushes.",
)
@click.option(
    "--set-secrets",
    is_flag=True,
    help="Set DATAHUB_GMS_URL/DATAHUB_GMS_TOKEN secrets on the repo from your DataHub credentials; on DataHub "
    "Cloud also CTX_INDEX_URL, CTX_PLUGINS and CTX_HARNESS (and the index secrets) for the evals. Use a service "
    "account's token: CI deploys as the token's user, and a page that user stamps as verified is never certified. "
    "On a repo ctx init already made (its ctx.yaml exists) whose origin is the --github repo, and without "
    "--force, it only sets or refreshes them (and --protect): no file is written, committed or pushed. Without that "
    "origin, init runs as usual and creates and pushes the repo. Also creates the ctx:skip-evals and ctx:all-evals "
    "labels the repo lacks.",
)
@click.option(
    "--protect",
    is_flag=True,
    help=f"Protect main: require the {gh.CHECK_CHECK} and {gh.TEST_CHECK} checks and a code-owner review. GitHub "
    "offers this on private repos only on paid plans; when it refuses, init says what to set by hand and carries on. "
    "On a repo ctx init already made whose origin is the --github repo, and without --force, it only protects main "
    "(with --set-secrets, also sets the secrets): no file is written, and without --set-secrets no token is stored. "
    "Also creates the ctx:skip-evals and ctx:all-evals labels the repo lacks.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Rewrite the files an earlier ctx init made: only those tracked, unchanged since HEAD and last committed "
    "by ctx init. Every other existing file (yours, someone else's edit, uncommitted work) is left as it is and "
    "listed. With --embedded it rewrites nothing (init does not commit there, so it cannot tell its files from "
    "yours): use ctx upgrade to refresh ctx's own files.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Show what would be created and done; change nothing.",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="One JSON envelope on stdout (schema ctx/v1); progress goes to stderr.",
)
def init(
    path: Path,
    project: str | None,
    domains: list[str],
    from_datahub: bool,
    datahubenv: Path | None,
    document_urn_template: str,
    table_platform: str | None,
    codeowners_team_prefix: str | None,
    chosen_standards: tuple[str, ...],
    embedded: bool,
    github_repo: str | None,
    set_secrets: bool,
    protect: bool,
    force: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Create a context repo: the layout, ctx.yaml, CODEOWNERS, AGENTS.md, CLAUDE.md, a pre-commit config and
    four GitHub workflows: ctx-check (ctx check on every PR), ctx-test (the static tests, then the evals a PR
    affects, on every PR), ctx-deploy (on every merge to main: a dry run until ctx.yaml sets `deploy: merge`,
    then it publishes the pages to DataHub) and ctx-drift (hourly: opens an issue when DataHub differs from the
    repo, and another when a newer ctx would update the repo's tooling).

    Optionally create it on GitHub (--github), set its secrets (--set-secrets) and protect main (--protect)."""
    import shlex

    from datahub_context import output

    def say(line: str) -> None:
        click.echo(line, err=as_json)

    target = path.resolve()
    q = shlex.quote(str(target))
    # One shape for every outcome: what does not apply is null or [] (output.InitBody, the envelope's schema).
    env: output.InitBody = {
        "dry_run": dry_run,
        "path": str(target),
        "files": [],
        "steps": [],
        "github": None,
        "push": None,
        "secrets_set": False,
        "evals": [],
        "doctor": None,
        "protection": None,
        "warnings": [],
        "notes": [],
        "todo": [],
    }

    def warn(text: str) -> None:
        text = gh.redact(text)
        env["warnings"].append(text)
        say(click.style("warning: ", fg="yellow", bold=True) + text)

    def todo(
        kind: output.TodoKind,
        detail: str,
        lines: list[str] | None = None,
        path: str | None = None,
    ) -> None:
        item: output.TodoItem = {"kind": kind, "path": path, "detail": detail}
        if lines:
            item["lines"] = lines
        env["todo"].append(item)

    def fail(error: str, code: int) -> NoReturn:
        """Stop with `error`: an envelope (ok false) under --json, else one line; never a traceback."""
        error = gh.redact(error)
        if as_json:
            click.echo(output.init_envelope(env, False, [], error=error))
        else:
            click.echo(click.style("error: ", fg="red", bold=True) + error, err=True)
            for t in env["todo"]:
                click.echo(f"todo: {t['detail']}", err=True)
        raise SystemExit(code)

    usage = None
    if github_repo is not None and not GITHUB_REPO.fullmatch(github_repo):
        usage = f"--github takes owner/name (like example-org/analytics), not {gh.redact(github_repo)!r}."
    elif (set_secrets or protect) and not github_repo:
        usage = "--set-secrets and --protect need --github owner/name."
    # A repo init already made is embedded or not; a re-run says the same, or it would write a second layout.
    elif (
        not embedded
        and _is_ctx_yaml(target / "context/ctx.yaml")
        and not (target / "ctx.yaml").is_file()
    ):
        usage = f"{target} keeps its context under context/ (context/ctx.yaml): run ctx init with --embedded."
    elif embedded and _is_ctx_yaml(target / "ctx.yaml"):
        usage = f"{target} is a context repo (ctx.yaml at its root): run ctx init without --embedded."
    if usage:
        if as_json:
            fail(usage, output.EXIT_USAGE)
        raise click.UsageError(usage)
    cfg_rel = "context/ctx.yaml" if embedded else "ctx.yaml"
    # A re-run on a repo init already made and already on GitHub (origin is --github's repo), to set or refresh the
    # secrets (--set-secrets) or protect main (--protect, which stores no token): files, commit and push are left alone. Without that origin, init runs as usual and publishes.
    secrets_only = False
    if (
        (set_secrets or protect)
        and not force
        and github_repo
        and (target / cfg_rel).is_file()
    ):
        o = gh.origin(target)
        secrets_only = o is not None and gh.origin_problem(o, github_repo) is None
    # Origin may be the repo while its main was never pushed: then the push still runs, as on a first init.
    pushed_main = secrets_only and gh.remote_has_main(target)
    ignored_flags = [
        flag
        for flag, value in (
            ("--name", project),
            ("--domain", domains),
            ("--from-datahub", from_datahub),
            ("--table-platform", table_platform),
            ("--codeowners-team-prefix", codeowners_team_prefix),
            ("--standard", chosen_standards),
            ("--document-urn-template", document_urn_template != DEFAULT_DOCUMENT_URN),
        )
        if value
    ]
    doms = [parse_domain(d) for d in domains]
    creds = None
    if from_datahub or set_secrets:
        try:
            creds = gh.datahub_credentials(datahubenv)
        except Exception as e:  # noqa: BLE001 - any credential problem is an environment error
            fail(f"DataHub credentials: {e}", output.EXIT_ENV)
        if set_secrets and creds and not creds[1]:
            # CI needs a token to deploy; an empty secret would only fail later, in the first workflow run.
            fail(
                f"DataHub credentials: --set-secrets stores a token for CI, and {creds[0]} came with none: set "
                "DATAHUB_GMS_TOKEN, or pick a profile that has one (--profile)",
                output.EXIT_ENV,
            )
    if creds and from_datahub and not secrets_only:
        try:
            found = gh.datahub_domains(*creds)
        except Exception as e:  # noqa: BLE001 - DataHub unreachable or refusing is an environment error
            fail(f"DataHub domains: {str(e)[:400]}", output.EXIT_ENV)
        known = {d.slug for d in doms}
        doms += [d for d in found if d.slug not in known]
        say(f"DataHub: {len(found)} top-level domain(s)")
    # A new ctx.yaml publishes OKF only where the server has the aspect it writes; an existing one keeps its setting,
    # so init run again builds the same bytes.
    cfg_path = target / cfg_rel
    okf = (
        okf_enabled(cfg_path.read_text(encoding="utf-8"))
        if cfg_path.is_file()
        else True
    )
    server = (
        None
        if secrets_only or cfg_path.is_file()
        else creds or gh.datahub_server(datahubenv)
    )
    if server and gh.okf_supported(*server) is False:
        okf = False
        warn(
            f"{server[0]} has no okfProperties aspect, so ctx.yaml sets okf: false and the OKF import is off: "
            f"{OKF_LOSES}. Owners, glossary terms and domains still publish. Upgrade to {OKF_SERVERS}, then set "
            "okf: true"
        )
    opts = InitOptions(
        project=project or target.name,
        domains=doms,
        document_urn_template=document_urn_template,
        table_platform=table_platform,
        codeowners_team_prefix=codeowners_team_prefix,
        embedded=embedded,
        tenant=creds[0].rstrip("/").removesuffix("/gms") if creds else None,
        # Kept from a ctx.yaml init wrote before, so running init again changes nothing; a new repo gets one.
        repo_id=telemetry.repo_id(
            target / "context" if embedded else target, here_only=True
        )
        if (target / cfg_rel).is_file()
        else telemetry.new_repo_id(),
        okf=okf,
        # Running init again keeps what ctx.yaml chose, and adds each --standard.
        standards=tuple(
            dict.fromkeys(
                [
                    *(
                        chosen_in((target / cfg_rel).parent)
                        if (target / cfg_rel).is_file()
                        else ()
                    ),
                    *chosen_standards,
                ]
            )
        ),
    )
    files = build(opts)
    telemetry.where(target)
    telemetry.note(
        standards=",".join(opts.standards) or "okf",
        embedded=embedded,
        repo_id=opts.repo_id,
        repo_id_source="config" if opts.repo_id else None,
    )

    # One rule for every file that exists: the same bytes are left as they are (and committed if untracked);
    # --force rewrites only ctx's own copy (tracked, unchanged since HEAD, last committed by ctx init); anything
    # else is never overwritten. CLAUDE.md, CODEOWNERS and the pre-commit config get a todo saying what to add.
    # --embedded never commits, so there ctx cannot tell its own files from the team's and --force rewrites none.
    def ours(rel: str) -> bool:
        return force and not embedded and gh.ctx_committed(target, rel)

    kept = (
        []
        if secrets_only
        else team_file_todos(
            target, files, ours, lambda rel: gh.tracked_clean(target, rel)
        )
    )
    for k in kept:
        todo("edit", k["detail"], k["lines"], k["path"])
    if secrets_only:
        files = {}
    # A ctx file that is missing is recreated only when git says it never existed here: one the team deleted or
    # moved stays gone (a note says how to restore it).
    missing = [rel for rel in sorted(files) if not (target / rel).exists()]
    present = [rel for rel in files if rel not in missing]
    for rel, note in gh.deleted_in_git(target, missing, present).items():
        files.pop(rel)
        env["notes"].append(note)
    clashes: list[str] = []
    for rel in sorted(files):
        p = target / rel
        if not p.exists():
            continue
        try:
            if p.read_bytes() == files[rel].encode("utf-8") or ours(rel):
                continue
        except OSError:
            pass
        clashes.append(rel)
    if force:
        for rel in clashes:
            files.pop(rel)
        if clashes and embedded:
            todo(
                "review",
                f"{EMBEDDED_KEEPS.format(q=q)}. --force left these as they are:",
                [f"  {r}" for r in clashes],
            )
        elif clashes:
            todo(
                "review",
                f"--force kept {len(clashes)} existing file(s) as they are: each has changes ctx init did not "
                "make (committed by someone else, or not committed), so ctx left it alone and wrote nothing over "
                "it",
                [f"  {rel}" for rel in clashes],
            )
        clashes = []
    env["files"] = sorted(files)
    # What --force or a re-run would write with the same bytes is left alone: count it apart.
    unchanged = [rel for rel in files if _same_bytes(target / rel, files[rel])]

    # What a re-run on a repo init already made does: the secrets and variables, and/or main's protection.
    rerun_does = " and ".join(
        w
        for w, on in (
            ("sets the secrets and variables", set_secrets),
            ("protects main", protect),
        )
        if on
    )
    if secrets_only:
        say(
            f"{target} is already a ctx repo ({cfg_rel} exists) on {github_repo}: this run only {rerun_does}"
            + ("" if set_secrets else "; it stores no token (--set-secrets does)")
        )
        if ignored_flags:
            note = f"ignored on this re-run (they only shape the files init writes): {', '.join(ignored_flags)}"
            env["notes"].append(note)
            say(note)
    else:
        say(
            f"{'Would write' if dry_run else 'Writing'} {len(files) - len(unchanged)} file(s) in {target}"
            f" ({len(doms)} domain(s){', embedded under context/' if embedded else ''}"
            f"{f'; {len(unchanged)} already up to date' if unchanged else ''})"
        )
    if dry_run:
        for rel in sorted(files):
            if rel not in unchanged:
                say(f"  {rel}")
    elif files:
        tops = sorted(
            {rel.split("/", 1)[0] + ("/" if "/" in rel else "") for rel in files}
        )
        say(
            "  "
            + "  ".join(t for t in tops if not t.startswith("."))
            + "  + workflows: ctx-check, ctx-test, ctx-deploy, ctx-drift"
        )
    steps = env["steps"]
    if secrets_only:
        steps.append(
            f"skip writing files: {cfg_rel} exists and origin is {github_repo}, so this run only {rerun_does} "
            "(ctx upgrade refreshes ctx's own files; --force rewrites them)"
        )
        steps.append(
            "skip the commit and the push: this run writes nothing"
            if pushed_main
            else "skip the commit: this run writes nothing (main is not on GitHub yet, so the push still runs)"
        )
    elif not embedded:
        steps.append(
            "git init if needed, then commit the files ctx wrote (nothing else)"
        )
    stop = None
    if github_repo:
        plan, stop = gh.push_plan(target, github_repo, embedded)
        if not pushed_main:
            steps.append(plan)
    if set_secrets:
        steps.append(
            "set secrets DATAHUB_GMS_URL, DATAHUB_GMS_TOKEN (values not shown), and on DataHub Cloud "
            "the evals' package index and plugin"
        )
    if protect:
        steps.append(
            f"protect main once it is on GitHub: require '{gh.CHECK_CHECK}', '{gh.TEST_CHECK}' and a code-owner "
            "review (added to an existing rule, never replacing it)"
        )
    for st in steps:
        say(f"{'Would' if dry_run else 'Will'}: {st}")
    if stop:
        fail(f"GitHub: {stop}", output.EXIT_ENV)
    if clashes:
        existing = clashes + [k["path"] or "" for k in kept]
        if embedded:
            todo(
                "review",
                f"{EMBEDDED_KEEPS.format(q=q)}. These differ:",
                [f"  {r}" for r in clashes],
            )
        else:
            todo(
                "review",
                f"{target} already has these files: keep them (pick another directory), or {RERUN_FORCE}",
            )
        fail(
            f"{len(existing)} file(s) already exist: {', '.join(existing[:5])}"
            f"{', ...' if len(existing) > 5 else ''}"
            + (
                f" ({len(kept)} of them yours, which ctx never overwrites)"
                if kept
                else ""
            ),
            output.EXIT_FINDINGS,
        )
    if not secrets_only:
        others = [m.name for m in standard.choosable() if m.name not in opts.standards]
        if others:
            env["notes"].append(
                f"the repo is written in {', '.join(['OKF', *opts.standards])}. Turn on another standard "
                f"when the team needs it: ctx standards add <{'|'.join(others)}> (`ctx standards list` says what "
                "each one is for)."
            )
    if not table_platform and not secrets_only:
        env["notes"].append(
            "pages link to the tables they name once ctx.yaml sets sync.table_dataset_urn "
            "(the commented line under sync:, or ctx init --table-platform <platform>)."
        )
    if not set_secrets and not secrets_only:
        env["notes"].append(
            "the evals run in CI once DATAHUB_GMS_URL and DATAHUB_GMS_TOKEN are repository secrets "
            "(ctx init --github owner/name --set-secrets does it). Use a service account's token: CI deploys as "
            "the token's user, and a page that user stamps as verified is never certified."
        )

    def evals_lines(lines: list[str]) -> None:
        for line in lines:
            if line.startswith("warning: "):
                warn(line.removeprefix("warning: "))
            else:
                env["evals"].append(line)
                say(line)

    if dry_run:
        if github_repo and set_secrets and creds:
            try:
                evals_lines(
                    gh.configure_answer_check(github_repo, *creds, dry_run=True)
                )
            except Exception as e:  # noqa: BLE001 - reading the tenant's index failed: an environment error
                fail(f"DataHub package index: {str(e)[:400]}", output.EXIT_ENV)
        argv = _init_argv(
            path=target,
            project=project,
            domains=domains,
            from_datahub=from_datahub,
            datahubenv=datahubenv,
            document_urn_template=document_urn_template,
            table_platform=table_platform,
            codeowners_team_prefix=codeowners_team_prefix,
            chosen_standards=chosen_standards,
            embedded=embedded,
            github_repo=github_repo,
            set_secrets=set_secrets,
            protect=protect,
            force=force,
            as_json=as_json,
        )
        if as_json:
            click.echo(output.init_envelope(env, True, [argv]))
        else:
            for t in env["todo"]:
                say(f"todo: {t['detail']}")
                for ln in t.get("lines") or []:
                    say(ln)
        return

    try:
        target.mkdir(parents=True, exist_ok=True)
        write(
            target, files, force=True
        )  # what exists here is ctx's to rewrite, or the same bytes
    except OSError as e:
        fail(f"could not write {target}: {e}", output.EXIT_ENV)
    if not embedded and not secrets_only:
        try:
            committed, others, ignored = gh.git_init_and_commit(
                target,
                f"chore: initialize {opts.project} context repo {gh.CTX_COMMIT}",
                sorted(files),
            )
        except (RuntimeError, OSError) as e:
            fail(f"git: {str(e)[:400] or type(e).__name__}", output.EXIT_ENV)
        say("Committed ctx's files." if committed else "Nothing new to commit.")
        if ignored:
            warn(
                f"the repo's .gitignore matches {len(ignored)} file(s) ctx wrote, committed anyway (they are its "
                f"workflows and setup; without them its checks never run): {', '.join(ignored[:10])}"
                f"{', ...' if len(ignored) > 10 else ''}. Unignore them in .gitignore"
            )
        if others:
            todo(
                "review",
                f"{len(others)} other change(s) in {target} are not ctx's, so init left them uncommitted "
                "(and pushed none of them): commit or ignore them yourself",
                [f"  {o}" for o in others[:50]]
                + ([f"  ... and {len(others) - 50} more"] if len(others) > 50 else []),
            )
    remote_main = False
    created = False
    if github_repo and pushed_main:
        # Nothing pushed: origin already is this repo, and its main is there.
        env["github"] = f"https://github.com/{github_repo}"
        remote_main = True
    elif github_repo:
        try:
            pub = gh.github_publish(target, github_repo, embedded)
        except (RuntimeError, OSError) as e:
            todo(
                "review",
                f"the files are written{' and committed' if not embedded else ''} in {target}; fix gh or origin "
                f"(gh auth status, git remote -v), then {RERUN_FORCE}",
            )
            fail(f"GitHub: {github_repo}: {str(e)[:400]}", output.EXIT_ENV)
        env["github"] = pub["url"]
        created, remote_main = pub["created"], pub["remote_main"]
        env["push"] = {
            "created": created,
            "push": pub["push"],
            "detail": pub["detail"],
            "remote_main": remote_main,
        }
        if created:
            say(f"Created {pub['url']}.")
        if pub["push"] == "pushed":
            say(f"Pushed main: {pub['url']}")
        elif pub["push"] == "already_pushed":
            say(f"Already pushed: {pub['url']} ({pub['detail']})")
        else:
            say(f"Not pushed: {pub['url']} ({pub['detail']})")
            if embedded:
                todo(
                    "review",
                    f"ctx pushed nothing ({pub['detail']}): commit what it wrote under {target}, then "
                    + (
                        f"open a PR on {github_repo}"
                        if remote_main
                        else f"push your main branch to {github_repo}, which has none yet: git -C {q} push -u "
                        "origin main"
                    ),
                )
            elif remote_main:
                branch = gh.current_branch(target)
                todo(
                    "review",
                    f"ctx pushed nothing to {github_repo} ({pub['detail']}): review the local commit, then push "
                    + (
                        f"your branch and open a PR: git -C {q} push -u origin {branch} && gh pr create --repo "
                        f"{github_repo} --head {branch}"
                        if branch and branch not in ("main", "master")
                        else f"it as a branch and open a PR: git -C {q} push origin HEAD:ctx-init && gh pr create "
                        f"--repo {github_repo} --head ctx-init"
                    ),
                )
            else:
                todo(
                    "review",
                    f"ctx pushed nothing to {github_repo} ({pub['detail']}), which has no main yet: push the "
                    f"branch you want as main: git -C {q} push -u origin <branch>:main",
                )
    if github_repo and set_secrets and creds:
        try:
            gh.github_set_secrets(github_repo, *creds)
            env["secrets_set"] = True
            say("Secrets set.")
            evals_lines(gh.configure_answer_check(github_repo, *creds))
        except (RuntimeError, OSError) as e:
            todo(
                "review",
                f"the repo is on GitHub ({env['github']}); fix gh (it needs repo admin), then "
                + ("run the same ctx init again" if secrets_only else RERUN_FORCE),
            )
            fail(
                f"GitHub: setting {github_repo}'s secrets and variables: {str(e)[:400]}",
                output.EXIT_ENV,
            )
        env["doctor"], rep = _init_doctor(
            target, "context" if embedded else "", github_repo, *creds, echo=say
        )
        doc = env["doctor"]
        # The token just stored is CI's: a stamp by its own user never certifies. Not checked (no datahub
        # target): nothing to say.
        ci_note = (
            None
            if doc is None
            else dt.ci_note(
                rep.actor if rep else None, rep.account if rep else None, github_repo
            )
        )
        if ci_note:
            env["notes"].append(ci_note)
        if doc and doc["ok"] is False:
            warn(
                "the DataHub token just stored cannot do everything ctx deploy needs: ctx doctor says what to grant"
            )
        elif doc and doc["error"]:
            warn(f"could not check what the DataHub token can do ({doc['error']})")
        elif doc and doc["ok"] is None:
            warn(
                "could not tell whether the DataHub token can do everything ctx deploy needs: DataHub did not "
                "answer every check (the ones its report marks ?)"
            )
    if github_repo and (set_secrets or protect):
        # The labels the ctx-test workflow reads (skip the evals, run them all), so reviewers can add them.
        made, missed = gh.ensure_labels(github_repo)
        env["steps"] += made
        for m in made:
            say(m[:1].upper() + m[1:] + ".")
        for m in missed:
            warn(m)
    if github_repo and protect:
        # Only once main is on GitHub. Only a repo init created gets the whole rule; an existing rule is the
        # team's, so ctx only adds to it. GitHub can refuse (a free plan has no protection on private repos).
        env["protection"] = prot = gh.protect_main(
            github_repo, created=created, remote_main=remote_main
        )
        if prot["applied"]:
            say(
                f"main requires '{gh.CHECK_CHECK}' and '{gh.TEST_CHECK}' and a code-owner review."
            )
        else:
            if prot["applied_parts"] or (
                prot["existing_rule"] and prot["http_status"] is None
            ):
                warn(f"main's protection is incomplete: {prot['reason']}")
            elif prot["http_status"] is None:
                warn(f"main is not protected: {prot['reason']}")
            else:
                warn(f'main is not protected. GitHub said: "{prot["reason"]}"')
            manual = prot["manual"] or ""
            todo("edit", manual[:1].upper() + manual[1:])
    first = doms[0].slug if doms else "<domain>"
    if not secrets_only:
        todo(
            "create",
            f"write the first guide: ctx new guide <name> --domain {first} -C {q}",
        )
        todo(
            "create",
            f'write the first eval: ctx new eval <name> --domain {first} --question "..." -C {q}',
        )
    if ("context/ctx.yaml" if embedded else "ctx.yaml") in env["files"]:
        env["notes"].append(
            "merges to main only dry-run (deploy: dry_run in ctx.yaml): read the ctx-deploy run's job summary, "
            "then set deploy: merge to publish"
        )
    nxt = [f"ctx status -C {q}"]
    if env["doctor"] and env["doctor"]["ok"] is not True:
        # The same credentials init used, so the command runs as given.
        creds_opt = (
            f" --datahubenv {shlex.quote(str(datahubenv))}" if datahubenv else ""
        )
        nxt.insert(0, f"ctx doctor -C {q}{creds_opt}")
    if as_json:
        click.echo(output.init_envelope(env, True, nxt))
        return
    doc = env["doctor"]
    if env["warnings"] or (doc and doc["ok"] is not True):
        # A ✗ or a warning above: ready to use, but not all set.
        click.echo(click.style("✓ ready, with warnings above", fg="yellow", bold=True))
    else:
        click.echo(click.style("✓ ready", fg="green", bold=True))
    for t in env["todo"]:
        click.echo(f"todo: {t['detail']}")
        for ln in t.get("lines") or []:
            click.echo(ln)
    for n in nxt:
        click.echo(f"next: {n}")
    for n in env["notes"]:
        click.echo(f"note: {n}")


def _table_settings(repo: Any) -> dict[str, Any]:
    """How an import names and looks up tables, from ctx.yaml's `sync.table_dataset_urn`; the defaults (Snowflake
    and dbt, lower case) when ctx.yaml does not set it or cannot be read."""
    import yaml

    from datahub_context import importer as im

    try:
        cfg = repo.config()
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        cfg = {}
    return {
        "platforms": im.table_platforms(cfg),
        "template": im.table_template(cfg),
        "keep_case": im.keeps_table_case(cfg),
        "dialect": im.sql_dialect(cfg),
    }


def _is_ctx_yaml(path: Path) -> bool:
    """Whether `path` is a ctx.yaml ctx wrote (a mapping with its top-level keys), not another tool's file."""
    import yaml

    try:
        doc = (
            yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
        )
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    return isinstance(doc, dict) and bool(set(CTX_KEYS) & set(doc))


def _same_bytes(path: Path, text: str) -> bool:
    """Whether `path` already holds exactly `text` (what scaffold.write leaves alone)."""
    try:
        return path.is_file() and path.read_bytes() == text.encode("utf-8")
    except OSError:
        return False


RERUN_FORCE = (
    "run the same ctx init again with --force. It rewrites a file only when it is ctx's own: tracked, unchanged "
    "since HEAD and last committed by ctx init. It leaves every other file as it is (yours, someone else's edits, "
    "uncommitted work) and lists them, commits only its own files, and pushes only when origin is empty and the "
    "history is ctx's own"
)
EMBEDDED_KEEPS = (
    "ctx init --embedded never rewrites an existing file, --force included: it does not commit, so it cannot tell "
    "its own files from the team's. To refresh ctx's own files (workflows, skills, AGENTS.md, schemas), run ctx "
    "upgrade -C {q} --dry-run, review the diff, then ctx upgrade -C {q}; the rest are yours to merge by hand"
)
GITHUB_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _init_argv(
    *,
    path: Path,
    project: str | None,
    domains: list[str],
    from_datahub: bool,
    datahubenv: Path | None,
    document_urn_template: str,
    table_platform: str | None,
    codeowners_team_prefix: str | None,
    chosen_standards: tuple[str, ...],
    embedded: bool,
    github_repo: str | None,
    set_secrets: bool,
    protect: bool,
    force: bool,
    as_json: bool,
) -> str:
    """The ctx init command line for these arguments, without --dry-run: what a dry run says to run next."""
    import shlex

    args = ["ctx", "init", str(path)]
    if project:
        args += ["--name", project]
    for d in domains:
        args += ["--domain", d]
    for s in chosen_standards:
        args += ["--standard", s]
    for flag, value in (
        ("--datahubenv", datahubenv),
        ("--table-platform", table_platform),
        ("--codeowners-team-prefix", codeowners_team_prefix),
        ("--github", github_repo),
    ):
        if value:
            args += [flag, str(value)]
    if document_urn_template != DEFAULT_DOCUMENT_URN:
        args += ["--document-urn-template", document_urn_template]
    for flag, on in (
        ("--from-datahub", from_datahub),
        ("--embedded", embedded),
        ("--set-secrets", set_secrets),
        ("--protect", protect),
        ("--force", force),
        ("--json", as_json),
    ):
        if on:
            args.append(flag)
    return shlex.join(args)


# ---------------------------------------------------------------- onboarding and maintenance


def _init_doctor(
    path: Path,
    root: str,
    owner_repo: str,
    server: str,
    token: str,
    echo: Callable[[str], None] = click.echo,
) -> "tuple[output.Doctor | None, Any]":
    """After `ctx init --set-secrets`: can the token just stored deploy the repo? Reported, never fatal.

    Returns ({ok, lines, error}, the doctor report), or (None, None) when the repo has no datahub target; the report is
    None when the check broke. ok: true when every check is ok, false when one is missing, null when DataHub could
    not answer one or the check itself broke (error)."""
    from datahub_context import deploy as dp
    from datahub_context import doctor
    from datahub_context.pages import Repo
    from datahub_context.plugins import ACCESS_UNKNOWN

    try:
        repo = Repo(path, root=root)
        target = dp.datahub_target(repo.config())
        if target is None:
            return None, None
        rep = _access(repo, owner_repo, target, server, token, want_account=True)
    except Exception as e:  # noqa: BLE001 - the repo is made; init warns that the check broke
        return {"ok": None, "lines": [], "error": str(e)[:200]}, None
    # Init says what the token means for certification in its notes, once.
    lines = doctor.lines(rep, note=False)
    echo("The DataHub token (ctx doctor):")
    for line in lines:
        echo(f"  {line}")
    if not rep.ok:
        echo("  fix these before the first deploy, then run ctx doctor again")
    unknown = any(c.status == ACCESS_UNKNOWN for _, c in rep.checks)
    # ok: false when something is missing, null when DataHub could not answer a check, true only when all are ok.
    return {
        "ok": False if not rep.ok else None if unknown else True,
        "lines": lines,
        "error": None,
    }, rep


def _connection_json(conn: Any) -> dict[str, Any]:
    """The DataHub a command talked to, for --json: where it came from, never the token."""
    return {
        "url": conn.url,
        "source": conn.source,
        "profile": conn.profile,
        "token": bool(conn.token),
    }


def _datahub(datahubenv: Path | None):
    from datahub_context.datahub import DataHub

    return DataHub(*gh.datahub_credentials(datahubenv))


def _github_repo(repo) -> str | None:
    """owner/name from the identity map, else from the origin remote.

    Page moves pin URNs into the committed map with this, never with _repo_name: a clone that only lacks its
    origin would otherwise pin folder-named URNs over the documents its GitHub name published."""
    import re

    from datahub_context.reconcile import MAP_PATH, load_map

    m = load_map(repo.read(MAP_PATH))
    mapped = str((m.get("publish") or {}).get("repo") or "")
    # A folder name (_repo_name) recorded before the repo was on GitHub gives way to the remote.
    if mapped and not mapped.startswith(f"{LOCAL_OWNER}/"):
        return mapped
    try:
        url = repo.git("remote", "get-url", "origin").strip()
    except subprocess.CalledProcessError:
        return None
    hit = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", url)
    return hit.group(1) if hit else None


LOCAL_OWNER = "local"


def _repo_name(repo) -> str:
    """The owner/name the repo's documents are named after: its GitHub name, else local/<folder>.

    A repo not yet on GitHub (a first try on a laptop) still publishes: its documents are named after the folder.
    """
    import re

    folder = re.sub(r"[^\w.-]", "-", repo.path.resolve().name)
    return _github_repo(repo) or f"{LOCAL_OWNER}/{folder}"


def _suggest_datasets(
    run_gql: Any, missing: dict[str, str], template: Any, linked: int = 0
) -> None:
    """What DataHub has under the names deploy could not link, and the template that would link them. With
    `linked` tables already resolving under the current template, no new template is offered: it would be read
    from the missing ones alone and could break the links that work."""
    from datahub_context import deploy as dp

    if not template:
        return
    try:
        found, suggestion = dp.dataset_candidates(run_gql, missing, str(template))
    except Exception as e:  # noqa: BLE001 - a hint only: a failed search changes nothing that is published
        click.echo(
            f"    (could not look for these tables in DataHub: {str(e)[:120]})",
            err=True,
        )
        return
    if not found:
        return
    click.echo("    DataHub has datasets with these names:", err=True)
    for t, urns in found.items():
        click.echo(f"      {t}: {', '.join(urns[:3])}", err=True)
    if suggestion and not linked:
        click.echo(
            f"    To link them, set sync.table_dataset_urn in ctx.yaml to: {suggestion}",
            err=True,
        )
    elif suggestion:
        click.echo(
            f"    {linked} other table(s) link under the current sync.table_dataset_urn, so change the table ids "
            "in these pages to the names DataHub has, rather than the template",
            err=True,
        )
    else:
        click.echo(
            "    Match the platform, env and case of these in sync.table_dataset_urn, or the table ids in the pages",
            err=True,
        )


def _uncommitted_map_note(repo_path: Path, root: str, ref: str | None) -> str | None:
    """A note when the identity map in the working tree differs from the committed one deploy reads."""
    from datahub_context import reconcile as rc

    if ref not in (None, "HEAD"):
        return None
    prefix = root.strip("/") + "/" if root.strip("/. ") else ""
    try:
        changed = (
            Repo(repo_path)
            .git("status", "--porcelain", "--", prefix + rc.MAP_PATH)
            .strip()
        )
    except (subprocess.CalledProcessError, OSError):
        return None
    if not changed:
        return None
    return (
        f"note: {rc.MAP_PATH} has changes that are not committed (ctx reconcile --write writes it). Deploy reads "
        "the committed copy, so its domain and page links apply once you commit it"
    )


def _local_note(owner_repo: str) -> str | None:
    """What a repo named after its folder should know: the names change once it is on GitHub."""
    if not owner_repo.startswith(f"{LOCAL_OWNER}/"):
        return None
    return (
        f"note: no GitHub origin remote, so the documents are named {owner_repo}, after the folder, and their "
        "'Defined in git' links lead nowhere. Once the repo is on GitHub, deploy names them after it instead: "
        "the copies named after the folder stay in DataHub until you delete them"
    )


def _clash(repo_path: Path, root: str, files: dict) -> str | None:
    """Why writing `files` without --force stops: some exist."""
    base = repo_path / root.strip("/") if root.strip("/. ") else repo_path
    clashes = [p for p in files if (base / p).exists()]
    if not clashes:
        return None
    return f"{len(clashes)} file(s) exist, e.g. {clashes[0]}; use --force to overwrite"


def _write_files(repo_path: Path, root: str, files: dict, force: bool) -> None:
    base = repo_path / root.strip("/") if root.strip("/. ") else repo_path
    clash = None if force else _clash(repo_path, root, files)
    if clash:
        raise click.ClickException(clash)
    for rel, content in files.items():
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(content, encoding="utf-8")


@dataclasses.dataclass
class _Staged:
    """What `_stage` did: how many files it staged, and a line for each thing a person should know."""

    count: int = 0
    notes: list[str] = dataclasses.field(default_factory=list)


def _git_run(repo_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args], capture_output=True, text=True
    )


def _unstaged(repo_path: Path, root: str, rel: str) -> bool:
    """Whether `rel` (from the context root) has changes git has not staged; False outside a git repo."""
    prefix = root.strip("/") + "/" if root.strip("/. ") else ""
    try:
        return (
            _git_run(repo_path, "diff", "--quiet", "--", prefix + rel).returncode == 1
        )
    except OSError:
        return False


def _stage(
    repo_path: Path, root: str, rels: Iterable[str], held: Iterable[str] = ()
) -> _Staged:
    """`git add` the files an import wrote (`rels`, from the context root), and only those, so `git mv` works on
    them at once. `held`: files it wrote but leaves unstaged, as they had changes of the person's before the import
    (each said). A file git ignores is not staged, and said; so is a failure to stage (the files are written
    anyway). Nothing outside a git repo."""
    prefix = root.strip("/") + "/" if root.strip("/. ") else ""
    out = _Staged()
    held = sorted(set(held))
    out.notes += [
        f"{h}: not staged, since it had changes not staged before the import; review it, then git add it"
        for h in held
    ]
    paths = sorted({prefix + r for r in rels if r not in held})
    if not paths:
        return out
    try:
        inside = _git_run(repo_path, "rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return _Staged()
        ignored = set(_git_run(repo_path, "check-ignore", "--", *paths).stdout.split())
        if ignored:
            out.notes.append(
                f"not staged, as git ignores them (.gitignore): {', '.join(sorted(ignored))}"
            )
        todo = [p for p in paths if p not in ignored]
        for i in range(0, len(todo), 200):
            batch = todo[i : i + 200]
            r = _git_run(repo_path, "add", "--", *batch)
            if r.returncode != 0:
                out.notes.append(
                    f"could not stage {len(batch)} file(s): {(r.stderr or r.stdout).strip()[:200]}"
                )
            else:
                out.count += len(batch)
    except OSError as e:
        out.notes.append(f"could not stage the files: {e}")
    return out


def _say_staged(st: _Staged) -> None:
    if st.count:
        click.echo(f"Staged {st.count} file(s) with git add, so git mv moves them.")
    for n in st.notes:
        click.echo(f"  note: {n}")


repo_opt = click.option(
    "-C",
    "--repo",
    "repo_path",
    type=click.Path(file_okay=False, path_type=Path),
    default=".",
    show_default=True,
    help="Local clone of the context repo.",
    callback=telemetry.repo_option,
)
root_opt = click.option(
    "--root", default="", help="Context root inside the repo ('context' when embedded)."
)
ENV_HELP = (
    "Credentials file (default: the datahub CLI's order: --profile, DATAHUB_PROFILE, DATAHUB_GMS_URL/"
    "DATAHUB_GMS_TOKEN, the current profile, ~/.datahubenv)."
)


profile_opt = click.option(
    "--profile",
    expose_value=False,
    callback=_remember_profile,
    help="The datahub CLI profile to use (`datahub profile list`); else DATAHUB_PROFILE, else as the datahub CLI.",
)
_datahubenv_opt = click.option(
    "--datahubenv",
    type=click.Path(dir_okay=False, path_type=Path),
    help=ENV_HELP,
)


def env_opt(f: Any) -> Any:
    """--datahubenv and --profile: which DataHub a command talks to."""
    return _datahubenv_opt(profile_opt(f))


json_opt = click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="One JSON envelope on stdout (schema ctx/v1).",
)


@main.command(short_help="Find DataHub copies of your pages; keep the identity map")
@repo_opt
@root_opt
@env_opt
@click.option(
    "--github",
    "github_repo",
    help="The context repo on GitHub (owner/name). Default: the identity map's, else the origin remote.",
)
@click.option(
    "--write", is_flag=True, help="Write the identity map to .ctx/datahub.yaml."
)
@click.option(
    "--check",
    is_flag=True,
    help="Exit 1 when DataHub holds a copy of a page the identity map does not list as decided.",
)
@click.option(
    "--report",
    "report_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the report here.",
)
def reconcile(
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    github_repo: str | None,
    write: bool,
    check: bool,
    report_path: Path | None,
) -> None:
    """Classify every DataHub document against the repo's pages; build the identity map (read-only on DataHub).

    Owners' decisions in the committed map (entries moved to `supersedes` or `keep`) are kept.
    """
    from datahub_context import output
    from datahub_context import reconcile as rc
    from datahub_context.pages import Repo

    if write and check:
        raise click.UsageError("--check reports drift; --write records it. Use one.")
    repo_path, root = _locate(repo_path, root)
    repo = Repo(repo_path, root=root)
    github_repo = github_repo or _repo_name(repo)
    try:
        dh = _datahub(datahubenv)
    except (RuntimeError, click.ClickException) as e:
        click.echo(f"error: {e}", err=True)
        raise SystemExit(output.EXIT_ENV) from e
    cfg = repo.config().get("adopt") or {}
    rec = rc.reconcile(
        repo.pages(),
        dh.documents(),
        github_repo,
        root=root,
        adopt_subtypes=cfg.get("subtypes") or rc.DEFAULT_ADOPT,
        ambient_subtypes=cfg.get("ambient") or rc.DEFAULT_AMBIENT,
        anchors=len(dh.anchors()),
    )
    old = rc.load_map(repo.read(rc.MAP_PATH))
    rec = rc.apply_decisions(rec, old)
    domains = rc.match_domains(
        repo.config().get("domains") or {}, old.get("domains") or {}, dh.domains
    )
    if check:
        if not old.get("pages"):
            click.echo(
                "error: no identity map; run `ctx reconcile --write` first", err=True
            )
            raise SystemExit(output.EXIT_ENV)
        d = rc.drift(rec, old)
        click.echo(rc.drift_report(d))
        if d.new or d.move:
            raise SystemExit(1)
        return
    from datahub_context import deploy as dp

    text = (
        rc.report(rec, dp.published_files(repo), dp.placeholders(repo))
        + "\n\n"
        + rc.domains_report(domains)
    )
    click.echo(text)
    listed = rc.write_candidates(rec, github_repo)
    click.echo(
        f"DataHub-only documents (adopt with `ctx import datahub --from-map`): {listed}"
    )
    if report_path:
        report_path.write_text(text)
    if write:
        # A map `ctx init --from-datahub` started holds domains only; its pages are written here the first time.
        if old.get("pages"):
            d = rc.drift(rec, old)
            amended = rc.amend_map(old, d)
            # A page imported since the map was first written (`ctx import datahub` writes its own entry).
            kept, kept_notes = rc.keep_identities(amended, rec, dh.ui)
            if domains.linked:
                amended["domains"] = domains.linked
            new = rc.dump_map(amended)
            click.echo(
                f"Identity map updated: {len(d.new)} new possible copies, {len(d.move)} moved to supersedes"
                + (
                    f", {len(kept)} {'page keeps its' if len(kept) == 1 else 'pages keep their'} DataHub "
                    "document."
                    if kept
                    else "."
                )
            )
            for note in kept_notes:
                click.echo(f"  note: {note}")
        else:
            new = rc.to_map(rec, dh.ui, github_repo, domains.linked)
            click.echo(f"Wrote {rc.MAP_PATH}.")
        changed = new != (repo.read(rc.MAP_PATH) or "")
        _write_files(repo_path, root, {rc.MAP_PATH: new}, force=True)
        if changed:
            click.echo(
                f"  Commit {rc.MAP_PATH}: deploy reads the committed copy, so the links apply once it is in git."
            )


class _ImportGroup(_Group):
    """`ctx import`: its own commands, then one per installed importer plugin (entry point ctx.importers)."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        own = super().list_commands(ctx)
        return own + sorted(n for n in _importers() if n not in own)

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        own = super().get_command(ctx, cmd_name)
        if own is not None:
            return own
        found = _importers().get(cmd_name)
        return _importer_command(found) if found is not None else None


@functools.cache
def _importers() -> dict[str, Any]:
    """Installed importer plugins by name, loaded or with why not (one discovery per process)."""
    from datahub_context import plugins as pl

    return {f.name: f for f in pl.discover("importer")}


@main.group(
    name="import",
    cls=_ImportGroup,
    short_help="Bring in guides, DataHub documents and evals you already have",
)
def import_() -> None:
    """Bring existing context into the repo. Bodies are copied byte for byte.

    Besides guides, datahub and evals, each installed importer plugin adds its own source (ctx plugins lists them).
    """


@import_.command("guides")
@repo_opt
@root_opt
@env_opt
@click.option(
    "--from",
    "checkout",
    type=click.Path(file_okay=False, path_type=Path),
    required=True,
    help="Local checkout of the repo that holds the guides.",
)
@click.option(
    "--source-repo",
    required=True,
    help="That repo on GitHub (owner/name), recorded as provenance.",
)
@click.option(
    "--path",
    "guides_dir",
    default="guides",
    show_default=True,
    help="Folder in that checkout to import, relative to it (`.` for the whole repo) or absolute inside it.",
)
@click.option(
    "--type",
    "page_type",
    type=click.Choice(PAGE_TYPES, case_sensitive=False),
    help="Page type for every imported file. Default: the file's own `type:`, else a folder named for a type "
    "(runbooks/, tables/, decisions/, policies/, routing/, guides/), else Guide.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Re-import files already imported, over their page wherever it is; overwrite a page this import did not "
    "write.",
)
@click.option(
    "--rename-on-conflict",
    is_flag=True,
    help="A file whose page is taken (by a page already in the repo, or another file of this run) is imported "
    "beside it as <name>-<suffix>.md, with its own id, instead of being skipped. The suffix is --suffix, else "
    "the --source-repo's name. Read the two side by side and merge them. A Table page is never renamed.",
)
@click.option(
    "--suffix",
    help="With --rename-on-conflict (and implying it): the suffix for a file imported beside a taken page.",
)
@click.option("-v", "--verbose", is_flag=True, help="List every skipped file.")
@json_opt
def import_guides(
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    checkout: Path,
    source_repo: str,
    guides_dir: str,
    page_type: str | None,
    force: bool,
    rename_on_conflict: bool,
    suffix: str | None,
    verbose: bool,
    as_json: bool,
) -> None:
    """Markdown files from a git folder: subfolders become domains; covers are the tables named that exist in DataHub.

    \b
      ctx import guides --from ../analytics --source-repo example-org/analytics --path docs/guides
      ctx import guides --from ../analytics --source-repo example-org/analytics --path . --type Runbook

    Finding no .md file under --path is a failure (exit 1), not an empty success; every file left out is listed
    with why. A file whose page is taken is skipped (exit 1, with a note); --rename-on-conflict imports it beside
    that page instead. Each page's tables DataHub has no dataset for, and pages of one kind that now cover the same
    tables (OVL001), are listed as notes.
    """
    from datahub_context import output
    from datahub_context.importer import (
        IMPORTED_SUFFIXES,
        import_git_guides,
        slug,
        tenant_exists,
    )
    from datahub_context.pages import Repo

    command = "import guides"

    def stop(code: int, error: str, **body: Any) -> NoReturn:
        if as_json:
            click.echo(
                output.envelope(
                    command,
                    False,
                    error=error,
                    source=source_repo,
                    path=guides_dir,
                    **body,
                    next=[],
                )
            )
        elif code == output.EXIT_USAGE:
            raise click.UsageError(error)
        else:
            click.echo(click.style("error: ", fg="red", bold=True) + error, err=True)
        raise SystemExit(code)

    rename_suffix = None
    if suffix is not None or rename_on_conflict:
        rename_suffix = slug(
            suffix if suffix is not None else source_repo.strip("/").rsplit("/", 1)[-1],
            40,
        )
        if suffix is not None and rename_suffix != suffix:
            stop(
                output.EXIT_USAGE,
                f"--suffix {suffix!r}: use lower-case letters, digits and hyphens (such as {rename_suffix})",
            )
    repo_path, root = _locate(repo_path, root)
    base = repo_path / root.strip("/") if root.strip("/. ") else repo_path
    tables = _table_settings(Repo(repo_path, root=root))
    page_type = next(
        (t for t in PAGE_TYPES if page_type and t.lower() == page_type.lower()), None
    )

    class _NoDataHub(Exception):
        pass

    lookup: list = []

    def exists(names):
        # Asked only about tables that pages being written name: a run with nothing to write needs no credentials.
        try:
            if not lookup:
                lookup.append(
                    tenant_exists(
                        _datahub(datahubenv),
                        tables["platforms"],
                        template=tables["template"],
                    )
                )
            return lookup[0](names)
        except (
            OSError,
            RuntimeError,
            click.ClickException,
        ) as e:  # requests' errors are OSErrors
            raise _NoDataHub(f"DataHub: {e}") from e

    try:
        res = import_git_guides(
            checkout,
            source_repo,
            guides_dir,
            exists,
            page_type=page_type,
            into=base,
            force=force,
            keep_case=tables["keep_case"],
            rename_suffix=rename_suffix,
        )
    except ValueError as e:
        stop(output.EXIT_USAGE, str(e))
    except _NoDataHub as e:
        stop(output.EXIT_ENV, str(e))
    skipped = res.skipped
    if not res.candidates:
        looked = ", ".join(f"*{s}" for s in IMPORTED_SUFFIXES)
        error = (
            f"no files to import: found no {looked} page under --path {guides_dir} in {checkout}"
            + (
                f" ({len(skipped)} other file(s) skipped)"
                if skipped
                else " (no files there)"
            )
            + "; pass --path with the folder that holds them (--path . for the whole repo)"
        )
        if not as_json:
            _print_skipped(skipped, verbose)
        stop(
            output.EXIT_FINDINGS,
            error,
            imported=[],
            skipped=skipped,
            defaulted=[],
            notes=[],
            todo=[],
        )
    # The importer already decided what may be overwritten (--force, or a page it re-imports in place).
    _write_files(repo_path, root, res.files, True)
    staged = _stage(repo_path, root, res.files)
    overlaps = _import_overlaps(repo_path, root, res.files)
    failed = (
        f"{len(res.conflicts)} file(s) not imported: their page is taken (see skipped, reason conflict)"
        if res.conflicts
        else None
    )
    if as_json:
        click.echo(
            output.envelope(
                command,
                not failed,
                **({"error": failed} if failed else {}),
                source=source_repo,
                path=guides_dir,
                imported=res.imported,
                skipped=skipped,
                defaulted=res.defaulted,
                notes=res.notes,
                todo=res.todo,
                staged=staged.count,
                staging_notes=staged.notes,
                uncovered=res.uncovered,
                renamed=res.renamed,
                overlaps=[o.as_json() for o in overlaps],
                next=["ctx check"] if res.files else [],
            )
        )
        if failed:
            raise SystemExit(output.EXIT_FINDINGS)
        return
    types = collections.Counter(i["type"] for i in res.imported)
    if set(types) <= {"Guide"}:
        click.echo(f"Imported {len(res.files)} guide(s).")
    else:
        mix = ", ".join(f"{n} {t}" for t, n in sorted(types.items()))
        click.echo(f"Imported {len(res.files)} page(s): {mix}.")
    for i in res.imported:
        how = {
            "--type": "--type",
            "frontmatter": "its type:",
            "folder": "its folder",
            "default": "the default",
        }
        click.echo(
            f"  {i['path']}  <- {i['source']} ({i['type']}, from {how[i['type_from']]})"
        )
    for n in res.notes:
        click.echo(f"  note: {n}")
    if overlaps:
        click.echo(
            f"note: {len(overlaps)} pair(s) of pages cover the same tables, possibly the same guidance twice: read "
            "each pair side by side and merge them, or name each other under related (ctx explain OVL001):"
        )
        for o in overlaps:
            click.echo(f"  {o.path}  and  {o.other}: {o.describe()}")
    if res.defaulted:
        click.echo(
            f"Typed Guide by default ({len(res.defaulted)}): no --type, no `type:` in the source, no folder named "
            "for a type."
        )
        for d in res.defaulted:
            click.echo(f"  {d}")
        # Re-importing a narrower --path would also drop the domain its folder gave, and a wider one would retype
        # pages their folder or `type:` typed: only this same --path, and only when all of it defaulted.
        click.echo(
            "  fix: edit `type:` in the page, and its id prefix to match (runbook:<name> for a Runbook); "
            "ctx check says where that type belongs"
        )
        if res.all_defaulted:
            click.echo(
                f"  or, as every file under --path {guides_dir} was typed Guide by default: re-import it with "
                f"--path {guides_dir} --type <{'|'.join(PAGE_TYPES)}> --force (this rewrites those pages)"
            )
    _print_skipped(skipped, verbose)
    if res.todo:
        by_path: dict[str, list[str]] = {}
        for t in res.todo:
            by_path.setdefault(t["path"], []).append(t["detail"].split(":", 1)[0])
        click.echo(f"To fill in ({len(res.todo)}):")
        for path, fields in by_path.items():
            click.echo(f"  {path}: {', '.join(fields)}")
    if res.files:
        click.echo(OWNERS_FROM_CODEOWNERS)
    _say_staged(staged)
    if res.files:
        click.echo("next: ctx check")
    if failed:
        # An expected outcome (two sources with one page name), not a failure of the import: a note, exit 1 (§7).
        click.echo(
            f"note: {len(res.conflicts)} file(s) not imported: their page is taken (skipped, conflict, above). "
            "Merge each into the page that is there by hand; --force would overwrite that page instead"
            + (
                ", and --rename-on-conflict imports it beside that page to merge from."
                if not rename_suffix
                else "."
            )
        )
        raise SystemExit(output.EXIT_FINDINGS)


def _importer_command(found: Any) -> click.Command:  # noqa: ANN401 - a plugins.Loaded
    """`ctx import <importer>` for one importer plugin: its own options, then ctx's (as `ctx import guides`)."""
    from datahub_context import plugins as pl

    plugin = found.obj
    summary = (getattr(plugin, "summary", "") or "").strip() if plugin else ""
    help_text = (
        f"{summary or f'Import from {found.name}.'}\n\n"
        f"From the importer plugin {pl.describe(found)}. ctx places each document, gives it an id and records where "
        "it came from (migrated_from), by the rules of ctx import guides; it never writes to the source.\n\n"
        f"It commits the whole source as a snapshot to the branch ctx-import/{found.name}, never to your checkout; "
        "git merges that branch into yours through a pull request, keeping edits made in git (ctx explain import)."
    )
    params: list[click.Parameter] = []
    for opt in (getattr(plugin, "options", ()) or ()) if plugin else ():
        flag = "--" + opt.name.replace("_", "-")
        params.append(
            click.Option(
                [flag, opt.name],
                is_flag=opt.flag,
                multiple=opt.multiple and not opt.flag,
                envvar=opt.envvar,
                show_envvar=bool(opt.envvar),
                help=opt.help,
                default=None if not opt.flag else False,
            )
        )

    def run(**kw: Any) -> None:
        _import_plugin(found, **kw)

    cmd = _Command(
        found.name,
        callback=run,
        params=params,
        help=help_text,
        short_help=(summary or f"From the importer plugin {found.name}")[:70],
    )
    for deco in _IMPORT_PLUGIN_OPTS:  # on a Command, each option is appended in order
        cmd = deco(cmd)
    return cmd


_IMPORT_PLUGIN_OPTS = (
    repo_opt,
    root_opt,
    env_opt,
    click.option(
        "--type",
        "page_type",
        type=click.Choice(PAGE_TYPES, case_sensitive=False),
        help="Page type for every imported document. Default: the document's own type, else a folder named for a "
        "type, else Guide.",
    ),
    # Gone with the snapshot branch; kept hidden only to say what to do instead.
    click.option("--force", "ctx_force", is_flag=True, hidden=True),
    click.option(
        "--rename-on-conflict",
        is_flag=True,
        help="A document whose page is taken is imported beside it as <name>-<suffix>.md instead of being skipped.",
    ),
    click.option(
        "--report",
        "report_file",
        type=click.Path(dir_okay=False, path_type=Path),
        help="Write a pull request's body to this file: what the source changed since the last snapshot, and the "
        "pages that will conflict when merged into the current branch.",
    ),
    click.option(
        "--adopt",
        is_flag=True,
        help="For pages imported straight into this branch before: write the first snapshot and record it as "
        "merged here (git merge -s ours). Needs a clean working tree.",
    ),
    click.option(
        "--base",
        "base_ref",
        help="The commit the first snapshot branches from. Default: HEAD.",
    ),
    click.option(
        "--suffix",
        "ctx_suffix",
        help="With --rename-on-conflict (and implying it): the suffix. Default: the importer's name.",
    ),
    click.option(
        "-v",
        "--verbose",
        "ctx_verbose",
        is_flag=True,
        help="List every skipped document.",
    ),
    json_opt,
)


def _import_plugin(
    found: Any,  # noqa: ANN401 - a plugins.Loaded
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    page_type: str | None,
    ctx_force: bool,
    rename_on_conflict: bool,
    ctx_suffix: str | None,
    ctx_verbose: bool,
    as_json: bool,
    report_file: Path | None,
    adopt: bool,
    base_ref: str | None,
    **options: Any,
) -> None:
    """Run one importer plugin and commit what it found as a snapshot to `ctx-import/<importer>` (snapshot.py)."""
    from datahub_context import output
    from datahub_context import plugins as pl
    from datahub_context.importer import (
        import_items,
        scan_files,
        scan_repo,
        slug,
        tenant_exists,
    )
    from datahub_context.migrate import listings
    from datahub_context.pages import Repo

    name = found.name
    command = f"import {name}"

    def stop(code: int, error: str, **body: Any) -> NoReturn:
        if as_json:
            click.echo(
                output.envelope(
                    command, False, error=error, source=name, **body, next=[]
                )
            )
        elif code == output.EXIT_USAGE:
            raise click.UsageError(error)
        else:
            click.echo(click.style("error: ", fg="red", bold=True) + error, err=True)
        raise SystemExit(code)

    if not found.ok:
        stop(output.EXIT_ENV, f"the importer plugin {pl.describe(found)}")
    if ctx_force:
        stop(
            output.EXIT_USAGE,
            f"--force: ctx import {name} commits the source to {sn.PREFIX}{name}, and git merges it, so there is "
            "nothing to force; to take the source's side over an edit, resolve that page's conflict with the "
            "snapshot's version",
        )
    plugin = found.obj
    rename_suffix = None
    if ctx_suffix is not None or rename_on_conflict:
        rename_suffix = slug(ctx_suffix if ctx_suffix is not None else name, 40)
        if ctx_suffix is not None and rename_suffix != ctx_suffix:
            stop(
                output.EXIT_USAGE,
                f"--suffix {ctx_suffix!r}: use lower-case letters, digits and hyphens (such as {rename_suffix})",
            )
    repo_path, root = _locate(repo_path, root)
    repo = Repo(repo_path, root=root)
    cfg = repo.config() or {}
    settings = (
        (cfg.get("import") or {}) if isinstance(cfg.get("import"), dict) else {}
    ).get(name) or {}
    if not isinstance(settings, dict):
        stop(
            output.EXIT_USAGE,
            f"ctx.yaml import.{name}: must be a mapping of the importer's settings",
        )
    given: dict[str, Any] = {}
    for opt in getattr(plugin, "options", ()) or ():
        value = options.get(opt.name)
        empty = value is None or value == () or (opt.flag and value is False)
        if empty and opt.name in settings:
            value = settings[opt.name]
            if opt.multiple and not isinstance(value, list):
                value = [value]
        elif opt.multiple:
            value = list(value or [])
        if opt.required and (value is None or value == [] or value == ""):
            stop(
                output.EXIT_USAGE,
                f"--{opt.name.replace('_', '-')} is required (or set import.{name}.{opt.name})",
            )
        given[opt.name] = value
    domains = settings.get("domains") or {}
    if not isinstance(domains, dict):
        stop(
            output.EXIT_USAGE,
            f"ctx.yaml import.{name}.domains: must map a source folder to a domain",
        )
    ictx = pl.ImportContext(
        repo_path=repo_path, root=root, options=given, settings=dict(settings)
    )
    try:
        why = plugin.available(ictx)
    except Exception as e:  # noqa: BLE001 - a plugin's failure is reported, never a traceback
        why = f"{type(e).__name__}: {e}"
    if why:
        stop(output.EXIT_ENV, f"{name} cannot run: {why}")
    tables = _table_settings(repo)
    page_type = next(
        (t for t in PAGE_TYPES if page_type and t.lower() == page_type.lower()), None
    )
    branch, record = sn.PREFIX + name, sn.record_path(name)
    prefix = root.strip("/") + "/" if root.strip("/. ") else ""
    try:
        begin = sn.start(repo_path, name, base_ref)
        if base_ref and begin.tip:
            stop(
                output.EXIT_USAGE,
                f"--base: {branch} exists, and --base only places the first snapshot",
            )
        if adopt and begin.tip:
            stop(
                output.EXIT_USAGE,
                f"--adopt: {branch} exists already; --adopt only records the first snapshot",
            )
        if adopt and (base_ref or sn.git(repo_path, "status", "--porcelain").strip()):
            stop(
                output.EXIT_USAGE,
                "--adopt merges into the current branch: commit or stash your changes first (and drop --base)",
            )
        if (
            adopt
            and not sn.git(repo_path, "symbolic-ref", "-q", "HEAD", ok=(0, 1)).strip()
        ):
            stop(
                output.EXIT_USAGE,
                "--adopt merges into the current branch, and HEAD is detached: check out the branch the pages were "
                "imported into first",
            )
        if (
            not begin.tip
            and not base_ref
            and sn.has_file(repo_path, "HEAD", prefix + record)
        ):
            stop(
                output.EXIT_ENV,
                f"HEAD has {prefix + record}, so {name} was imported on {branch} before, but that branch is not "
                f"here or on origin: fetch it (git fetch <remote> {branch}:{branch}), or pass --base HEAD to start "
                "a new history",
            )
    except sn.GitError as e:
        stop(output.EXIT_ENV, f"ctx import {name} commits to the branch {branch}: {e}")

    class _NoDataHub(Exception):
        pass

    lookup: list = []

    def exists(names):
        try:
            if not lookup:
                lookup.append(
                    tenant_exists(
                        _datahub(datahubenv),
                        tables["platforms"],
                        template=tables["template"],
                    )
                )
            return lookup[0](names)
        except (OSError, RuntimeError, click.ClickException) as e:
            raise _NoDataHub(f"DataHub: {e}") from e

    try:
        items = list(plugin.items(ictx))
    except Exception as e:  # noqa: BLE001 - a plugin's failure is reported, never a traceback
        stop(
            output.EXIT_ENV,
            f"{name} could not read its source: {type(e).__name__}: {str(e)[:300]}",
        )
    by_id: dict[str, Any] = {}
    for i in items:  # the first of an id given twice is the one imported
        by_id.setdefault(str(getattr(i, "id", "") or "").strip(), i)
    try:
        with sn.Tree(repo_path, begin.parent, prefix) as tree:
            try:
                before = sn.read_record(tree.file(record))
            except ValueError as e:
                stop(output.EXIT_USAGE, f"{prefix + record} on {branch}: {e}")
            parent_scan = scan_repo(tree.root)
            listed = listings(tree.root)
            if (
                not begin.tip
                and not adopt
                and any(s.startswith(f"{name}:") for s in parent_scan.sources)
            ):
                stop(
                    output.EXIT_USAGE,
                    f"pages in {begin.parent[:7]} were imported from {name} straight into the branch: run ctx import "
                    f"{name} --adopt once, so their edits are the merge base, not undone",
                )
            # An item gone from the source: its page is removed. Its place and id are not taken by another page
            # in this snapshot, or git would merge the edits made to it into an unrelated document.
            freed = {path for iid, path in before.items() if iid not in by_id}
            for path in freed:
                tree.file(path).unlink(missing_ok=True)
            # A new id is unique against the person's branch too (an existing page's id never changes).
            taken_ids = {
                pid: f"{path} on HEAD"
                for pid, path in scan_files(
                    sn.texts(repo_path, "HEAD", prefix)
                ).ids.items()
            }
            taken_ids.update(
                {
                    parent_scan.page_id[path]: f"{path} (removed in this snapshot)"
                    for path in freed
                    if path in parent_scan.page_id
                }
            )
            res = import_items(
                name,
                items,
                exists,
                page_type=page_type,
                into=tree.root,
                keep_case=tables["keep_case"],
                rename_suffix=rename_suffix,
                domain_map={str(k): str(v) for k, v in domains.items()},
                snapshot=True,
                freed=freed,
                taken_ids=taken_ids,
            )
            if not res.candidates:
                if not as_json:
                    _print_skipped(res.skipped, ctx_verbose)
                stop(
                    output.EXIT_FINDINGS,
                    f"no documents to import: {name} found {len(items)} item(s)"
                    + (f", {len(res.skipped)} skipped" if res.skipped else ""),
                    imported=[],
                    skipped=res.skipped,
                    notes=[],
                    todo=[],
                )
            gone = set(before.values()) - set(res.files)
            for path in gone:
                tree.file(path).unlink(missing_ok=True)
            for path, text in {
                **res.files,
                record: sn.record(name, res.imported, by_id),
            }.items():
                tree.file(path).parent.mkdir(parents=True, exist_ok=True)
                tree.file(path).write_bytes(text.encode("utf-8"))
            # The listings (index.md) the source's pages change, as ctx check --fix writes them, so the pull
            # request passes ctx check; a listing the pages leave alone stays as the parent has it.
            relisted = {
                path: text
                for path, text in listings(tree.root).items()
                if listed.get(path) != text
            }
            for path, text in relisted.items():
                tree.file(path).parent.mkdir(parents=True, exist_ok=True)
                tree.file(path).write_bytes(text.encode("utf-8"))
            commit = tree.commit(
                gone | set(res.files) | set(relisted) | {record},
                f"ctx import {name}: the source's {len(res.files)} page(s)",
            )
        squash = bool(begin.tip) and sn.squashed(
            repo_path, begin.tip or "", prefix + record
        )
        tip = commit or begin.tip
        if tip and tip != begin.local:
            # Compare-and-swap: a run that moved the branch since this one read it makes this one fail.
            sn.git(
                repo_path,
                "update-ref",
                "-m",
                f"ctx import {name}",
                f"refs/heads/{branch}",
                tip,
                begin.local or "",
            )
        if adopt and commit:
            try:
                sn.adopt(
                    repo_path, commit, prefix + record, f"ctx import {name} --adopt"
                )
            except sn.GitError:
                # A snapshot branch left behind unadopted would make the next import's merge undo the edits.
                sn.git(
                    repo_path,
                    "update-ref",
                    "-d",
                    f"refs/heads/{branch}",
                    commit,
                    ok=(0, 1, 128),
                )
                raise
        changes = (
            sn.changes(repo_path, begin.parent, commit, prefix)
            if commit
            else sn.Changes()
        )
        clash = (
            sn.conflicts(repo_path, "HEAD", commit, prefix)
            if commit and not adopt
            else []
        )
        head = (
            sn.git(
                repo_path, "symbolic-ref", "-q", "--short", "HEAD", ok=(0, 1)
            ).strip()
            or "main"
        )
    except _NoDataHub as e:
        stop(output.EXIT_ENV, str(e))
    except sn.GitError as e:
        stop(output.EXIT_ENV, f"ctx import {name} could not commit to {branch}: {e}")
    urls = {f"{name}:{getattr(i, 'id', '')}": getattr(i, "url", "") for i in items}
    for i in res.imported:
        if urls.get(i["source"]):
            i["url"] = urls[i["source"]]
    pr = f"{branch}-{commit[:7]}" if commit else None
    touched = {*changes.added, *changes.changed, *(m["path"] for m in changes.moved)}
    # A field is filled in on the person's branch, never in the snapshot: list only the pages this one touched.
    todo = [t for t in res.todo if t["path"] in touched]
    steps = (
        [f"git push origin {head} {branch}"]
        if adopt
        else [
            f"git push origin {branch} {branch}:{pr}",
            f"gh pr create --base {head} --head {pr} --title 'ctx import {name}'"
            + (f" --body-file {report_file}" if report_file else ""),
        ]
        if commit
        else []
    )
    notes = list(res.notes)
    behind = (
        f"could not reach origin to fetch {branch} ({begin.unreached}), so this snapshot continues from the local "
        f"branch, which may be behind origin's: if it is, run ctx import {name} again once origin can be reached"
        if begin.unreached
        else None
    )
    if behind:
        notes.insert(0, behind)
    if squash:
        notes.append(
            f"{head} has {name}'s import but no snapshot of {branch} as an ancestor: an import pull request was "
            "squashed or rebased, so git will offer conflicts resolved before again. Merge import pull requests "
            f"with a merge commit, and record the snapshot that was squashed in as merged: git merge -s ours "
            f"<that snapshot> (the last is {(begin.tip or '')[:7]})"
        )
    body = (
        sn.report(
            name,
            branch,
            commit,
            begin.parent,
            changes,
            clash,
            res.skipped,
            head,
            warning=behind,
        )
        if commit
        else ""
    )
    if report_file and commit:
        report_file.write_text(body, encoding="utf-8")
    failed = (
        f"{len(res.conflicts)} document(s) not imported: their page is taken (see skipped, reason conflict)"
        if res.conflicts
        else None
    )
    if as_json:
        click.echo(
            output.envelope(
                command,
                not failed,
                **({"error": failed} if failed else {}),
                source=name,
                imported=res.imported,
                skipped=res.skipped,
                defaulted=res.defaulted,
                notes=notes,
                todo=todo,
                uncovered=res.uncovered,
                renamed=res.renamed,
                snapshot={
                    "branch": branch,
                    "commit": commit,
                    "parent": begin.parent,
                    "from_origin": begin.from_origin,
                    "adopted": bool(adopt and commit),
                    "pr_branch": pr,
                    "changes": changes.as_json(),
                    "conflicts": clash,
                    "squashed": squash,
                    "may_be_behind_origin": bool(begin.unreached),
                },
                next=steps,
            )
        )
        if failed:
            raise SystemExit(output.EXIT_FINDINGS)
        return
    if not commit:
        click.echo(
            f"No change in {name} since the last snapshot ({(tip or '')[:7]} on {branch}): nothing committed."
        )
    else:
        click.echo(
            f"Committed the snapshot of {name}, {commit[:7]}, to {branch}: {changes.count()}."
        )
        for word, paths in (
            ("added", changes.added),
            ("changed", changes.changed),
            ("removed", changes.removed),
        ):
            click.echo("".join(f"  {word:8} {p}\n" for p in paths), nl=False)
        for m in changes.moved:
            click.echo(
                f"  moved    {m['from']} -> {m['path']}"
                + (" (and changed)" if m["changed"] else "")
            )
    for n in notes:
        click.echo(f"  note: {n}")
    _print_skipped(res.skipped, ctx_verbose)
    if todo:
        by_path: dict[str, list[str]] = {}
        for t in todo:
            by_path.setdefault(t["path"], []).append(t["detail"].split(":", 1)[0])
        click.echo(f"To fill in ({len(todo)}):")
        for path, fields in by_path.items():
            click.echo(f"  {path}: {', '.join(fields)}")
    if commit and adopt:
        click.echo(
            f"Adopted: {head} now records {branch} as merged (git merge -s ours), so the next import merges only "
            f"what the source changes after this. Next: {steps[0]}"
        )
    elif commit:
        if clash is None:
            click.echo(
                "Could not tell which pages will conflict: that needs git 2.38 or later (git merge-tree)."
            )
        elif clash:
            click.echo(
                f"{len(clash)} page(s) will conflict when merged into {head}: {', '.join(clash)}"
            )
        if report_file:
            click.echo(f"Wrote the pull request's body to {report_file}.")
        click.echo(
            "Next:\n"
            + "".join(f"  {s}\n" for s in steps)
            + "  merge it with a merge commit, not squash or rebase"
        )
        click.echo(
            f'The pull request has a branch of its own, {pr}: GitHub\'s "Resolve conflicts" merges {head} into the '
            f"pull request's branch, and that must never land on {branch}, which holds only what the source says."
        )
        if changes.added:
            click.echo(OWNERS_FROM_CODEOWNERS)
    if failed:
        click.echo(
            f"note: {len(res.conflicts)} document(s) not imported: their page is taken (skipped, conflict, above). "
            "Merge each into the page that is there by hand, or --rename-on-conflict imports it beside it."
        )
        raise SystemExit(output.EXIT_FINDINGS)


def _import_overlaps(repo_path: Path, root: str, written: Collection[str]) -> list[Any]:
    """Pairs of pages of one kind covering the same tables (OVL001) where an import just wrote one of the two. Listed
    even where the repo does not select the rule, but not where ctx.yaml `rules: ignore` names it, nor where the page
    `ctx check` would report it on (the later of the two by path) has it in ctx_ignore."""
    from datahub_context import overlap, ruleset
    from datahub_context.pages import Repo

    if not written:
        return []
    try:
        repo = Repo(repo_path, root=root)
        if "OVL001" in ruleset.resolve_or_default(repo.config())[0].ignored:
            return []
        pages = repo.pages(set(overlap.KINDS))
    except Exception:  # noqa: BLE001 - a ctx.yaml ctx cannot read: the note is a courtesy, ctx check reports it
        return []
    quiet = {
        p.path for p in pages if "OVL001" in map(str, p.fm.get("ctx_ignore") or [])
    }
    return [
        o
        for o in overlap.overlaps(pages)
        if (o.path in written or o.other in written) and o.path not in quiet
    ]


def _print_skipped(skipped: list[dict], verbose: bool) -> None:
    """Skipped files, grouped by why; the first few of each group unless --verbose."""
    from datahub_context import output

    if not skipped:
        return
    click.echo(f"Skipped {len(skipped)} file(s):")
    groups: dict[str, list[str]] = {}
    for s in skipped:
        reason = s["reason"]
        key = (
            reason.split(":", 1)[0]
            if reason.startswith(
                ("already imported", "unreadable", "frontmatter", "conflict")
            )
            else reason
        )
        groups.setdefault(key, []).append(
            s["path"]
            if key == reason
            else f"{s['path']} ({reason.split(':', 1)[1].strip()})"
        )
    for reason, paths in groups.items():
        click.echo(f"  {reason} ({len(paths)}):")
        shown = paths if verbose else paths[: output.SHOWN]
        for p in shown:
            click.echo(f"    {p}")
        if len(paths) > len(shown):
            click.echo(f"    ... and {len(paths) - len(shown)} more (--verbose)")


@import_.command("datahub")
@repo_opt
@root_opt
@env_opt
@click.option("--urn", "urns", multiple=True, help="Document to adopt. Repeatable.")
@click.option(
    "--from-map",
    is_flag=True,
    help="Adopt the documents the last `ctx reconcile` listed for adoption (kept outside the repo). Lists them "
    "and asks first.",
)
@click.option(
    "--match",
    "matches",
    multiple=True,
    help="With --from-map: only documents whose title or file holds this text, or matches it as a glob; any "
    "case. Repeatable.",
)
@click.option(
    "--domain",
    "domains",
    multiple=True,
    help="With --from-map: only documents in this DataHub domain (its URN, id or name). Repeatable.",
)
@click.option(
    "--yes", "-y", is_flag=True, help="Adopt what --from-map lists without asking."
)
@click.option(
    "--dry-run", is_flag=True, help="List what would be adopted; write nothing."
)
@click.option("--force", is_flag=True)
def import_datahub(
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    urns: tuple[str, ...],
    from_map: bool,
    matches: tuple[str, ...],
    domains: tuple[str, ...],
    yes: bool,
    dry_run: bool,
    force: bool,
) -> None:
    """Adopt DataHub-only documents (decisions, runbooks, norms, definitions) with a suggested domain.

    --from-map takes the list the last `ctx reconcile` wrote: every DataHub-only document on the tenant, other
    teams' included. It lists what it would adopt (title, file, suggested domain) and asks before writing; --yes
    skips the question, and without a terminal it lists them and stops (exit 2) unless --yes is given. Narrow the
    list with --match and --domain. Documents named with --urn are read by their URN and adopted as they are:
    one with no subtype, or one ctx has no page type for, as a Guide. Each one not adopted is named with why, and
    the command exits 1.

    \b
      ctx import datahub --from-map --dry-run          # the list, nothing written
      ctx import datahub --from-map --match churn --domain Analytics
      ctx import datahub --urn urn:li:document:abc
    """
    repo_path, root = _locate(repo_path, root)
    import yaml

    from datahub_context import output
    from datahub_context import reconcile as rc
    from datahub_context.importer import (
        import_datahub_docs,
        in_domain,
        name_matches,
        tenant_exists,
    )
    from datahub_context.pages import Repo

    if (matches or domains) and not from_map:
        raise click.UsageError("--match and --domain narrow --from-map's list")
    repo = Repo(repo_path, root=root)
    mapped: set[str] = set()
    if from_map:
        listed = rc.candidates_path(_repo_name(repo))
        if not listed.exists():
            raise click.UsageError(
                f"no adoption list at {listed}: run `ctx reconcile` first"
            )
        mapped = {
            a["urn"]
            for a in (yaml.safe_load(listed.read_text()) or {}).get("adopt") or []
        }
    wanted = set(urns) | mapped
    if not wanted:
        raise click.UsageError("give --urn or --from-map")
    dh = _datahub(datahubenv)
    # Each --urn is read by its URN: search may not have indexed a document made moments ago.
    docs: list[Any] = []
    not_found: dict[str, str] = {}
    for u in dict.fromkeys(urns):
        try:
            d = dh.document(u)
        except Exception as e:  # noqa: BLE001 - that document's reason, named below
            not_found[u] = f"could not be read from DataHub: {str(e)[:200]}"
            continue
        if d is None:
            not_found[u] = (
                "DataHub has no document with this URN, or the token may not read it"
            )
        else:
            docs.append(d)
    from_list = mapped - set(urns)
    if from_list:
        docs += [
            d
            for d in (dh.documents(domain=True) if domains else dh.documents())
            if d.urn in from_list and (not domains or in_domain(d.domain, domains))
        ]
    tables = _table_settings(repo)
    res = import_datahub_docs(
        docs,
        tenant_exists(dh, tables["platforms"], template=tables["template"]),
        dh.ui,
        repo.pages({"guide"}),
        keep_case=tables["keep_case"],
        as_guide=urns,
    )
    # Every --urn not adopted, with why: the command fails for it (exit 1).
    refused = {**not_found, **{u: w for u, w in res.not_adopted.items() if u in urns}}
    rows = [
        r
        for r in res.imported
        if r["urn"] in urns
        or not matches
        or any(
            name_matches(r["title"], m) or name_matches(r["path"], m) for m in matches
        )
    ]
    files = {r["path"]: res.files[r["path"]] for r in rows}
    # Each page keeps its document's URN, as `ctx reconcile` records an adopted one: deploy publishes onto it.
    id_map, map_notes = rc.record_adopted(
        rc.load_map(repo.read(rc.MAP_PATH)),
        {r["path"]: r["urn"] for r in rows},
        dh.ui,
        _repo_name(repo),
    )
    recorded = sum(
        ((id_map.get("pages") or {}).get(r["path"]) or {}).get("urn") == r["urn"]
        for r in rows
    )
    asking = from_map and not yes
    if dry_run or asking:
        narrowed = " (narrowed by --match/--domain)" if matches or domains else ""
        of = (
            f" of {len(mapped)} the last ctx reconcile listed{narrowed}"
            if from_map
            else ""
        )
        click.echo(f"Would adopt {len(rows)} document(s){of}" + (":" if rows else "."))
        _adoption_rows(rows)
        for n in res.notes:
            click.echo(f"  note: {n}")
        _not_adopted(refused)
    if not rows and (dry_run or asking):
        if refused:
            raise SystemExit(output.EXIT_FINDINGS)
        return
    if dry_run:
        if recorded:
            click.echo(
                f"Would record {recorded} in {rc.MAP_PATH} (identity: adopted), so deploy publishes "
                f"{'it onto its DataHub document' if recorded == 1 else 'each onto its DataHub document'} "
                "instead of beside it."
            )
        for n in map_notes:
            click.echo(f"  note: {n}")
        click.echo("Nothing written (--dry-run).")
        if refused:
            raise SystemExit(output.EXIT_FINDINGS)
        return
    if asking:
        if not _interactive():
            click.echo(
                f"error: not adopted: --from-map lists every DataHub-only document, other teams' included. Rerun "
                f"with --yes to adopt these {len(rows)}, or narrow the list with --match, --domain or --urn.",
                err=True,
            )
            raise SystemExit(output.EXIT_USAGE)
        if not click.confirm(f"Adopt these {len(rows)} document(s)?", default=False):
            click.echo("Nothing adopted.")
            return
    _write_files(repo_path, root, files, force)
    written = dict(files)
    if recorded:
        _write_files(repo_path, root, {rc.MAP_PATH: rc.dump_map(id_map)}, True)
        written[rc.MAP_PATH] = ""
    staged = _stage(repo_path, root, written)
    click.echo(f"Adopted {len(files)} document(s) of {len(wanted)} requested.")
    if recorded:
        click.echo(
            f"Recorded {recorded} in {rc.MAP_PATH} (identity: adopted), so deploy publishes "
            f"{'it onto its DataHub document' if recorded == 1 else 'each onto its DataHub document'} "
            "instead of beside it."
        )
    _say_staged(staged)
    if not asking:
        _adoption_rows(rows)
        for n in res.notes:
            click.echo(f"  note: {n}")
        _not_adopted(refused)
    for n in map_notes:
        click.echo(f"  note: {n}")
    if refused:
        raise SystemExit(output.EXIT_FINDINGS)


def _not_adopted(refused: dict[str, str]) -> None:
    """One line per document asked for by URN and not adopted, with why."""
    for urn, why in refused.items():
        click.echo(f"error: not adopted: {urn}: {why}", err=True)


def _interactive() -> bool:
    """Whether a person can answer a question: stdin and stdout are a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _adoption_rows(rows: list[dict]) -> None:
    for r in rows:
        where = (
            f"  DataHub domain: {r['datahub_domain']}"
            if r.get("datahub_domain")
            else ""
        )
        domain = str(r.get("suggested_domain") or "none").removeprefix("domain:")
        click.echo(f"  {r['title']}  {r['path']}  suggested domain: {domain}{where}")


@import_.command("evals")
@repo_opt
@root_opt
@env_opt
@click.option(
    "--urn",
    "urns",
    multiple=True,
    help="Import this eval (its DataHub URN). Repeatable.",
)
@click.option(
    "--match",
    "matches",
    multiple=True,
    help="Import evals whose name holds this text, or matches it as a glob (`churn*`); any case. Repeatable.",
)
@click.option(
    "--domain",
    "domains",
    multiple=True,
    help="Import evals in this DataHub domain: its URN, id or name. Repeatable.",
)
@click.option(
    "--agent", help="Import evals of this agent (its URN); DataHub filters them."
)
@click.option(
    "--type",
    "eval_type",
    type=click.Choice(["metadata", "sql"], case_sensitive=False),
    help="Import evals of this type; DataHub filters them.",
)
@click.option(
    "--dry-run", is_flag=True, help="List what would be imported; write nothing."
)
@click.option("--force", is_flag=True)
@click.option(
    "--from",
    "from_dir",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Read eval files (YAML or JSON, one eval each) from this folder and its subfolders instead of DataHub.",
)
@click.option(
    "--map",
    "map_file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="With --from: a YAML map saying where each part of a file is (question, definition, judges, "
    "judge_names, name). Without it, each file is a DataHub eval definition.",
)
@click.option(
    "--prefer",
    type=click.Choice(["datahub", "file"]),
    help="With --from: which wins when a file and DataHub's copy of its eval differ.",
)
@click.option(
    "--only-datahub",
    is_flag=True,
    help="With --from: skip files whose eval DataHub does not hold.",
)
@json_opt
def import_evals_cmd(
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    urns: tuple[str, ...],
    matches: tuple[str, ...],
    domains: tuple[str, ...],
    agent: str | None,
    eval_type: str | None,
    dry_run: bool,
    force: bool,
    from_dir: Path | None,
    map_file: Path | None,
    prefer: str | None,
    only_datahub: bool,
    as_json: bool,
) -> None:
    """The tenant's evals into shared/evals, each with the tables it covers and a suggested domain.

    Every eval on the tenant, unless filters narrow it: on a tenant other teams share, take only your own. Filters
    of different kinds all apply; one given twice keeps either value. Each imported eval is listed with its file.
    An eval the repo already has (its provenance.datahub), wherever a domain moved it, is skipped and listed: the
    repo owns it now, --force included. A new one gets a name no eval in the repo has.

    \b
      ctx import evals --dry-run                       # what would be imported; nothing written
      ctx import evals --match churn --match 'retention*'
      ctx import evals --domain Analytics --type sql
      ctx import evals --urn urn:li:eval:abc --urn urn:li:eval:def
      ctx import evals --from ../team-evals --map evals.map.yaml --dry-run
    """
    repo_path, root = _locate(repo_path, root)
    if from_dir is None:
        given = [
            f
            for f, v in (
                ("--map", map_file),
                ("--prefer", prefer),
                ("--only-datahub", only_datahub),
            )
            if v
        ]
        if given:
            raise click.UsageError(f"{', '.join(given)}: only with --from")
    else:
        given = [f for f, v in (("--domain", domains), ("--agent", agent)) if v]
        if given:
            raise click.UsageError(
                f"{', '.join(given)}: not with --from (DataHub filters them)"
            )
        _import_evals_from(
            repo_path,
            root,
            datahubenv,
            from_dir,
            map_file,
            prefer,
            only_datahub,
            urns,
            matches,
            eval_type,
            dry_run,
            force,
            as_json,
        )
        return
    from datahub_context.importer import import_evals, select_evals
    from datahub_context.pages import Repo

    repo = Repo(repo_path, root=root)
    tables = _table_settings(repo)
    server = {
        k: v
        for k, v in {
            "agent": agent,
            "eval_type": eval_type.upper() if eval_type else None,
            "domain": bool(domains) or None,
        }.items()
        if v
    }
    try:
        listed = _datahub(datahubenv).evals(**server)
    except Exception as e:  # noqa: BLE001 - under --json, any failure reading DataHub is an envelope
        if not as_json:
            raise
        from datahub_context import output

        click.echo(output.envelope("import evals", False, error=str(e), next=[]))
        raise SystemExit(output.EXIT_ENV) from e
    chosen = select_evals(listed, urns, matches, domains)
    filtered = bool(server or urns or matches)
    narrowed = [f for f, v in (("--agent", agent), ("--type", eval_type)) if v]
    for u in [u for u in urns if u not in {e.get("urn") for e in listed}]:
        where = (
            f"among the evals {' and '.join(narrowed)} let through"
            if narrowed
            else "on the tenant"
        )
        click.echo(f"warning: no eval {u} {where}", err=True)
    res = import_evals(
        chosen,
        repo.pages({"guide"}),
        dialect=tables["dialect"],
        keep_case=tables["keep_case"],
        existing=[(p.path, p.fm) for p in repo.pages({"eval"})],
        taken=[f for f in repo.files() if f.startswith("shared/evals/")],
        table_template=tables["template"],
        domains=list(repo.config().get("domains") or {}),
    )
    clash = None if force else _clash(repo_path, root, res.files)
    if clash and not dry_run and as_json:
        from datahub_context import output

        click.echo(output.envelope("import evals", False, error=clash, next=[]))
        raise SystemExit(output.EXIT_FINDINGS)
    cfg_unstaged = _unstaged(repo_path, root, "ctx.yaml")
    if not dry_run:
        _write_files(repo_path, root, res.files, force)
    # §7.3.3: the deploy publishes what was imported, unless the datahub target says otherwise.
    from datahub_context.migrate import evals_on

    # A run that would stop on a clash writes nothing, ctx.yaml included.
    turned_on = (
        bool(res.imported)
        and not clash
        and evals_on(repo_path, root, write=not dry_run)
    )
    staged = (
        _Staged()
        if dry_run
        else _stage(
            repo_path,
            root,
            [*res.files, *(["ctx.yaml"] if turned_on else [])],
            held=["ctx.yaml"] if turned_on and cfg_unstaged else [],
        )
    )
    if as_json:
        from datahub_context import output

        click.echo(
            output.envelope(
                "import evals",
                True,
                imported=[
                    {k: i.get(k) for k in ("name", "path", "urn", "source")}
                    for i in res.imported
                ],
                skipped=[
                    {"name": i["name"], "path": i.get("path"), "why": i["why"]}
                    for i in [*res.skipped, *res.not_imported]
                ],
                differences=[],
                evals_turned_on=turned_on,
                dry_run=dry_run,
                staged=staged.count,
                staging_notes=staged.notes,
                next=[],
            )
        )
        return
    of = (
        f" of {len(listed)} {'listed' if server else 'on the tenant'}"
        if filtered
        else ""
    )
    verb = "Would import" if dry_run else "Imported"
    click.echo(
        f"{verb} {len(res.imported)} eval(s){of}" + (":" if res.imported else ".")
    )
    for i in res.imported:
        domain = _suggested(i)
        click.echo(
            f"  {i['name']}  {i['path']}  covers {i['covers']}  suggested domain: {domain}"
        )
    if res.skipped:
        click.echo(f"Already in the repo, skipped ({len(res.skipped)}):")
        for i in res.skipped:
            click.echo(f"  {i['name']}  {i['path']}")
    if res.not_imported:
        click.echo(f"Not imported ({len(res.not_imported)}):")
        for i in res.not_imported:
            click.echo(f"  {i['name']}  {i['urn']}: {i['why']}")
    if turned_on:
        click.echo(
            f"{'Would turn' if dry_run else 'Turned'} evals on (evals: true on the datahub target in ctx.yaml): "
            "ctx deploy publishes the imported evals"
        )
    _say_staged(staged)
    if dry_run:
        if clash:
            click.echo(f"The run would stop: {clash}.")
        click.echo("Nothing written (--dry-run).")
    if not filtered and len(res.imported) > EVAL_IMPORT_HINT:
        click.echo(
            "hint: that is every eval on the tenant. To take only your team's, narrow with --match, --urn, "
            "--domain, --agent or --type (--dry-run lists without writing)."
        )


def _import_evals_from(
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    folder: Path,
    map_file: Path | None,
    prefer: str | None,
    only_datahub: bool,
    urns: tuple[str, ...],
    matches: tuple[str, ...],
    eval_type: str | None,
    dry_run: bool,
    force: bool,
    as_json: bool,
) -> None:
    """`ctx import evals --from` (§7.3.4): each file's DataHub eval definition, found through the map, converted as
    an eval read from DataHub; what the map and the definition do not consume goes to `extra`."""
    from datahub_context import eval_files as ef
    from datahub_context import output
    from datahub_context.importer import import_evals, name_matches
    from datahub_context.migrate import evals_on
    from datahub_context.pages import Repo

    def warn(text: str) -> None:
        click.echo(f"warning: {text}", err=True)

    def fail(code: int, error: str) -> NoReturn:
        if not as_json:
            if code == output.EXIT_USAGE:
                raise click.UsageError(error)
            raise click.ClickException(error)
        click.echo(output.envelope("import evals", False, error=error, next=[]))
        raise SystemExit(code)

    try:
        emap = ef.load_map(map_file) if map_file else None
    except ef.MapError as e:
        fail(output.EXIT_USAGE, str(e))
    repo = Repo(repo_path, root=root)
    tables = _table_settings(repo)
    found, skipped = ef.scan(folder, emap)
    source = ef.source_of(folder)
    existing = [(p.path, p.fm) for p in repo.pages({"eval"})]
    by_urn: dict[str, str] = {}
    by_source: dict[str, str] = {}
    for path, fm in existing:
        prov = fm.get("provenance") or {}
        if isinstance(prov.get("datahub"), str):
            by_urn.setdefault(prov["datahub"], path)
        if isinstance(prov.get("source"), str):
            by_source.setdefault(ef.without_commit(prov["source"]), path)

    def skip(f: ef.EvalFile, why: str) -> None:
        skipped.append(
            {"name": f.record.get("name") or f.stem, "path": f.path, "why": why}
        )

    chosen: list[ef.EvalFile] = []
    first_with: dict[str, str] = {}  # URN -> the first file (path order) that names it
    for f in found:
        src = source(f.path)
        mine = by_urn.get(f.urn or "") or by_source.get(ef.without_commit(src))
        if mine:
            skip(f, f"already in the repo ({mine})")
        elif urns and f.urn not in urns:
            continue
        elif matches and not any(
            name_matches(n, m)
            for m in matches
            for n in (f.record.get("name") or "", f.stem)
        ):
            continue
        elif (
            eval_type
            and str(f.record.get("evalType") or "SQL").upper() != eval_type.upper()
        ):
            continue
        elif only_datahub and not f.urn:
            skip(f, "no DataHub eval (--only-datahub)")
        elif f.urn and f.urn in first_with:
            skip(f, f"same DataHub eval as {first_with[f.urn]}")
        else:
            if f.urn:
                first_with[f.urn] = f.path
            chosen.append(f)

    held: dict[str, dict] | None = None
    dh = None
    unreadable: Exception | None = (
        None  # the first failed read by URN; later files skip the read
    )
    if any(f.urn for f in chosen):
        try:
            dh = _datahub(datahubenv)
        except RuntimeError as e:
            warn(
                f"{e} The import compares nothing with DataHub: a file with a urn that leaves out its name, "
                "description or evalType is skipped (DataHub holds them), and every other file is imported as written."
            )
        else:
            try:
                held = {e["urn"]: e for e in dh.evals()}
            except Exception as e:  # noqa: BLE001 - any failure reading DataHub ends the run, as an envelope too
                fail(output.EXIT_ENV, f"reading DataHub's evals failed: {e}")

    records: list[dict] = []
    differences: list[dict] = []
    for f in chosen:
        record = dict(f.record)
        names = list(f.names)
        theirs = None
        unchecked = held is None
        if f.urn and held is not None:
            theirs = held.get(f.urn)
            if theirs is None and dh is not None:
                # listEvals is search-backed and can lag an eval created moments ago: read it by URN before
                # deciding DataHub doesn't hold it, since dropping the URN makes the next deploy create a duplicate.
                if unreadable is None:
                    try:
                        theirs = dh.eval(f.urn)
                    except Exception as e:  # noqa: BLE001 - an unreadable eval keeps its URN rather than lose it
                        unreadable = e
                if unreadable is not None:
                    hint = (
                        " (reading an eval by URN needs the Manage Evals privilege)"
                        if "unauthorized" in str(unreadable).lower()
                        else ""
                    )
                    warn(
                        f"{f.path}: could not read {f.urn} from DataHub ({unreadable}){hint}, so its URN is kept and "
                        "the file is imported as if DataHub were unreachable"
                    )
                    unchecked = True
        if f.urn and unchecked:
            # Without DataHub, a field the file leaves out would overwrite DataHub's on the first deploy.
            missing = [
                k
                for k, given in (
                    ("name", f.named),
                    ("description", bool(record.get("description"))),
                    ("evalType", bool(record.get("evalType"))),
                )
                if not given
            ]
            if missing:
                skip(
                    f,
                    f"needs DataHub to read its {', '.join(missing)} (a deploy would overwrite them)",
                )
                continue
        if f.urn and not unchecked:
            if theirs is None:
                if only_datahub:
                    skip(f, f"DataHub does not hold {f.urn} (--only-datahub)")
                    continue
                warn(
                    f"{f.path}: DataHub does not hold {f.urn}; the eval is imported to live only in the repo"
                )
                record["urn"] = None
            else:
                record = ef.filled(record, theirs)
                fields = ef.differences(record, theirs)
                if fields:
                    diff: dict[str, Any] = {
                        "path": f.path,
                        "urn": f.urn,
                        "fields": fields,
                        "settled": prefer,
                        # Field by field, the file's value and DataHub's, so a person can choose --prefer.
                        "diff": ef.field_diffs(record, theirs, fields),
                    }
                    differences.append(diff)
                    if not prefer:
                        continue
                    if prefer == "datahub":
                        record, names, diff["replaced"] = ef.prefer_datahub(
                            record, names, theirs
                        )
        # A file that gives no name, for an eval DataHub doesn't hold, has none to keep: the deploy names it by its
        # id as words, as it does an eval `ctx new eval` wrote (§5.6).
        named = bool(record.get("name"))
        record["name"] = record.get("name") or f.stem
        record["ctx"] = {
            "named": named,
            "slug": f.stem,
            "names": names,
            "extra": f.extra,
            "source": source(f.path),
            "path": f.path,
        }
        records.append(record)
    unsettled = [d for d in differences if not d["settled"]]

    res = import_evals(
        records,
        repo.pages({"guide"}),
        dialect=tables["dialect"],
        keep_case=tables["keep_case"],
        existing=existing,
        taken=[f for f in repo.files() if f.startswith("shared/evals/")],
        table_template=tables["template"],
        domains=list(repo.config().get("domains") or {}),
    )
    skipped += [
        {"name": i["name"], "path": i.get("path"), "why": i["why"]}
        for i in res.not_imported
    ]
    clash = None if force else _clash(repo_path, root, res.files)
    if clash and not dry_run:
        fail(output.EXIT_FINDINGS, clash)
    cfg_unstaged = _unstaged(repo_path, root, "ctx.yaml")
    if not dry_run:
        _write_files(repo_path, root, res.files, force)
    # A run that would stop on a clash writes nothing, ctx.yaml included.
    turned_on = (
        bool(res.imported)
        and not clash
        and evals_on(repo_path, root, write=not dry_run)
    )
    staged = (
        _Staged()
        if dry_run
        else _stage(
            repo_path,
            root,
            [*res.files, *(["ctx.yaml"] if turned_on else [])],
            held=["ctx.yaml"] if turned_on and cfg_unstaged else [],
        )
    )
    if as_json:
        click.echo(
            output.envelope(
                "import evals",
                not unsettled,
                imported=[
                    {k: i.get(k) for k in ("name", "path", "urn", "source")}
                    for i in res.imported
                ],
                skipped=skipped,
                differences=differences,
                evals_turned_on=turned_on,
                dry_run=dry_run,
                staged=staged.count,
                staging_notes=staged.notes,
                next=[],
            )
        )
    else:
        verb = "Would import" if dry_run else "Imported"
        click.echo(
            f"{verb} {len(res.imported)} eval(s) from {folder}"
            + (":" if res.imported else ".")
        )
        for i in res.imported:
            domain = _suggested(i)
            click.echo(
                f"  {i['name']}  {i['path']}  {i['answers']} accepted answer(s), {i['judges']} judge item(s), "
                f"covers {i['covers']}, suggested domain: {domain}"
            )
            if i["extra"]:
                click.echo(f"    to extra: {', '.join(i['extra'])}")
        if skipped:
            click.echo(f"Skipped ({len(skipped)}):")
            for s in skipped:
                click.echo(f"  {s['path']}: {s['why']}")
        settled = [d for d in differences if d["settled"]]
        if settled:
            click.echo(f"Settled with --prefer {prefer} ({len(settled)}):")
        for d in settled:
            click.echo(
                f"  {d['path']}  {d['urn']}: differs from DataHub's eval in {', '.join(d['fields'])}"
            )
            for r in d.get("replaced") or []:
                # Both values, each named: the file's (replaced) first, then DataHub's (kept).
                for whose, value in (
                    ("the file's, replaced", r["file"]),
                    ("DataHub's, kept", r.get("datahub")),
                ):
                    text = json.dumps(value, ensure_ascii=False)
                    click.echo(
                        f"    {r['field']}, {whose}: "
                        + (text if len(text) <= 200 else text[:197] + "...")
                    )
        if unsettled:
            click.echo(
                f"Held back: {len(unsettled)} eval(s) differ from DataHub's (edited in DataHub since the file was "
                "written). Run again with --prefer datahub to keep DataHub's version, or --prefer file to keep "
                "the file's:"
            )
            for d in unsettled:
                click.echo(f"  {d['path']}  {d['urn']}: {', '.join(d['fields'])}")
                for field, lines in d["diff"].items():
                    click.echo(f"    {field}:")
                    for line in lines:
                        click.echo(f"      {line}")
        if turned_on:
            click.echo(
                f"{'Would turn' if dry_run else 'Turned'} evals on (evals: true on the datahub target in ctx.yaml): "
                "ctx deploy publishes the imported evals"
            )
        _say_staged(staged)
        if dry_run:
            if clash:
                click.echo(f"The run would stop: {clash}.")
            click.echo("Nothing written (--dry-run).")
    if unsettled:
        raise SystemExit(output.EXIT_FINDINGS)


def _suggested(imported: dict) -> str:
    """An imported eval's suggested domain, or `none (<why>)`."""
    domain = imported.get("suggested_domain")
    if domain:
        return str(domain).removeprefix("domain:")
    why = imported.get("suggested_reason")
    return f"none ({why})" if why else "none"


# What `ctx import guides` says of owners: a page names none, so the deploy takes CODEOWNERS' (SPEC §7.8).
OWNERS_FROM_CODEOWNERS = (
    "Owners: from CODEOWNERS. ctx deploy gives a page with no `owners:` the owners CODEOWNERS names for its "
    "path, as DataHub users and groups; add `owners:` to a page to name others."
)
# `ctx import evals` with no filter suggests them past this many evals.
EVAL_IMPORT_HINT = 10


def _locate(repo_path: Path, root: str) -> tuple[Path, str]:
    """(git top level, context root inside it), from anywhere inside the repo.

    Without --root, walk up from the directory to the first ctx.yaml (or context/ctx.yaml, an embedded repo).
    Paths everywhere are then relative to the context root, whichever directory ctx ran from."""
    start = repo_path.resolve()
    if root:
        ctx_dir = start / root
    else:
        found = None
        for d in (start, *start.parents):
            if (d / "ctx.yaml").exists():
                found = d
                break
            if (d / "context" / "ctx.yaml").exists():
                found = d / "context"
                break
        if found is None:
            return start, ""
        ctx_dir = found
    try:
        top = Path(
            subprocess.run(
                ["git", "-C", str(ctx_dir), "rev-parse", "--show-toplevel"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        ).resolve()
    except (subprocess.CalledProcessError, FileNotFoundError):
        return ctx_dir, ""
    rel = ctx_dir.resolve().relative_to(top).as_posix()
    return top, "" if rel == "." else rel


def _rules(cfg: dict[str, Any]) -> Any:
    """The repo's rules (ctx.yaml `rules:`); a block ctx cannot apply is a usage error."""
    from datahub_context import ruleset

    try:
        rules = ruleset.resolve(cfg)
    except ruleset.RulesConfigError as e:
        raise click.UsageError(f"ctx.yaml {e}") from None
    if rules.unknown:
        click.echo(
            f"warning: ctx.yaml rules names {', '.join(rules.unknown)}: not a ctx rule (a plugin's, or a typo; "
            "ctx explain rules lists them)",
            err=True,
        )
    return rules


def _rule_checks(checks: list[Any], rules: Any) -> list[Any]:
    """Each check's findings, as the repo's rules report them."""
    from datahub_context import ruleset

    for c in checks:
        c.findings = ruleset.apply(c.findings, rules)
    return checks


@dataclass
class _Static:
    repo: Any
    pages: list[Any]
    changed: list[str]
    base: str | None
    found: list[Any]
    ignored: list[Any]
    fixed: list[str]
    rules: Any = None

    @property
    def errors(self) -> int:
        return sum(f.level == "error" for f in self.found)


def _static(
    repo_path: Path,
    root: str,
    ref: str | None,
    base: str | None,
    *,
    fix_moves: bool = False,
) -> _Static:
    """The static checks `ctx check` runs, and `ctx test` runs first: the open standards, the profile, references,
    the change's shape, moved pages, and the plugins' check-stage checks. Offline."""
    from datahub_context import reconcile as rc
    from datahub_context import ruleset, standards
    from datahub_context.answer.command import run_checks
    from datahub_context.lint import Finding, mixed_change, other_kind_findings
    from datahub_context.lint import lint as run_lint
    from datahub_context.pages import Repo
    from datahub_context.status import _base, _changed

    repo = Repo(repo_path, ref=ref, root=root)
    pages = repo.pages()
    # As CI does: the change since where the branch started, uncommitted files included.
    base = base or _base(repo)
    changed = (repo.changed(base) if ref else _changed(repo, base)) if base else []
    fixed: list[str] = []
    moved = rc.moves(repo, base, _github_repo(repo)) if base else []
    if fix_moves and moved:
        _write_files(repo_path, root, {rc.MAP_PATH: rc.apply_moves(repo, moved)}, True)
        fixed.append(rc.MAP_PATH)
        moved = []
    extra = run_checks(
        "check",
        repo_path,
        root,
        head=ref,
        base=base,
        warn=lambda m: click.echo(m, err=True),
    )
    for c in extra:
        if c.skipped:
            click.echo(f"{c.name}: not checked: {c.skipped}", err=True)
    found = (
        [f for c in extra for f in c.findings]
        + standards.findings(repo)
        + run_lint(pages, config=repo.config(), placement=_placement(repo))
        + other_kind_findings(repo.other_kinds())
        + mixed_change(
            changed,
            repo.change_kind(base),
            repo.change_scope(base),
            repo.sql_owners(base),
        )
        + [
            Finding(
                m.new,
                "warning",
                f"moved from {m.old}: it keeps its DataHub document only through .ctx/datahub.yaml; "
                "ctx check --fix carries the entry over",
                rule="IDN001",
            )
            for m in moved
        ]
    )
    # The repo's rules decide what is reported (ctx.yaml `rules:`); a page may also silence a rule for itself:
    # `ctx_ignore: [WRD001]` in its frontmatter.
    rules = _rules(repo.config())
    found = ruleset.apply(found, rules)
    ignores = {p.path: set(map(str, p.fm.get("ctx_ignore") or [])) for p in pages}
    ignored = [f for f in found if f.rule in ignores.get(f.path, ())]
    found = [f for f in found if f not in ignored]
    return _Static(repo, pages, changed, base, found, ignored, fixed, rules)


@main.command(short_help="Static checks after every edit (offline, under a second)")
@click.argument("paths", nargs=-1)
@repo_opt
@root_opt
@click.option(
    "--ref", help="Check the files at this git ref instead of the working tree."
)
@click.option(
    "--base",
    help="Check the change since this ref (default: where your branch left the default branch).",
)
@click.option(
    "--changed",
    "only_changed",
    is_flag=True,
    help="Report only on files your branch changed.",
)
@click.option(
    "--fix",
    is_flag=True,
    help="Apply the safe fixes across the whole repo (index.md listings; `domain: domain:<d>` in each page under a "
    "declared domain's folder that has no `domain` key, as ctx upgrade writes it, so the next deploy republishes "
    "those pages), then check the whole repo again.",
)
@click.option(
    "--move",
    is_flag=True,
    help="With --fix: move each page named in PATHS that is outside its type's folder (LAY001) into it, keeping "
    "its DataHub document. Only the pages named; nothing else moves.",
)
@click.option("--strict", is_flag=True, help="Fail on warnings too.")
@json_opt
@click.option("-v", "--verbose", is_flag=True, help="List every path in each group.")
@click.option("-q", "--quiet", is_flag=True, help="One line per rule.")
def check(
    paths: tuple[str, ...],
    repo_path: Path,
    root: str,
    ref: str | None,
    base: str | None,
    only_changed: bool,
    fix: bool,
    move: bool,
    strict: bool,
    as_json: bool,
    verbose: bool,
    quiet: bool,
) -> None:
    """Static checks, offline and fast: the open standards (OKF, Apache Ossie, RDF), the profile schemas,
    references, eval anchoring, and, where the repo selects them, wording and edits to the evals that grade a change.

    Run it after every edit. Give PATHS to report on those files or folders only (with --fix, the report covers
    the whole repo: what a plain `ctx check` would now say).
    """
    from datahub_context import output
    from datahub_context.lint import entangled
    from datahub_context.migrate import (
        write_domains,
        write_eval_headers,
        write_indexes,
    )

    repo_path, root = _locate(repo_path, root)
    fixed: list[str] = []
    relocated: dict[str, str] = {}
    unmoved: dict[str, str] = {}
    in_place: list[str] = []
    if move and not fix:
        raise click.UsageError(
            "--move is part of --fix: ctx check --fix --move <page>..."
        )
    named = [
        x for x in paths if x.strip().removeprefix("./").strip("/") not in ("", ".")
    ]
    if move and not named:
        raise click.UsageError(
            "--move moves only the pages you name: ctx check --fix --move <page>..."
        )
    if fix:
        if ref:
            raise click.UsageError(
                "--fix edits the working tree; it cannot be combined with --ref"
            )
        base_dir = repo_path / root if root else repo_path
        # Pages first: the index.md listings are written for where they now are.
        if move:
            relocated, unmoved, in_place, fixed = _move_pages(repo_path, root, named)
        # A page moved into a domain's folder says its domain, as ctx upgrade would write it.
        fixed += write_domains(base_dir)
        # The eval header (EVL007) only where the repo runs the rule: a fix for a rule it did not choose would
        # rewrite every eval.
        cfg = Repo(repo_path, root=root).config()
        if ruleset.resolve_or_default(cfg)[0].runs("EVL007"):
            fixed += write_eval_headers(base_dir)[0]
        fixed += write_indexes(base_dir)
    st = _static(repo_path, root, ref, base, fix_moves=fix)
    repo, pages, changed, base = st.repo, st.pages, st.changed, st.base
    fixed += st.fixed
    found, ignored = st.found, st.ignored
    # After --fix the summary is what a plain `ctx check` would now say: what is left anywhere, not only in PATHS.
    if paths and not fix:
        wanted = tuple(x.strip("/") for x in paths)
        found = [f for f in found if f.path.startswith(wanted)]
    if only_changed:
        found = [f for f in found if f.path in changed]
    output.locate(found, repo.read)
    errors = sum(f.level == "error" for f in found)
    warnings = len(found) - errors
    steps = output.next_steps(found)
    failed = bool(errors or (strict and warnings) or unmoved)
    evals = sum(p.kind == "eval" for p in pages)
    metrics, models = _ossie_counts(repo, pages)
    contracts = _contracts(repo)
    # A scoped run counts the contracts it checked, as it does the pages.
    if paths and not fix:
        contracts = [c for c in contracts if c.startswith(wanted)]
    if only_changed:
        contracts = [c for c in contracts if c in changed]
    # Local, as every command here imports deploy: a large module that most commands never use.
    from datahub_context import deploy as dp

    # Not findings: a new repo has both until its teams write the starters and name real teams. Only the files
    # named as init names the starters are read, so a large repo is not read twice.
    held = dp.placeholders(repo, named=starters.FILES)
    owners_file, owner_rules = codeowners.load(repo)
    mapped = codeowners.mapping(repo.config())
    placeholder_teams = sorted(
        {
            o
            for *_, owners in owner_rules
            for o in owners
            if codeowners.placeholder_entry(o) and o.casefold() not in mapped
        }
    )
    todo: list[dict] = []
    if any(f.rule == "CHG001" for f in found):
        pairs = entangled(
            changed,
            repo.change_kind(base),
            repo.change_scope(base),
            repo.sql_owners(base),
        )
        todo.append(
            {
                "kind": "review",
                "path": None,
                "detail": "this change edits existing evals and the context they grade: say in the PR why each "
                "eval changed, or move the eval edits to their own PR",
                "eval_files": [e for e, _ in pairs],
                "context_files": sorted({c for _, cs in pairs for c in cs}),
            }
        )
    if as_json:
        click.echo(
            output.envelope(
                "check",
                not failed,
                summary={
                    "pages": len(pages) - evals,
                    "metrics": metrics,
                    "semantic_models": models,
                    "skills": len(repo.skill_roots()),
                    "contracts": len(contracts),
                    "evals": evals,
                    "errors": errors,
                    "warnings": warnings,
                    "ignored": len(ignored),
                },
                rules={
                    "source": st.rules.source,
                    "presets": list(st.rules.presets),
                    "active": len(st.rules.active),
                },
                fixed=fixed,
                moved=[{"from": a, "to": b} for a, b in relocated.items()],
                not_moved=[{"path": a, "reason": b} for a, b in unmoved.items()],
                in_place=in_place,
                findings=[output.finding_json(f) for f in found],
                held_back=held,
                codeowners_placeholders=placeholder_teams,
                todo=todo,
                next=steps,
            )
        )
    else:
        for t in todo:
            click.echo(f"todo: {t['detail']}")
            click.echo("  PR 1 (evals): " + " ".join(map(str, t["eval_files"] or [])))
            click.echo(
                "  PR 2 (context): " + " ".join(map(str, t["context_files"] or []))
            )
        for old, new in relocated.items():
            click.echo(f"moved {old} -> {new}")
        for old, why in unmoved.items():
            click.echo(f"not moved {old}: {why}")
        for path in in_place:
            click.echo(f"{path}: already in its type's folder")
        for path in fixed:
            click.echo(f"fixed {path}")
        output.print_findings(found, verbose=verbose, quiet=quiet)
        output.print_summary(
            len(pages) - evals,
            evals,
            errors,
            warnings,
            steps,
            len(ignored),
            metrics=metrics,
            models=models,
            skills=len(repo.skill_roots()),
            contracts=len(contracts),
        )
        # About the whole repo, not the files checked: left out of a scoped or quiet run.
        whole_repo = not (paths or only_changed or quiet)
        if held and whole_repo:
            # Deploy publishes one a person certified in DataHub anyway; ctx check does not read DataHub.
            # The summary's count is of the pages ctx checks by type; a domain or gotchas page is not one of them.
            k = len(held)
            click.echo(
                f"note: on deploy, {k} starter {'page' if k == 1 else 'pages'} (domain and gotchas pages, "
                f"not in the count above) {'is' if k == 1 else 'are'} {_held_stubs(held, shown=5)}"
            )
        if placeholder_teams and whole_repo:
            click.echo(
                f"note: {owners_file} still names ctx init's placeholder "
                f"{'team' if len(placeholder_teams) == 1 else 'teams'} {', '.join(placeholder_teams)}: replace "
                f"{'it' if len(placeholder_teams) == 1 else 'each'} with a real GitHub team (until then deploy "
                "links no owner for those paths)"
            )
    if failed:
        raise SystemExit(output.EXIT_FINDINGS)


def _ossie_counts(repo: Any, pages: list[Any]) -> tuple[int, int]:
    """(metrics, semantic models): each model's metrics and each page's inline `metric:` block."""
    # Local, as the other status imports here: status imports deploy, which most commands never use.
    from datahub_context.status import ossie_counts

    return ossie_counts(repo, pages)


def _contracts(repo: Any) -> list[str]:
    """The data contracts ctx reads (ODCS, where the profile names it): none in a repo that does not."""
    # Local: only ctx check counts contracts, so other commands don't load the ODCS standard.
    from datahub_context.builtin.standards.odcs.check import Odcs

    return Odcs().files(repo)


def _placement(repo: Any) -> Any:
    """What `ctx check --fix --move` needs from the repo (lint.Placement): whether a path exists (a file or a
    folder, in the working tree or at the ref), and whether a page's DataHub document can be pinned."""
    from datahub_context import reconcile as rc
    from datahub_context.lint import Placement

    entries = rc.load_map(repo.read(rc.MAP_PATH)).get("pages") or {}
    try:
        owner = _github_repo(repo)
    except (OSError, subprocess.CalledProcessError):
        owner = None
    if repo.ref:
        files = set(repo.files())
        dirs = {f.rsplit("/", i)[0] for f in files for i in range(1, f.count("/") + 1)}

        def exists(rel: str) -> bool:
            return rel in files or rel in dirs

    else:
        base = repo.path / repo.prefix

        def exists(rel: str) -> bool:
            return (base / rel).exists()

    return Placement(exists, lambda path: bool(owner) or path in entries)


def _context_path(raw: str, base_dir: Path, root: str) -> str:
    """A --move path as the user typed it, relative to the context root: resolved from the current directory
    when that names a file in the context (a page's name from its folder, an absolute path, context/... from the
    repo root), else read as already relative to the context root."""
    text = raw.strip()
    here = Path(text).expanduser()
    full = (here if here.is_absolute() else Path.cwd() / here).resolve()
    try:
        if full.exists():
            return full.relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        pass
    rel = text.removeprefix("./").strip("/")
    prefix = root.strip("/")
    return (
        rel.removeprefix(prefix + "/")
        if prefix and rel.startswith(prefix + "/")
        else rel
    )


def _move_pages(
    repo_path: Path, root: str, named: list[str]
) -> tuple[dict[str, str], dict[str, str], list[str], list[str]]:
    """`ctx check --fix --move`: move each named page that LAY001 reports into its type's folder (git mv when git
    tracks it), and pin the DataHub document its old path published to in the identity map. Returns (moved, not
    moved with why, already in place, files written)."""
    from datahub_context import reconcile as rc
    from datahub_context.identity import file_urn
    from datahub_context.lint import NOT_PINNABLE, link_names, relocation
    from datahub_context.pages import Repo

    repo = Repo(repo_path, root=root)
    config = repo.config()
    pages = repo.pages()
    by_path = {p.path: p for p in pages}
    links = link_names(pages)
    where = _placement(repo)
    entries = rc.load_map(repo.read(rc.MAP_PATH)).get("pages") or {}
    owner_repo = _github_repo(repo)
    base_dir = repo_path / root if root else repo_path
    moved: dict[str, str] = {}
    unmoved: dict[str, str] = {}
    in_place: list[str] = []
    pins: list[Any] = []
    for old in dict.fromkeys(_context_path(x, base_dir, root) for x in named):
        p = by_path.get(old)
        if p is None:
            unmoved[old] = "not a page (name its file)"
            continue
        dest, why = relocation(p, pages, config, links, where)
        if dest is None and why is None:
            in_place.append(old)
            continue
        if dest is None:
            unmoved[old] = str(why)
            continue
        urn = (entries.get(old) or {}).get("urn") or (
            file_urn(owner_repo, repo.prefix + old) if owner_repo else None
        )
        if not urn:
            unmoved[old] = NOT_PINNABLE
            continue
        (base_dir / dest).parent.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(
                ["git", "-C", str(base_dir), "mv", old, dest],
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError):
            # Not a git repo, or the file is not tracked.
            (base_dir / old).rename(base_dir / dest)
        moved[old] = dest
        pins.append(rc.Move(old, dest, p.id, str(urn)))
    if not pins:
        return moved, unmoved, in_place, []
    _write_files(repo_path, root, {rc.MAP_PATH: rc.apply_moves(repo, pins)}, True)
    return moved, unmoved, in_place, [rc.MAP_PATH]


def _static_summary(st: _Static, findings: list[Any]) -> str:
    """The PR comment when the static tests fail: the errors, and that no eval ran."""
    from datahub_context import output
    from datahub_context.answer import report

    errors = [f for f in findings if f.level == "error"]
    lines = [
        output.GATE_MARKER,
        f"{report.TITLE} · ❌ Static tests failed",
        "",
        f"{len(errors)} error(s), so no eval ran. Run `ctx check` on your branch, fix them, and push.",
        "",
    ]
    lines += [
        f"- `{f.path}`: {f.message} ({f.rule})"
        if f.rule
        else f"- `{f.path}`: {f.message}"
        for f in errors[:30]
    ]
    if len(errors) > 30:
        lines.append(f"- ... {len(errors) - 30} more")
    return "\n".join(lines) + "\n"


def static_failed(
    st: _Static,
    repo_path: Path,
    reporters: tuple[str, ...],
    as_json: bool,
    out_dir: Path | None = None,
) -> None:
    """Stop `ctx test` before the evals: report the static errors (PR comment too) and exit 1."""
    import time

    from datahub_context import answer_check, output
    from datahub_context import plugins as pl
    from datahub_context.answer import command as cmd

    summary = _static_summary(st, st.found)
    # --out, as for the evals: CI uploads that folder as the run's artifact.
    out = out_dir or (
        answer_check.cache_dir()
        / "runs"
        / repo_path.resolve().name
        / time.strftime("%Y%m%d-%H%M%S")
    )
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.md").write_text(summary, encoding="utf-8")
    body = {
        "status": "static",
        "exit_code": output.EXIT_FINDINGS,
        "static": {"errors": st.errors, "warnings": len(st.found) - st.errors},
        "findings": [output.finding_json(f) for f in st.found],
        "results": str(out),
        "todo": [
            {
                "kind": "fix",
                "path": None,
                "detail": "fix what ctx check reports, then ctx test",
            }
        ],
        "next": ["ctx check"],
    }
    if reporters:
        rep = pl.TestReport(
            status="static",
            exit_code=output.EXIT_FINDINGS,
            out=out,
            summary=summary,
            envelope={"schema": output.SCHEMA, "command": "test", "ok": False, **body},
        )
        body["reported"] = cmd.report(reporters, rep, lambda m: click.echo(m, err=True))
    if as_json:
        click.echo(output.envelope("test", False, **body))
    else:
        output.print_findings([f for f in st.found if f.level == "error"])
        click.echo(
            click.style(
                f"✗ static tests: {st.errors} error(s); no eval ran",
                fg="red",
                bold=True,
            )
        )
        click.echo("next: ctx check")
    raise SystemExit(output.EXIT_FINDINGS)


def _static_tests(
    repo_path: Path, root: str, head: str | None, base: str | None, as_json: bool
) -> None:
    """`ctx test --static`: ctx check's tests, then the test-stage checks, offline. Exit 1 on an error."""
    from datahub_context import output
    from datahub_context.answer import command as cmd

    st = _static(repo_path, root, head, base)
    checks = cmd.run_checks(
        "test",
        repo_path,
        root,
        head,
        st.base,
        None,
        None,
        warn=lambda m: click.echo(m, err=True),
    )
    _rule_checks(checks, st.rules)
    found = st.found + [f for c in checks for f in c.findings]
    output.locate(found, st.repo.read)
    errors = sum(f.level == "error" for f in found)
    if as_json:
        click.echo(
            output.envelope(
                "test",
                not errors,
                status="static" if errors else "pass",
                static={"errors": errors, "warnings": len(found) - errors},
                checks=[c.as_json() for c in checks],
                findings=[output.finding_json(f) for f in found],
                next=["ctx check"] if errors else ["ctx test"],
            )
        )
    else:
        output.print_findings(found, quiet=True)
        for c in checks:
            if c.skipped:
                click.echo(
                    click.style(f"  {c.name}: not checked: {c.skipped}", dim=True)
                )
        mark = click.style("✗", fg="red") if errors else click.style("✓", fg="green")
        click.echo(
            f"{mark} static tests: {errors} error(s), {len(found) - errors} warning(s)"
        )
        click.echo(
            "next: ctx check" if errors else "next: ctx test (runs the evals too)"
        )
    if errors:
        raise SystemExit(output.EXIT_FINDINGS)


def capped_help(ran: int, affected: int, left_out: list[str]) -> list[str]:
    """What a capped run tells the person who ran it: which evals did not run, and how to run them."""
    return [
        f"  ran {ran} of {affected} affected evals, the highest ranked (the cap)"
        + (f"; not run: {', '.join(left_out)}" if left_out else ""),
        "  to run them all: ctx test --all-evals; on a pull request, add the ctx:all-evals label",
        "  to change the cap for every run: set test.max_evals in ctx.yaml",
    ]


@main.command(
    name="test",
    short_help="Static tests, then the evals your change affects: did any answer get worse?",
)
@repo_opt
@root_opt
@env_opt
@click.option(
    "--base",
    help="Compare against this ref (default: where your branch left the default branch).",
)
@click.option(
    "--head",
    help="Test this ref (default: your working tree, uncommitted changes included).",
)
@click.option(
    "--max-evals",
    type=click.IntRange(min=1),
    default=None,
    help="Run at most this many affected evals, the highest ranked (default: ctx.yaml test.max_evals, else 6).",
)
@click.option(
    "--all-evals",
    is_flag=True,
    help="Run every affected eval: no cap (the ctx:all-evals label in CI).",
)
@click.option(
    "--sequential",
    is_flag=True,
    help="Run main, then your change, instead of both at once (half the load on what answers).",
)
@click.option(
    "--select",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help='JSON file {"evals": [ids]}: evals to run besides those whose covers meet a changed page.',
)
@click.option(
    "--static",
    "static_only",
    is_flag=True,
    help="Run the static tests only (ctx check's, then the test-stage checks). Offline: no credentials.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Which evals would run. Offline: no credentials, no tenant.",
)
@click.option(
    "--evals-from",
    type=click.Choice(["datahub", "repo"]),
    default="datahub",
    show_default=True,
    help="datahub: evals published to DataHub run by URN, the rest from the repo. repo: every eval from its YAML.",
)
@click.option(
    "--out",
    "out_dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Results directory.",
)
@click.option(
    "--harness",
    "harness_name",
    envvar="CTX_HARNESS",
    help="The eval harness that asks the questions (ctx plugins lists them). Default: the only one installed.",
)
@click.option(
    "--judge",
    "judge_name",
    envvar="CTX_JUDGE",
    help="The judge for answers the harness does not grade itself.",
)
@click.option(
    "--report",
    "reporters",
    multiple=True,
    help="Also send the result here: github (PR comment, job summary), json (a file). Repeatable.",
)
@json_opt
def test_(
    repo_path: Path,
    root: str,
    datahubenv: Path | None,
    base: str | None,
    head: str | None,
    max_evals: int | None,
    all_evals: bool,
    sequential: bool,
    select: Path | None,
    static_only: bool,
    dry_run: bool,
    evals_from: str,
    out_dir: Path | None,
    harness_name: str | None,
    judge_name: str | None,
    reporters: tuple[str, ...],
    as_json: bool,
) -> None:
    """Static tests, then evals. First everything `ctx check` checks, then the test-stage checks; on an error it
    stops and runs no eval (--static: only these, offline). Then the evals your change affects, on the base and on
    your change, and whether answers got worse. The same code runs in CI on every PR. An eval harness (a plugin)
    asks the questions; with none installed, ctx says the evals were not run.

    Exit 0: nothing got worse (or no harness is installed). 1: a static test failed, or an eval got worse.
    3: the harness cannot run (no credentials, not served by this DataHub). 4: inconclusive.
    """

    from datahub_context import answer_check, output

    repo_path, root = _locate(repo_path, root)
    if static_only:
        _static_tests(repo_path, root, head, base, as_json)
        return
    if dry_run:
        from datahub_context.answer.selection import config_max_evals
        from datahub_context.pages import Repo
        from datahub_context.status import (
            _base,
            _changed,
            changed_skills,
            config_at_merge_base,
            eval_for,
            ranked_evals,
            seen_changes,
            staged_changes,
            untested_pages,
        )

        repo = Repo(repo_path, ref=head, root=root)
        base_ref = base or _base(repo)
        changed = (
            repo.changed(base_ref) if head and base_ref else _changed(repo, base_ref)
        )
        pages = repo.pages()
        seen = seen_changes(repo, base_ref, changed)
        # The pages ctx test stages, read as it reads them: domain and gotcha pages included.
        staged = staged_changes(repo, changed)
        unseen = [p for p in staged if p not in seen]
        extra = (
            {str(i) for i in json.loads(select.read_text()).get("evals") or []}
            if select
            else set()
        )
        ranked = ranked_evals(pages, seen, repo, base_ref, extra)
        why = dict(ranked)
        ids = [eid for eid, _ in ranked]
        by_id = {p.id: p for p in pages}
        baseline = []
        if not any(p in seen for p in staged) and not changed_skills(
            repo, seen, base_ref
        ):
            # An eval-only change: its evals run once on main, as a baseline.
            baseline = [p.id for p in pages if p.kind == "eval" and p.path in seen]
            ids = baseline
        from_repo = [
            e
            for e in ids
            if evals_from == "repo"
            or not (by_id[e].fm.get("provenance") or {}).get("datahub")
        ]
        cap = (
            None
            if all_evals or baseline  # ctx test runs every changed eval as a baseline
            else max_evals
            if max_evals is not None
            else config_max_evals(config_at_merge_base(repo, base_ref))
        )
        runs = ids if cap is None else ids[:cap]
        untested = untested_pages(pages, seen)
        page_at = {p.path: p for p in pages}
        plan = {
            "base": base_ref,
            "changed": changed,
            "unseen": unseen,
            "untested": untested,
            "affected": len(ids),
            "evals": runs,
            "why": {e: why[e] for e in runs if e in why},
            "capped": max(0, len(ids) - len(runs)),
            "left_out": ids[len(runs) :],
            "from_repo": [e for e in runs if e in from_repo],
            "baseline": bool(baseline),
        }
        if as_json:
            click.echo(
                output.envelope(
                    "test",
                    True,
                    dry_run=True,
                    plan=plan,
                    todo=[
                        {
                            "kind": "create",
                            "path": u,
                            "detail": f"no eval covers this page: {eval_for(page_at[u])}",
                        }
                        for u in untested
                    ],
                    next=["ctx test"] if runs else [],
                )
            )
            return
        click.echo(
            f"dry run: {len(changed)} changed file(s)"
            + (f", {len(unseen)} reading the same to an agent" if unseen else "")
            + "; "
            + (
                f"evals only, so {len(runs)} eval(s) would run once on main, as a baseline"
                if baseline
                else f"{len(runs)} eval(s) would run"
            )
        )
        for e in runs:
            click.echo(
                f"  {e}"
                + (click.style("  (from the repo)", dim=True) if e in from_repo else "")
            )
            if why.get(e):
                click.echo(click.style(f"      {'; '.join(why[e])}", dim=True))
        if plan["capped"]:
            click.echo(
                f"  ... {plan['capped']} more affected, past the cap of {cap}: "
                + ", ".join(ids[len(runs) :])
                + " (--all-evals, or the ctx:all-evals label in CI, runs them)"
            )
        for path in untested:
            click.echo(
                click.style(
                    f"  {path}: no eval covers it; nothing will test it", fg="yellow"
                )
            )
        if runs:
            click.echo("next: ctx test")
        for path in untested:
            click.echo(f"todo: {eval_for(page_at[path])}")
        return
    import asyncio
    import time

    from datahub_context import plugins as pl
    from datahub_context.answer import command as cmd
    from datahub_context.answer import report, runner

    def err(m: str) -> None:
        click.echo(m, err=True)

    def stop(code: int, msg: str, nxt: list[str] | None = None) -> None:
        if as_json:
            click.echo(output.envelope("test", False, error=msg, next=nxt or []))
        else:
            click.echo(f"error: {msg}", err=True)
        raise SystemExit(code)

    # Static tests first: a change that fails them is not worth asking an agent about.
    st = _static(repo_path, root, head, base)
    if st.errors:
        output.locate(st.found, st.repo.read)
        static_failed(st, repo_path, reporters, as_json, out_dir)
    harnesses = pl.discover("harness")
    for f in harnesses:
        if not f.ok:
            err(f"warning: harness {pl.describe(f)}")
    try:
        url, token = gh.datahub_credentials(datahubenv)
    except (RuntimeError, click.ClickException) as e:
        url, token = None, None
        cred_error = e.message if isinstance(e, click.ClickException) else str(e)
    else:
        cred_error = ""
    picked = cmd.pick_harness(harnesses, harness_name, url, token)
    if picked.error:
        needs_login = (
            picked.found is None
            and picked.code == 3
            and not url
            and any(f.ok and f.obj.needs_token for f in harnesses)
        )
        stop(
            picked.code,
            picked.error + (f" ({cred_error})" if needs_login and cred_error else ""),
            ["datahub init"] if not url else [],
        )
    harness = picked.obj
    judge = None
    if harness is not None:
        judged = cmd.pick_judge(pl.discover("judge"), judge_name, harness, url, token)
        if judged.error:
            stop(judged.code, judged.error)
        judge = judged.obj
        where = (
            f" ({picked.found.dist} {picked.found.version})"
            if picked.found and picked.found.dist
            else ""
        )
        err(
            f"evals: the {harness.name} harness{where}"
            + (f", the {judge.name} judge" if judge else "")
        )
    else:
        err(
            f"evals: not run: {cmd.NOT_INSTALLED} (ctx plugins lists what is installed)"
        )

    try:
        head = head or answer_check.snapshot(repo_path)
        base = base or answer_check.default_base(repo_path)
    except RuntimeError as e:
        stop(output.EXIT_USAGE, str(e))
    assert head is not None and base is not None
    out = (
        out_dir
        or answer_check.cache_dir()
        / "runs"
        / repo_path.resolve().name
        / time.strftime("%Y%m%d-%H%M%S")
    )
    out.mkdir(parents=True, exist_ok=True)
    checks = _rule_checks(
        cmd.run_checks("test", repo_path, root, head, base, url, token, warn=err),
        st.rules,
    )
    findings = [f for c in checks for f in c.findings]
    check_errors = sum(f.level == "error" for f in findings)
    not_read = deploy_evals.not_read(st.repo)
    # ctx check's warnings and those of the checks only ctx test runs (such as the deploy plan's).
    warnings = [f for f in st.found + findings if f.level != "error"]

    code, data = 0, dict[str, Any]()
    if harness is not None:
        err(f"evals: {base[:10]}..{head[:10]}, log: {out / 'gate.log'}")
        plugins = runner.Plugins(
            harness=harness,
            harness_target=pl.target_for(harness, url, token),
            judge=judge,
            judge_target=pl.target_for(judge, url, token) if judge else pl.Target(),
        )
        opts = runner.Options(
            base=base,
            head=head,
            root=root,
            max_evals=max_evals,
            all_evals=all_evals,
            evals_from=evals_from,
            select=select,
            parallel=not sequential,
        )
        try:
            code = asyncio.run(runner.run(repo_path, plugins, opts, out))
        except Exception as e:  # noqa: BLE001 - a run that stopped before comparing is inconclusive, never worse
            import traceback

            # The harness's own log usually says why (the model gateway, the tenant); else the exception does.
            cause = answer_check.failure_cause(out / "gate.log")
            if cause.startswith("see "):
                cause = f"{type(e).__name__}: {e}"
            with open(out / "gate.log", "a", encoding="utf-8") as log:
                traceback.print_exc(file=log)
            err(f"error: the evals could not run: {cause}")
            code = output.EXIT_INCONCLUSIVE
        verdicts = out / "verdicts.json"
        data = json.loads(verdicts.read_text()) if verdicts.exists() else {}
        status = {0: "pass", 1: "fail", 4: "inconclusive"}.get(code, "error")
        if code == 0 and (data.get("verdict") or {}).get("status") == "baseline":
            status = "baseline"
    else:
        status = "skipped"
        (out / "summary.md").write_text(cmd.not_run_summary(cmd.NOT_INSTALLED, checks))
    checks_failed = bool(check_errors) and status in ("pass", "baseline", "skipped")
    if check_errors and code == 0:
        code = output.EXIT_FINDINGS
    summary_path = out / "summary.md"
    summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
    # The static tests' result leads the comment's footer (under the heading when it has none), so the PR shows both
    # kinds of test; their warnings fold above the footer, and a check's errors go under the heading.
    lines = summary.split("\n")
    heading = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
    if heading is not None:
        below: list[str] = []
        if checks_failed:
            # The evals' verdict is not the result: a check this run made failed it, so the heading says so.
            lines[heading] = report.checks_failed_heading(lines[heading])
            below = [
                f"**Checks: {check_errors} error(s)** from the checks `ctx test` runs after the static tests. They "
                "fail the run whatever the evals say; `ctx test --static` lists them too.",
                *cmd.finding_lines(
                    [f for f in findings if f.level == "error"], cmd.MAX_ERRORS
                ),
            ]
        summary = report.with_static(
            "\n".join(lines),
            f"Static tests passed ({report.plural(len(warnings), 'warning')})",
            below,
            cmd.finding_lines(warnings, cmd.MAX_WARNINGS),
        )
        summary = report.fit(summary)
        summary_path.write_text(summary, encoding="utf-8")
    if checks_failed:
        status = "checks"
    ok = code == 0
    # Evals whose tries errored (the harness, the model gateway): the cause, so no reader takes them as run.
    errored = (data.get("verdict") or {}).get("errored") or {}
    stopped = (
        f"every eval errored: {errored['heading']}"
        if errored.get("all")
        else f"{errored['evals']} of {errored['of']} evals errored: {errored['heading']}"
        if errored
        else ""
    )
    todo = (
        []
        if status in ("pass", "baseline", "skipped")
        else [
            {
                "kind": "read",
                "path": str(
                    summary_path if summary_path.exists() else out / "gate.log"
                ),
                "detail": {
                    "fail": "an eval got worse: the queries and grader notes say why; fix the page, then ctx test",
                    "inconclusive": f"{stopped}; fix the cause, then re-run ctx test"
                    if errored.get("all")
                    else "some evals gave no result or mixed results; re-run ctx test or read the queries",
                    "checks": "a check ctx test runs found an error: fix what ctx test --static lists, then ctx test",
                }.get(status, "the evals did not finish"),
            }
        ]
    )
    body = {
        "status": status,
        "exit_code": code,
        "base": base,
        "head": head,
        "results": str(out),
        "harness": harness.name if harness else None,
        "judge": judge.name if judge else None,
        "harnesses": [
            {"name": f.name, "dist": f.dist, "version": f.version, "error": f.error}
            for f in harnesses
        ],
        "answer_check": None if harness else cmd.NOT_INSTALLED,
        "verdict": data.get("verdict"),
        "affected": data.get("affected"),
        "ran": data.get("ran"),
        "evals": data.get("evals", []),
        # Evals that cover a changed skill: the harness loads no skill yet (SPEC §11.4).
        **({"skill_evals": data["skill_evals"]} if data.get("skill_evals") else {}),
        # §5.2: eval files ctx cannot read, each with why: not run, so neither a pass nor a fail.
        "not_read": [n.as_json() for n in not_read],
        "static": {"errors": 0, "warnings": len(warnings)},
        "checks": [c.as_json() for c in checks],
        "findings": [output.finding_json(f) for f in findings],
        "todo": todo,
        "next": []
        if ok
        else ["ctx test --static", "ctx test"]
        if checks_failed
        else ["ctx test"],
    }
    telemetry.note(
        status=status,
        evals_affected=data.get("affected"),
        evals_ran=data.get("ran"),
        evals_errored=errored.get("evals", 0),
        evals_not_read=len(not_read),
        error_code="evals_stopped"
        if harness is not None
        and code == output.EXIT_INCONCLUSIVE
        and errored.get("all")
        else None,
    )
    if reporters:
        rep = pl.TestReport(
            status=status,
            exit_code=code,
            out=out,
            summary=summary,
            envelope={"schema": output.SCHEMA, "command": "test", "ok": ok, **body},
            head=head,
        )
        body["reported"] = cmd.report(reporters, rep, err)
    if as_json:
        click.echo(output.envelope("test", ok, **body))
        raise SystemExit(code)
    if summary and harness is not None:
        click.echo(summary.replace(output.GATE_MARKER, "").strip())
    if findings:
        output.print_findings(findings)
    for n in not_read:
        click.echo(f"  not run: {n.path} ({n.id}): {n.why}")
    for c in checks:
        if c.skipped:
            click.echo(click.style(f"  {c.name}: not checked: {c.skipped}", dim=True))
    meaning = {
        "pass": "nothing got worse",
        "baseline": "baseline recorded: how these evals fare on main today",
        "fail": "an eval got worse",
        "inconclusive": "inconclusive: some evals gave no result or mixed results",
        "skipped": "evals not run: " + cmd.NOT_INSTALLED,
        "checks": "a check failed",
    }.get(status, f"the evals did not finish (exit {code})")
    if errored.get("all") and status == "inconclusive":
        meaning = f"inconclusive: {stopped}"
    elif errored:
        meaning += f"; {stopped}"
    if check_errors:
        meaning += f"; {check_errors} check error(s)"
    good = ok and status != "skipped"
    mark = click.style(
        "✓" if good else "✗" if not ok else "-",
        fg="green" if good else "red" if not ok else None,
        bold=True,
    )
    click.echo(f"{mark} {meaning}")
    if (
        data.get("affected")
        and data.get("ran") is not None
        and data["affected"] > data["ran"]
    ):
        for line in capped_help(
            data["ran"], data["affected"], data.get("left_out") or []
        ):
            click.echo(line)
    click.echo(f"results: {out}")
    for t in todo:
        click.echo(f"todo: {t['detail']} ({t['path']})")
    raise SystemExit(code)


@main.command(
    name="plugins",
    short_help="The installed eval harnesses, judges, checks, reporters, deploy hooks and importers",
)
@env_opt
@json_opt
def plugins_(datahubenv: Path | None, as_json: bool) -> None:
    """The plugins ctx found (Python entry points ctx.eval_harnesses, ctx.judges, ctx.checks, ctx.reporters,
    ctx.deploy_hooks, ctx.importers),
    the package each comes from, and whether it can run here. A plugin that failed to load says why.

    Exit 0, or 1 when a plugin failed to load.
    """
    from datahub_context import output
    from datahub_context import plugins as pl
    from datahub_context.answer.command import NOT_INSTALLED

    try:
        url, token = gh.datahub_credentials(datahubenv)
    except (RuntimeError, click.ClickException):
        url, token = None, None
    listing: dict[str, list[dict[str, Any]]] = {}
    broken = 0
    for kind in pl.GROUPS:
        rows = []
        for f in pl.discover(kind):
            why = None
            if f.ok and kind in ("harness", "judge", "deploy_hook"):
                why = f.obj.available(pl.target_for(f.obj, url, token))
            elif f.ok and kind == "reporter":
                why = f.obj.available()
            broken += not f.ok
            rows.append(
                {
                    "name": f.name,
                    "dist": f.dist,
                    "version": f.version,
                    "error": f.error,
                    "available": f.ok and not why,
                    "unavailable": why,
                    **(
                        {"grades": f.obj.grades, "observes": sorted(f.obj.observes)}
                        if f.ok and kind == "harness"
                        else {}
                    ),
                    **(
                        {"handles": sorted(getattr(f.obj, "handles", ()))}
                        if f.ok and kind == "deploy_hook"
                        else {}
                    ),
                }
            )
        listing[kind] = rows
    if as_json:
        click.echo(
            output.envelope("plugins", not broken, api=pl.API, plugins=listing, next=[])
        )
        raise SystemExit(1 if broken else 0)
    heading = {
        "harness": "eval harnesses",
        "judge": "judges",
        "check": "checks",
        "reporter": "reporters",
        "deploy_hook": "deploy hooks",
        "importer": "importers (ctx import <name>)",
        "telemetry_sink": "telemetry sinks (ctx explain telemetry)",
    }
    for kind, rows in listing.items():
        click.echo(f"{heading[kind]} ({pl.GROUPS[kind]}):")
        if kind == "harness" and not any(r["error"] is None for r in rows):
            click.echo(f"  none: {NOT_INSTALLED}")
        for r in rows:
            where = f" ({r['dist']} {r['version']})" if r["dist"] else ""
            state = (
                click.style(f"failed: {r['error']}", fg="red")
                if r["error"]
                else click.style(f"unavailable: {r['unavailable']}", fg="yellow")
                if r["unavailable"]
                else click.style("ok", fg="green")
            )
            handles = (
                f" (handles {', '.join(r['handles'])})" if r.get("handles") else ""
            )
            click.echo(f"  {r['name']}{where}{handles}: {state}")
    raise SystemExit(1 if broken else 0)


class _GraphQL:
    """`execute_graphql`, the one DataHubGraph call a deploy hook relies on, over ctx's own client, so the access
    checks need no acryl-datahub."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def execute_graphql(
        self, query: str, variables: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        return self.client.graphql(query, variables)


def _access(
    at: Any,
    owner_repo: str | None,
    target: dict[str, Any],
    server: str,
    token: str,
    graph: Any = None,
    hooks: list[Any] | None = None,
    max_retire: int = 25,
    gql: Any = None,
    want_account: bool = False,
    owner_cache: codeowners.Cache | None = None,
) -> Any:
    """`ctx doctor`'s report for the repo as `at` has it: what deploying it needs this token to do, asked of
    DataHub, nothing written. `graph`, `gql`: a deploy's DataHubGraph and its GraphQL; else ctx's own client.
    `want_account`: also whether DataHub marks the token's user a service account (doctor and init say it; a
    deploy does not ask). `owner_cache`: a deploy's GitHub owner lookups, shared with its own."""
    from datahub_context import deploy as dp
    from datahub_context import deploy_evals as de
    from datahub_context import deploy_hooks as dh
    from datahub_context import doctor
    from datahub_context import plugins as pl
    from datahub_context import reconcile as rc
    from datahub_context import retire as rt
    from datahub_context.datahub import DataHub
    from datahub_context.identity import file_urn

    client = DataHub(server, token)
    graph = graph or _GraphQL(client)
    found = pl.discover("deploy_hook") if hooks is None else hooks
    id_map = rc.load_map(at.read(rc.MAP_PATH))
    mapped = id_map.get("pages") or {}
    page_urns: list[str] = []
    if owner_repo:
        for p in dp.published_files(at) or ["ctx-doctor-probe.md"]:
            entry = mapped.get(p)
            urn = entry.get("urn") if isinstance(entry, dict) else None
            page_urns.append(urn or file_urn(owner_repo, at.prefix + p))
    own = {file_urn(owner_repo, at.prefix + p) for p in mapped} if owner_repo else set()
    copies = [c.urn for c in rt.plan(id_map, own).copies]

    def from_hooks() -> list[tuple[str, Any]]:
        out: list[tuple[str, Any]] = []
        no_hook = dh.unhandled(target, found, server, token)
        if no_hook:
            out.append(
                (
                    "",
                    pl.AccessCheck(
                        "deploy hooks", pl.ACCESS_MISSING, no_hook, blocking=True
                    ),
                )
            )
        if not owner_repo:
            return out
        evals, skipped, not_read = (
            de.collect_all(at, at.config())
            if de.enabled(target) and dh.handle(found, de.KEY)
            else (None, [], [])
        )
        if evals:
            evals = _owners_looked_up(evals, at, gql or client.graphql, owner_cache)
        base = pl.DeployContext(
            repo_path=at.path,
            owner_repo=owner_repo,
            branch="main",
            commit=at.ref or "",
            path_prefix=at.prefix,
            target=target,
            dry_run=True,
            evals=None if evals is None else tuple(evals),
            evals_skipped=tuple(skipped),
            evals_not_read=tuple(n.id for n in not_read),
            max_retire=max_retire,
        )
        return out + dh.access(found, base, server, token, graph)

    # Certifying needs its own privilege; checked only when the lifecycle policy would certify (or clear).
    cfg = at.config() or {}
    certifies = any(
        lc.certifies(lc.settings(cfg, d))
        or lc.settings(cfg, d)["certification"]["on_content_change"] == "revoke"
        for d in [None, *(cfg.get("domains") or {})]
    )
    return doctor.check(
        gql or client.graphql,
        server,
        page_urns,
        copies,
        from_hooks,
        # A metric is certified as its page is (inline) or from its own stamp (in a semantic model): same privilege.
        certify_urns=[*page_urns, *dp.metric_urns(at, target)] if certifies else (),
        want_account=want_account,
        checkpoint_urn=dp.checkpoint_urn(owner_repo) if owner_repo else None,
        skill_urns=_skill_urns(at, owner_repo, id_map),
    )


def _skill_urns(at: Any, owner_repo: str | None, id_map: dict[str, Any]) -> list[str]:
    """The agentSkills a deploy of `at` would write (SPEC §11.5); none outside a repo or without skill bundles."""
    from datahub_context import agent_skills
    from datahub_context import deploy_skills as ds

    try:
        if not owner_repo or not at.skill_roots():
            return []
        return [
            ds.urn_of(owner_repo, s.dir_name, id_map, s.id)
            for s in agent_skills.skills(at)
        ]
    except Exception:  # noqa: BLE001 - only the skills check is skipped; the other access checks still run
        return []


def _owners_looked_up(
    evals: list[Any], at: Any, run_gql: Any, cache: codeowners.Cache | None
) -> list[Any]:
    """The evals with their GitHub and CODEOWNERS owners looked up as the deploy does before its hook runs
    (`deploy.eval_owners`), so an access check counts only the owners the deploy would add: an entry DataHub has no
    user or group for is added to nothing and needs no privilege. A lookup that fails adds none, as in the deploy."""
    from datahub_context import deploy as dp

    try:
        return dp.eval_owners(
            evals, at, run_gql, codeowners.mapping(at.config() or {}), cache
        )[0]
    except Exception:  # noqa: BLE001 - the deploy then publishes the evals without those owners
        return [dataclasses.replace(e, owners_codeowners=()) for e in evals]


_REFUSED = re.compile(
    r"unauthorized to modify entity: HttpStatus: 403 Urn: (urn:li:(\w+):\S+?)['\"]"
)


def _refused(errors: str, owner_repo: str | None) -> str:
    """What a 403 refused, from the entity DataHub names: its checkpoint, a document, or something else."""
    from datahub_context import deploy as dp
    from datahub_context import doctor

    found = _REFUSED.search(errors)
    urn, kind = found.groups() if found else ("", "document")
    if owner_repo and urn == dp.checkpoint_urn(owner_repo):
        return (
            "the token cannot write the deploy's checkpoint (403), so the next deploy cannot tell which pages "
            f"were removed from the repo: grant {doctor.CHECKPOINT_FIX}. The pages were written before it"
        )
    if kind == "document":
        return (
            "the token cannot write these documents (403): creating a document needs the MANAGE_DOCUMENTS "
            "platform privilege (or CREATE_ENTITY on documents where the instance honors it)"
        )
    return f"the token cannot write {urn} (403): grant Edit Entity on {kind} entities"


def _emit_sync(graph: Any, mcp: Any) -> None:
    """One certification, written synchronously so DataHub's answer is this page's alone."""
    from datahub.emitter.rest_emitter import EmitMode

    graph.emit_mcp(mcp, emit_mode=EmitMode.SYNC_PRIMARY)


_LISTED = 20  # paths a deploy lists per group before "and N more" (--json lists all)


def _documents(source: Any, graph: dict[str, Any]) -> list[dict[str, str]]:
    """Each document the deploy publishes, {path, urn, kind: root|folder|page}: as the source resolved them,
    else (a source that does not record them) the pages the plan names."""
    found = getattr(source, "documents", None)
    if not isinstance(found, list):
        found = [
            {"path": path, "urn": str(e.get("urn") or ""), "kind": "page"}
            for path, e in sorted((graph.get("docs") or {}).items())
        ]
    first: dict[str, dict[str, str]] = {}
    for d in found:
        first.setdefault(d["urn"], d)  # a file resolved twice is one document
    return list(first.values())


def _deployed_documents(
    source: Any, graph: dict[str, Any], life: Any
) -> tuple[Any, ...]:
    """Every page at the deployed commit, with its document and whether the lifecycle policy holds it back, for the
    deploy hooks (`DeployContext.documents`). The plan names every page, changed or not; the source's own record
    wins where it resolved a page differently. A page held back but certified in DataHub is published."""
    from datahub_context import plugins as pl

    urns = {
        path: str(e.get("urn") or "") for path, e in (graph.get("docs") or {}).items()
    }
    for d in _documents(source, graph):
        if d.get("kind") == "page" and d.get("path"):
            urns[d["path"]] = d["urn"]
    kept = set(getattr(life, "kept_certified", None) or ())
    held_now: dict[str, str] = dict(getattr(life, "held", None) or {})
    out = []
    for path, urn in sorted(urns.items()):
        if not urn:
            continue
        planned = ((graph.get("docs") or {}).get(path) or {}).get("lifecycle") or {}
        held = held_now.get(path) or planned.get("held")
        out.append(
            pl.DeployedDocument(
                path, urn, None if path in kept or not held else str(held)
            )
        )
    return tuple(out)


def _metric_list(graph: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {
            "name": str(m["name"]),
            "urn": ir.metric_urn(m["platform"], m["path"], m["id"]),
            "semantic_model": str(m.get("semantic_model") or ""),
        }
        for m in graph.get("metrics") or []
    ]


def _model_list(graph: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {"name": str(m["name"]), "urn": ir.model_urn(m["platform"], m["path"], m["id"])}
        for m in graph.get("models") or []
    ]


def _capped(items: list[str]) -> list[str]:
    shown = items[:_LISTED]
    more = len(items) - len(shown)
    return shown + ([f"and {more} more (--json lists all)"] if more else [])


def _published_lines(
    documents: list[dict[str, str]], graph: dict[str, Any], held: Collection[str]
) -> list[str]:
    """What a deploy publishes, for a person: each page and folder with its document, then the metrics and
    semantic models. Pages held back are listed with the held-back pages instead."""
    pages = [d for d in documents if d["kind"] == "page" and d["path"] not in held]
    folders = [d for d in documents if d["kind"] != "page"]
    metrics, models = _metric_list(graph), _model_list(graph)
    by_urn = {
        str(e.get("urn") or ""): (path, e)
        for path, e in (graph.get("docs") or {}).items()
    }
    lines: list[str] = []
    for label, items in (
        (
            f"pages ({len(pages)})",
            [
                f"{d['path']}  {d['urn']}"
                + _page_owners(*by_urn.get(d["urn"], ("", None)), graph)
                for d in pages
            ],
        ),
        (
            f"folder documents ({len(folders)}: the repo and each folder, holding no text)",
            [
                f"{d['path'] + '/' if d['path'] else '(repo root)'}  {d['urn']}"
                for d in folders
            ],
        ),
        (f"metrics ({len(metrics)})", [f"{m['name']}  {m['urn']}" for m in metrics]),
        (
            f"semantic models ({len(models)})",
            [f"{m['name']}  {m['urn']}" for m in models],
        ),
        (
            f"data contracts ({len(graph.get('contracts') or [])})",
            [
                f"{c['path']}  {', '.join(c['datasets'])}"
                for c in graph.get("contracts") or []
            ],
        ),
    ):
        if items:
            lines.append(f"{label}:")
            lines += [f"  {i}" for i in _capped(items)]
    return lines


def _distinct_owners(items: list[Any]) -> str:
    """How many distinct owner entries `items` (OwnerNotLinked, one per file and entry) name, in words."""
    n = len({o.owner for o in items})  # as the job summary counts them
    return f"{n} owner entr{'y' if n == 1 else 'ies'}"


def _page_owners(path: str, doc: dict[str, Any] | None, graph: dict[str, Any]) -> str:
    """A page's owners as the deploy gives them, for its line in the log: the users and groups its `owners` name,
    else those CODEOWNERS gives it, marked `(CODEOWNERS)`. Empty when the plan does not know the page."""
    if doc is None:
        return ""
    own = list(doc.get("owners") or [])
    if "codeowners_owners" in doc:
        from_co = list(doc["codeowners_owners"])
    elif path in (graph.get("codeowners") or []):
        # Not looked up in DataHub (the lookup failed, or this run has no DataHub): CODEOWNERS' entries as written.
        from_co = list((graph.get("github_owners") or {}).get(path) or [])
    else:
        from_co = []
    parts = own + ([f"{', '.join(from_co)} (CODEOWNERS)"] if from_co else [])
    return f"  owners: {', '.join(parts) or 'none'}"


class _PageWrites:
    """The documents whose writes DataHub refused in this run, from the sink's own per-record callback (its report
    keeps only a sample). Certification is written after the pipeline, only for pages whose writes all landed.

    It also counts writes and refusals. The REST sink in SYNC mode (what deploy uses) calls this callback but never
    updates its own report, so without these a refused write would neither count nor fail the run."""

    def __init__(self) -> None:
        self.failed_urns: set[str] = set()
        self.seen = False
        self.written = 0
        self.errors: list[str] = []

    def install(self, sink: Any) -> None:
        from datahub.ingestion.api.sink import WriteCallback

        write = getattr(sink, "write_record_async", None)
        if write is None:
            return  # not a sink that takes records one by one: every page counts as failed when the run failed
        tracker = self

        class _Callback(WriteCallback):
            # DataHub's sinks pass these by keyword: the parameter names are WriteCallback's.
            def __init__(self, inner: Any) -> None:
                self.inner = inner

            def on_success(self, record_envelope: Any, success_metadata: dict) -> None:
                tracker.written += 1
                self.inner.on_success(record_envelope, success_metadata)

            def on_failure(
                self,
                record_envelope: Any,
                failure_exception: Exception,
                failure_metadata: dict,
            ) -> None:
                record = getattr(record_envelope, "record", None)
                urn = getattr(record, "entityUrn", None) or getattr(
                    getattr(record, "proposedSnapshot", None), "urn", None
                )
                tracker.failed_urns.add(str(urn))
                tracker.errors.append(f"{urn}: {failure_exception}"[:500])
                self.inner.on_failure(
                    record_envelope, failure_exception, failure_metadata
                )

        def tracked(record_envelope: Any, write_callback: Any) -> Any:
            tracker.seen = True
            return write(record_envelope, _Callback(write_callback))

        sink.write_record_async = tracked

    def failed(self, graph: dict[str, Any], run_failed: bool) -> set[str]:
        """The page documents not to certify: those refused, or all of them when the run failed untracked."""
        if run_failed and not self.seen:
            return {str(e.get("urn")) for e in (graph.get("docs") or {}).values()}
        return self.failed_urns


@main.command(
    short_help="Can this DataHub token deploy the repo? Asks DataHub; writes nothing"
)
@env_opt
@repo_opt
@root_opt
@json_opt
def doctor(datahubenv: Path | None, repo_path: Path, root: str, as_json: bool) -> None:
    """Check, before the first deploy, that the DataHub token can do everything `ctx deploy` will do for this repo:
    create documents, edit each page's document, unpublish the superseded copies, and what each deploy hook needs
    (on DataHub Cloud, publishing the evals: Manage Evals, and Edit Owners on evals). DataHub
    answers each without anything being written. Each check is ok, missing (with the privilege to grant), or
    unknown (DataHub could not say, such as an eval privilege before any eval exists). It also says whether DataHub
    marks the token's user a service account: if not (or DataHub cannot say) and this is also CI's token, pages that
    user stamps as verified are never certified, and it shows the `gh secret set` command that replaces CI's token.

    Run it with the token CI deploys with (DATAHUB_GMS_URL/DATAHUB_GMS_TOKEN). `ctx init --set-secrets` runs it, and
    `ctx deploy` runs the same checks before it writes.

    It also looks up, as the deploy does, each CODEOWNERS entry that gives a page or eval its owners: an entry that
    names no DataHub user or group is a warning (the deploy publishes without that owner), listed with how many
    pages and evals get no owner from it and the `owners.map` lines to fill in ctx.yaml. A GitHub handle is not a
    DataHub user id: map each one whose DataHub user differs.

    Outside a context repo (no ctx.yaml here or above), it checks the token alone: that DataHub accepts it, who it
    is, and whether it can create documents.

    Exit 0 when every check is ok, 3 when something is missing or could not be checked (DataHub unreachable, or a
    check it did not answer: unknown is never ok) or there are no
    credentials, 2 with no datahub target. A CODEOWNERS entry that names no one, or whose lookup fails, never
    changes the exit code: it is a warning.
    """
    from datahub_context import deploy as dp
    from datahub_context import doctor as doc
    from datahub_context import output
    from datahub_context.datahub import DataHub
    from datahub_context.pages import Repo

    repo_path, root = _locate(repo_path, root)
    in_repo = (repo_path / root / "ctx.yaml").is_file()
    target = None
    repo = Repo(repo_path, root=root)
    if in_repo:
        try:
            target = dp.datahub_target(repo.config())
        except ValueError as e:
            raise click.UsageError(f"ctx.yaml {e}") from None
        if target is None:
            raise click.UsageError("ctx.yaml publish.targets has no datahub target")
    try:
        conn = gh.datahub_connection(datahubenv)
        server, token = conn.url, conn.token
    except Exception as e:  # noqa: BLE001 - any credential problem is an environment error
        if as_json:
            click.echo(
                output.envelope(
                    "doctor", False, error=f"DataHub credentials: {e}", next=[]
                )
            )
        else:
            click.echo(f"error: DataHub credentials: {e}", err=True)
        raise SystemExit(output.EXIT_ENV) from None
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    if not in_repo:
        # No repo to deploy: whether DataHub takes the token, who it is, and whether it can create documents.
        rep = doc.check(DataHub(server, token).graphql, server, [], want_account=True)
        if as_json:
            click.echo(
                output.envelope(
                    "doctor",
                    rep.confirmed,
                    scope="token",
                    repo=None,
                    deploy_mode=None,
                    **rep.as_json(),
                    datahub=_connection_json(conn),
                    next=[] if rep.confirmed else ["ctx doctor"],
                )
            )
        else:
            click.echo(
                f"ctx doctor: no ctx.yaml in {repo_path} or above, so only the token is checked against {server} (from {conn.source})"
            )
            for line in doc.lines(rep, None, ci=in_ci):
                click.echo(line)
            line, color = rep.verdict(
                "DataHub accepts this token; run ctx doctor in the context repo to check what deploying it needs",
                "fix the token or its privileges",
            )
            click.echo(click.style(line, fg=color))
        raise SystemExit(output.EXIT_OK if rep.confirmed else output.EXIT_ENV)
    assert target is not None
    owner_repo = _repo_name(repo)
    # One lookup per CODEOWNERS entry, for the eval access check and the owners check alike.
    owner_cache: codeowners.Cache = {}
    rep = _access(
        repo,
        owner_repo,
        target,
        server,
        token,
        want_account=True,
        owner_cache=owner_cache,
    )
    from datahub_context import deploy_evals as de
    from datahub_context import deploy_hooks as dh
    from datahub_context import deploy_mode as dm
    from datahub_context import plugins as pl

    # The evals the deploy publishes: only with a deploy hook that publishes them.
    published_evals = (
        de.collect(repo, repo.config())[0]
        if de.enabled(target) and dh.handle(pl.discover("deploy_hook"), de.KEY)
        else []
    )
    owners_found, owners_warning = (
        (None, None)
        # DataHub refused the token, or did not answer who it is: one lookup per entry would only add retries.
        if any(c.name == "token" for _, c in [*rep.missing, *rep.unknown])
        else doc.owners(
            DataHub(server, token).graphql, repo, published_evals, owner_cache
        )
    )

    # The privileges are checked all the same: merges need them once the repo sets deploy: merge.
    deploy_mode = dm.mode(target)
    if as_json:
        click.echo(
            output.envelope(
                "doctor",
                rep.confirmed,
                scope="repo",
                repo=owner_repo,
                deploy_mode=deploy_mode,
                **rep.as_json(),
                datahub=_connection_json(conn),
                # Each CODEOWNERS entry that names no DataHub user or group: a warning, never why doctor fails.
                owners=owners_found.as_json() if owners_found else None,
                owners_warning=owners_warning,
                next=[] if rep.confirmed else ["ctx doctor"],
            )
        )
    else:
        click.echo(
            f"ctx doctor: can this token deploy {owner_repo or 'this repo'} to {server} (from {conn.source})?"
        )
        if deploy_mode == dm.DRY_RUN:
            click.echo(
                f"note: deploy is dry_run in ctx.yaml: {dm.STATUS_NOTE}. These checks are what publishing needs"
            )
        elif not dm.valid(deploy_mode):
            click.echo(
                click.style(f"✗ deploy {dm.describe(deploy_mode)}", fg="red"),
                err=True,
            )
        if note := _local_note(owner_repo):
            click.echo(note)
        for line in doc.lines(rep, owner_repo, ci=in_ci):
            click.echo(line)
        if owners_found is not None:
            for line in doc.owner_lines(
                owners_found, [repo.prefix + e.path for e in published_evals]
            ):
                click.echo(line)
        if owners_warning:
            click.echo(click.style(owners_warning, fg="yellow"))
        if okf_warning := okf_off(target, repo.pages()):
            click.echo(click.style(f"! {okf_warning}", fg="yellow"))
        line, color = rep.verdict(
            "this token can deploy the repo",
            "fix the missing privileges before the deploy needs them",
        )
        click.echo(click.style(line, fg=color))
    raise SystemExit(output.EXIT_OK if rep.confirmed else output.EXIT_ENV)


def _new_semantic(
    kind: str,
    name: str,
    domain: str | None,
    covers: list[str],
    title: str | None,
    inline: bool,
    model: str | None,
    first_metric: str | None,
    conformed: bool,
    repo_path: Path,
    root: str,
    as_json: bool,
) -> None:
    """`ctx new metric` and `ctx new semantic-model`: Apache Ossie, in a semantic model or inline on a guide."""
    import yaml

    from datahub_context import new as nw
    from datahub_context import output, ruleset, standards
    from datahub_context.builtin.standards.ossie import model as ossie
    from datahub_context.lint import lint as run_lint
    from datahub_context.migrate import write_indexes
    from datahub_context.pages import Repo

    base_dir = repo_path / root if root else repo_path
    repo = Repo(repo_path, root=root)
    layout = repo.layout()
    # A repo that declares exactly one domain starts its metrics there; --conformed makes a company-wide one (§4.5).
    domain = domain or (None if conformed else layout.default_domain)
    domain_path = layout.path_of(domain) if domain else None
    models = list(ossie.models(standards.bundle_files(repo), repo.read, layout))
    # What ctx new writes: the Ossie version ctx.yaml pins.
    pinned = ossie.pinned(repo.config())
    # Where each metric is defined now (DEF002): semantic models, and the pages that define one.
    homes: dict[str, str] = {}
    for m in models:
        for x, _ in ossie.metrics_of(m.doc):
            if x.get("name"):
                homes.setdefault(ossie.metric_id(m.domain, str(x["name"])), m.path)
    for p in repo.pages():
        for d in p.fm.get("defines") or []:
            homes.setdefault(str(d), p.path)
        # An inline metric is its page's even where `defines` does not list it (OSS003 reports that).
        block = p.fm.get("metric")
        if isinstance(block, dict) and block.get("name") and p.kind != "eval":
            homes.setdefault(ossie.metric_id(p.domain, str(block["name"])), p.path)

    def stop(rel: str | None, error: str, message: str) -> NoReturn:
        if as_json:
            click.echo(output.envelope("new", False, path=rel, error=error, next=[]))
        else:
            click.echo(f"error: {message}", err=True)
        raise SystemExit(output.EXIT_FINDINGS)

    metric = first_metric if kind == "semantic-model" else name
    if kind == "semantic-model" and not metric:
        raise click.UsageError(
            "a semantic model starts with one metric: pass --metric <name>"
        )
    if kind == "semantic-model" and inline:
        raise click.UsageError("--inline is for a metric")
    if kind == "metric" and first_metric:
        raise click.UsageError("--metric is for semantic-model; the metric is NAME")
    assert metric is not None
    mid = ossie.metric_id(domain, metric)
    action = "created"
    try:
        nw.ossie_name(metric)
        if mid in homes:
            stop(
                homes[mid],
                "defined",
                f"{mid} is already defined in {homes[mid]}; a metric has one home (DEF002): edit it there",
            )
        here = [m for m in models if m.domain == domain]
        if kind == "metric" and inline:
            if model:
                raise click.UsageError("--model and --inline: pick one")
            rel, text = nw.metric_page(metric, domain, covers, title, domain_path)
        elif kind == "semantic-model":
            rel, text = nw.semantic_model(
                name,
                metric,
                title or nw._title(metric),
                covers,
                domain,
                domain_path,
                pinned,
            )
            same = next((m for m in here if m.doc.get("name") == name), None)
            if same:
                stop(
                    same.path,
                    "exists",
                    f"{same.path} exists and holds the semantic model {name}; add a metric to it with "
                    f"ctx new metric <name>{f' --domain {domain}' if domain else ''} --model {name}",
                )
        else:
            if model:
                chosen = [
                    m
                    for m in here
                    if Path(m.path).stem == model or m.doc.get("name") == model
                ]
                if not chosen:
                    raise click.UsageError(
                        f"no semantic model {model} in {nw.semantic_folder(domain, domain_path)}/"
                        + (
                            f"; it has: {', '.join(m.path for m in here)}"
                            if here
                            else ""
                        )
                        + f". To start one: ctx new semantic-model {model}"
                        + (f" --domain {domain}" if domain else "")
                        + f" --metric {metric}"
                    )
                here = chosen[:1]
            if len(here) > 1:
                raise click.UsageError(
                    f"{nw.semantic_folder(domain, domain_path)}/ has {len(here)} semantic models; pass "
                    f"--model with one of: {', '.join(Path(m.path).stem for m in here)}"
                )
            if here:
                if covers:
                    raise click.UsageError(
                        f"the metric reads {here[0].path}'s datasets; --covers is for a new model or --inline"
                    )
                rel = here[0].path
                # newline="": keep a CRLF file's line endings (read_text would turn them into \n).
                with open(base_dir / rel, encoding="utf-8", newline="") as f:
                    current = f.read()
                try:
                    text = nw.add_metric(
                        current, rel, metric, title or nw._title(metric)
                    )
                except nw.Unappendable:
                    stop(
                        rel,
                        "unappendable",
                        f"cannot add to the metrics in {rel} without rewriting the file; add this "
                        f"under metrics: by hand\n"
                        + nw.metric_item(
                            metric,
                            title or nw._title(metric),
                            ossie.version_of(here[0].doc, pinned),
                        ),
                    )
                action = "added"
            else:
                model_name = (
                    re.sub(r"[^a-z0-9]+", "_", domain.lower()).strip("_")
                    if domain
                    else "conformed"
                )
                if not nw.OSSIE_NAME.match(model_name):
                    # An Ossie name starts with a letter; a domain such as 2024-plan does not.
                    model_name = "d_" + model_name
                rel, text = nw.semantic_model(
                    model_name,
                    metric,
                    title or nw._title(metric),
                    covers,
                    domain,
                    domain_path,
                    pinned,
                )
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    target = base_dir / rel
    if action == "created" and target.exists():
        stop(rel, "exists", f"{rel} exists; edit it, or pick another name")
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    write_indexes(base_dir)
    # The written file's own id, as for the other kinds: the guide's id, or the semantic model's Ossie name.
    plain = text.replace("\r\n", "\n")
    file_id = (
        yaml.safe_load(plain.split("---\n")[1]).get("id")
        if rel.endswith(".md")
        else (
            json.loads(plain) if rel.endswith(".json") else yaml.safe_load(plain)
        ).get("name")
    )
    repo = Repo(repo_path, root=root)
    found = [
        f
        for f in ruleset.apply(
            standards.findings(repo) + run_lint(repo.pages(), config=repo.config()),
            _rules(repo.config()),
        )
        if f.path == rel
    ]
    output.locate(found, repo.read)
    fill = [f"the expression of {mid}"]
    if ossie.SOURCE_PLACEHOLDER in text and action == "created" and not inline:
        fill.append("the dataset's source (database.schema.table) and its name")
    if inline:
        fill.append("the page")
    detail = (
        f"write {' and '.join(fill)} (NEW001 until you do; ctx deploy publishes the metric once its expression "
        "is written)"
        + (
            ""
            if inline
            else "; replace TODO(owner) in its DATAHUB extension with a real owner"
        )
    )
    if as_json:
        click.echo(
            output.envelope(
                "new",
                not any(f.level == "error" for f in found),
                path=rel,
                id=file_id,
                metric_id=mid,
                action=action,
                findings=[output.finding_json(f) for f in found],
                todo=[{"kind": "edit", "path": rel, "detail": detail}],
                next=["ctx check"],
            )
        )
        return
    click.echo(
        click.style(
            "created " if action == "created" else f"added {mid} to ", fg="green"
        )
        + rel
    )
    click.echo(f"todo: {detail}")
    click.echo("next: ctx check")


# What `ctx new skill` leaves to the author.
SKILL_TODO = (
    "write the description (what the skill does and when to use it) and the steps; name the guides, metrics and "
    "tables that hold the facts it uses, never copy them (ctx explain skills)"
)


@main.command(short_help="Create a page, eval, metric, semantic model or skill")
@click.argument(
    "kind",
    type=click.Choice(
        [
            "guide",
            "table",
            "eval",
            "decision",
            "runbook",
            "routing",
            "policy",
            "metric",
            "semantic-model",
            "skill",
        ]
    ),
)
@click.argument("name")
@click.option(
    "--domain",
    help="The domain it belongs to (a folder under domains/). Omit for shared/.",
)
@click.option(
    "--covers",
    multiple=True,
    help="A table (table:db.schema.table) or page id it covers; for a policy, what it applies to (ids or URNs). Repeatable.",
)
@click.option("--title", help="Display title (default: from NAME).")
@click.option("--question", help="eval: the question, as a person would ask it.")
@click.option(
    "--grading",
    type=click.Choice(["query", "answer"], case_sensitive=False),
    default="query",
    show_default=True,
    help="eval: query compares the agent's SQL to reference_query; answer compares its answer to "
    "reference_answer (metadata questions: who owns a table, which table holds a fact, what a term means).",
)
@click.option("--grain", help="table: what one row is.")
@click.option(
    "--inline",
    is_flag=True,
    help="metric: write a guide that defines the metric in its frontmatter, instead of adding it to a "
    "semantic model.",
)
@click.option(
    "--model",
    help="metric: the semantic model to add it to (file name or Ossie name), when the domain has several.",
)
@click.option(
    "--metric",
    "first_metric",
    help="semantic-model: the name of its first metric.",
)
@click.option(
    "--conformed",
    is_flag=True,
    help="metric, semantic-model: a company-wide one under semantic/, in a repo that declares one domain "
    "(which is otherwise the default).",
)
@repo_opt
@root_opt
@json_opt
def new(
    kind: str,
    name: str,
    domain: str | None,
    covers: tuple[str, ...],
    title: str | None,
    question: str | None,
    grading: str,
    grain: str | None,
    inline: bool,
    model: str | None,
    first_metric: str | None,
    conformed: bool,
    repo_path: Path,
    root: str,
    as_json: bool,
) -> None:
    """Create a page, eval, metric, semantic model or skill with valid frontmatter, at the right path.

    A skill is a procedure an agent carries out, as an Agent Skills bundle: `ctx new skill <name>` writes
    skills/<name>/SKILL.md (with --domain, in the domain's folder), and an eval tests it with --covers skill:<name>.

    A metric is Apache Ossie. `ctx new metric` adds it to the domain's semantic model (domains/<d>/semantic/; without
    --domain, the repo's one domain if ctx.yaml declares one, else semantic/), writing the model when there is none; --inline writes a guide that defines it
    instead. Fill in its expression (and a new model's dataset source): NEW001 until you do, and ctx deploy
    publishes it as a DataHub Metric once you have.

    \b
      ctx new guide churn-by-segment --domain revenue --covers table:db.s.accounts
      ctx new eval weekly-active-accounts --domain revenue --covers table:db.s.accounts \\
          --question "How many accounts were active last week?"
      ctx new eval accounts-owner --domain revenue --covers table:db.s.accounts --grading answer \\
          --question "Who owns the accounts table?"
      ctx new table db.analytics.orders --domain sales --grain "one row per order"
      ctx new metric active_accounts --domain revenue --title "Active accounts"
      ctx new metric active_accounts --domain revenue --inline --covers table:db.s.accounts
      ctx new semantic-model billing --domain revenue --metric arr --covers table:db.s.accounts
      ctx new skill weekly-report --domain revenue
    """
    import yaml

    from datahub_context import new as nw
    from datahub_context import output, standards
    from datahub_context.lint import lint as run_lint
    from datahub_context.migrate import write_indexes
    from datahub_context.pages import Repo

    repo_path, root = _locate(repo_path, root)
    base_dir = repo_path / root if root else repo_path
    new_repo = Repo(repo_path, root=root)
    domain_specs = new_repo.config().get("domains") or {}
    domains = domain_specs.keys()
    if domain and domains and domain not in domains:
        raise click.UsageError(
            f"no domain {domain}; ctx.yaml has: {', '.join(sorted(domains))}"
        )
    if domain and conformed:
        raise click.UsageError(
            "--domain and --conformed: a metric has one domain or none"
        )
    if kind in ("metric", "semantic-model") and not standard.applies(
        standard.OSSIE, new_repo
    ):
        raise click.UsageError(
            f"a {kind} is Apache Ossie, which this repo does not use (ctx.yaml's profile does not name ossie). "
            "Turn it on with `ctx standards add ossie`; it is the team's call, so ask first if it is not yours."
        )
    if kind in ("metric", "semantic-model"):
        _new_semantic(
            kind,
            name,
            domain,
            list(covers),
            title,
            inline,
            model,
            first_metric,
            conformed,
            repo_path,
            root,
            as_json,
        )
        return
    for flag, value in (
        ("--inline", inline),
        ("--model", model),
        ("--metric", first_metric),
        ("--conformed", conformed),
    ):
        if value:
            raise click.UsageError(f"{flag} is for metric and semantic-model")
    try:
        rel, text = nw.build(
            kind,
            name,
            domain,
            list(covers),
            title=title,
            question=question,
            grading=grading,
            grain=grain,
            domain_path=new_repo.layout().path_of(domain) if domain else None,
        )
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    target = base_dir / rel
    if target.exists():
        if as_json:
            click.echo(output.envelope("new", False, path=rel, error="exists", next=[]))
        else:
            click.echo(f"error: {rel} exists; edit it, or pick another name", err=True)
        raise SystemExit(output.EXIT_FINDINGS)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    write_indexes(base_dir)
    repo = Repo(repo_path, root=root)
    from datahub_context import ruleset

    found = [
        f
        for f in ruleset.apply(
            standards.findings(repo) + run_lint(repo.pages(), config=repo.config()),
            _rules(repo.config()),
        )
        if f.path == rel
    ]
    if as_json:
        click.echo(
            output.envelope(
                "new",
                not any(f.level == "error" for f in found),
                path=rel,
                id=f"skill:{Path(rel).parent.name}"
                if kind == "skill"
                else (
                    yaml.safe_load(text.split("---\n")[1])
                    if text.startswith("---")
                    else yaml.safe_load(text)
                ).get("id"),
                findings=[output.finding_json(f) for f in found],
                todo=[
                    {
                        "kind": "edit",
                        "path": rel,
                        "detail": (
                            f"write {'reference_answer' if grading == 'answer' else 'reference_query'} (NEW001 "
                            "until you do); tier candidate informs PRs, locked with a real owner blocks them once "
                            "you trust it"
                            if kind == "eval"
                            else "write the page (NEW001 until you do); hygiene_filter: filters every query "
                            "must apply (rows that are never real, like is_test = false); required_filters: "
                            "filters each question must choose (a date range)"
                            if kind == "table"
                            else SKILL_TODO
                            if kind == "skill"
                            else "write the page (NEW001 until you do)"
                        ),
                    }
                ],
                next=["ctx check"],
            )
        )
        return
    click.echo(click.style("created ", fg="green") + rel)
    if kind == "skill":
        click.echo(f"todo: {SKILL_TODO}")
        click.echo("next: ctx check")
        return
    slug = Path(rel).stem
    if "_" in name and "_" not in slug and "-" in slug:
        # Said, not silent: a team converting its own files looks for the name it gave.
        click.echo(
            f"note: named {slug}, not {name}: ctx names files and ids with dashes"
        )
    click.echo(f"todo: write it ({rel})")
    click.echo("next: ctx check")


@main.command(short_help="Where things stand, and what to run next")
@repo_opt
@root_opt
@json_opt
def status(repo_path: Path, root: str, as_json: bool) -> None:
    """Where the repo stands and what to run next: checks, your branch, affected evals, copies, tooling."""
    from datahub_context import output
    from datahub_context.status import collect

    repo_path, root = _locate(repo_path, root)
    if not (repo_path / root / "ctx.yaml").exists():
        msg = f"{repo_path.resolve()} is not a context repo (no ctx.yaml here or above)"
        data_repo = any(
            (repo_path / f).exists()
            for f in ("dbt_project.yml", "models", "pyproject.toml", ".git")
        )
        step = (
            "ctx init . --embedded --from-datahub"
            if data_repo
            else "ctx init <dir> --from-datahub"
        )
        todo = [
            {
                "kind": "read",
                "path": None,
                "detail": "`ctx explain start`: what a context repo is and how to begin",
            }
        ]
        try:
            gh.datahub_credentials(None)
        except RuntimeError:
            todo.insert(
                0,
                {
                    "kind": "edit",
                    "path": None,
                    "detail": "set DATAHUB_GMS_URL and DATAHUB_GMS_TOKEN (a DataHub access token), or run "
                    "`datahub init`; never write the token into the repo",
                },
            )
        if as_json:
            click.echo(
                output.envelope("status", False, error=msg, next=[step], todo=todo)
            )
        else:
            click.echo(f"error: {msg}\nnext: {step}", err=True)
            for t in todo:
                click.echo(f"todo: {t['detail']}", err=True)
        raise SystemExit(output.EXIT_ENV)
    st = collect(repo_path, root)
    if as_json:
        click.echo(output.envelope("status", st["check"]["errors"] == 0, **st))
        return
    prof = st["profile"]
    std = ", ".join(
        f"{m.name} {prof[m.name]}" for m in standard.manifests() if m.name in prof
    )
    click.echo(
        click.style(st["project"] or repo_path.resolve().name, bold=True)
        + f"  profile {prof.get('version', '?')} ({std})"
    )
    pages = ", ".join(f"{n} {k}" for k, n in st["pages"].items() if k != "eval")
    evals = ", ".join(f"{n} {t}" for t, n in st["evals"].items())
    rows = [("pages", pages or "none")]
    if st["metrics"] or st["semantic_models"]:
        rows.append(
            (
                "metrics",
                f"{st['metrics']} ({st['semantic_models']} semantic "
                f"{'model' if st['semantic_models'] == 1 else 'models'})",
            )
        )
    rows += [
        ("evals", f"{sum(st['evals'].values())} ({evals})" if evals else "none"),
    ]
    c = st["check"]
    rows.append(
        (
            "check",
            click.style(f"{c['errors']} errors", fg="red" if c["errors"] else "green")
            + f", {c['warnings']} warnings",
        )
    )
    b = st["branch"]
    if b["changed"]:
        n = len(b["affected_evals"])
        rows.append(
            (
                "branch",
                f"{len(b['changed'])} file(s) changed; {n} eval(s) affected"
                + (
                    f" (ctx test runs the first {st['test']['runs']})"
                    if st["test"]["affected"] > st["test"]["runs"]
                    else ""
                )
                + (" (context and evals mixed: split the PR)" if b["mixed"] else ""),
            )
        )
    else:
        rows.append(("branch", "no changes"))
    if st["copies"]:
        cp = st["copies"]
        rows.append(
            (
                "copies",
                f"{cp['supersedes']} DataHub copies mapped across {cp['mapped_pages']} pages; {cp['review']} to review",
            )
        )
    if st["deploy_mode"]:
        from datahub_context import deploy_mode as dm

        rows.append(
            (
                "deploy",
                dm.describe(st["deploy_mode"])
                if st["deploy_mode"] == dm.MERGE
                else click.style(
                    dm.describe(st["deploy_mode"]),
                    fg="yellow" if st["deploy_mode"] == dm.DRY_RUN else "red",
                ),
            )
        )
    t = st["tooling"]
    rows.append(
        (
            "tooling",
            "current"
            if t["current"]
            else click.style("out of date: " + ", ".join(t["stale"]), fg="yellow"),
        )
    )
    a = st["access"]
    rows.append(
        (
            "access",
            f"DataHub {(a['datahub_url'] + ' from ' + a['credentials_from']) if a['datahub_credentials'] else 'none (datahub init, or --profile)'}, gh {'yes' if a['gh'] else 'no'}",
        )
    )
    for k, v in rows:
        click.echo(f"  {k:<8} {v}")
    for t in st["todo"]:
        click.echo(f"todo: {t['detail']}" + (f" ({t['path']})" if t["path"] else ""))
        for item in (t.get("items") or [])[:5]:
            click.echo(f"        {item['page']} → {item['title']} ({item['match']})")
        if len(t.get("items") or []) > 5:
            click.echo(f"        ... and {len(t['items']) - 5} more")
    for step in st["next"]:
        click.echo(f"next: {step}")
    if not st["next"] and not st["todo"]:
        click.echo(click.style("✓ nothing to do", fg="green"))


def _explain_rules(repo_path: Path, root: str, as_json: bool) -> None:
    """The rules topic, then every rule: in the recommended preset, and whether it runs in this repo."""
    from datahub_context import output, ruleset
    from datahub_context.rules import RULES, as_dict
    from datahub_context.topics import TOPICS

    title, text = TOPICS["rules"]
    here = None
    try:
        located, located_root = _locate(repo_path, root)
        from datahub_context.pages import Repo

        repo = Repo(located, root=located_root)
        if repo.read("ctx.yaml") is not None:
            here = _rules(repo.config())
    except (click.ClickException, OSError, ValueError):
        here = None
    recommended = ruleset.PRESETS[ruleset.DEFAULT_PRESET]
    rows = [
        {
            **as_dict(r),
            "recommended": r.id in recommended,
            "runs_here": None if here is None else r.id in here.active,
            "severity_here": None if here is None else here.severity.get(r.id),
        }
        for r in RULES.values()
    ]
    if as_json:
        click.echo(
            output.envelope(
                "explain",
                True,
                topic={"name": "rules", "title": title, "text": text},
                presets={name: sorted(ids) for name, ids in ruleset.PRESETS.items()},
                default_preset=ruleset.DEFAULT_PRESET,
                here=None if here is None else ruleset.describe(here),
                rules=rows,
                next=[],
            )
        )
        return
    click.echo(click.style(title, bold=True) + "\n\n" + text + "\n")
    if here is not None:
        click.echo(ruleset.describe(here) + "\n")
    head = f"  {'ID':<7} {'recommended':<12} {'here':<6} title"
    click.echo(head if here is not None else head.replace(f"{'here':<6} ", ""))
    for row in rows:
        rec = "yes" if row["recommended"] else "-"
        cell = "" if here is None else f"{('yes' if row['runs_here'] else '-'):<6} "
        click.echo(f"  {row['id']:<7} {rec:<12} {cell}{row['title']}")


@main.command(short_help="The guide: how ctx works, and why a rule exists")
@click.argument("rule_id", required=False)
@click.option("--all", "everything", is_flag=True, help="Print every topic in full.")
@repo_opt
@root_opt
@json_opt
def explain(
    rule_id: str | None, everything: bool, repo_path: Path, root: str, as_json: bool
) -> None:
    """The ctx guide. With no argument: what ctx is, the topics (`ctx explain <topic>`) and the rules.
    With a topic: how that part works, what to run, what stops it. With a rule id (IDX001): why it exists and
    how to fix it. --all prints every topic."""
    from datahub_context import output
    from datahub_context.rules import RULES, as_dict
    from datahub_context.topics import INTRO, SUMMARIES, TOPICS

    if everything:
        if as_json:
            click.echo(
                output.envelope(
                    "explain",
                    True,
                    topics=[
                        {"name": k, "title": t, "text": x}
                        for k, (t, x) in TOPICS.items()
                    ],
                    next=[],
                )
            )
            return
        for k, (t, x) in TOPICS.items():
            click.echo(click.style(f"{t}  (ctx explain {k})", bold=True) + f"\n\n{x}\n")
        return
    if not rule_id:
        if as_json:
            click.echo(
                output.envelope(
                    "explain",
                    True,
                    intro=INTRO,
                    rules=[as_dict(r) for r in RULES.values()],
                    topics=[
                        {"name": k, "title": t, "summary": SUMMARIES[k]}
                        for k, (t, _) in TOPICS.items()
                    ],
                    next=[],
                )
            )
            return
        click.echo(INTRO + "\n\nTopics (ctx explain <topic>; --all prints them all):")
        for k, summary in SUMMARIES.items():
            click.echo(f"  {k:<13} {summary}")
        click.echo("\nRules (ctx explain <RULE> says why and how to fix):")
        for each in RULES.values():
            click.echo(f"  {each.id}  {each.title}")
        return
    if rule_id.lower() == "rules":
        _explain_rules(repo_path, root, as_json)
        return
    topic = TOPICS.get(rule_id.lower())
    if topic:
        title, text = topic
        if as_json:
            click.echo(
                output.envelope(
                    "explain",
                    True,
                    topic={"name": rule_id.lower(), "title": title, "text": text},
                    # §5.2: the eval format's schema, so a tool with only the installed ctx can check a file.
                    **(
                        {"schema": eval_version.schema(1)}
                        if rule_id.lower() == "evals"
                        else {}
                    ),
                    next=[],
                )
            )
            return
        click.echo(click.style(title, bold=True) + "\n\n" + text)
        return
    r = RULES.get(rule_id.upper())
    if r is None:
        raise click.UsageError(f"no rule or topic {rule_id}; `ctx explain` lists them")
    d = as_dict(r)
    if as_json:
        click.echo(output.envelope("explain", True, rule=d, next=[]))
        return
    click.echo(click.style(f"{r.id}: {r.title}", bold=True))
    click.echo(f"\n{r.why}\n")
    ex = d["example"]
    if isinstance(ex, dict):
        for label, color in (("bad", "red"), ("good", "green")):
            click.echo(click.style(f"{label}:", fg=color, bold=True))
            for line in str(ex[label]).splitlines():
                click.echo(f"  {line}")
        click.echo()
    if r.fix:
        click.echo(
            f"fix: {r.fix}" + ("  (safe: ctx check --fix applies it)" if r.safe else "")
        )


@main.command(short_help="Move the repo to this ctx's profile (review the diff)")
@repo_opt
@root_opt
@click.option("--dry-run", is_flag=True, help="Show the diff; write nothing.")
@click.option("--stat", is_flag=True, help="With --dry-run: file names only, no diff.")
@click.option(
    "--github",
    "github_settings",
    is_flag=True,
    help="Also move the repo's GitHub settings (needs gh and repo admin): branch protection's required checks get "
    "the new names (eval-gate becomes ctx-test), and the skip label becomes ctx:skip-evals. Run it after the "
    "upgrade PR merges.",
)
@json_opt
def upgrade(
    repo_path: Path,
    root: str,
    dry_run: bool,
    stat: bool,
    github_settings: bool,
    as_json: bool,
) -> None:
    """Move the repo to this ctx's profile: pages, ctx.yaml, AGENTS.md, workflows and listings.

    Run it with --dry-run first and read the diff; then run it and commit the change on its own. A repo from an
    earlier ctx keeps a temporary eval-gate job, so its branch protection keeps passing; once the upgrade PR has
    merged, `ctx upgrade --github` switches protection to the new check names and removes that job.
    """
    import difflib
    import shutil
    import tempfile

    from datahub_context import output
    from datahub_context.migrate import kind_changes
    from datahub_context.migrate import upgrade as run_upgrade

    repo_path, root = _locate(repo_path, root)
    from datahub_context.migrate import unused_key_notes

    # What the upgrade decides for imported evals, said as a review item: from the run itself, so it says what
    # the upgrade wrote.
    evals_notes: list[dict[str, str]] = []
    cfg_file = repo_path / root / "ctx.yaml" if root else repo_path / "ctx.yaml"
    cfg_notes = (
        unused_key_notes(cfg_file.read_text(encoding="utf-8"))
        if cfg_file.exists()
        else []
    )
    github: dict[str, Any] | None = None
    if github_settings:
        from datahub_context.pages import Repo

        slug = _github_repo(Repo(repo_path, root=root))
        if not slug:
            raise click.UsageError(
                "--github needs the repo's GitHub name (an origin remote on github.com)"
            )
        github = gh.migrate_github(slug, dry_run)
    drop_alias = bool(github and github["gate_retired"])
    diff: list[str] = []
    if dry_run:
        with tempfile.TemporaryDirectory() as d:
            copy = Path(d) / "repo"
            shutil.copytree(repo_path, copy, ignore=shutil.ignore_patterns(".git"))
            changed = run_upgrade(
                copy,
                root,
                drop_gate_alias=drop_alias,
                notes=evals_notes,
                history=repo_path,
            )
            for entry in changed:
                rel = entry.removesuffix(" (removed)")
                old = (
                    (repo_path / rel).read_text(encoding="utf-8", errors="replace")
                    if (repo_path / rel).exists()
                    else ""
                )
                new = (
                    (copy / rel).read_text(encoding="utf-8", errors="replace")
                    if (copy / rel).exists()
                    else ""
                )
                diff += difflib.unified_diff(
                    old.splitlines(keepends=True),
                    new.splitlines(keepends=True),
                    f"a/{rel}",
                    f"b/{rel}",
                )
    else:
        changed = run_upgrade(
            repo_path, root, drop_gate_alias=drop_alias, notes=evals_notes
        )
    steps = (["ctx upgrade"] if dry_run else ["ctx check"]) if changed else []
    todo = kind_changes(repo_path, root) + cfg_notes + evals_notes
    if as_json:
        click.echo(
            output.envelope(
                "upgrade",
                True,
                dry_run=dry_run,
                changed=changed,
                github=github,
                diff="".join(diff) or None,
                next=steps,
                todo=todo,
            )
        )
        return
    for t in todo:
        click.echo(f"review: {t['path']}: {t['detail']}")
    if github:
        for line in github["actions"]:
            click.echo(f"github{' (would)' if dry_run else ''}: {line}")
        for line in github["notes"]:
            click.echo(f"github: {line}", err=True)
    if dry_run and not stat:
        for line in diff:
            color = (
                "green"
                if line.startswith("+")
                else "red"
                if line.startswith("-")
                else "cyan"
                if line.startswith("@@")
                else None
            )
            click.echo(click.style(line.rstrip("\n"), fg=color))
    verb = "would change" if dry_run else "changed"
    if stat or not dry_run:
        for path in changed:
            click.echo(f"{verb} {path}")
    click.echo(
        f"{len(changed)} file(s) {verb}"
        if changed
        else click.style("✓ already current", fg="green")
    )
    for step in steps:
        click.echo(f"next: {step}")


@main.group(
    name="standards",
    short_help="The open standards the repo is written in: list them, turn one on or off",
)
# The standards commands import what they use in their bodies, as the rest of cli.py does, so `ctx --help` stays
# fast.
def standards_group() -> None:
    """The open standards a context repo is written in. OKF is every page's format and always on. The others are
    the team's choice: ctx.yaml's `profile` names each one the repo uses, and only those have folders and are
    checked. `ctx init --standard` picks them up front; these commands change the choice later."""


def _standards_repo(
    repo_path: Path, root: str
) -> tuple[Path, Path, str, dict[str, Any]]:
    """(git top level, context root, ctx.yaml's text, ctx.yaml)."""
    import yaml

    repo_path, root = _locate(repo_path, root)
    ctx_dir = repo_path / root
    path = ctx_dir / "ctx.yaml"
    if not path.is_file():
        raise click.ClickException(f"no ctx.yaml in {ctx_dir}; run ctx init first")
    # Bytes, not read_text: ctx.yaml keeps its own line endings when ctx standards edits it.
    text = path.read_bytes().decode("utf-8")
    try:
        cfg = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise click.ClickException(f"ctx.yaml is not YAML ctx can read: {e}") from e
    return repo_path, ctx_dir, text, cfg if isinstance(cfg, dict) else {}


def _standards_write(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _standards_edit(edit: Callable[[], str], name: str, version: str | None) -> str:
    """ctx.yaml after `edit`, or a ClickException saying what to change by hand when ctx cannot edit it in place."""
    from datahub_context import repo_standards as rs

    try:
        return edit()
    except rs.ProfileLayoutError as e:
        what = (
            f"set `{name}: {version}` under profile"
            if version
            else f"remove `{name}` from profile"
        )
        raise click.ClickException(
            f"{e}, so ctx cannot edit it in place: {what} in ctx.yaml by hand"
        ) from e


def _standards_current(cfg: dict[str, Any]) -> None:
    """Stop on a profile from before standards were a choice: there Ossie and RDF always apply."""
    if standard.legacy(cfg):
        prof = cfg.get("profile")
        version = prof.get("version") if isinstance(prof, dict) else None
        raise click.ClickException(
            f"ctx.yaml's profile ({'version ' + str(version) if version else 'no version'}) is from before "
            "standards were a choice, so Ossie and RDF always apply. Run `ctx upgrade` first: it pins the ones "
            "the repo uses, and then `ctx standards` can change them"
        )


def _standards_agents(
    ctx_dir: Path, before: tuple[str, ...], after: tuple[str, ...]
) -> str | None:
    """AGENTS.md rewritten for `after`, when it is exactly what this ctx wrote for `before`; else None."""
    from datahub_context import scaffold

    agents = ctx_dir / "AGENTS.md"
    if before == after or not agents.is_file():
        return None
    if agents.read_text(encoding="utf-8") == scaffold.agents_md(before):
        return scaffold.agents_md(after)
    return None


@standards_group.command("list")
@repo_opt
@root_opt
@json_opt
def standards_list(repo_path: Path, root: str, as_json: bool) -> None:
    """Each standard ctx knows: whether the repo uses it, the version it pins, what it is for and its folders."""
    from datahub_context import output

    _, _, _, cfg = _standards_repo(repo_path, root)
    raw = cfg.get("profile")
    profile: dict[str, Any] = raw if isinstance(raw, dict) else {}
    rows: list[dict[str, Any]] = [
        {
            "name": m.name,
            "on": standard.named(m, cfg),
            "pinned": profile[m.name] if standard.is_pin(profile.get(m.name)) else None,
            "version": m.version,
            "always": m is standard.OKF,
            "about": m.about,
            "folders": [f"{f}/" for f in m.folders],
        }
        for m in standard.manifests()
    ]
    off = [r["name"] for r in rows if not r["on"]]
    # A legacy profile cannot change its standards until ctx upgrade pins them.
    next_steps = (
        ["ctx upgrade"]
        if standard.legacy(cfg)
        else [f"ctx standards add {off[0]}"]
        if off
        else []
    )
    if as_json:
        click.echo(
            output.envelope("standards list", True, standards=rows, next=next_steps)
        )
        return
    width = max(len(m.name) for m in standard.manifests())
    for r in rows:
        state = "always" if r["always"] else ("on" if r["on"] else "off")
        pin = str(r["pinned"] or (r["version"] if r["on"] else "-"))
        where = f"  {', '.join(r['folders'])}" if r["folders"] else ""
        click.echo(f"{r['name']:<{width}}  {state:<6}  {pin:<11}  {r['about']}{where}")
    for step in next_steps:
        click.echo(f"next: {step}")


@standards_group.command("add")
@click.argument("name", type=click.Choice([m.name for m in standard.choosable()]))
@click.option(
    "--version",
    "pin",
    help="The version to pin (default: the one this ctx checks; `ctx standards list` shows it).",
)
@repo_opt
@root_opt
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@json_opt
def standards_add(
    name: str, pin: str | None, repo_path: Path, root: str, dry_run: bool, as_json: bool
) -> None:
    """Turn a standard on: pin it in ctx.yaml's `profile`, create its folders (a README at the root, and the
    domain folders `ctx new` writes to), and refresh the listings and AGENTS.md. Existing files are never
    overwritten; running it again changes nothing.

    Exit 0, or 2 for a version this ctx does not check."""
    from datahub_context import output
    from datahub_context import repo_standards as rs
    from datahub_context.migrate import write_indexes

    m = standard.get(name)
    version = pin or m.version
    if version not in m.supported:
        raise click.UsageError(
            f"{name} {version}: this ctx checks {name} {', '.join(m.supported)}"
        )
    _, ctx_dir, text, cfg = _standards_repo(repo_path, root)
    telemetry.note(standard=name)
    _standards_current(cfg)
    before = standard.chosen(cfg)
    already = standard.named(m, cfg) and (
        not pin or str((cfg.get("profile") or {}).get(name)) == version
    )
    new_text = (
        text
        if already
        else _standards_edit(lambda: rs.set_pin(text, name, version), name, version)
    )
    files = rs.starting_files(ctx_dir, cfg, name)
    agents = _standards_agents(ctx_dir, before, tuple(dict.fromkeys([*before, name])))
    changed = (
        (["ctx.yaml"] if new_text != text else [])
        + sorted(files)
        + (["AGENTS.md"] if agents else [])
    )
    if not dry_run:
        if new_text != text:
            _standards_write(ctx_dir / "ctx.yaml", new_text)
        for rel, body in files.items():
            (ctx_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            (ctx_dir / rel).write_text(body, encoding="utf-8")
        if agents:
            (ctx_dir / "AGENTS.md").write_text(agents, encoding="utf-8")
        changed += [p for p in write_indexes(ctx_dir) if p not in changed]
    notes = []
    if dry_run and changed:
        notes.append("the index.md listings are rewritten too, as ctx check --fix does")
    if (ctx_dir / "AGENTS.md").is_file() and not agents and name not in before:
        notes.append(
            "AGENTS.md is not the one ctx wrote, so it does not mention "
            + name
            + " yet; ctx upgrade refreshes it"
        )
    next_steps = ["ctx check"] if changed else []
    if as_json:
        click.echo(
            output.envelope(
                "standards add",
                True,
                standard=name,
                version=version,
                dry_run=dry_run,
                already=already and not files,
                files=changed,
                notes=notes,
                next=next_steps,
            )
        )
        return
    if already and not files:
        click.echo(f"{name} is already on ({version}); nothing to do")
        return
    verb = "would change" if dry_run else "changed"
    click.echo(
        f"{name} {version} is on" if not dry_run else f"would turn on {name} {version}"
    )
    for rel in changed:
        click.echo(f"  {verb}: {rel}")
    for n in notes:
        click.echo(f"note: {n}")
    for step in next_steps:
        click.echo(f"next: {step}")


@standards_group.command("remove")
@click.argument("name", type=click.Choice([m.name for m in standard.choosable()]))
@repo_opt
@root_opt
@click.option("--dry-run", is_flag=True, help="Show what would change; change nothing.")
@json_opt
def standards_remove(
    name: str, repo_path: Path, root: str, dry_run: bool, as_json: bool
) -> None:
    """Turn a standard off: drop its pin from ctx.yaml's `profile` and refresh the listings and AGENTS.md. Its files
    stay where they are, as ordinary files ctx check no longer reads: delete them, or keep them, in the same PR."""
    from datahub_context import output
    from datahub_context import repo_standards as rs
    from datahub_context.migrate import write_indexes

    m = standard.get(name)
    _, ctx_dir, text, cfg = _standards_repo(repo_path, root)
    telemetry.note(standard=name)
    _standards_current(cfg)
    before = standard.chosen(cfg)
    if not standard.named(m, cfg):
        if as_json:
            click.echo(
                output.envelope(
                    "standards remove",
                    True,
                    standard=name,
                    dry_run=dry_run,
                    already=True,
                    files=[],
                    left=[],
                    notes=[],
                    next=[],
                )
            )
        else:
            click.echo(f"{name} is already off; nothing to do")
        return
    new_text = _standards_edit(lambda: rs.drop_pin(text, name), name, None)
    agents = _standards_agents(ctx_dir, before, tuple(n for n in before if n != name))
    left = rs.files_under(ctx_dir, cfg, name)
    changed = ["ctx.yaml"] + (["AGENTS.md"] if agents else [])
    if not dry_run:
        _standards_write(ctx_dir / "ctx.yaml", new_text)
        if agents:
            (ctx_dir / "AGENTS.md").write_text(agents, encoding="utf-8")
        changed += [p for p in write_indexes(ctx_dir) if p not in changed]
    notes = []
    if dry_run:
        notes.append("the index.md listings are rewritten too, as ctx check --fix does")
    if (ctx_dir / "AGENTS.md").is_file() and not agents:
        notes.append(
            f"AGENTS.md is not the one ctx wrote, so it still describes {name}; edit it, or ctx upgrade refreshes it"
        )
    if left:
        notes.append(
            f"{len(left)} file(s) under {', '.join(f + '/' for f in m.folders)} stay as ordinary files that "
            "ctx check no longer reads; delete them or keep them"
        )
    if as_json:
        click.echo(
            output.envelope(
                "standards remove",
                True,
                standard=name,
                dry_run=dry_run,
                already=False,
                files=changed,
                left=left,
                notes=notes,
                next=["ctx check"],
            )
        )
        return
    verb = "would change" if dry_run else "changed"
    click.echo(f"{name} is off" if not dry_run else f"would turn off {name}")
    for rel in changed:
        click.echo(f"  {verb}: {rel}")
    for n in notes:
        click.echo(f"note: {n}")
    click.echo("next: ctx check")


@main.command(name="index", hidden=True)
@repo_opt
@root_opt
@click.pass_context
def index_(ctx: click.Context, repo_path: Path, root: str) -> None:
    """Same as `ctx check --fix`."""
    ctx.invoke(check, repo_path=repo_path, root=root, fix=True)


@main.group(short_help="Make git the source of truth in DataHub")
def cutover() -> None:
    """Make the context repo the source of truth in DataHub."""


@cutover.command("plan")
@repo_opt
@root_opt
@click.option(
    "--old-repo",
    "old_repos",
    multiple=True,
    help="Repo whose GitHub source must be disabled. Repeatable.",
)
@click.option("--branch", default="main", show_default=True)
@click.option(
    "--out",
    "out_path",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the plan here.",
)
def cutover_plan(
    repo_path: Path, root: str, old_repos: list[str], branch: str, out_path: Path | None
) -> None:
    """Steps for an admin: disable old sources, keep existing URNs, publish, unpublish copies. Changes nothing."""
    repo_path, root = _locate(repo_path, root)
    from datahub_context import cutover as co
    from datahub_context import reconcile as rc
    from datahub_context.pages import Repo

    m = rc.load_map(Repo(repo_path, root=root).read(rc.MAP_PATH))
    if not m:
        raise click.ClickException("no identity map; run `ctx reconcile --write` first")
    text = co.render(co.plan(m, list(old_repos), branch=branch, root=root))
    click.echo(text)
    if out_path:
        out_path.write_text(text)


def _retire_repo(
    at_ref: Any,
    owner_repo: str,
    sha: str,
    retirement: Any,
    *,
    server: str,
    token: str,
    dry_run: bool,
    max_retire: int,
    as_json: bool,
) -> None:
    """`ctx deploy` for a repo whose map says it moved or retired: unpublish what it published, write nothing."""
    from datahub.ingestion.graph.client import DataHubGraph
    from datahub.ingestion.graph.config import DatahubClientConfig

    from datahub_context import deploy as dp
    from datahub_context import output
    from datahub_context import retire as rt

    def stop(message: str, code: int) -> None:
        if as_json:
            click.echo(output.envelope("deploy", False, repo=owner_repo, error=message))
        else:
            _deploy_failed(f"not deployed: {message}")
        raise SystemExit(code)

    left = dp.published_files(at_ref)
    problems = list(retirement.errors)
    if left:
        problems.append(
            f"the repo still has {len(left)} pages to publish ({', '.join(left[:3])}"
            f"{', ...' if len(left) > 3 else ''}): remove them, or drop moved_to/retired from "
            f"{'.ctx/datahub.yaml'}"
        )
    if problems:
        stop("; ".join(problems), output.EXIT_FINDINGS)
    run_gql = rt.graphql_runner(
        DataHubGraph(DatahubClientConfig(server=server, token=token or None))
    )
    try:
        current = rt.owned(run_gql, owner_repo)
    except Exception as e:  # noqa: BLE001 - DataHub unreachable or refusing reads: nothing is written yet
        stop(
            f"could not list the documents this repo published: {str(e)[:200]}",
            output.EXIT_ENV,
        )
    urns = rt.to_unpublish(current)
    too_big = rt.too_many(urns, max_retire, "documents")
    if too_big:
        stop(too_big, output.EXIT_FINDINGS)
    done = rt.Outcome() if dry_run else rt.unpublish(run_gql, urns)
    failed = bool(done.failed)
    report = {
        "documents_found": len(current),
        "already_unpublished": len(current) - len(urns),
        "unpublished" if not dry_run else "would_unpublish": len(done.unpublished)
        if not dry_run
        else len(urns),
    }
    cause = (
        f"could not unpublish {len(done.failed)} documents: "
        + "; ".join(f"{u} ({m})" for u, m in list(done.failed.items())[:3])
        if failed
        else None
    )
    successor = f" (moved to {retirement.moved_to})" if retirement.moved_to else ""
    if as_json:
        click.echo(
            output.envelope(
                "deploy",
                not failed,
                dry_run=dry_run,
                repo=owner_repo,
                commit=sha,
                retired=True,
                moved_to=retirement.moved_to,
                report=report,
                error=cause,
                next=["ctx deploy"] if dry_run and not failed else [],
            )
        )
    else:
        counts = ", ".join(f"{k}={v}" for k, v in report.items())
        if failed:
            click.echo(f"✗ retiring {owner_repo}@{sha[:10]} failed: {counts}", err=True)
            click.echo(f"  {cause}", err=True)
        else:
            verb = "would retire" if dry_run else "retired"
            click.echo(f"{verb} {owner_repo}@{sha[:10]}{successor}: {counts}")
        if dry_run:
            for u in urns:
                click.echo(f"  would unpublish {u}")
    raise SystemExit(output.EXIT_FINDINGS if failed else output.EXIT_OK)


def _write_back_proposals(
    target: dict[str, Any], owner_repo: str, keep_edits: bool
) -> tuple[tuple[Any, ...], str | None]:
    """(the open write-back pull requests, maybe none; why they could not be checked, or None). Asked only when
    `write_back` brings edits back as pull requests (`proposals` mode brings none back) and the run does not keep
    every edit anyway."""
    settings = wb.settings(target)
    if keep_edits or not settings or settings["mode"] != "pull_request":
        return (), None
    try:
        return wb.open_proposals(owner_repo, settings["app"]), None
    except wb.CannotCheck as e:
        return (), str(e)


def _proposed_label(proposals: Sequence[Any]) -> str:
    if not proposals:
        return ""
    if len(proposals) == 1:
        p = proposals[0]
        return (
            f"changed in DataHub, kept: write-back pull request #{p.number} proposes the change ({p.url}); "
            "merge it to keep the change, close it to get the repo's version back"
        )
    return (
        "changed in DataHub, kept: open write-back pull requests propose the changes; merge one to keep its "
        "change, close it to get the repo's version back"
    )


def _proposed_lines(drift: Any, proposals: Sequence[Any]) -> list[str]:
    """`_drift_lines` for the proposed pages, each naming every pull request that proposes it when several are open."""
    lines = _drift_lines(drift, only=drift.proposed)
    if len(proposals) < 2:
        return lines
    out = []
    for path, line in zip(drift.proposed, lines, strict=True):
        by = ", ".join(f"#{p.number} {p.url}" for p in proposals if path in p.paths)
        out.append(f"{line}: {by}" if by else line)
    return out


def _write_back_note(
    drift: Any,
    target: dict[str, Any],
    proposals: Sequence[Any] = (),
    cannot_check: str | None = None,
) -> list[str]:
    """Git approves changes even with `write_back` (SPEC §7.7): say what a replaced edit not yet proposed means."""
    if not (drift.overwritten and target.get("write_back")):
        return []
    settings = wb.settings(target)
    if settings and settings["mode"] == wb.PROPOSALS_MODE:
        return [
            "git is where changes are approved: write_back is in proposals mode, which brings back DataHub "
            "proposals, not edits, so these edits are not proposed (restore one from the page's history and "
            "propose it in DataHub or in the repo)"
        ]
    if cannot_check:
        return [
            f"! could not check for an open write-back pull request ({cannot_check}), so an edit it proposes was "
            "replaced too: restore it from the page's history"
        ]
    where = (
        f"not in write-back pull request #{proposals[0].number}"
        if len(proposals) == 1
        else "not in any open write-back pull request"
        if proposals
        else "no write-back pull request is open"
    )
    return [
        f"git is where changes are approved: {where}, so these edits are not proposed (restore one from the "
        "page's history and propose it in the repo)"
    ]


def _drift_markdown(
    page_diffs: dict[str, Any],
    drift: Any,
    owner_repo: str,
    sha: str,
    evals_not_deployed: list[str] | None = None,
    evals_unknown: list[str] | None = None,
) -> None:
    """In GitHub Actions: the diff as markdown in the job summary, and as the drift issue's whole body in the file
    CTX_DRIFT_ISSUE names (the drift workflow sets it, and uses the file when it is there)."""
    from datahub_context import drift_diff as dd

    evals = sum(1 for e in page_diffs.values() if e.get("eval"))
    what = " and ".join(
        x
        for x in ("pages" if len(page_diffs) > evals else "", "evals" if evals else "")
        if x
    )
    intro = [
        f"`ctx deploy --check` found {what} in DataHub that differ from `{owner_repo}` at `{sha[:10]}`. The next "
        "`ctx deploy` puts the repo's version back"
        + (
            " (DataHub keeps the replaced version in each page's history)"
            if "pages" in what
            else ""
        )
        + ". To keep a change made in DataHub, put it in the repo.",
    ]
    owner_pages, tag_pages = _added_pages(drift)
    if owner_pages:
        intro += ["", _sentence(ADDED_OWNERS.format(n=len(owner_pages)))]
    if tag_pages:
        intro += ["", _sentence(ADDED_TAGS.format(n=len(tag_pages)))]
    if drift.not_deployed:
        intro += [
            "",
            f"{len(drift.not_deployed)} pages changed in the repo are not in DataHub yet; the next `ctx deploy` "
            "publishes them.",
        ]
    if evals_not_deployed:
        intro += [
            "",
            f"{len(evals_not_deployed)} evals changed in the repo are not in DataHub yet; the next `ctx deploy` "
            "publishes them.",
        ]
    if evals_unknown:
        intro += ["", _EVALS_UNKNOWN.format(n=len(evals_unknown)) + "."]
    if drift.no_baseline:
        intro += [
            "",
            f"Could not tell for {len(drift.no_baseline)} pages (published before this check, and their deployed "
            "commit is not in this clone).",
        ]
    run = [
        os.environ.get(k, "")
        for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    ]
    footer = (
        [f"Checked {sha} in {run[0]}/{run[1]}/actions/runs/{run[2]}"]
        if all(run)
        else []
    )
    if any(e.get("withheld") for e in page_diffs.values()):
        intro += [
            "",
            f"DataHub's text and values are left out: the repo is public, or its visibility is unknown "
            f"(`{dd.KEY}` on the datahub target in ctx.yaml: `{dd.PRIVATE_ONLY}`, the default, shows them only in "
            f"a private repo; `{dd.ALWAYS}` shows them anyway). Run `ctx deploy --check --diff` locally to see them.",
        ]
    try:
        text = dd.markdown(page_diffs, intro=intro, footer=footer)
    except Exception as e:  # noqa: BLE001 - the check's result stands; only its report is missing
        click.echo(f"! could not write the drift report: {e}", err=True)
        return
    for var, mode in (("GITHUB_STEP_SUMMARY", "a"), ("CTX_DRIFT_ISSUE", "w")):
        path = os.environ.get(var)
        if not path:
            continue
        try:
            with open(path, mode, encoding="utf-8", errors="replace") as f:
                f.write(text)
        except Exception as e:  # noqa: BLE001 - the check's result stands; only its report is missing
            click.echo(f"! could not write {var} ({path}): {e}", err=True)


def _sentence(text: str) -> str:
    """`text` as a sentence in an issue: capitalised, with a full stop, and code in backticks kept."""
    return (text[:1].upper() + text[1:]).replace("owners.map", "`owners.map`").replace(
        "ctx.yaml", "`ctx.yaml`"
    ) + "."


def _print_diff(page_diffs: dict[str, Any], in_ci: bool) -> None:
    """The diff on stdout. In GitHub Actions it is cut to fit an issue, and workflow commands are off while it
    prints, so a page line such as `::error::` is text, not a command."""
    import secrets

    from datahub_context import drift_diff as dd

    try:
        lines = dd.text_lines(page_diffs, budget=dd.LOG_BUDGET if in_ci else None)
    except Exception as e:  # noqa: BLE001 - the check's result stands; only the diff is missing
        click.echo(f"! could not show the diff: {e}", err=True)
        return
    token = secrets.token_hex(16) if in_ci else None
    if token:
        click.echo(f"::stop-commands::{token}")
    for line in lines:
        click.echo(line.encode("utf-8", "replace").decode("utf-8"))
    if token:
        click.echo(f"::{token}::")


def _drift_lines(drift: Any, only: list[str] | None = None) -> list[str]:
    """One line per page changed in DataHub: the path, what changed, and who last edited it there."""
    paths = (
        only
        if only is not None
        else list(dict.fromkeys(drift.overwritten + drift.kept))
    )
    lines = []
    for path in paths:
        d = drift.details.get(path) or {}
        what = ", ".join(
            "title or text" if f == "content" else f for f in d.get("fields") or []
        )
        who = (
            f"; last edited by {d['by']}" + (f" at {d['at']}" if d.get("at") else "")
            if d.get("by") and "content" in (d.get("fields") or [])
            else ""
        )
        lines.append(f"{path} ({what}{who})" if what else path)
    if only is None:
        lines += _added_lines(drift)
    return lines


_EVALS_UNKNOWN = (
    "{n} evals differ from DataHub but can't be compared until the next ctx deploy records a digest in their "
    "marker (published before it carried one): not counted"
)


def _eval_drift_lines(edited: dict[str, list[str]]) -> list[str]:
    """One line per eval edited in DataHub (§5.8): the path and the fields that differ."""
    return [f"{path} (eval: {', '.join(fields)})" for path, fields in edited.items()]


def _added_lines(drift: Any) -> list[str]:
    """One line per page and key added in DataHub. Owners say where the page's owners come from, since a page that
    names none takes CODEOWNERS'; tags and terms are the file's."""
    from datahub_context import deploy as dp

    owners_from = getattr(drift, "owners_from", {}) or {}
    return [
        f"{path}: owners {', '.join(urns)} added in DataHub: "
        + dp.added_owners_advice(owners_from.get(path))
        if key == "owners"
        else f"{path}: {key} {', '.join(urns)} added in DataHub, not in the file"
        for path, by_key in drift.added_in_datahub.items()
        for key, urns in by_key.items()
    ]


def _added_pages(drift: Any) -> tuple[list[str], list[str]]:
    """(the pages with owners added in DataHub; those with tags or glossary terms added there)."""
    added = drift.added_in_datahub
    return (
        [p for p, by_key in added.items() if "owners" in by_key],
        [p for p, by_key in added.items() if set(by_key) - {"owners"}],
    )


# Where a page's owners come from, and what to do about owners added in DataHub: one place for the deploy's warning,
# its annotation and the drift issue.
ADDED_OWNERS = (
    "owners added in DataHub, on {n} pages (not removed). A page's owners come from its frontmatter `owners` when "
    "it names any, else from its CODEOWNERS line: add the person or group there (in CODEOWNERS, with owners.map in "
    "ctx.yaml where a GitHub handle or team differs from its DataHub user or group), or remove them in DataHub"
)
ADDED_TAGS = (
    "tags or glossary terms added in DataHub that the files do not have, on {n} pages (not removed): add them to "
    "the file, or remove them in DataHub"
)


@main.command(short_help="Publish the pages to DataHub (CI, on merge to main)")
@click.option("--ref", default=None, help="The commit to publish.  [default: HEAD]")
@click.option(
    "--branch",
    default="main",
    show_default=True,
    help="The branch name recorded on each document (its GitHub link).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Read DataHub, write nothing: the metadata goes to a local file to review.",
)
@click.option(
    "--on-merge",
    is_flag=True,
    help="Do what ctx.yaml `deploy` says a merge to main does: publish under merge, a dry run under dry_run. "
    "The deploy workflow passes it.",
)
@click.option(
    "--max-retire",
    type=int,
    default=25,
    show_default=True,
    help="Stop, before writing anything, if more superseded copies than this would be unpublished.",
)
@click.option(
    "--check",
    "check_only",
    is_flag=True,
    help="Report pages changed in DataHub that differ from the repo, write nothing; exit 1 if any.",
)
@click.option(
    "--diff",
    "show_diff",
    is_flag=True,
    help="With --check: show what differs, page by page: the text as a diff (- the repo, + DataHub) and the "
    "title, owners, tags and glossary terms that differ. In GitHub Actions --check shows it anyway.",
)
@click.option(
    "--keep-edits",
    is_flag=True,
    help="Keep changes made in DataHub this run instead of replacing them with the repo's version.",
)
@click.option(
    "--keep",
    "keep_paths",
    multiple=True,
    metavar="PATH",
    help="Like --keep-edits, for this page only (repeatable).",
)
# Replacing DataHub edits is the default now; these are accepted so existing workflows keep running.
@click.option("--overwrite-edits", is_flag=True, hidden=True)
@click.option("--overwrite", "overwrite_paths", multiple=True, hidden=True)
@env_opt
@repo_opt
@root_opt
@json_opt
def deploy(**kwargs: Any) -> None:
    """Publish the pages to DataHub with DataHub's own GitHub documents source, read from this clone.

    Documents get the connector's URNs, folders and change detection, so a repo can move between ctx deploy and
    the managed connector without duplicates. Frontmatter becomes the title and fm.<key> properties (fm.status,
    fm.grain, ...). Pages removed from the repo are removed from DataHub, and the copies listed under
    `supersedes` in .ctx/datahub.yaml are unpublished (reversible; only those still published are touched, and
    a run that would unpublish more than --max-retire stops before writing). A repo whose identity map says
    `moved_to: <owner>/<repo>` (or `retired: true`) unpublishes every document it published and writes none.
    Git wins: a page whose title, text, tags, owners or glossary terms were changed in DataHub gets the repo's
    version back, even if its file did not change, and the run lists it with who last edited it there (the
    replaced version stays in the page's history in DataHub). --keep PATH (or --keep-edits) keeps the change for
    this run. Tags, owners and terms added in DataHub that the file does not have are listed, not removed.
    --check reports all of this without writing, and exits 1 when DataHub differs from the repo; --diff adds what
    differs (the text as a diff, - the repo and + DataHub, and the title, owners, tags and terms). In GitHub Actions
    --check shows the diff anyway, cut to fit an issue, writes it to the job summary, and writes the drift issue's
    body to the file CTX_DRIFT_ISSUE names, when set.
    ctx.yaml `deploy` on the datahub target says what a merge to main does: `dry_run` (what ctx init writes)
    previews, writing a job summary of what would publish; `merge` publishes. --on-merge (the deploy workflow's)
    follows it; run by hand without it, ctx deploy publishes. Under dry_run, --check has nothing to compare.
    ctx.yaml `lifecycle` decides which pages publish (one held back is published as UNPUBLISHED, and again
    once it qualifies) and, on DataHub Cloud, certifies a page whose human `verified` stamp covers its current
    text (`human:<DataHub user id>`; the token needs Certify on documents), and says why for each stamped page it
    does not; a certified page whose text changed since is flagged, kept or cleared (ctx explain lifecycle).
    Then every installed deploy hook (ctx plugins) runs, to keep what the target asks the server to run in step
    with it: `write_back` (edits made in DataHub come back as pull requests) needs one, and the deploy refuses
    a target that sets it when none is installed.
    A page or eval whose YAML does not parse stops it before DataHub is read (exit 2; ctx check names the line);
    --check lists those files, compares the rest, and exits 1.
    Run it in CI after ctx check and ctx test, on merge to main. Needs: pip install 'datahub-context[deploy]'.

    \b
      ctx deploy --dry-run    # what would be written, to a file; nothing changes
      ctx deploy --check      # does DataHub differ from the repo? (exit 1 if so)
      ctx deploy --check --diff   # ...and what differs, page by page
      ctx deploy               # publish HEAD
      ctx deploy --on-merge    # what a merge does: publish, or only a dry run under deploy: dry_run
    """
    from datahub_context import output

    if kwargs["show_diff"] and not kwargs["check_only"]:
        raise click.UsageError("--diff shows what --check found: use it with --check")
    if not kwargs["check_only"]:
        _deploy(**kwargs)
        return
    try:
        broken = _unparsable(
            *_locate(kwargs["repo_path"], kwargs["root"]), kwargs["ref"]
        )
    except subprocess.CalledProcessError:
        broken = []  # not a git repo, or no such ref: the check itself says so
    if broken:
        click.echo(f"✗ {_unparsable_line(broken)}", err=True)
    try:
        _deploy(**kwargs)
    except SystemExit as e:
        if broken and not e.code:
            raise SystemExit(output.EXIT_FINDINGS) from None
        raise
    except Exception as e:  # noqa: BLE001 - exit 1 means "DataHub differs"; a check that broke must not say so
        click.echo(f"✗ could not check: {type(e).__name__}: {str(e)[:300]}", err=True)
        raise SystemExit(output.EXIT_ENV) from None
    if broken:
        raise SystemExit(output.EXIT_FINDINGS)


def _unparsable(repo_path: Path, root: str, ref: str | None) -> list[str]:
    """Pages and evals at the deployed commit whose YAML does not parse."""
    from datahub_context.pages import Repo

    head = Repo(repo_path, root=root).git("rev-parse", ref or "HEAD").strip()
    return Repo(repo_path, ref=head, root=root).unreadable()


def _unparsable_line(broken: list[str]) -> str:
    shown = ", ".join(broken[:5]) + (
        f" and {len(broken) - 5} more" if len(broken) > 5 else ""
    )
    return f"YAML that does not parse (OKF002; ctx check shows the line): {shown}"


def _dry_run_summary(
    at_ref: Any,
    owner_repo: str,
    sha: str,
    graph: dict[str, Any],
    held: dict[str, str],
    *,
    warnings: list[str],
    closing: str,
    say: bool,
    owners_checked: bool = False,
    published_anyway: Collection[str] = (),
    evals: list[str] | None = None,
    published: bool = False,
    owners_not_linked: list[str] | None = None,
    owner_entries: int | None = None,
    no_owners: str | None = None,
) -> None:
    """A deploy's GitHub job summary (when GITHUB_STEP_SUMMARY is set): what would publish (or, `published`, did),
    each eval (`evals`), and `closing`. With `say`, `closing` is also the run's last line, and an annotation in
    GitHub Actions."""
    from datahub_context import deploy as dp
    from datahub_context import deploy_mode as dm

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        # `published_anyway`: held back, but certified by a person in DataHub, so published (kept_certified).
        pages = dp.preview(at_ref, published_anyway)
        # Read from the repo too: a dry run without DataHub credentials has no lifecycle report.
        if "github_resolved" in graph:
            # Looked up in DataHub: each page's owners as the deploy links them (CODEOWNERS' apart).
            docs = graph.get("docs") or {}
            for p in pages:
                doc = docs.get(p["path"])
                if doc is not None:
                    p["linked"] = list(doc.get("owners") or [])
                    p["linked_codeowners"] = list(doc.get("codeowners_owners") or [])
        stubs = [p for p in dp.placeholders(at_ref) if p not in published_anyway]
        held = {**dict.fromkeys(stubs, starters.HELD), **held}
        text = dm.job_summary(
            owner_repo,
            sha,
            pages,
            # Looked up in DataHub, each owner it lacks is among `warnings`; else the repo alone can only guess.
            no_identity=[]
            if owners_checked
            else dm.no_identity_owners(pages, dp.owner_urn),
            held=held,
            unresolved=list(graph.get("unresolved") or []),
            warnings=warnings,
            closing=closing,
            evals=evals,
            published=published,
            owners_not_linked=owners_not_linked,
            owner_entries=owner_entries,
            no_owners=no_owners,
        )
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(text)
    if say:
        click.echo(closing)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            click.echo(f"::notice title=ctx deploy::{closing}", err=True)


def _eval_lines(
    hook_runs: list[Any], evals_note: str | None, repo: Any, target: dict[str, Any]
) -> list[str] | None:
    """Each eval the deploy publishes, for its job summary: what the deploy hook that publishes them did to each
    (an eval only its marker changes is a marker-only update), then the ones it left as they are. None when the
    repo has no evals."""
    from datahub_context import deploy_evals as de

    evals = de.collect(repo, repo.config())[0]
    if not evals:
        return None
    if not de.enabled(target):
        return [
            f"{len(evals)} eval(s) not published: `evals: false` on the datahub target leaves DataHub's evals alone"
        ]
    if evals_note:
        return [evals_note]
    lines = [a for h in hook_runs for a in h.actions]
    lines += [f"{h.name}: skipped ({h.skipped})" for h in hook_runs if h.skipped]
    lines += [f"{h.name}: failed ({h.error})" for h in hook_runs if h.error]
    if any(h.skipped or h.error for h in hook_runs) or not hook_runs:
        return lines  # nothing to say of the others: no hook compared them
    named = " ".join(lines)
    lines += [
        f"{e.id}: unchanged"
        for e in evals
        if e.tier != "retired"
        and not re.search(rf"(?<![\w:.-]){re.escape(e.id)}(?![\w.-])", named)
    ]
    return lines


def _link_notes_markdown(notes: list[str]) -> str:
    """A publishing run's job summary: the links it left out (a dry run's summary lists them itself)."""
    from datahub_context import deploy_mode as dm

    return "\n".join(
        ["### ctx deploy: links left out", ""]
        + [f"- {dm.cell(n)}" for n in notes]
        + ["", ""]
    )


def _workflow_data(text: str) -> str:
    """Text for a GitHub Actions workflow command, escaped as GitHub reads it back."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _deploy_failed(line: str, why: str | None = None) -> None:
    """Why a deploy failed: `✗ <line>` (and `why` under it) on stderr and, in GitHub Actions, the same as an error
    annotation, so the run's page says why instead of only "Process completed with exit code 3"."""
    click.echo(f"✗ {line}", err=True)
    if why:
        click.echo(f"  {why}", err=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        text = f"{line}: {why}" if why else line
        click.echo(f"::error title=ctx deploy::{_workflow_data(text)}", err=True)


def _held_stubs(paths: list[str], shown: int = 20) -> str:
    """One line for every page deploy holds back as init's starter, naming up to `shown` of them."""
    names = ", ".join(paths[:shown]) + (
        f" and {len(paths) - shown} more" if len(paths) > shown else ""
    )
    return (
        f"held back, published as UNPUBLISHED until written ({starters.HELD}): {names}"
    )


def _uncommitted(repo: Any) -> list[str]:
    """Files under the context root that differ from the last commit (untracked ones included), which a deploy of
    HEAD does not read."""
    try:
        out = repo.git(
            "-c",
            "core.quotePath=false",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--",
            repo.prefix or ".",
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return []
    paths: list[str] = []
    items = iter(out.split("\0"))
    for item in items:
        if len(item) < 4:
            continue
        paths.append(item[3:])
        if "R" in item[:2] or "C" in item[:2]:
            next(items, None)  # -z puts a rename's source after its destination
    return [
        p
        for p in paths
        if p.startswith(repo.prefix) and not repo.excluded(p[len(repo.prefix) :])
    ]


def _deploy(
    ref: str | None,
    branch: str,
    dry_run: bool,
    on_merge: bool,
    max_retire: int,
    check_only: bool,
    show_diff: bool,
    keep_edits: bool,
    keep_paths: tuple[str, ...],
    overwrite_edits: bool,
    overwrite_paths: tuple[str, ...],
    datahubenv: Path | None,
    repo_path: Path,
    root: str,
    as_json: bool,
) -> None:
    """`ctx deploy` itself (see `deploy`)."""
    import time

    from datahub_context import deploy as dp
    from datahub_context import drift_diff as dd
    from datahub_context import output
    from datahub_context.answer_check import cache_dir
    from datahub_context.pages import Repo

    repo_path, root = _locate(repo_path, root)
    if check_only:
        dry_run = True
    if overwrite_edits or overwrite_paths:
        click.echo(
            "note: --overwrite and --overwrite-edits are the default now (git wins); --keep PATH keeps an edit",
            err=True,
        )
    repo = Repo(repo_path, root=root)
    try:
        target = dp.datahub_target(repo.config())
    except ValueError as e:
        raise click.UsageError(f"ctx.yaml {e}") from None
    if target is None:
        raise click.UsageError("ctx.yaml publish.targets has no datahub target")
    if (target.get("mode") or "push") != "push":
        raise click.UsageError(
            f"publish mode {target.get('mode')!r} is not built yet; only push (SPEC.md 7.5)"
        )
    from datahub_context import deploy_evals as de
    from datahub_context import deploy_mode as dm
    from datahub_context import deploy_skills as ds

    bad_write_back = (
        wb.problems(target)
        + de.problems(target)
        + dm.problems(target)
        + dd.problems(target)
    )
    if bad_write_back:
        raise click.UsageError(f"ctx.yaml {'; '.join(bad_write_back)}")
    deploy_mode = dm.mode(target)
    if check_only and deploy_mode == dm.DRY_RUN:
        # Merges publish nothing, so DataHub has nothing of the repo's to differ from: no drift issue.
        if as_json:
            click.echo(
                output.envelope(
                    "deploy",
                    True,
                    check=True,
                    deploy_mode=deploy_mode,
                    published=False,
                    warning=dm.NOTHING_TO_COMPARE,
                    next=[],
                )
            )
        else:
            click.echo(f"✓ {dm.NOTHING_TO_COMPARE}")
        raise SystemExit(output.EXIT_OK)
    # Only the merge run follows the setting; asked by hand (or with publish checked), the deploy publishes.
    by_setting = on_merge and deploy_mode == dm.DRY_RUN and not dry_run
    if by_setting:
        dry_run = True
        click.echo(
            "note: ctx.yaml says deploy: dry_run, so this merge is a dry run; nothing is published",
            err=True,
        )
    elif deploy_mode == dm.DRY_RUN and not dry_run and not check_only:
        click.echo(f"note: {dm.HAND_RUN_NOTE}", err=True)
    owner_repo = _repo_name(repo)
    if note := _local_note(owner_repo):
        click.echo(note, err=True)
    if note := _uncommitted_map_note(repo_path, root, ref):
        click.echo(note, err=True)
    # A page or eval whose YAML does not parse would publish as a plain document, its frontmatter as text.
    # --check still compares the rest (`deploy` reports these files and fails the check).
    broken = [] if check_only else _unparsable(repo_path, root, ref)
    if broken:
        error = f"not deployed: {_unparsable_line(broken)}"
        if as_json:
            click.echo(
                output.envelope(
                    "deploy", False, published=False, repo=owner_repo, error=error
                )
            )
        else:
            _deploy_failed(error)
        raise SystemExit(output.EXIT_USAGE)
    try:
        from datahub.ingestion.run.pipeline import Pipeline
    except ImportError:
        click.echo(
            "error: ctx deploy runs DataHub's ingestion: pip install 'datahub-context[deploy]'",
            err=True,
        )
        raise SystemExit(output.EXIT_ENV) from None
    try:
        server, token = gh.datahub_credentials(datahubenv)
        if not token and os.environ.get("GITHUB_ACTIONS") == "true":
            # CI deploys with a token: none means the secret is not set yet, not a DataHub with auth off.
            raise RuntimeError("DATAHUB_GMS_TOKEN is not set")
    except Exception as e:  # noqa: BLE001 - any credential problem is an environment error
        # A new repo's first runs in CI, before its secrets are set: a merge under dry_run, or the workflow run by
        # hand with `publish` unchecked (--dry-run). Either lists what the repo would publish, from git alone.
        if by_setting or (
            dry_run and not check_only and os.environ.get("GITHUB_ACTIONS") == "true"
        ):
            sha = repo.git("rev-parse", ref or "HEAD").strip()
            click.echo(
                "note: no DataHub credentials, so the dry run lists the pages from the repo alone",
                err=True,
            )
            _dry_run_summary(
                Repo(repo_path, ref=sha, root=root),
                owner_repo,
                sha,
                {},
                {},
                warnings=[
                    "DataHub was not read: set the secrets DATAHUB_GMS_URL and DATAHUB_GMS_TOKEN for a dry run "
                    "that checks owners, links and privileges against DataHub"
                ],
                closing=dm.NOT_PUBLISHED if by_setting else dm.EXPLICIT_DRY_RUN,
                say=not as_json,
            )
            if as_json:
                click.echo(
                    output.envelope(
                        "deploy",
                        True,
                        dry_run=True,
                        deploy_mode=deploy_mode,
                        published=False,
                        repo=owner_repo,
                        commit=sha,
                        warning=f"no DataHub credentials: {e}",
                        next=[],
                    )
                )
            raise SystemExit(output.EXIT_OK) from None
        click.echo(f"error: DataHub credentials: {e}", err=True)
        raise SystemExit(output.EXIT_ENV) from None
    from datahub_context import deploy_hooks as dh
    from datahub_context import plugins as pl

    hooks = pl.discover("deploy_hook")
    # Before anything is written: a setting no hook can provision would publish the pages and silently not do it.
    # A check runs no hook, so a missing one does not stop it.
    no_hook = None if check_only else dh.unhandled(target, hooks, server, token)
    if no_hook:
        if as_json:
            click.echo(
                output.envelope(
                    "deploy", False, published=False, repo=owner_repo, error=no_hook
                )
            )
        else:
            _deploy_failed(f"not deployed: {no_hook}")
        raise SystemExit(output.EXIT_ENV)
    sha = repo.git("rev-parse", ref or "HEAD").strip()
    # Only when no --ref was given: one that was (HEAD included) is what the run was asked to plan.
    if dry_run and not check_only and ref is None and (dirty := _uncommitted(repo)):
        click.echo(
            f"note: the dry run plans from the last commit ({sha[:10]}), so uncommitted changes are not "
            f"included: {', '.join(dirty[:3])}"
            + (f" and {len(dirty) - 3} more" if len(dirty) > 3 else ""),
            err=True,
        )
    from datahub_context import reconcile as rc
    from datahub_context import retire as rt

    retirement = rt.retirement(
        rc.load_map(Repo(repo_path, ref=sha, root=root).read(rc.MAP_PATH)), owner_repo
    )
    if retirement and check_only:
        # A retired or moved repo publishes nothing, so there is nothing to compare.
        note = f"{owner_repo} is retired or moved (identity map): nothing to compare"
        if as_json:
            click.echo(
                output.envelope(
                    "deploy",
                    True,
                    check=True,
                    repo=owner_repo,
                    commit=sha,
                    warning=note,
                )
            )
        else:
            click.echo(f"✓ {note}")
        raise SystemExit(output.EXIT_OK)
    if retirement:
        _retire_repo(
            Repo(repo_path, ref=sha, root=root),
            owner_repo,
            sha,
            retirement,
            server=server,
            token=token,
            dry_run=dry_run,
            max_retire=max_retire,
            as_json=as_json,
        )
    out = (
        cache_dir()
        / "deploy"
        / owner_repo.replace("/", "-")
        / time.strftime("%Y%m%d-%H%M%S")
    )
    out.mkdir(parents=True, exist_ok=True)
    api = {"server": server, "token": token or None}
    # Synchronous writes (SYNC_PRIMARY): each record is in DataHub's store before the deploy says it published.
    # With the sink's default (ASYNC_BATCH) DataHub applies them later, and a read right after the deploy (the
    # certification step, --check, a drift run, a person or agent opening the page) can still see the version it
    # replaced.
    sink = (
        {"type": "file", "config": {"filename": str(out / "mcps.json")}}
        if dry_run
        else {"type": "datahub-rest", "config": {**api, "mode": "SYNC"}}
    )
    at_ref = Repo(repo_path, ref=sha, root=root)
    graph = dp.plan(at_ref, owner_repo, at_ref.config(), target, branch)
    # An edit an open write-back pull request proposes waits for its review instead of being replaced.
    proposals, cannot_check = _write_back_proposals(target, owner_repo, keep_edits)
    rec = dp.recipe(
        repo_path=repo_path,
        prefix=repo.prefix,
        owner_repo=owner_repo,
        branch=branch,
        ref=sha,
        target=target,
        sink=sink,
        graph=graph,
        keep_edits=keep_edits,
        # The source names files from the repo root; a path may be given from the context root too.
        keep_paths=[
            p if p.startswith(repo.prefix) else repo.prefix + p
            for p in (q.removeprefix("./") for q in keep_paths)
        ],
        proposed_paths=sorted(wb.proposed_paths(proposals)),
    )
    rec["datahub_api"] = api
    if dry_run:
        # State is only committed by a real run; a preview must not move it.
        rec["source"]["config"]["stateful_ingestion"] = {"enabled": False}
    # Decide what to retire before writing anything: a bad map or too large a change stops the run here.
    from datahub.ingestion.graph.client import DataHubGraph
    from datahub.ingestion.graph.config import DatahubClientConfig

    from datahub_context.identity import file_urn

    id_map = rc.load_map(at_ref.read(rc.MAP_PATH))
    own = {file_urn(owner_repo, repo.prefix + p) for p in (id_map.get("pages") or {})}
    rplan = rt.plan(id_map, own)
    dh_graph = DataHubGraph(DatahubClientConfig(server=server, token=token or None))
    run_gql = rt.graphql_runner(dh_graph)
    retire_urns: list[str] = []
    retire_warnings: list[str] = []
    # A check retires nothing, so the superseded copies are not its business.
    retire_error = None if check_only else "; ".join(rplan.errors[:5]) or None
    if not check_only and not retire_error and rplan.copies:
        try:
            retire_urns = rt.to_unpublish(rt.states(run_gql, rplan.copies))
        except Exception as e:  # noqa: BLE001 - DataHub unreachable or refusing reads: nothing is written yet
            retire_error = f"could not read the superseded copies: {str(e)[:200]}"
        over = rt.too_many(retire_urns, max_retire)
        if over and by_setting:
            # A merge under deploy: dry_run unpublishes nothing, so the limit is the first publish's to meet.
            retire_warnings.append(
                f"the first publish would unpublish {len(retire_urns)} superseded copies, above --max-retire "
                f"{max_retire}: run the ctx deploy workflow by hand with `publish` checked and max_retire raised"
            )
            if not as_json:
                click.echo(f"! {retire_warnings[-1]}", err=True)
        else:
            retire_error = retire_error or over
    if retire_error:
        _deploy_failed(f"not deployed: {retire_error}")
        raise SystemExit(output.EXIT_FINDINGS)
    missing_tables: dict[str, str] = {}
    try:
        missing_tables = dp.missing_datasets(run_gql, graph.get("table_links") or {})
    except Exception as e:  # noqa: BLE001 - an older DataHub or a refused read: the links are written unchecked
        click.echo(
            f"! could not check that the linked tables exist in DataHub: {str(e)[:200]}",
            err=True,
        )
    # Before the recipe is read: an owner DataHub has no user or group for is not linked (the evals' rule).
    owners_not_linked: list[dp.OwnerNotLinked] = []
    owners_checked = False
    try:
        owners_not_linked = dp.check_owners(graph, run_gql)
        owners_checked = True
    except Exception as e:  # noqa: BLE001 - an older DataHub or a refused read: the owners are linked as written
        click.echo(
            f"! could not check that the owners exist in DataHub, so they are linked as written: {str(e)[:200]}",
            err=True,
        )
    from datahub_context import codeowners

    owner_map = codeowners.mapping(at_ref.config())
    # One lookup per GitHub owner for the pages and the evals alike.
    owner_cache: codeowners.Cache = {}
    for problem in codeowners.map_problems(at_ref.config()):
        click.echo(f"! ctx.yaml {problem}: left out", err=True)
    try:
        # A page that names no owner takes CODEOWNERS'; GitHub users and teams are looked up as DataHub owners.
        owners_not_linked += dp.github_owners(graph, run_gql, owner_map, owner_cache)
    except Exception as e:  # noqa: BLE001 - never why a deploy fails: the pages publish without those owners
        click.echo(
            f"! could not look up the GitHub owners (CODEOWNERS) in DataHub, so this deploy adds none of them "
            f"and removes no owner for them: {str(e)[:200]}",
            err=True,
        )
    skills_planned: list[dict[str, Any]] = graph.get("skills") or []
    if skills_planned:
        try:
            # A skill's owners are CODEOWNERS' for its bundle, looked up as a page's are.
            owners_not_linked += [
                dp.OwnerNotLinked(path, entry, why)
                for path, entry, why in ds.owners(
                    skills_planned, run_gql, owner_map, owner_cache
                )
            ]
        except Exception as e:  # noqa: BLE001 - the skills publish without owners
            click.echo(
                f"! could not look up the skills' owners (CODEOWNERS) in DataHub, so they publish without them: "
                f"{str(e)[:200]}",
                err=True,
            )
    # Whether this DataHub has the agentSkill entity: one without it publishes every page and no skill.
    skills_state, skills_why = (ds.SUPPORTED, None)
    skills_kept: list[str] = graph.get("skills_kept") or []
    if (skills_planned or skills_kept) and not check_only:
        skills_state, skills_why = ds.support(dh_graph)
        if skills_state != ds.UNSUPPORTED:
            # Kept in this run's state, so stale removal soft-deletes only a skill the repo no longer has; when
            # support is unknown, or a SKILL.md cannot be read, the skills already published stay as they are.
            graph["skill_state_urns"] = [k["urn"] for k in skills_planned] + skills_kept
    owner_warnings = dp.owner_lines(owners_not_linked)
    no_template = (
        []
        if graph.get("table_template")
        else [u for u in graph["unresolved"] if u.startswith("table:")]
    )
    other_unresolved = [u for u in graph["unresolved"] if u not in no_template]
    # Before anything is written: what this token cannot do (ctx doctor's checks). A check reads only.
    access_missing: list[Any] = []
    if not check_only:
        try:
            access = _access(
                at_ref,
                owner_repo,
                target,
                server,
                token,
                graph=dh_graph,
                hooks=hooks,
                max_retire=max_retire,
                gql=run_gql,
                owner_cache=owner_cache,
            )
            access_missing = access.missing
        except Exception as e:  # noqa: BLE001 - checking access must never be why a deploy fails
            click.echo(
                f"! could not check what the token can do: {str(e)[:200]}", err=True
            )
        stops = [c for _, c in access_missing if c.blocking]
        if stops and not dry_run:
            message = "; ".join(
                f"{c.name}: {c.detail or 'missing'}"
                + (f" (grant {c.fix})" if c.fix else "")
                for c in stops
            )
            message += ". Nothing was written; ctx doctor lists what this token can do"
            if as_json:
                click.echo(
                    output.envelope(
                        "deploy", False, published=False, repo=owner_repo, error=message
                    )
                )
            else:
                _deploy_failed(f"not deployed: {message}")
            raise SystemExit(output.EXIT_ENV)
    access_warnings = retire_warnings + [
        f"the token cannot do this: {c.name}"
        + (f" ({c.detail})" if c.detail else "")
        + (f"; grant {c.fix}" if c.fix else "")
        for _, c in access_missing
    ]
    if not as_json:
        for w in access_warnings[len(retire_warnings) :]:
            click.echo(f"! {w}", err=True)
    # No run summary is reported to DataHub: ctx reports the run itself.
    pipeline = Pipeline.create(rec, report_to=None)
    writes = _PageWrites()
    writes.install(pipeline.sink)
    # The pipeline prints its progress report on stdout once a minute: with --json, stdout holds the envelope only.
    with (
        contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext()
    ):
        pipeline.run()
    report = pipeline.source.get_report()
    sink_report = pipeline.sink.get_report()
    drift: dp.Drift = pipeline.source.drift  # type: ignore[attr-defined]
    # The pipeline writes pages only; certifications follow, one write each, so a refused one is its page's
    # warning (lifecycle.certification_skipped) and never fails the deploy or a page in its batch.
    # The sink's report misses writes it made synchronously; the per-record callback sees them all.
    records_written = max(sink_report.total_records_written, writes.written)
    write_failures = max(len(sink_report.failures), len(writes.errors))
    failed = bool(pipeline.has_failures()) or bool(writes.errors)
    certs = getattr(pipeline.source, "certifications", None)
    cert_mcps: list[Any] = []
    if certs is not None:
        cert_mcps = certs.write(
            None if dry_run else functools.partial(_emit_sync, dh_graph),
            writes.failed(graph, failed),
        )
        if dry_run and cert_mcps:
            from datahub.emitter.serialization_helper import pre_json_transform

            (out / "certifications.json").write_text(
                json.dumps(
                    [pre_json_transform(m.to_obj()) for m in cert_mcps], indent=2
                )
            )
    # Skills after the pages, one record at a time: a refused write is that skill's warning, never the deploy's.
    skills_written: list[dict[str, Any]] = []
    skills_failed: dict[str, str] = {}
    if skills_planned and not check_only and skills_state == ds.SUPPORTED:
        skill_mcps, skills_failed = ds.write(
            skills_planned,
            None if dry_run else functools.partial(_emit_sync, dh_graph),
            graph.get("codeowners_url"),
        )
        if dry_run and skill_mcps:
            from datahub.emitter.serialization_helper import pre_json_transform

            (out / "skills.json").write_text(
                json.dumps(
                    [pre_json_transform(m.to_obj()) for m in skill_mcps], indent=2
                )
            )
        skills_written = [
            {"id": k["id"], "urn": k["urn"], "path": k["path"]}
            for k in skills_planned
            if k["id"] not in skills_failed
        ]
    elif skills_planned and not check_only and skills_state == ds.UNKNOWN:
        skills_why = f"{skills_why}, {ds.KEPT_WHEN_UNKNOWN}"
    retired = rt.Outcome()
    if retire_urns and not failed and not dry_run:
        # Pages first: a failed publish must not leave the copies retired and the pages missing.
        retired = rt.unpublish(run_gql, retire_urns)
        failed = failed or bool(retired.failed)
    evals_note = dh.evals_note(target, hooks, check=check_only)
    if evals_note and not de.collect(at_ref, at_ref.config())[0]:
        evals_note = None  # a repo with no evals has none to skip
    # §5.2: eval files ctx cannot read. Nothing is written to their DataHub evals, and none is retired.
    evals_not_read = (
        de.collect_all(at_ref, at_ref.config())[2] if de.enabled(target) else []
    )
    not_read_ids = tuple(n.id for n in evals_not_read)
    hook_runs: list[dh.Outcome] = []
    repo_evals: dict[str, dict[str, Any]] = {}
    # The evals this run publishes, for the count of pages and evals that publish with no owners.
    published_evals: list[Any] = []
    # A check only reads: what the target asks the server to run is not its business.
    if not failed and not check_only:
        # Built only for a hook that publishes them.
        evals, evals_skipped = (
            de.collect(at_ref, at_ref.config())
            if de.enabled(target) and dh.handle(hooks, de.KEY)
            else (None, [])
        )
        if evals:
            published_evals = list(evals)
            try:
                evals, eval_owner_problems = dp.eval_owners(
                    evals, at_ref, run_gql, owner_map, owner_cache
                )
            except Exception as e:  # noqa: BLE001 - the evals publish without those owners
                eval_owner_problems = []
                click.echo(
                    f"! could not look up the evals' GitHub owners (CODEOWNERS) in DataHub: {str(e)[:200]}",
                    err=True,
                )
            if eval_owner_problems:
                owners_not_linked += eval_owner_problems
                owner_warnings = dp.owner_lines(owners_not_linked)
        # After the pages: a hook's failure leaves them published, and never undoes them.
        hook_runs = dh.run(
            hooks,
            pl.DeployContext(
                repo_path=repo_path,
                owner_repo=owner_repo,
                branch=branch,
                commit=sha,
                path_prefix=repo.prefix,
                target=target,
                dry_run=dry_run,
                evals=None if evals is None else tuple(evals),
                evals_skipped=tuple(evals_skipped),
                evals_not_read=not_read_ids,
                max_retire=max_retire,
                documents=_deployed_documents(
                    pipeline.source, graph, getattr(pipeline.source, "lifecycle", None)
                ),
            ),
            server,
            token,
            dh_graph,
        )
    elif failed and not check_only and de.enabled(target) and dh.handle(hooks, de.KEY):
        evals_note = de.NOT_ATTEMPTED
    elif not failed and check_only and de.enabled(target):
        # §5.8: each hook that publishes evals, as a dry run, says which DataHub edited. Only when the target
        # publishes them: with evals: false DataHub's evals carry no marker to tell an edit there from the repo's.
        checking = dh.handlers(hooks, de.KEY)
        evals = de.collect(at_ref, at_ref.config())[0] if checking else []
        # The check compares definitions: without owners, unmapped criteria or skipped evals the hook neither
        # looks owners up nor warns of each eval's hourly.
        evals = [
            dataclasses.replace(
                e,
                owners=(),
                owners_checked=(),
                owners_unnamed=(),
                owners_github=(),
                not_mapped=(),
            )
            for e in evals
        ]
        if checking:
            hook_runs = dh.run(
                checking,
                pl.DeployContext(
                    repo_path=repo_path,
                    owner_repo=owner_repo,
                    branch=branch,
                    commit=sha,
                    path_prefix=repo.prefix,
                    target=target,
                    dry_run=True,
                    evals=tuple(evals),
                    evals_not_read=not_read_ids,
                    # A check retires nothing: superseded copies are the deploy's to cap.
                    max_retire=sys.maxsize,
                ),
                server,
                token,
                dh_graph,
            )
            repo_evals = {e.path: e.definition for e in evals}
    # Leads the owners to check: how many pages and evals publish with no owners, and the entries to map. Looked
    # up from the lookups above (shared cache); not when they failed, which the run already said.
    ownerless = None
    if not check_only and graph.get("github_resolved") is not None:
        try:
            ownerless = dp.codeowners_ownerless(
                at_ref, published_evals, run_gql, owner_map, owner_cache
            )
        except Exception:  # noqa: BLE001 - every lookup failed: the run said so, with the owners
            ownerless = None
    no_owner_line = ownerless.line() if ownerless else None
    hooks_failed = [h for h in hook_runs if h.error]
    eval_edited: dict[str, list[str]] = {}
    eval_values: dict[str, dict[str, Any]] = {}
    eval_not_deployed: list[str] = []
    eval_unknown: list[str] = []
    if check_only:
        for h in hook_runs:
            eval_unknown += [p for p in h.no_baseline if p not in eval_unknown]
            for path, fields in h.edited_in_datahub.items():
                eval_edited[path] = list(
                    dict.fromkeys(eval_edited.get(path, []) + fields)
                )
            eval_values.update(h.edited_values)
            eval_not_deployed += [
                p for p in h.not_deployed if p not in eval_not_deployed
            ]
    # A publish puts the repo's version back over an eval edited in DataHub (§5.8): counted with the pages.
    evals_overwritten: dict[str, list[str]] = {}
    if not check_only:
        for h in hook_runs:
            if h.error:
                continue
            for path, fields in h.edited_in_datahub.items():
                evals_overwritten[path] = list(
                    dict.fromkeys(evals_overwritten.get(path, []) + fields)
                )
    documents = _documents(pipeline.source, graph)
    self_links = graph.get("self_links") or {}
    self_note = dp.self_link_note(self_links)
    links_not_written: dict[str, list[str]] = getattr(
        pipeline.source, "links_not_written", {}
    )
    refused_lines = [
        f"{path}: left out, DataHub refuses it: {'; '.join(why)}"
        for path, why in links_not_written.items()
    ]
    # A dry run's summary lists these with the other unresolved references; a publish lists them with the links.
    unreadable_lines = (
        []
        if dry_run
        else [f"left out: {u}" for u in graph["unresolved"] if dp.UNREADABLE_URN in u]
    )
    link_notes = ([self_note] if self_note else []) + refused_lines + unreadable_lines
    summary = {
        k: getattr(report, k)
        for k in (
            "files_processed",
            "folders_processed",
            "files_skipped_unchanged",
            "files_skipped",
        )
        if hasattr(report, k)
    }
    summary["metrics"] = len(graph["metrics"])
    summary["linked_pages"] = sum(1 for e in graph["docs"].values() if any(e.values()))
    summary["records_written"] = records_written
    summary["write_failures"] = write_failures
    summary["superseded_copies"] = len(rplan.copies)
    summary[
        "superseded_unpublished" if not dry_run else "superseded_would_unpublish"
    ] = len(retired.unpublished) if not dry_run else len(retire_urns)
    summary["edited_in_datahub_overwritten"] = len(drift.overwritten) + len(
        evals_overwritten
    )
    summary["edited_in_datahub_kept"] = len(drift.kept)
    summary["edited_in_datahub_proposed"] = len(drift.proposed)
    summary["added_in_datahub"] = len(drift.added_in_datahub)
    edited = {
        "overwritten": drift.overwritten,
        "kept": drift.kept,
        # Kept because an open write-back pull request proposes them; not drift.
        "proposed": drift.proposed,
        "write_back_pull_requests": [
            {"number": p.number, "url": p.url} for p in proposals
        ],
        "write_back_unchecked": cannot_check,
        "unknown": drift.no_baseline,
        "details": drift.details,
        "added_in_datahub": drift.added_in_datahub,
        # Each page with owners added in DataHub: where its owners come from (its frontmatter, or CODEOWNERS).
        "owners_from": getattr(drift, "owners_from", {}),
        "not_deployed": drift.not_deployed if check_only else [],
        # Edited in DataHub, and the file now says the same: no longer drift; the next deploy records it.
        "matches": list(getattr(drift, "matches", [])),
        # §5.8, from the deploy hook that publishes evals: eval path to the fields DataHub differs on, and the
        # evals changed in the repo and not deployed yet (listed, not counted).
        "evals": eval_edited,
        # Evals edited in DataHub that this publish (or dry run) puts the repo's version back over.
        "evals_overwritten": evals_overwritten,
        "not_deployed_evals": eval_not_deployed,
        # Differ from DataHub, whose marker carries no digest yet: not told apart, not counted.
        "unknown_evals": eval_unknown,
    }
    if check_only:
        summary["evals_edited_in_datahub"] = len(eval_edited)
    drifted = bool(
        drift.overwritten or drift.kept or drift.added_in_datahub or eval_edited
    )
    in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    page_diffs = dd.diffs(drift) if check_only and (show_diff or in_ci) else None
    if page_diffs is not None and eval_edited:
        page_diffs.update(dd.eval_diffs(eval_edited, repo_evals, eval_values))
    # What reaches GitHub (log, issue, job summary) holds DataHub's text only where drift_diff allows it.
    if page_diffs is not None and in_ci:
        if not dd.shown(target, os.environ.get(dd.PRIVATE_ENV)):
            page_diffs = dd.withhold(page_diffs)
    if page_diffs is not None:
        edited["diff"] = page_diffs
    life: lc.Report = pipeline.source.lifecycle  # type: ignore[attr-defined]
    summary["held_back"] = len(life.held)
    summary["certified"] = len(life.certified)
    summary["certification_skipped"] = len(life.not_certified)
    summary["certification_outdated"] = len(life.outdated)
    summary["certification_revoked"] = len(life.revoked)
    summary["certification_revoke_failed"] = len(life.revoke_failed)
    summary["certification_cleared_held"] = len(life.cleared_held)
    lifecycle_json = {
        "held": life.held,
        "kept_certified": life.kept_certified,
        "certified": life.certified,
        "outdated": life.outdated,
        "revoked": life.revoked,
        "cleared": life.cleared,
        # ctx's certification cleared because the page is held back (not counted as revoked).
        "cleared_held": life.cleared_held,
        # on_content_change: revoke, but DataHub still shows these certified, and why.
        "revoke_failed": dict(sorted(life.revoke_failed.items())),
        # Each page with a human stamp that is not certified, and why.
        "certification_skipped": dict(sorted(life.not_certified.items())),
        # A stamp named the deploy token's own user: what to do, once.
        "certification_note": life.self_stamp_note,
    }
    skipped_note = "verified by a person, but not certified"
    revoke_note = "content changed since it was certified, but the certification could not be cleared"
    outdated_note = (
        f"certified, but the page changed since (its text, or a status certification requires): {len(life.outdated)}. "
        "Verify the page again (a human verified stamp), or certify it again in DataHub"
    )
    # A token DataHub does not accept, or one without the rights to write documents, is an environment problem.
    errors = f"{sink_report.failures} {writes.errors} {getattr(report, 'failures', '')}"
    status = next((code for code in (401, 403) if f"'status': {code}" in errors), None)
    code = (
        output.EXIT_ENV
        # A check that could not finish is not a finding: exit 1 means DataHub differs from the repo.
        if failed and (status or check_only)
        else output.EXIT_FINDINGS
        if failed or (check_only and drifted)
        else output.EXIT_OK
    )
    kept_note = (
        f"kept, changed in DataHub and different from the repo: {len(drift.kept)}. DataHub shows what the repo "
        "does not have: copy the change into the repo, or deploy without --keep to replace it"
    )
    owner_pages, tag_pages = _added_pages(drift)
    added_owners_note = ADDED_OWNERS.format(n=len(owner_pages))
    added_tags_note = ADDED_TAGS.format(n=len(tag_pages))
    cause = {
        401: "DataHub did not accept the token (401): check DATAHUB_GMS_TOKEN",
        403: _refused(errors, owner_repo),
    }.get(status or 0)
    if failed and not cause and "okfProperties" in errors:
        cause = (
            f"this DataHub has no okfProperties aspect: OKF publishing needs {OKF_SERVERS}. Upgrade it, "
            "or set okf: false on the datahub target in ctx.yaml"
        )
    if retired.failed:
        cause = (
            f"could not unpublish {len(retired.failed)} superseded copies: "
            + "; ".join(f"{u} ({m})" for u, m in list(retired.failed.items())[:3])
        )
    if hooks_failed:
        failed = True
        code = (
            output.EXIT_ENV
            # A check that could not finish is not a finding (§5.8).
            if check_only or any(h.environment for h in hooks_failed)
            else output.EXIT_FINDINGS
        )
        cause = "; ".join(f"deploy hook {h.name}: {h.error}" for h in hooks_failed)
    hook_warnings = [f"{h.name}: {w}" for h in hook_runs for w in h.warnings]
    telemetry.note(
        mode="check" if check_only else "dry_run" if dry_run else "publish",
        on_merge=on_merge,
        deploy_mode=deploy_mode,
        documents=len(documents),
        records_written=records_written,
        write_failures=write_failures,
        hooks_failed=len(hooks_failed),
        error_code=f"auth_{status}" if status else None,
    )
    if as_json:
        click.echo(
            output.envelope(
                "deploy",
                # ok follows the exit code (§7.4): a check that found DataHub differs exits 1, so it is not ok.
                not failed and not (check_only and drifted),
                dry_run=dry_run,
                deploy_mode=deploy_mode,
                # Not a dry run, and it finished or wrote something before it failed: a failure after the pages
                # were written (unpublishing a copy, a deploy hook) leaves them published.
                published=not dry_run and (not failed or records_written > 0),
                repo=owner_repo,
                commit=sha,
                report=summary,
                unresolved=graph["unresolved"],
                tables_not_linked=no_template or None,
                links_skipped=self_links or None,
                links_not_written=links_not_written or None,
                tables_not_in_datahub=missing_tables or None,
                owners_not_linked=[o.as_json() for o in owners_not_linked] or None,
                # Pages and evals that publish with no owners: no CODEOWNERS entry of theirs names anyone in DataHub.
                no_owners=ownerless.as_json() if ownerless and no_owner_line else None,
                edited_in_datahub=edited,
                # A held-back page's document is written UNPUBLISHED: marked, as the log lists it apart.
                documents=None
                if check_only
                else [
                    {**d, "held": True} if d["path"] in life.held else d
                    for d in documents
                ],
                metrics=None if check_only else _metric_list(graph),
                semantic_models=None if check_only else _model_list(graph),
                lifecycle=lifecycle_json,
                hooks=[h.as_json() for h in hook_runs],
                evals_skipped=evals_note,
                # §5.2: eval files ctx cannot read; their DataHub evals are left as they are, never retired.
                not_read=[n.as_json() for n in evals_not_read] or None,
                skills=None if check_only or not skills_planned else skills_written,
                skills_not_published=skills_why if skills_planned else None,
                skills_not_written=skills_failed or None,
                warning="; ".join(
                    [
                        n
                        for n, paths in (
                            (kept_note, drift.kept),
                            (added_tags_note, tag_pages),
                            (added_owners_note, owner_pages),
                            (outdated_note, life.outdated),
                        )
                        if paths
                    ]
                    + hook_warnings
                    + access_warnings
                    + ([] if check_only else link_notes)
                )
                or None,
                access=[
                    {**c.as_json(), "source": src or "ctx"} for src, c in access_missing
                ]
                or None,
                error=cause if failed else None,
                out=str(out),
                check=check_only or None,
                next=[]
                if failed or not dry_run or by_setting or (check_only and not drifted)
                else ["ctx deploy"],
                **(
                    {
                        "todo": [
                            {
                                "kind": "edit",
                                "path": "ctx.yaml",
                                "detail": "when the dry run looks right, set `deploy: merge` on the datahub "
                                "target so merges to main publish",
                            }
                        ]
                    }
                    if by_setting and not failed
                    else {}
                ),
            )
        )
    elif check_only:
        n = len(set(drift.overwritten) | set(drift.kept) | set(drift.added_in_datahub))
        differs_on = " and ".join(
            x
            for x in (
                f"{n} pages" if n else "",
                f"{len(eval_edited)} evals" if eval_edited else "",
            )
            if x
        )
        if failed:
            click.echo(
                f"✗ could not check {owner_repo}@{sha[:10]}: {cause or 'see the errors above'}",
                err=True,
            )
        elif not drifted:
            click.echo(
                f"✓ nothing changed in DataHub that {owner_repo}@{sha[:10]} does not have"
            )
        else:
            click.echo(
                f"! DataHub differs from {owner_repo}@{sha[:10]} on {differs_on}:",
                err=True,
            )
            for line in _drift_lines(drift) + _eval_drift_lines(eval_edited):
                click.echo(f"  {line}", err=True)
            click.echo(
                "  ctx deploy puts the repo's version back (git wins).", err=True
            )
            if page_diffs:
                _print_diff(page_diffs, in_ci)
            else:
                click.echo("  ctx deploy --check --diff shows what differs.", err=True)
        for path in getattr(drift, "matches", []):
            click.echo(f"  {path}: matches DataHub; the next ctx deploy records it")
        if drift.not_deployed:
            click.echo(
                f"  {len(drift.not_deployed)} pages changed in the repo are not in DataHub yet; the next "
                "ctx deploy publishes them"
            )
        if eval_not_deployed:
            click.echo(
                f"  {len(eval_not_deployed)} evals changed in the repo are not in DataHub yet; the next ctx "
                "deploy publishes them"
            )
        if drift.no_baseline:
            click.echo(
                f"  could not tell for {len(drift.no_baseline)} pages (published before this check, and their "
                "deployed commit is not in this clone)"
            )
        if eval_unknown:
            click.echo(f"  {_EVALS_UNKNOWN.format(n=len(eval_unknown))}:")
            for path in eval_unknown:
                click.echo(f"    {path}")
        if evals_note:
            click.echo(f"  {evals_note}")
        for unread in evals_not_read:
            click.echo(
                f"  ! eval not read, its DataHub eval left as it is: {unread.path} ({unread.id}): {unread.why}",
                err=True,
            )
        for h in hook_runs:
            if h.skipped:
                click.echo(f"  evals not compared: {h.skipped}")
            for w in h.warnings:
                click.echo(f"  ! deploy hook {h.name}: {w}", err=True)
    else:
        counts = ", ".join(f"{k}={v}" for k, v in summary.items())
        if hooks_failed:
            verb = "would publish" if dry_run else "published"
            _deploy_failed(
                f"deploy of {owner_repo}@{sha[:10]} failed after the pages ({verb}: {counts})",
                why=cause,
            )
        elif failed:
            held = (
                "nothing was written (dry run)"
                if dry_run
                else "DataHub may hold some of it, not all"
            )
            _deploy_failed(
                f"deploy of {owner_repo}@{sha[:10]} failed; {held}: {counts}",
                why=cause or "see the pipeline errors above",
            )
        else:
            verb = "would publish" if dry_run else "published"
            click.echo(f"{verb} {owner_repo}@{sha[:10]}: {counts}")
            for line in _published_lines(documents, graph, life.held):
                click.echo(f"  {line}")
        if no_template:
            click.echo(
                f"  ! {len(no_template)} table reference(s) not linked to their datasets: ctx.yaml has no "
                f"sync.table_dataset_urn. Agents reading a table in DataHub will not see these pages. Add:\n"
                f"      sync:\n        table_dataset_urn: {dp.TABLE_TEMPLATE_EXAMPLE}",
                err=True,
            )
        if missing_tables:
            click.echo(
                f"  ! {len(missing_tables)} of {len(graph.get('table_links') or {})} linked table(s) are not in "
                "DataHub, so their links lead nowhere. Check the platform, env and case in "
                "sync.table_dataset_urn:",
                err=True,
            )
            for t, u in list(missing_tables.items())[:10]:
                click.echo(f"    {t} -> {u}", err=True)
            _suggest_datasets(
                run_gql,
                missing_tables,
                (at_ref.config().get("sync") or {}).get("table_dataset_urn"),
                linked=len(graph.get("table_links") or {}) - len(missing_tables),
            )
        # The datasets published evals require an answer to reference: one DataHub lacks makes that condition
        # unmeetable. Checked here, where it is printed: not under --json or --check.
        missing_eval_tables: dict[str, str] = {}
        if de.enabled(target) and dh.handle(hooks, de.KEY):
            try:
                missing_eval_tables = dp.missing_datasets(
                    run_gql,
                    de.dataset_references(de.collect(at_ref, at_ref.config())[0]),
                )
            except Exception as e:  # noqa: BLE001 - a check only: the evals publish as before
                click.echo(
                    f"  ! could not check that the evals' tables exist in DataHub: {str(e)[:200]}",
                    err=True,
                )
        if missing_eval_tables:
            click.echo(
                f"  ! {len(missing_eval_tables)} table(s) that evals require an answer to reference are not in "
                "DataHub, so an answer cannot reference them and those evals fail that condition:",
                err=True,
            )
            for key in list(missing_eval_tables)[:10]:
                click.echo(f"    {key}", err=True)
        if other_unresolved:
            click.echo(f"  not linked: {', '.join(other_unresolved[:10])}")
        if self_note:
            click.echo(f"  {self_note}")
        if skills_written:
            click.echo(
                f"  {'would publish' if dry_run else 'published'} {len(skills_written)} skill(s) as agentSkill: "
                + ", ".join(k["id"] for k in skills_written[:_LISTED])
                + (
                    f" and {len(skills_written) - _LISTED} more"
                    if len(skills_written) > _LISTED
                    else ""
                )
            )
        if skills_planned and skills_why and not check_only:
            click.echo(
                f"  ! {len(skills_planned)} skill(s) not published: {skills_why}",
                err=True,
            )
        for sid, refused in skills_failed.items():
            click.echo(
                f"  ! skill {sid} not written, DataHub refused it: {refused}", err=True
            )
        if links_not_written:
            click.echo(
                "  ! left out, DataHub refuses them (each page published without them):",
                err=True,
            )
            for path, why in links_not_written.items():
                click.echo(f"    {path}: {'; '.join(why)}", err=True)
        if owner_warnings:
            # On stdout with the pages list, after it, so CI's log never interleaves the two.
            if no_owner_line:
                click.echo(f"  ! {no_owner_line}")
            click.echo(
                f"  ! owners to check ({_distinct_owners(owners_not_linked)}; each stays where it "
                "is written, in frontmatter or CODEOWNERS):"
            )
            for w in owner_warnings:
                click.echo(f"    {w}")
        if not check_only and (okf_warning := okf_off(target, at_ref.pages())):
            click.echo(f"  ! {okf_warning}", err=True)
        lists: tuple[tuple[str, list[str]], ...] = (
            (
                "changed in DataHub, replaced with the repo's version (the replaced version is in the "
                "page's history in DataHub)"
                if not dry_run
                else "changed in DataHub, would be replaced with the repo's version",
                _drift_lines(drift, only=drift.overwritten)
                + _write_back_note(drift, target, proposals, cannot_check),
            ),
            (
                "evals changed in DataHub, replaced with the repo's version"
                if not dry_run
                else "evals changed in DataHub, would be replaced with the repo's version",
                _eval_drift_lines(evals_overwritten),
            ),
            (
                _proposed_label(proposals),
                _proposed_lines(drift, proposals),
            ),
            (
                "! changed in DataHub, kept (--keep): DataHub shows what the repo does not have",
                _drift_lines(drift, only=drift.kept),
            ),
            (
                "! added in DataHub, not in the repo (not removed)",
                _added_lines(drift),
            ),
            (
                "! could not tell whether these were edited in DataHub (published before this check, "
                "and their last deployed commit is not in this clone)",
                drift.no_baseline,
            ),
        )
        stubs = [p for p, why in life.held.items() if why == starters.HELD]
        if stubs:
            click.echo(f"  {_held_stubs(stubs)}")
        lists += (
            (
                "held back, published as UNPUBLISHED (ctx.yaml lifecycle)",
                [
                    f"{p} ({why})"
                    for p, why in life.held.items()
                    if why != starters.HELD
                ],
            ),
            (
                "held back by the lifecycle policy, but certified in DataHub, so published",
                life.kept_certified,
            ),
            ("certified from a human verified stamp", life.certified),
            (
                f"! {skipped_note}",
                [f"{p}: {why}" for p, why in sorted(life.not_certified.items())],
            ),
            (f"! {outdated_note}", life.outdated),
            (
                "certification cleared: content changed since it was certified",
                life.revoked,
            ),
            (
                f"! {revoke_note}",
                [f"{p}: {why}" for p, why in sorted(life.revoke_failed.items())],
            ),
        )
        for label, paths in lists:
            if paths:
                click.echo(f"  {label}:", err=label.startswith("!"))
                for p in paths:
                    click.echo(f"    {p}", err=label.startswith("!"))
        if life.self_stamp_note:
            click.echo(f"  ! {life.self_stamp_note}", err=True)
        if drift.kept:
            click.echo(f"  {kept_note}", err=True)
        if evals_note:
            click.echo(f"  {evals_note}")
        for unread in evals_not_read:
            click.echo(
                f"  ! eval not read, its DataHub eval left as it is: {unread.path} ({unread.id}): {unread.why}",
                err=True,
            )
        for h in hook_runs:
            if h.skipped:
                click.echo(f"  deploy hook {h.name}: skipped ({h.skipped})")
            for a in h.actions:
                click.echo(f"  deploy hook {h.name}: {a}")
            for w in h.warnings:
                click.echo(f"  ! deploy hook {h.name}: {w}", err=True)
        if dry_run:
            click.echo(f"metadata: {out / 'mcps.json'}")
            if (out / "certifications.json").exists():
                click.echo(
                    f"certifications (written after the pages): {out / 'certifications.json'}"
                )
            if retire_urns:
                click.echo(f"would unpublish {len(retire_urns)} superseded copies:")
                for u in retire_urns:
                    click.echo(f"  {u}")
    if page_diffs and drifted and not failed and in_ci:
        _drift_markdown(
            page_diffs, drift, owner_repo, sha, eval_not_deployed, eval_unknown
        )
    if not check_only and not failed:
        # Each page and eval, and what needs a look; a publish lists what it published, a dry run what it would.
        _dry_run_summary(
            at_ref,
            owner_repo,
            sha,
            graph,
            dict(life.held),
            warnings=access_warnings + hook_warnings + link_notes,
            owners_not_linked=owner_warnings,
            owner_entries=len({o.owner for o in owners_not_linked}),
            no_owners=no_owner_line,
            closing=(dm.NOT_PUBLISHED if by_setting else dm.EXPLICIT_DRY_RUN)
            if dry_run
            else dm.PUBLISHED,
            say=dry_run and not as_json and by_setting,
            owners_checked=owners_checked,
            published_anyway=life.kept_certified,
            evals=_eval_lines(hook_runs, evals_note, at_ref, target),
            published=not dry_run,
        )
    if (
        link_notes
        and not dry_run
        and not check_only
        and failed
        and (summary_file := os.environ.get("GITHUB_STEP_SUMMARY"))
    ):
        # A failed publish writes no summary of its own: the links it left out still need a look.
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(_link_notes_markdown(link_notes))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # The run succeeds, so without an annotation a warning sits unread in the log.
        # The hourly --check is about drift: the links are the deploy's to report. A self-link is harmless, so a
        # publish leaves it to its summary line; a dry run, read before merging, annotates it.
        if self_note and dry_run and not check_only:
            click.echo(f"::notice title=ctx deploy::{self_note}", err=True)
        for line in [] if check_only else refused_lines + unreadable_lines:
            click.echo(f"::warning title=ctx deploy::{line}", err=True)
        for note, paths in (
            (kept_note, drift.kept),
            (added_tags_note, tag_pages),
            (added_owners_note, owner_pages),
            (outdated_note, life.outdated),
            (skipped_note, sorted(life.not_certified)),
            (revoke_note, sorted(life.revoke_failed)),
        ):
            if paths:
                click.echo(
                    f"::warning title=ctx deploy::{note}: {', '.join(paths[:20])}",
                    err=True,
                )
        if life.self_stamp_note:
            click.echo(f"::warning title=ctx deploy::{life.self_stamp_note}", err=True)
        # The hourly --check is about drift: what a hook warns of is the deploy's to annotate.
        for w in [] if check_only else hook_warnings:
            click.echo(f"::warning title=ctx deploy::deploy hook {w}", err=True)
        if no_owner_line:
            click.echo(f"::warning title=ctx deploy::{no_owner_line}", err=True)
        if owner_warnings and not check_only:
            click.echo(
                f"::warning title=ctx deploy::{_distinct_owners(owners_not_linked)} to check: "
                + "; ".join(owner_warnings[:5]),
                err=True,
            )
    raise SystemExit(code)
