# Copyright 2026 Acryl Data, Inc.
# SPDX-License-Identifier: Apache-2.0
"""Finding the open write-back pull requests, whose DataHub edits a deploy keeps (SPEC §7.7)."""

import io
import json
import urllib.error

import pytest

from datahub_context import write_back as wb

REPO = "example-org/analytics"


def _pull(
    number,
    ref="datahub-sync-back",
    repo=REPO,
    user_type="Bot",
    login="datahub-cloud-app[bot]",
):
    return {
        "number": number,
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "head": {"ref": ref, "repo": {"full_name": repo}},
        "user": {"login": login, "type": user_type},
    }


def _github(pull_pages, files_by_pr):
    calls = []

    def fetch(url, headers):
        calls.append((url, dict(headers)))
        if "/files?" in url:
            number = int(url.split("/pulls/", 1)[1].split("/", 1)[0])
            page = int(url.rsplit("page=", 1)[1])
            pages = files_by_pr.get(number, [])
            return pages[page - 1] if page <= len(pages) else []
        page = int(url.rsplit("page=", 1)[1])
        return pull_pages[page - 1] if page <= len(pull_pages) else []

    return fetch, calls


def test_no_open_pull_request_proposes_nothing():
    fetch, calls = _github([[]], {})
    assert wb.open_proposals(REPO, env={}, fetch=fetch) == ()
    url, headers = calls[0]
    assert url.startswith(f"https://api.github.com/repos/{REPO}/pulls?")
    assert (
        "state=open" in url and "sort=created&direction=asc" in url
    )  # oldest first: stable pages
    assert "Authorization" not in headers  # a public repo needs no token


@pytest.mark.parametrize(
    "name, yes",
    [
        ("datahub-sync-back", True),
        ("datahub/proposal/urn-li-actionRequest-42", True),
        ("datahub/proposal-42", False),
        ("datahub-sync-back-2", False),
        ("feature/datahub/proposal/1", False),
        ("agent/proposal-mau-1", False),
    ],
)
def test_write_back_branches(name, yes):
    assert wb.is_write_back_branch(name) is yes


def test_only_pull_requests_a_github_app_opened_from_a_write_back_branch_of_the_repo_count():
    pulls = [
        _pull(7, "datahub/proposal/p1"),
        _pull(8, "feature/docs"),  # not a write-back branch
        _pull(
            9, "datahub-sync-back", user_type="User"
        ),  # a person pushed a branch with that name
        _pull(10, "datahub/proposal/p2", repo="someone/analytics"),  # from a fork
        _pull(
            11, "datahub/proposal/p3", login="github-actions[bot]"
        ),  # a workflow opened it
        _pull(
            12, "datahub/proposal/p4", login="some-other-app[bot]"
        ),  # another app on the repo
        _pull(5, "datahub-sync-back"),
    ]
    fetch, calls = _github(
        [pulls], {7: [[{"filename": "docs/a.md"}]], 5: [[{"filename": "docs/b.md"}]]}
    )
    found = wb.open_proposals(REPO, env={}, fetch=fetch)
    assert [p.number for p in found] == [5, 7]  # oldest first
    assert wb.proposed_paths(found) == {"docs/a.md", "docs/b.md"}
    asked = {
        u.split("/pulls/", 1)[1].split("/", 1)[0] for u, _ in calls if "/files?" in u
    }
    assert asked == {"5", "7"}  # files are read only for the write-back pull requests


def test_every_page_of_open_pull_requests_and_of_files_and_old_names():
    first = [_pull(i, "feature/x") for i in range(100)]
    second = [_pull(112, "datahub/proposal/p")]
    files = [
        [{"filename": f"docs/p{i}.md"} for i in range(100)],
        [{"filename": "docs/new.md", "previous_filename": "docs/old.md"}],
    ]
    fetch, calls = _github([first, second], {112: files})
    found = wb.open_proposals(
        REPO,
        env={"GITHUB_TOKEN": "t", "GITHUB_API_URL": "https://ghe.example.com/api/v3/"},
        fetch=fetch,
    )
    assert len(found) == 1 and found[0].number == 112
    assert found[0].url.endswith("/pull/112")
    assert {"docs/p0.md", "docs/p99.md", "docs/new.md", "docs/old.md"} <= found[0].paths
    assert len(calls) == 4  # two pages of pull requests, then two pages of files
    assert all(u.startswith("https://ghe.example.com/api/v3/repos/") for u, _ in calls)
    assert calls[0][1]["Authorization"] == "Bearer t"


@pytest.mark.parametrize("code, hint", [(404, True), (403, True), (502, False)])
def test_a_refusal_cannot_be_checked(code, hint):
    def fetch(url, headers):
        raise urllib.error.HTTPError(url, code, "no", {}, io.BytesIO())  # type: ignore[arg-type]

    with pytest.raises(wb.CannotCheck) as e:
        wb.open_proposals(REPO, env={}, fetch=fetch)
    assert str(code) in str(e.value)
    assert ("GITHUB_TOKEN" in str(e.value)) == hint


