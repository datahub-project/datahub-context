# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""`ctx deploy --check --diff` and the drift issue show what differs, not only which pages."""

import json
import re

import pytest
import yaml
from click.testing import CliRunner
from test_deploy import (  # noqa: F401 - clone is a fixture
    BODY,
    TITLE,
    _edited,
    _info,
    _run_against,
    _tag,
    _unchanged_hash,
    clone,
)
from test_lifecycle import PATH, _cli_repo, _deploy_cli, _git

from datahub_context import deploy as dp
from datahub_context import deploy_mode as dm
from datahub_context import drift_diff as dd
from datahub_context import lifecycle as lc
from datahub_context import scaffold
from datahub_context.cli import main

_Drift = dp.Drift
REPO_TEXT = "# MAU\n\nCount distinct users.\n\nExclude test accounts.\n"
DH_TEXT = "# MAU\n\nCount distinct users who logged in.\n\nExclude test accounts.\n"


def _drift() -> dp.Drift:
    """A page whose text and owners were changed in DataHub, and a tag added there."""
    d = _Drift()
    d.overwritten = [PATH]
    d.details[PATH] = {
        "fields": ["content", "owners"],
        "by": "urn:li:corpuser:jane",
        "at": "2026-11-11T12:26:40Z",
    }
    d.texts[PATH] = {"repo": ("MAU", REPO_TEXT), "datahub": ("Monthly users", DH_TEXT)}
    d.values[PATH] = {
        "owners": {
            "only_in_repo": ["urn:li:corpuser:ana"],
            "only_in_datahub": ["urn:li:corpuser:bo"],
        }
    }
    d.added_in_datahub[PATH] = {"tags": ["urn:li:tag:pii"]}
    return d


def test_the_diff_names_both_sides_and_who_edited():
    pages = dd.diffs(_drift())
    entry = pages[PATH]
    assert entry["title"] == {"repo": "MAU", "datahub": "Monthly users"}
    assert (
        f"--- repo/{PATH}" in entry["text"] and f"+++ DataHub/{PATH}" in entry["text"]
    )
    assert "-Count distinct users." in entry["text"]
    assert "+Count distinct users who logged in." in entry["text"]
    assert entry["values"] == {
        "owners": {
            "only_in_repo": ["urn:li:corpuser:ana"],
            "only_in_datahub": ["urn:li:corpuser:bo"],
        },
        "tags": {"only_in_repo": [], "only_in_datahub": ["urn:li:tag:pii"]},
    }
    assert entry["by"] == "urn:li:corpuser:jane" and not entry["kept"]
    text = "\n".join(dd.text_lines(pages))
    assert "last edited in DataHub by jane at 2026-11-11T12:26:40Z" in text
    assert "owners in DataHub, not in the repo: urn:li:corpuser:bo" in text
    assert "title: - MAU" in text and "+ Monthly users" in text


def test_the_issue_body_has_a_collapsible_diff_per_page():
    body = dd.markdown(dd.diffs(_drift()), intro=["Intro."], footer=["Checked abc"])
    assert body.startswith("Intro.")
    assert (
        f"<details><summary><code>{PATH}</code>: changed: title or text, owners" in body
    )
    assert (
        "```diff\n--- repo/" in body and "+Count distinct users who logged in." in body
    )
    assert "- owners in the repo, not in DataHub: `urn:li:corpuser:ana`" in body
    assert "- tags in DataHub, not in the repo: `urn:li:tag:pii`" in body
    assert "- title in DataHub: `Monthly users`" in body
    assert body.rstrip().endswith("Checked abc")


def test_a_page_with_fences_and_markup_cannot_break_the_issue():
    d = dp.Drift()
    path = "shared/<b>.md"
    d.overwritten = [path]
    d.details[path] = {"fields": ["content"]}
    d.texts[path] = {
        "repo": ("T", "a\n"),
        "datahub": ("T", "a\n```sql\nselect 1\n```\n"),
    }
    body = dd.markdown(dd.diffs(d), intro=[], footer=[])
    assert "<code>shared/&lt;b&gt;.md</code>" in body
    # The fence is longer than any backtick run inside it.
    assert "````diff\n" in body and "\n````\n" in body


