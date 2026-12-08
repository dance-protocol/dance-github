"""open_pull_request: for a caller (a dance master) that holds the write credential
and writes its own title, body and commit message."""

from __future__ import annotations

import pytest

from dance_github.adapter import DanceError, DanceGitHub
from dance_github.github import GitHubClient, GitHubError


def _open(dance: DanceGitHub, branch: str = "dance/thr_1", **kw):
    changes = kw.pop("changes", [{"op": "put", "path": "docs/new.md", "content": "hello\n"}])
    return dance.open_pull_request(changes, branch=branch, title="Add docs", body="Body text.",
                                   message="Add docs\n\nDance-Thread: thr_1", **kw)


def test_opens_one_pull_request_on_the_named_branch(gh, dance):
    out = _open(dance)
    pr = gh.pulls[(gh.full.lower(), out["number"])]
    assert out["branch"] == "dance/thr_1" and pr["head"]["ref"] == "dance/thr_1"
    assert pr["body"] == "Body text." and pr["title"] == "Add docs"
    assert out["head_commit"] == gh.repo()["refs"]["dance/thr_1"] == pr["head"]["sha"]
    assert gh.files_at(out["head_commit"])["docs/new.md"] == b"hello\n"
    assert gh.commits[out["head_commit"]]["message"].endswith("Dance-Thread: thr_1")
    assert out["base"] == "main" and out["state"] == "open" and "existing" not in out
    assert len(gh.calls_to("POST", r"/pulls$")) == 1


def test_calling_again_returns_the_same_pull_request(gh, dance):
    first = _open(dance)
    again = _open(dance)
    assert again["number"] == first["number"] and again["existing"] is True
    assert len(gh.calls_to("POST", r"/pulls$")) == 1
    gh.merge_pr(first["number"])
    assert _open(dance)["state"] == "merged"


def test_a_branch_left_without_a_pull_request_is_reused(gh, dance):
    gh.fail("POST", f"/repos/{gh.full}/pulls", GitHubError(502, "bad gateway"))
    with pytest.raises(GitHubError):
        _open(dance)
    assert "dance/thr_1" in gh.repo()["refs"]
    out = _open(dance)
    assert out["number"] and gh.calls_to("PATCH", r"/git/refs/heads/dance/thr_1$")


def test_refuses_without_push_rights_and_never_forks(gh, dance):
    gh.repo()["permissions"]["push"] = False
    with pytest.raises(DanceError, match="cannot push"):
        _open(dance)
    assert not gh.calls_to("POST", r"/forks$")


@pytest.mark.parametrize("changes, match", [
    ([{"op": "put", "path": "../x", "content": ""}], r"'\.\.'"),
    ([{"op": "delete", "path": "nope.md"}], "not a file"),
    ([{"op": "put", "path": "README.md", "content": "# Widgets\n\nWidgets are small.\n"}], "exactly as they are"),
])
def test_bad_changes_raise_dance_error(gh, dance, changes, match):
    with pytest.raises(DanceError, match=match):
        _open(dance, changes=changes)


@pytest.mark.parametrize("branch", ["", "-x", "a..b", "a b", "x" * 300])
def test_branch_names_are_checked(dance, branch):
    with pytest.raises(DanceError, match="branch"):
        _open(dance, branch=branch)


def test_the_fake_serves_a_real_client_and_keeps_headers(gh):
    client = GitHubClient("host-token-123", transport=gh.transport)
    dance = DanceGitHub(client, gh.full)
    out = _open(dance)
    assert out["number"] >= 1
    assert gh.http and all(r["headers"]["Authorization"] == "Bearer host-token-123" for r in gh.http)
    with pytest.raises(GitHubError) as err:
        client.get(f"/repos/{gh.full}/pulls/999")
    assert err.value.status == 404