def test_the_app_is_the_one_write_back_names():
    staging = _pull(4, login="datahub-cloud-app-staging[bot]")
    assert not wb.is_write_back_pull(staging, REPO)
    assert wb.is_write_back_pull(staging, REPO, "datahub-cloud-app-staging")
    assert not wb.is_write_back_pull(_pull(5), REPO, "datahub-cloud-app-staging")
    fetch, _ = _github([[staging]], {4: [[{"filename": "docs/a.md"}]]})
    found = wb.open_proposals(REPO, "datahub-cloud-app-staging", env={}, fetch=fetch)
    assert [p.number for p in found] == [4]


def test_more_open_pull_requests_than_ctx_reads_cannot_be_checked():
    fetch, _ = _github(
        [[_pull(i, "feature/x") for i in range(100)]] * wb._MAX_PULL_PAGES + [[]], {}
    )
    with pytest.raises(wb.CannotCheck, match="not all could be read"):
        wb.open_proposals(REPO, env={}, fetch=fetch)


@pytest.mark.parametrize(
    "answer", [{"message": "rate limited"}, ["not a pull request"]]
)
def test_an_answer_that_is_not_a_list_of_pull_requests_cannot_be_checked(answer):
    with pytest.raises(wb.CannotCheck):
        wb.open_proposals(REPO, env={}, fetch=lambda url, headers: answer)


def _no_github(url, headers):
    raise AssertionError("ctx asked GitHub itself")


def _saved(tmp_path, pulls, files):
    """What ctx's workflows save: the open pull requests from write-back branches, then each one's files."""
    (tmp_path / "pulls.jsonl").write_text("".join(json.dumps(p) + "\n" for p in pulls))
    for number, rows in files.items():
        (tmp_path / f"{number}.files.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows)
        )
    return {"CTX_WRITE_BACK_DIR": str(tmp_path), "GITHUB_TOKEN": "t"}


def test_ci_saves_what_github_answered_and_ctx_applies_the_same_rule(tmp_path):
    env = _saved(
        tmp_path,
        [
            _pull(9, "datahub/proposal/p2"),
            _pull(3),
            _pull(4, user_type="User"),  # a person
            _pull(6, login="github-actions[bot]"),  # a workflow
        ],
        {
            9: [{"filename": "docs/b.md", "previous_filename": "docs/old-b.md"}],
            3: [{"filename": "docs/a.md", "previous_filename": None}],
            4: [{"filename": "docs/c.md"}],
            6: [{"filename": "docs/d.md"}],
        },
    )
    found = wb.open_proposals(REPO, env=env, fetch=_no_github)
    assert [(p.number, p.paths) for p in found] == [
        (3, frozenset({"docs/a.md"})),
        (9, frozenset({"docs/b.md", "docs/old-b.md"})),
    ]
    assert found[0].url == f"https://github.com/{REPO}/pull/3"


def test_ci_saved_nothing_open(tmp_path):
    assert wb.open_proposals(REPO, env=_saved(tmp_path, [], {}), fetch=_no_github) == ()


def test_a_write_back_pull_request_whose_files_were_not_saved_cannot_be_checked(
    tmp_path,
):
    env = _saved(tmp_path, [_pull(3)], {})
    with pytest.raises(wb.CannotCheck, match="CTX_WRITE_BACK_DIR"):
        wb.open_proposals(REPO, env=env, fetch=_no_github)


def test_a_workflow_from_before_hands_ctx_one_pull_request():
    # `gh pr list --head datahub-sync-back --json number,url,files --jq '.[0] // {}'`: no author or branch to check.
    one = {
        "number": 3,
        "url": f"https://github.com/{REPO}/pull/3",
        "files": [{"path": "docs/a.md"}],
    }
    found = wb.open_proposals(
        REPO, env={"CTX_WRITE_BACK_PR": json.dumps(one)}, fetch=_no_github
    )
    assert found == (wb.OpenProposal(3, one["url"], frozenset({"docs/a.md"})),)
    assert (
        wb.open_proposals("o/r", env={"CTX_WRITE_BACK_PR": "{}"}, fetch=_no_github)
        == ()
    )
    with pytest.raises(wb.CannotCheck, match="CTX_WRITE_BACK_PR"):
        wb.open_proposals(
            "o/r", env={"CTX_WRITE_BACK_PR": "not json"}, fetch=_no_github
        )


def test_ci_s_errors_cannot_be_checked():
    with pytest.raises(wb.CannotCheck, match="HTTP 403"):
        wb.open_proposals(
            "o/r", env={"CTX_WRITE_BACK_PR_ERROR": "HTTP 403\n"}, fetch=_no_github
        )