def test_a_long_diff_is_cut_per_page_and_overall_with_a_note():
    d = dp.Drift()
    for i in range(40):
        path = f"shared/p{i}.md"
        d.overwritten.append(path)
        d.details[path] = {"fields": ["content"]}
        repo = "".join(f"line {n}\n" for n in range(600))
        dh = "".join(f"changed line {n} {'x' * 40}\n" for n in range(600))
        d.texts[path] = {"repo": ("T", repo), "datahub": ("T", dh)}
    pages = dd.diffs(d)
    body = dd.markdown(pages, intro=["i"], footer=["f"])
    assert len(body) <= dd.ISSUE_BUDGET
    assert "more lines: run `ctx deploy --check --diff` locally" in body
    assert "more pages: run `ctx deploy --check --diff` locally" in body
    assert body.count("<details>") == body.count("</details>")
    log = dd.text_lines(pages, budget=dd.LOG_BUDGET)
    assert sum(len(x.encode()) + 1 for x in log) <= dd.LOG_BUDGET
    assert log[-1].endswith(
        "more pages: run `ctx deploy --check --diff` locally for all of it"
    )
    # Locally, nothing is cut.
    full = dd.text_lines(pages)
    assert not any("more lines" in x or "more pages" in x for x in full)


def test_the_source_keeps_both_copies_of_an_edited_page(clone, tmp_path):  # noqa: F811
    source, _ = _run_against(clone, tmp_path, _edited())
    entry = dd.diffs(source.drift)["shared/routing/decks.md"]
    assert entry["fields"] == ["content"] and entry["by"] == "urn:li:corpuser:jane"
    assert "+Edited in DataHub." in entry["text"] and "title" not in entry


def test_the_source_keeps_the_values_that_differ(clone, tmp_path):  # noqa: F811
    pytest.importorskip(
        "datahub.ingestion.source.github_documents.github_documents_source"
    )
    from datahub.metadata.schema_classes import GlobalTagsClass

    published = dp_info_unchanged()
    stale = {
        "GlobalTagsClass": GlobalTagsClass(
            tags=[_tag("urn:li:tag:old", "okf"), _tag("urn:li:tag:x", "pii")]
        )
    }
    source, _ = _run_against(clone, tmp_path, published, stale)
    entry = dd.diffs(source.drift)["shared/routing/decks.md"]
    # Another source's tag is that source's, not drift.
    assert entry["values"] == {
        "tags": {"only_in_repo": [], "only_in_datahub": ["urn:li:tag:old"]}
    }


def dp_info_unchanged():
    return _info(
        TITLE,
        BODY,
        ctx_published_hash=dp.published_hash(TITLE, BODY),
        source_content_hash=_unchanged_hash(),
    )


# ---------------------------------------------------------------- the command


@pytest.fixture
def drifted(monkeypatch):
    """ctx deploy's pipeline reports `_drift()`."""
    monkeypatch.setattr(dp, "Drift", _drift)


def test_diff_needs_check(tmp_path):
    root = _cli_repo(tmp_path)
    r = CliRunner().invoke(main, ["deploy", "--repo", str(root), "--diff"])
    assert r.exit_code == 2 and "use it with --check" in r.output


def test_check_diff_prints_the_diff_and_json_carries_it(monkeypatch, tmp_path, drifted):
    root = _cli_repo(tmp_path)
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check")
    assert r.exit_code == 1, r.output
    assert "ctx deploy --check --diff shows what differs" in r.output
    assert "+Count distinct users who logged in." not in r.output

    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--diff")
    assert r.exit_code == 1, r.output
    assert "What differs, page by page (- the repo, + DataHub):" in r.stdout
    assert "+Count distinct users who logged in." in r.stdout

    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--diff", "--json")
    doc = json.loads(r.stdout)
    # §7.4/§7.5: `ok` follows the exit code, so a check that found a page differing is not ok.
    assert r.exit_code == 1 and doc["ok"] is False
    diff = doc["edited_in_datahub"]["diff"][PATH]
    assert diff["title"] == {"repo": "MAU", "datahub": "Monthly users"}
    assert diff["values"]["owners"]["only_in_datahub"] == ["urn:li:corpuser:bo"]
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--json")
    assert "diff" not in json.loads(r.stdout)["edited_in_datahub"]


