from __future__ import annotations

import pytest

from dance_github.adapter import DanceError, read_marker, strip_markers
from dance_github.github import GitHubError


@pytest.mark.parametrize("kind", ["info", "answer"])
def test_reply_posts_comment_with_marker(gh, dance, kind):
    n = gh.make_pr(user="agent")
    result = dance.reply(f"gh:acme/widgets#{n}", kind, {"text": "Added the test."})
    assert result["posted"] is True and result["kind"] == kind
    comment = gh.comments[("acme/widgets", n)][-1]
    assert comment["user"]["login"] == "agent"
    assert strip_markers(comment["body"]) == "Added the test."
    marker = read_marker("reply", comment["body"])
    assert marker == {"v": 1, "kind": kind, "claimed_runtime": "claude-code", "runtime_proven": False}
    assert result["url"] == comment["html_url"]


def test_reply_on_issue_and_on_others_threads(gh, dance):
    n = gh.make_issue(user="someone")
    dance.reply(n, "info", {"text": "More detail."})
    assert len(gh.comments[("acme/widgets", n)]) == 1


def test_reply_text_cannot_hide_html_comments(gh, dance):
    n = gh.make_issue()
    dance.reply(n, "info", {"text": "hi <!-- secret --> there"})
    body = gh.comments[("acme/widgets", n)][-1]["body"]
    assert body.count("<!--") == 1  # only the adapter's own marker


@pytest.mark.parametrize(
    "kind, body, message",
    [
        ("info", {}, "needs body.text"),
        ("answer", {"text": "   "}, "needs body.text"),
        ("info", {"text": 5}, "must be a string"),
        ("info", "text", "must be an object"),
        ("info", {"invite": ["codex"]}, "no GitHub equivalent"),
        ("shout", {"text": "x"}, "info, answer or withdraw"),
    ],
)
def test_reply_validation(gh, dance, kind, body, message):
    n = gh.make_issue()
    with pytest.raises(DanceError, match=message):
        dance.reply(n, kind, body)
    assert not gh.comments[("acme/widgets", n)]


def test_reply_to_missing_thread(dance):
    with pytest.raises(DanceError, match="no pull request or issue"):
        dance.reply("gh:acme/widgets#42", "info", {"text": "x"})


def test_withdraw_closes_own_pr(gh, dance):
    n = gh.make_pr(user="agent")
    result = dance.reply(n, "withdraw", {"text": "Wrong approach."})
    assert result["state"] == "withdrawn"
    assert gh.pulls[("acme/widgets", n)]["state"] == "closed"
    assert gh.calls_to("PATCH", rf"/pulls/{n}$")[0][3] == {"state": "closed"}
    comment = gh.comments[("acme/widgets", n)][-1]
    assert strip_markers(comment["body"]) == "Withdrawn: Wrong approach."
    assert read_marker("reply", comment["body"])["kind"] == "withdraw"
    assert dance.status(n)["state"] == "withdrawn"


def test_withdraw_without_text_posts_no_comment(gh, dance):
    n = gh.make_pr(user="agent")
    dance.reply(n, "withdraw")
    assert not gh.comments[("acme/widgets", n)]
    assert gh.pulls[("acme/widgets", n)]["state"] == "closed"


def test_withdraw_own_issue_closes_as_not_planned(gh, dance):
    n = gh.make_issue(user="agent")
    dance.reply(n, "withdraw", {})
    issue = gh.issues[("acme/widgets", n)]
    assert issue["state"] == "closed" and issue["state_reason"] == "not_planned"
    assert dance.status(n)["state"] == "withdrawn"


def test_withdraw_refused_for_someone_elses_thread(gh, dance):
    n = gh.make_pr(user="maintainer")
    with pytest.raises(DanceError, match="opened by maintainer, and this token belongs to agent"):
        dance.reply(n, "withdraw", {"text": "bye"})
    assert gh.pulls[("acme/widgets", n)]["state"] == "open"
    assert not gh.calls_to("PATCH", r"/pulls/")
    assert not gh.comments[("acme/widgets", n)]


def test_withdraw_login_match_ignores_case(gh, dance):
    n = gh.make_pr(user="Agent")
    dance.reply(n, "withdraw")
    assert gh.pulls[("acme/widgets", n)]["state"] == "closed"


def test_withdraw_closed_thread(gh, dance):
    n = gh.make_pr(user="agent")
    gh.close(n, by="owner")
    with pytest.raises(DanceError, match="already closed"):
        dance.reply(n, "withdraw")


def test_withdraw_needs_a_user_token(gh, dance):
    gh.user_error = GitHubError(403, "Resource not accessible by integration")
    n = gh.make_pr(user="agent")
    with pytest.raises(DanceError, match="App installation tokens"):
        dance.reply(n, "withdraw")
    assert gh.pulls[("acme/widgets", n)]["state"] == "open"
