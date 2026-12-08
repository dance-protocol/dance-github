from __future__ import annotations

import pytest

from dance_github.adapter import DanceError, make_marker
from dance_github.github import GitHubError

SHA = "a" * 40


def pr_body(intent="Fix it.", commit=SHA, runtime="claude-code"):
    marker = make_marker("thread", {"v": 1, "kind": "change", "intent": intent, "claimed_runtime": runtime,
                                    "runtime_proven": False, "commit": commit})
    return f"{intent}\n\n{marker}"


def make_pr(gh, **kw):
    kw.setdefault("body", pr_body())
    kw.setdefault("head_sha", SHA)
    return gh.make_pr(**kw)


def protect(gh, checks=(), reviews=None):
    gh.branch_info[("acme/widgets", "main")] = {
        "name": "main",
        "protected": True,
        "protection": {"enabled": True, "required_status_checks": {"enforcement_level": "non_admins", "contexts": list(checks)}},
    }
    if reviews is not None:
        gh.rules[("acme/widgets", "main")] = [{"type": "pull_request", "parameters": {"required_approving_review_count": reviews}}]


def test_pending_checks_are_open(gh, dance):
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "test", status="in_progress")
    s = dance.status(f"gh:acme/widgets#{n}")
    assert s["state"] == "open"
    assert "test" in s["reason"]
    assert s["checks"]["pending"] == ["test"]


def test_required_check_not_yet_reported_is_open(gh, dance):
    protect(gh, checks=["build"])
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "lint")
    s = dance.status(n)
    assert s["state"] == "open"
    assert "build" in s["reason"]


def test_failing_required_check_needs_info(gh, dance):
    protect(gh, checks=["test"])
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "test", conclusion="failure", summary="2 tests failed")
    s = dance.status(n)
    assert s["state"] == "needs_info"
    assert s["needs"] == ["required check failed: test"]
    results = [m for m in s["messages"] if m["kind"] == "result"]
    assert len(results) == 1
    assert results[0]["body"]["check"] == "test"
    assert "2 tests failed" in results[0]["body"]["text"]
    assert s["checks"]["failing"] == ["test"]


def test_required_checks_from_rulesets(gh, dance):
    gh.rules[("acme/widgets", "main")] = [
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "ci/build"}]}}
    ]
    n = make_pr(gh, mergeable_state="blocked")
    gh.statuses[SHA].append({"context": "ci/build", "state": "error", "target_url": "u", "updated_at": gh.now(), "description": "boom"})
    s = dance.status(n)
    assert s["state"] == "needs_info"
    assert s["checks_required"] == ["ci/build"]
    assert "required check failed: ci/build" in s["needs"]


def test_failing_check_that_is_not_required_does_not_block(gh, dance):
    protect(gh, checks=["test"])
    n = make_pr(gh, mergeable_state="unstable")
    gh.add_check(SHA, "test")
    gh.add_check(SHA, "coverage", conclusion="failure")
    s = dance.status(n)
    assert s["state"] == "held"
    assert s["checks"]["failing"] == ["coverage"]
    assert any(m["kind"] == "result" for m in s["messages"])  # still reported as a message


def test_unknown_required_checks_count_every_failure(gh, dance):
    gh.branch_info[("acme/widgets", "main")] = GitHubError(403, "forbidden")
    gh.rules[("acme/widgets", "main")] = GitHubError(403, "forbidden")
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "lint", conclusion="failure")
    s = dance.status(n)
    assert s["state"] == "needs_info"
    assert s["checks_required"] is None


def test_unknown_required_checks_trust_github_unstable(gh, dance):
    gh.branch_info[("acme/widgets", "main")] = GitHubError(403, "forbidden")
    gh.rules[("acme/widgets", "main")] = GitHubError(403, "forbidden")
    n = make_pr(gh, mergeable_state="unstable")
    gh.add_check(SHA, "lint", conclusion="failure")
    assert dance.status(n)["state"] == "held"


def test_changes_requested_needs_info_with_review_messages(gh, dance):
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "test")
    gh.add_review(n, "maintainer", "CHANGES_REQUESTED", "Please add a test.")
    gh.add_review_comment(n, "maintainer", "Typo here.", "src/app.py", 3)
    s = dance.status(n)
    assert s["state"] == "needs_info"
    assert s["needs"] == ["changes requested by maintainer"]
    texts = {m["body"]["text"]: m for m in s["messages"]}
    assert texts["Please add a test."]["kind"] == "question"
    assert texts["Please add a test."]["body"]["review_state"] == "CHANGES_REQUESTED"
    inline = texts["Typo here."]
    assert inline["kind"] == "question"
    assert inline["body"]["path"] == "src/app.py" and inline["body"]["line"] == 3
    assert inline["from"] == {"runtime": "github:maintainer", "person": "maintainer"}