def test_in_github_actions_the_check_writes_the_issue_body(
    monkeypatch, tmp_path, drifted
):
    root = _cli_repo(tmp_path)
    issue, summary = tmp_path / "issue.md", tmp_path / "summary.md"
    env = {
        "GITHUB_ACTIONS": "true",
        "CTX_DRIFT_ISSUE": str(issue),
        "GITHUB_STEP_SUMMARY": str(summary),
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "example-org/analytics",
        "GITHUB_RUN_ID": "42",
        "CTX_REPO_PRIVATE": "true",
    }
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", env=env)
    assert r.exit_code == 1, r.output
    # The run log carries the diff, so a drift workflow from an older ctx puts it in the issue too.
    assert "+Count distinct users who logged in." in r.stdout
    body = issue.read_text()
    assert body == summary.read_text()
    assert body.startswith(
        "`ctx deploy --check` found pages in DataHub that differ from `example-org/context`"
    )
    assert "```diff" in body and "<details>" in body
    assert "https://github.com/example-org/analytics/actions/runs/42" in body
    assert "token" not in body.lower()


def test_no_drift_writes_no_issue_body(monkeypatch, tmp_path):
    root = _cli_repo(tmp_path)
    issue = tmp_path / "issue.md"
    env = {"GITHUB_ACTIONS": "true", "CTX_DRIFT_ISSUE": str(issue)}
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", env=env)
    assert r.exit_code == 0, r.output
    assert not issue.exists()


def test_the_drift_workflow_uses_the_body_ctx_writes_and_falls_back():
    text = scaffold.build(scaffold.InitOptions(project="p", domains=[]))[
        ".github/workflows/ctx-drift.yml"
    ]
    steps = yaml.safe_load(text)["jobs"]["ctx-drift"]["steps"]
    check = next(s for s in steps if s.get("id") == "check")
    track = next(s for s in steps if s.get("name") == "Track it in one issue")
    assert check["env"]["CTX_DRIFT_ISSUE"] == track["env"]["CTX_DRIFT_ISSUE"]
    assert '[ -s "$CTX_DRIFT_ISSUE" ]' in track["run"]
    # A ctx that writes no body (an older 0.1 build) still gets its output into the issue.
    assert 'head -c 60000 "$RUNNER_TEMP/drift.txt"' in track["run"]
    # The dry_run skip is untouched.
    assert f'grep -qF "{dm.NOTHING_TO_COMPARE}"' in check["run"]


# ---------------------------------------------------------------- what reaches GitHub


def _ci(tmp_path, **more):
    return {
        "GITHUB_ACTIONS": "true",
        "CTX_DRIFT_ISSUE": str(tmp_path / "issue.md"),
        **more,
    }


def _set_drift_diff(root, value):
    (root / "ctx.yaml").write_text(
        f"project: t\npublish:\n  targets:\n  - datahub: {{drift_diff: {value}}}\n"
    )
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", value)


@pytest.mark.parametrize(
    ("setting", "private", "shown"),
    [
        (None, "true", True),
        (None, "false", False),
        (None, None, False),  # unknown counts as public
        (None, "unknown", False),
        ("always", "false", True),
        ("always", None, True),
        ("never", "true", False),
        ("private_only", "TRUE", True),
    ],
)
def test_datahub_text_reaches_github_only_where_the_setting_allows(
    setting, private, shown
):
    target = {"drift_diff": setting} if setting else {}
    assert dd.shown(target, private) is shown


def test_an_invalid_drift_diff_is_dpl002():
    assert dd.problems({"drift_diff": "public"}) == [
        "publish.targets.datahub.drift_diff: must be private_only, always, never, not 'public'"
    ]
    assert dd.problems({"drift_diff": "always"}) == dd.problems(None) == []


@pytest.mark.parametrize(
    ("setting", "private", "text"),
    [
        (None, "true", True),
        (None, "false", False),
        (None, None, False),
        ("always", "false", True),
    ],
)
def test_a_public_repos_issue_lists_pages_without_datahubs_text(
    monkeypatch, tmp_path, drifted, setting, private, text
):
    root = _cli_repo(tmp_path)
    if setting:
        _set_drift_diff(root, setting)
    env = _ci(tmp_path, **({"CTX_REPO_PRIVATE": private} if private else {}))
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--json", env=env)
    assert r.exit_code == 1, r.output
    body = (tmp_path / "issue.md").read_text()
    entry = json.loads(r.stdout)["edited_in_datahub"]["diff"][PATH]
    for out in (body, r.stdout):
        assert ("who logged in" in out) is text
        assert ("Monthly users" in out) is text
        assert ("urn:li:corpuser:bo" in out) is text
    # Which fields differ, and who edited, are always there.
    assert "changed: title or text, owners" in body and "jane" in body
    assert entry.get("withheld", False) is not text
    if not text:
        assert "drift_diff" in body and "ctx deploy --check --diff" in body


