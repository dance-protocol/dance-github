from __future__ import annotations

import pytest

from dance_github.adapter import DanceError
from dance_github.github import RateLimitError

SHA = "c" * 40


def open_pr(gh):
    n = gh.make_pr(head_sha=SHA, mergeable_state="blocked")
    gh.add_check(SHA, "test", status="in_progress")
    return n


def test_returns_at_once_when_messages_exist_after_seq(gh, dance, ftime):
    n = open_pr(gh)
    gh.add_comment(n, "maintainer", "Question?")
    out = dance.watch(n, after=0, timeout_s=30)
    assert out["timed_out"] is False
    assert [m["body"]["text"] for m in out["messages"]] == ["Question?"]
    assert out["last_seq"] == 1
    assert ftime.slept == []


def test_returns_at_once_when_thread_is_closed(gh, dance, ftime):
    n = gh.make_pr(head_sha=SHA)
    gh.merge_pr(n)
    out = dance.watch(n, after=5)
    assert out["closed"] is True
    assert out["state"] == "accepted"
    assert out["receipt"]["type"] == "github-receipt"
    assert ftime.slept == []


def test_timeout_without_change(gh, dance, ftime):
    n = open_pr(gh)
    out = dance.watch(n, after=0, timeout_s=12)
    assert out["timed_out"] is True
    assert out["messages"] == []
    assert out["state"] == "open"
    assert out["last_seq"] == 0
    assert sum(ftime.slept) == pytest.approx(12)
    assert ftime.slept == [5, 5, 2]


def test_timeout_is_capped_at_55_seconds(gh, dance, ftime):
    n = open_pr(gh)
    out = dance.watch(n, timeout_s=600)
    assert out["timed_out"] is True
    assert sum(ftime.slept) == pytest.approx(55)


def test_zero_timeout_polls_once(gh, dance, ftime):
    n = open_pr(gh)
    out = dance.watch(n, timeout_s=0)
    assert out["timed_out"] is True
    assert ftime.slept == []


def test_new_comment_ends_the_wait(gh, dance, ftime):
    n = open_pr(gh)
    ftime.at(12, lambda: gh.add_comment(n, "maintainer", "Please rebase."))
    out = dance.watch(n, after=0, timeout_s=55)
    assert out["timed_out"] is False
    assert out["changed"] is True
    assert [m["body"]["text"] for m in out["messages"]] == ["Please rebase."]
    assert ftime.now - 1000 == pytest.approx(15)


def test_check_finishing_ends_the_wait_with_new_state(gh, dance, ftime):
    n = open_pr(gh)

    def finish():
        gh.check_runs[SHA][0].update(status="completed", conclusion="success", completed_at=gh.now())

    ftime.at(7, finish)
    out = dance.watch(n, after=0, timeout_s=55)
    assert out["timed_out"] is False
    assert out["changed"] is True
    assert out["messages"] == []
    assert out["state"] == "held"


def test_review_ends_the_wait(gh, dance, ftime):
    n = open_pr(gh)
    ftime.at(3, lambda: gh.add_review(n, "maintainer", "CHANGES_REQUESTED", "Needs work."))
    out = dance.watch(n, after=0)
    assert out["state"] == "needs_info"
    assert out["needs"] == ["changes requested by maintainer"]
    assert out["messages"][0]["kind"] == "question"


def test_short_rate_limit_is_waited_out(gh, dance, ftime):
    n = open_pr(gh)
    gh.fail("GET", f"/repos/acme/widgets/issues/{n}", RateLimitError(429, 3), times=1)
    ftime.at(20, lambda: gh.add_comment(n, "maintainer", "hi"))
    out = dance.watch(n, timeout_s=30)
    assert out["timed_out"] is False
    assert ftime.slept[:2] == [3, 5]  # Retry-After honoured, then normal polling


def test_long_rate_limit_ends_the_wait(gh, dance, ftime):
    n = open_pr(gh)
    gh.fail("GET", f"/repos/acme/widgets/issues/{n}", RateLimitError(403, 60), times=1)
    out = dance.watch(n, timeout_s=20)
    assert out["timed_out"] is True
    assert out["rate_limited"] == {"retry_after_s": 60}
    assert out["state"] is None
    assert ftime.slept == []


def test_long_rate_limit_after_first_poll_keeps_last_state(gh, dance, ftime):
    n = open_pr(gh)

    def limit():
        gh.fail("GET", f"/repos/acme/widgets/issues/{n}", RateLimitError(403, 600))

    ftime.at(1, limit)
    out = dance.watch(n, timeout_s=20)
    assert out["timed_out"] is True
    assert out["state"] == "open"
    assert out["rate_limited"]["retry_after_s"] == 600


@pytest.mark.parametrize("after, timeout, message", [("1", 5, "after"), (True, 5, "after"), (0, "soon", "timeout_s")])
def test_watch_validation(gh, dance, after, timeout, message):
    n = open_pr(gh)
    with pytest.raises(DanceError, match=message):
        dance.watch(n, after=after, timeout_s=timeout)


def test_after_minus_one_returns_the_proposal(gh, dance):
    n = open_pr(gh)
    out = dance.watch(n, after=-1)
    assert out["messages"][0]["kind"] == "proposal"