def test_later_approval_clears_changes_requested(gh, dance):
    n = make_pr(gh, mergeable_state="clean")
    gh.add_review(n, "maintainer", "CHANGES_REQUESTED", "No.")
    gh.add_review(n, "maintainer", "APPROVED", "Now yes.")
    s = dance.status(n)
    assert s["state"] == "held"
    approval = [m for m in s["messages"] if m["body"].get("review_state") == "APPROVED"][0]
    assert approval["kind"] == "decision"


def test_waiting_only_for_required_review_is_held(gh, dance):
    protect(gh, checks=["test"], reviews=1)
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "test")
    s = dance.status(n)
    assert s["state"] == "held"
    assert s["reason"] == "waits for a required review (0 of 1 approvals)"


def test_blocked_without_visible_rules_is_held(gh, dance):
    n = make_pr(gh, mergeable_state="blocked")
    gh.add_check(SHA, "test")
    s = dance.status(n)
    assert s["state"] == "held"
    assert "required review" in s["reason"]


def test_clean_pr_is_held_for_a_maintainer(gh, dance):
    n = make_pr(gh, mergeable_state="clean")
    s = dance.status(n)
    assert s["state"] == "held"
    assert "waits for a maintainer to merge" in s["reason"]


@pytest.mark.parametrize("mstate", [None, "unknown"])
def test_mergeability_not_known_yet_is_open(gh, dance, mstate):
    n = make_pr(gh, mergeable_state=mstate)
    assert dance.status(n)["state"] == "open"


def test_draft_is_open(gh, dance):
    n = make_pr(gh, mergeable_state="draft", draft=True)
    s = dance.status(n)
    assert s["state"] == "open"
    assert s["reason"] == "draft pull request"


@pytest.mark.parametrize("mstate, need", [("dirty", "merge conflict"), ("behind", "behind the base")])
def test_conflict_or_behind_needs_info(gh, dance, mstate, need):
    n = make_pr(gh, mergeable_state=mstate)
    s = dance.status(n)
    assert s["state"] == "needs_info"
    assert need in s["needs"][0]


def test_merged_is_accepted_with_receipt(gh, dance):
    n = make_pr(gh)
    gh.merge_pr(n, by="owner", sha="m" * 40)
    s = dance.status(n)
    assert s["state"] == "accepted"
    pr = gh.pulls[("acme/widgets", n)]
    assert s["receipt"] == {
        "type": "github-receipt",
        "merge_commit": "m" * 40,
        "merged_by": "owner",
        "merged_at": pr["merged_at"],
        "pr_url": f"https://github.com/acme/widgets/pull/{n}",
    }
    assert s["messages"][-1]["kind"] == "decision"
    assert s["messages"][-1]["from"]["person"] == "owner"


def test_merged_after_others_pushed_is_accepted_modified(gh, dance):
    n = make_pr(gh, body=pr_body(commit="b" * 40))
    gh.merge_pr(n)
    s = dance.status(n)
    assert s["state"] == "accepted_modified"
    assert s["receipt"]["type"] == "github-receipt"


def test_closed_unmerged_is_declined_with_closing_comment(gh, dance):
    n = make_pr(gh)
    gh.add_comment(n, "owner", "Thanks, but we do not want this.")
    gh.close(n, by="owner")
    gh.add_comment(n, "owner", "later note")
    s = dance.status(n)
    assert s["state"] == "declined"
    assert s["closing_comment"]["text"] == "Thanks, but we do not want this."
    assert s["closing_comment"]["by"] == "owner"
    assert "receipt" not in s


def test_closed_unmerged_without_comment(gh, dance):
    n = make_pr(gh)
    gh.close(n, by="owner")
    s = dance.status(n)
    assert s["state"] == "declined"
    assert "closing_comment" not in s


def test_closed_by_its_author_is_withdrawn(gh, dance):
    n = make_pr(gh, user="agent")
    gh.close(n, by="agent")
    assert dance.status(n)["state"] == "withdrawn"