def test_locally_diff_shows_everything_whatever_the_setting(
    monkeypatch, tmp_path, drifted
):
    root = _cli_repo(tmp_path)
    _set_drift_diff(root, "never")
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--diff")
    assert r.exit_code == 1 and "+Count distinct users who logged in." in r.stdout


def test_no_page_line_can_close_the_old_templates_fence():
    """The old drift workflow puts the log in ``` ... ```: a page line of ``` must not end that fence."""
    d = _Drift()
    d.overwritten = [PATH]
    d.details[PATH] = {"fields": ["content"]}
    d.texts[PATH] = {
        "repo": ("T", "a\n```\nx\n"),
        "datahub": ("```", "a\n```\n@team see </details>\n```\n"),
    }
    log = dd.text_lines(dd.diffs(d), budget=dd.LOG_BUDGET)
    closing = re.compile(r"^ {0,3}`{3,}\s*$")
    assert not [x for x in log if closing.match(x) or re.match(r"^ {0,3}`{3}", x)]
    assert all(x.startswith(dd.INDENT) for x in log[2:] if x)


def test_titles_and_values_stay_on_one_line_and_mention_nobody():
    d = _Drift()
    path = "shared/@team.md"
    d.overwritten = [path]
    d.details[path] = {"fields": ["content", "tags"], "by": "urn:li:corpuser:@lead"}
    d.texts[path] = {"repo": ("A", "x\n"), "datahub": ("B\n\n</details>\n@team", "x\n")}
    d.values[path] = {
        "tags": {"only_in_repo": [], "only_in_datahub": ["a\n</details>"]}
    }
    body = dd.markdown(dd.diffs(d), intro=[], footer=[])
    assert body.count("</details>") == 3  # the page's own, and two inside code spans
    assert "- title in DataHub: `B </details> @team`" in body
    assert "- tags in DataHub, not in the repo: `a </details>`" in body
    summary = next(x for x in body.splitlines() if x.startswith("<details>"))
    # The path is code (it links nothing there); the editor outside it mentions nobody.
    assert "<code>shared/@team.md</code>" in summary
    assert "by @\u200blead" in summary
    log = "\n".join(dd.text_lines(dd.diffs(d)))
    assert "+ B </details> @team" in log


def test_a_page_that_does_not_fit_leaves_the_others_shown():
    d = _Drift()
    for path, title in (("a.md", "x" * 50_000), ("b.md", "short")):
        d.overwritten.append(path)
        d.details[path] = {"fields": ["content"]}
        d.texts[path] = {"repo": ("T", "1\n"), "datahub": (title, "2\n")}
    body = dd.markdown(dd.diffs(d), intro=[], footer=[])
    assert "<code>b.md</code>" in body and "<code>a.md</code>" not in body
    assert "*1 more pages: run `ctx deploy --check --diff` locally" in body


def test_values_are_capped_per_field():
    d = _Drift()
    d.overwritten = [PATH]
    d.details[PATH] = {"fields": ["tags"]}
    d.values[PATH] = {
        "tags": {
            "only_in_repo": [],
            "only_in_datahub": [f"urn:li:tag:t{i}" for i in range(30)],
        }
    }
    body = dd.markdown(dd.diffs(d), intro=[], footer=[])
    assert "`urn:li:tag:t19`" in body and "t20" not in body and "and 10 more" in body


def test_a_lone_surrogate_does_not_turn_drift_into_a_broken_check(
    monkeypatch, tmp_path
):
    def drift():
        d = _drift()
        d.texts[PATH] = {
            "repo": ("MAU", REPO_TEXT),
            "datahub": ("MAU", "bad \udc80 text\n"),
        }
        return d

    monkeypatch.setattr(dp, "Drift", drift)
    root = _cli_repo(tmp_path)
    env = _ci(tmp_path, CTX_REPO_PRIVATE="true")
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", env=env)
    assert r.exit_code == 1, r.output
    assert "+bad ? text" in (tmp_path / "issue.md").read_text()


def test_in_actions_page_lines_are_not_workflow_commands(monkeypatch, tmp_path):
    def drift():
        d = _drift()
        d.texts[PATH] = {
            "repo": ("MAU", "::error::x\nsame\n"),
            "datahub": ("MAU", "::error::x\nother\n"),
        }
        return d

    monkeypatch.setattr(dp, "Drift", drift)
    root = _cli_repo(tmp_path)
    r = _deploy_cli(
        monkeypatch,
        root,
        lc.Report(),
        "--check",
        env=_ci(tmp_path, CTX_REPO_PRIVATE="true"),
    )
    lines = r.stdout.splitlines()
    start = next(i for i, x in enumerate(lines) if x.startswith("::stop-commands::"))
    token = lines[start].split("::")[2]
    end = lines.index(f"::{token}::")
    assert (
        len(token) == 32
        and start < next(i for i, x in enumerate(lines) if "::error::x" in x) < end
    )
    # Locally there is nothing to stop.
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--diff")
    assert "::stop-commands::" not in r.stdout


def test_value_diff_follows_metadata_drift_on_an_unresolved_entry():
    class _A:
        sourceDetail = {"origin": "okf"}

    have = {"tags": [("urn:li:tag:old", _A()), ("urn:li:tag:new", None)]}
    assert dp.value_diff({"tags": (set(), True)}, have) == {
        "tags": {
            "only_in_repo": [],
            "only_in_datahub": ["urn:li:tag:new", "urn:li:tag:old"],
        }
    }
    # The import removes nothing from a key with an unresolved entry: the file's old value is not drift.
    assert dp.value_diff({"tags": (set(), False)}, have) == {
        "tags": {"only_in_repo": [], "only_in_datahub": ["urn:li:tag:new"]}
    }


def test_a_page_also_changed_in_the_repo_says_copying_would_undo_it(clone, tmp_path):  # noqa: F811
    from test_deploy import _edit_repo

    # Unchanged in the repo: no such note.
    source, _ = _run_against(
        clone, tmp_path, _edited(source_content_hash=_unchanged_hash())
    )
    assert "repo_changed" not in dd.diffs(source.drift)["shared/routing/decks.md"]
    _edit_repo(clone)
    source, _ = _run_against(clone, tmp_path, _edited())
    pages = dd.diffs(source.drift)
    assert pages["shared/routing/decks.md"]["repo_changed"] is True
    assert dd.REPO_CHANGED in "\n".join(dd.text_lines(pages))
    assert dd.REPO_CHANGED in dd.markdown(pages, intro=[], footer=[])


def test_hunk_line_numbers_are_the_files():
    # Five lines of frontmatter and a blank line come before the text in the file.
    text = dd.unified(PATH, REPO_TEXT, DH_TEXT, offset=6)
    assert "@@ -7,5 +7,5 @@" in text
    assert "@@ -1,5 +1,5 @@" in dd.unified(PATH, REPO_TEXT, DH_TEXT)


def test_the_source_numbers_the_diff_from_the_top_of_the_file(clone, tmp_path):  # noqa: F811
    source, _ = _run_against(clone, tmp_path, _edited())
    text = dd.diffs(source.drift)["shared/routing/decks.md"]["text"]
    lines = (clone / "shared/routing/decks.md").read_text().split("\n")
    start = int(re.search(r"^@@ -(\d+)", text, re.M).group(1))
    # The hunk starts at the file's own line: its first context line is that line of the file.
    first = next(x for x in text.split("\n")[3:] if x.startswith(" "))
    assert lines[start - 1] == first[1:]


def test_a_page_whose_file_took_the_datahub_edit_matches(clone, tmp_path):  # noqa: F811
    from test_deploy import PAGE, _git

    # The DataHub edit, copied into the file and committed; the editor in DataHub dropped the final newline.
    (clone / "shared/routing/decks.md").write_text(PAGE + "Edited in DataHub.\n")
    _git(clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "copy")
    info = _edited()
    info.contents.text = info.contents.text.rstrip("\n")
    source, _ = _run_against(clone, tmp_path, info)
    assert source.drift.matches == ["shared/routing/decks.md"]
    assert not source.drift.overwritten and not source.drift.not_deployed
    assert dd.diffs(source.drift) == {}


def _matched() -> dp.Drift:
    d = _Drift()
    d.matches = [PATH]
    return d


def test_check_says_a_page_matching_datahub_is_not_drift(monkeypatch, tmp_path):
    monkeypatch.setattr(dp, "Drift", _matched)
    root = _cli_repo(tmp_path)
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--diff")
    assert r.exit_code == 0, r.output
    assert f"{PATH}: matches DataHub; the next ctx deploy records it" in r.output
    assert dd.REPO_CHANGED not in r.output and "differs" not in r.output
    r = _deploy_cli(monkeypatch, root, lc.Report(), "--check", "--json")
    assert json.loads(r.stdout)["edited_in_datahub"]["matches"] == [PATH]