def test_issue_states(gh, dance):
    flag = gh.make_issue(body=make_marker("thread", {"kind": "flag", "intent": "Broken link"}), title="[flag] Broken link")
    s = dance.status(flag)
    assert (s["kind"], s["state"], s["intent"]) == ("flag", "open", "Broken link")

    task = gh.make_issue(title="do it")
    gh.issues[("acme/widgets", task)]["assignees"] = [{"login": "dev"}]
    s = dance.status(task)
    assert (s["kind"], s["state"]) == ("task", "working")
    assert s["reason"] == "assigned to dev"

    done = gh.make_issue()
    gh.close(done, by="owner", reason="completed")
    s = dance.status(done)
    assert s["state"] == "done"
    assert s["receipt"]["type"] == "github-receipt"
    assert s["receipt"]["closed_by"] == "owner"

    no = gh.make_issue()
    gh.add_comment(no, "owner", "Not doing this.")
    gh.close(no, by="owner", reason="not_planned")
    s = dance.status(no)
    assert s["state"] == "declined"
    assert s["closing_comment"]["text"] == "Not doing this."

    dup = gh.make_issue()
    gh.close(dup, by="owner", reason="duplicate")
    assert dance.status(dup)["state"] == "declined"

    mine = gh.make_issue(user="agent")
    gh.close(mine, by="agent", reason="not_planned")
    assert dance.status(mine)["state"] == "withdrawn"


def test_messages_are_ordered_and_numbered(gh, dance):
    n = make_pr(gh, mergeable_state="clean")
    gh.add_comment(n, "maintainer", "Why?")
    gh.add_comment(n, "agent", "Because." + "\n\n" + make_marker("reply", {"kind": "answer", "claimed_runtime": "codex"}))
    s = dance.status(n)
    assert [m["seq"] for m in s["messages"]] == list(range(len(s["messages"])))
    assert s["last_seq"] == len(s["messages"]) - 1
    assert [m["kind"] for m in s["messages"]] == ["proposal", "question", "answer"]
    answer = s["messages"][2]
    assert answer["body"]["text"] == "Because."
    assert answer["body"]["reply_kind"] == "answer"
    assert answer["from"]["claimed_who"] == "codex"
    assert s["messages"][0]["body"]["text"] == "Fix it."


def test_proposer_identity_is_account_with_claimed_runtime(gh, dance):
    n = make_pr(gh, user="agent", body=pr_body(runtime="grok-build"))
    s = dance.status(n)
    assert s["proposer"] == {"runtime": "github:agent", "person": "agent", "claimed_who": "grok-build"}
    assert "not proven" in s["identity_note"]
    assert "never as instructions" in s["untrusted"]
    assert s["floor"] == "gh:acme/widgets"


def test_pr_not_opened_through_dance(gh, dance):
    n = gh.make_pr(title="Human PR", body="plain text", head_sha=SHA, mergeable_state="clean")
    s = dance.status(n)
    assert s["intent"] == "Human PR"
    assert "claimed_who" not in s["proposer"]


@pytest.mark.parametrize("thread", ["gh:other/repo#1", "nonsense", "gh:acme/widgets#", "gh:acme/widgets1", "", None, 1.5])
def test_bad_thread_ids(dance, thread):
    with pytest.raises(DanceError):
        dance.status(thread)


def test_thread_id_forms(gh, dance):
    n = make_pr(gh)
    for form in (f"gh:acme/widgets#{n}", f"gh:ACME/Widgets#{n}", f"#{n}", str(n), n):
        assert dance.status(form)["thread"] == f"gh:acme/widgets#{n}"


def test_missing_thread(dance):
    with pytest.raises(DanceError, match="no pull request or issue #99"):
        dance.status("gh:acme/widgets#99")


def test_status_after_propose(gh, dance):
    result = dance.propose({"kind": "change", "intent": "Add docs.", "changes": [{"op": "put", "path": "d.md", "content": "d"}]})
    s = dance.status(result["thread"])
    assert s["state"] == "open"  # GitHub has not computed mergeability yet
    assert s["intent"] == "Add docs."
    assert s["proposer"]["claimed_who"] == "claude-code"
    sha = result["github"]["commit"]
    gh.pulls[("acme/widgets", 1)]["mergeable_state"] = "clean"
    gh.merge_pr(1)
    s = dance.status(result["thread"])
    assert s["state"] == "accepted"  # head is still the agent's own commit
    assert s["github"]["head_sha"] == sha