def test_a_whitespace_edit_in_datahub_to_an_unchanged_file_is_replaced_not_stuck(
    clone,  # noqa: F811
    tmp_path,
):
    # The file did not change since the deploy; only DataHub's copy did (its final newline dropped). That is an
    # edit in DataHub, which the deploy replaces: "matches" would leave it for a deploy that skips the file.
    info = _info(
        TITLE,
        BODY.rstrip("\n"),
        ctx_published_hash=dp.published_hash(TITLE, BODY),
        source_content_hash=_unchanged_hash(),
    )
    source, written = _run_against(clone, tmp_path, info)
    assert source.drift.matches == []
    assert source.drift.overwritten == ["shared/routing/decks.md"] and written


def test_a_matching_page_is_rewritten_so_the_deploy_records_it(clone, tmp_path):  # noqa: F811
    from test_deploy import PAGE, _git

    (clone / "shared/routing/decks.md").write_text(PAGE + "Edited in DataHub.\n")
    _git(clone, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qam", "copy")
    info = _edited()
    info.contents.text = info.contents.text.rstrip("\n")
    source, written = _run_against(clone, tmp_path, info)
    assert source.drift.matches == ["shared/routing/decks.md"]
    assert written and written[0].customProperties[
        dp.PUBLISHED_HASH_KEY
    ] == dp.published_hash(TITLE, written[0].contents.text)


def test_a_markdown_line_break_is_not_ignored():
    body = "# Decks\n\nUse the hub copy.  \nThen ask.\n"
    info = _info(
        TITLE,
        body.replace(".  \n", ".\n"),
        ctx_published_hash=dp.published_hash(TITLE, BODY),
    )
    page = _page_with(body)
    assert not dp.took_datahub_edit(
        "shared/routing/decks.md", page, info, lambda *a: None
    )
    same = _info(
        TITLE, body.rstrip("\n"), ctx_published_hash=dp.published_hash(TITLE, BODY)
    )
    assert dp.took_datahub_edit("shared/routing/decks.md", page, same, lambda *a: None)


def _page_with(body: str) -> str:
    from test_deploy import PAGE

    return PAGE.replace(BODY, body)


def test_dry_run_json_marks_held_back_pages_as_the_log_lists_them(
    monkeypatch, tmp_path
):
    root = _cli_repo(tmp_path)
    life = lc.Report()
    life.held[PATH] = "draft"
    r = _deploy_cli(monkeypatch, root, life, "--dry-run", "--json")
    doc = json.loads(r.stdout)
    assert [d for d in doc["documents"] if d["path"] == PATH][0]["held"] is True
    r = _deploy_cli(monkeypatch, root, life, "--dry-run")
    assert "pages (" not in r.output and f"{PATH} (draft)" in r.output


# ---------------------------------------------------------------- evals edited in DataHub (SPEC §5.8)

EVAL_PATH = "shared/evals/active.yaml"
REPO_EVAL = {
    "name": "Active",
    "question": "How many active accounts?",
    "evalType": "SQL",
    "referenceOutputs": [{"output": "SELECT COUNT(*) FROM db.s.accounts WHERE active"}],
    "conditions": [
        {"type": "LLM_JUDGE", "llmJudge": {"guidelines": "Same filters."}},
        {
            "type": "ASSET_REFERENCE",
            "assetReference": {"mustReference": ["urn:li:dataset:x"]},
        },
    ],
}


def test_an_eval_s_entry_lists_each_field_s_items_only_in_the_repo_and_only_in_datahub():
    theirs = {
        "referenceOutputs": [{"output": "SELECT 1"}],
        "conditions": [
            {"type": "LLM_JUDGE", "llmJudge": {"guidelines": "Same filters."}}
        ],
    }
    got = dd.eval_diffs(
        {EVAL_PATH: ["referenceOutputs", "conditions"]},
        {EVAL_PATH: REPO_EVAL},
        {EVAL_PATH: theirs},
    )
    assert got == {
        EVAL_PATH: {
            "fields": ["referenceOutputs", "conditions"],
            "kept": False,
            "eval": True,
            "values": {
                "conditions": {
                    "only_in_repo": ["must reference urn:li:dataset:x"],
                    "only_in_datahub": [],
                },
                "referenceOutputs": {
                    "only_in_repo": ["SELECT COUNT(*) FROM db.s.accounts WHERE active"],
                    "only_in_datahub": ["SELECT 1"],
                },
            },
        }
    }
    lines = dd.text_lines(got)
    assert f"    {EVAL_PATH} (eval; changed: referenceOutputs, conditions)" in lines
    assert any(
        "referenceOutputs in DataHub, not in the repo: SELECT 1" in x for x in lines
    )


def test_an_eval_without_datahub_s_values_lists_its_fields_only():
    got = dd.eval_diffs({EVAL_PATH: ["name"]}, {EVAL_PATH: REPO_EVAL}, {})
    assert got == {EVAL_PATH: {"fields": ["name"], "kept": False, "eval": True}}


def test_a_long_eval_value_is_cut_and_a_reordered_field_shows_both_sides():
    long = "SELECT " + "x, " * 400 + "1"
    got = dd.eval_diffs(
        {EVAL_PATH: ["referenceOutputs"]},
        {
            EVAL_PATH: {
                **REPO_EVAL,
                "referenceOutputs": [{"output": "a"}, {"output": long}],
            }
        },
        {EVAL_PATH: {"referenceOutputs": [{"output": long}, {"output": "a"}]}},
    )
    values = got[EVAL_PATH]["values"]["referenceOutputs"]
    assert len(values["only_in_repo"]) == 2 and len(values["only_in_datahub"]) == 2
    assert len(values["only_in_repo"][1]) == dd.EVAL_VALUE_CHARS and values[
        "only_in_repo"
    ][1].endswith("…")


def test_withholding_an_eval_s_entry_keeps_its_fields_and_drops_datahub_s_values():
    entry = dd.eval_diffs(
        {EVAL_PATH: ["question"]},
        {EVAL_PATH: REPO_EVAL},
        {EVAL_PATH: {"question": "How many accounts, active or not?"}},
    )
    held = dd.withhold(entry)
    assert held == {
        EVAL_PATH: {
            "fields": ["question"],
            "kept": False,
            "eval": True,
            "withheld": True,
        }
    }
    text = dd.markdown(held, intro=["x"], footer=[])
    line = next(ln for ln in text.splitlines() if EVAL_PATH in ln)
    assert "eval; changed: question" in line and "active or not" not in text


LONG_SQL = "\n".join(
    [
        "SELECT",
        "  date_trunc('month', day) AS month,",
        "  COUNT(DISTINCT user_id) AS mau",
    ]
    + ["FROM db.s.accounts", "WHERE active", "GROUP BY 1"]
    + [f"-- note {n}" for n in range(30)]
)


def test_a_mid_answer_edit_in_a_long_query_shows_as_a_line_diff():
    """An accepted answer edited in the middle shows the lines that changed, not two one-line blobs."""
    repo = {**REPO_EVAL, "referenceOutputs": [{"output": LONG_SQL + "\nORDER BY 1"}]}
    theirs = {"referenceOutputs": [{"output": LONG_SQL + "\nORDER BY 1 DESC"}]}
    got = dd.eval_diffs(
        {EVAL_PATH: ["referenceOutputs"]}, {EVAL_PATH: repo}, {EVAL_PATH: theirs}
    )
    entry = got[EVAL_PATH]
    assert "values" not in entry
    lines = entry["text"].splitlines()
    assert "-ORDER BY 1" in lines and "+ORDER BY 1 DESC" in lines
    assert f"--- repo/{EVAL_PATH} referenceOutputs[1]" in lines
    # Only the context around the edit, not the whole answer.
    assert "-- note 0" not in entry["text"]
    out = dd.text_lines(got)
    assert "      +ORDER BY 1 DESC" in out
    md = dd.markdown(got, intro=["x"], footer=[])
    assert "```diff" in md and "+ORDER BY 1 DESC" in md


def test_multi_line_guidelines_and_question_are_line_diffs_and_one_liners_stay_values():
    repo = {
        **REPO_EVAL,
        "question": "How many active accounts?\nCount each account once.",
        "conditions": [
            {
                "type": "LLM_JUDGE",
                "llmJudge": {"guidelines": "Same filters.\nSame grain."},
            }
        ],
        "name": "Active",
    }
    theirs = {
        "question": "How many active accounts?\nCount each account per region.",
        "conditions": [
            {
                "type": "LLM_JUDGE",
                "llmJudge": {"guidelines": "Same filters.\nAny grain."},
            }
        ],
        "name": "Active accounts",
    }
    got = dd.eval_diffs(
        {EVAL_PATH: ["name", "question", "conditions"]},
        {EVAL_PATH: repo},
        {EVAL_PATH: theirs},
    )[EVAL_PATH]
    lines = got["text"].splitlines()
    assert (
        "-Count each account once." in lines
        and "+Count each account per region." in lines
    )
    assert "-Same grain." in lines and "+Any grain." in lines
    assert got["values"] == {
        "name": {"only_in_repo": ["Active"], "only_in_datahub": ["Active accounts"]}
    }


def test_a_long_eval_line_diff_is_cut_with_a_note_and_withheld_in_a_public_repo():
    many = "\n".join(f"line {n}" for n in range(600))
    repo = {**REPO_EVAL, "referenceOutputs": [{"output": many}]}
    theirs = {"referenceOutputs": [{"output": many.replace("line", "row")}]}
    got = dd.eval_diffs(
        {EVAL_PATH: ["referenceOutputs"]}, {EVAL_PATH: repo}, {EVAL_PATH: theirs}
    )
    out = dd.text_lines(got, budget=dd.LOG_BUDGET)
    assert any("more lines" in x and dd.LOCAL in x for x in out)
    md = dd.markdown(got, intro=["x"], footer=[])
    assert "more lines" in md and len(md) < dd.ISSUE_BUDGET
    held = dd.withhold(got)
    assert "text" not in held[EVAL_PATH] and held[EVAL_PATH]["fields"] == [
        "referenceOutputs"
    ]
    assert "row 1" not in dd.markdown(held, intro=["x"], footer=[])


def test_an_answer_line_cannot_break_out_of_the_issue_s_fence():
    repo = {**REPO_EVAL, "referenceOutputs": [{"output": "SELECT 1\n-- a"}]}
    theirs = {"referenceOutputs": [{"output": "SELECT 1\n```\n</details> @someone"}]}
    got = dd.eval_diffs(
        {EVAL_PATH: ["referenceOutputs"]}, {EVAL_PATH: repo}, {EVAL_PATH: theirs}
    )
    md = dd.markdown(got, intro=["x"], footer=[])
    assert "````diff" in md  # fenced with more backticks than the answer holds


def test_eval_line_diffs_pair_items_by_kind_and_label_each_side_by_its_own_position():
    """An LLM judge's guidelines are compared with an LLM judge's, and an answer DataHub edited with the repo's
    answer it came from, each labelled by its position on its own side."""
    other = "SELECT region, COUNT(*)\nFROM db.s.accounts\nGROUP BY 1"
    repo = {
        **REPO_EVAL,
        "referenceOutputs": [{"output": other}, {"output": LONG_SQL + "\nORDER BY 1"}],
        "conditions": [
            {
                "type": "ASSET_REFERENCE",
                "assetReference": {"mustReference": ["urn:li:dataset:x"]},
            },
            {
                "type": "LLM_JUDGE",
                "llmJudge": {"guidelines": "Same filters.\nSame grain."},
            },
        ],
    }
    theirs = {
        "referenceOutputs": [{"output": LONG_SQL + "\nORDER BY 1 DESC"}],
        "conditions": [
            {
                "type": "LLM_JUDGE",
                "llmJudge": {"guidelines": "Same filters.\nAny grain."},
            },
        ],
    }
    text = dd.eval_diffs(
        {EVAL_PATH: ["referenceOutputs", "conditions"]},
        {EVAL_PATH: repo},
        {EVAL_PATH: theirs},
    )[EVAL_PATH]["text"]
    lines = text.splitlines()
    # The edited answer: repo's 2nd against DataHub's 1st; the repo's 1st is gone from DataHub.
    i = lines.index(f"--- repo/{EVAL_PATH} referenceOutputs[2]")
    assert lines[i + 1] == f"+++ DataHub/{EVAL_PATH} referenceOutputs[1]"
    j = lines.index(f"--- repo/{EVAL_PATH} referenceOutputs[1]")
    assert lines[j + 1] == f"+++ DataHub/{EVAL_PATH} referenceOutputs (none)"
    # The guidelines against the guidelines, not against the asset reference.
    k = lines.index(f"--- repo/{EVAL_PATH} conditions LLM_JUDGE[1]")
    assert lines[k + 1] == f"+++ DataHub/{EVAL_PATH} conditions LLM_JUDGE[1]"
    assert "-Same grain." in lines and "+Any grain." in lines
    # The asset reference DataHub dropped.
    m = lines.index(f"--- repo/{EVAL_PATH} conditions must reference[1]")
    assert lines[m + 1] == f"+++ DataHub/{EVAL_PATH} conditions (none)"


def test_the_issue_intro_names_pages_and_evals():
    md = dd.markdown({}, intro=["x"], footer=[])
    assert (
        "Each page or eval below shows the repo's version as `-` and DataHub's as `+`."
        in md
    )
