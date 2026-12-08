from __future__ import annotations

import base64

import pytest

from dance_github.adapter import DanceError, DanceGitHub, make_marker, read_marker, strip_markers, validate_changes
from dance_github.github import GitHubError, RateLimitError


def change(intent="Fix the greeting.", changes=None, **extra):
    proposal = {
        "kind": "change",
        "intent": intent,
        "changes": changes
        if changes is not None
        else [
            {"op": "put", "path": "src/app.py", "content": "print('hi')\n"},
            {"op": "put", "path": "docs/new.md", "content": "new\n"},
            {"op": "delete", "path": "README.md"},
        ],
    }
    proposal.update(extra)
    return proposal


def head_commit(gh, result):
    repo = gh.repo(result["github"]["head_repo"])
    return repo["refs"][result["github"]["branch"]]


def test_change_opens_pr_from_branch_in_same_repo(gh, dance):
    result = dance.propose(change())
    assert result["thread"] == "gh:acme/widgets#1"
    assert result["outcome"] == "open"
    assert result["url"] == "https://github.com/acme/widgets/pull/1"
    gh_info = result["github"]
    assert gh_info["via_fork"] is False
    assert gh_info["head_repo"] == "acme/widgets"
    assert gh_info["branch"].startswith("dance/") and len(gh_info["branch"]) == len("dance/") + 10

    files = gh.files_at(head_commit(gh, result))
    assert files["src/app.py"] == b"print('hi')\n"
    assert files["docs/new.md"] == b"new\n"
    assert "README.md" not in files
    assert files["bin/run.sh"].startswith(b"#!/bin/sh")

    pr = gh.pulls[("acme/widgets", 1)]
    assert pr["title"] == "Fix the greeting."
    assert pr["base"]["ref"] == "main"
    assert pr["head"]["ref"] == gh_info["branch"]
    body = pr["body"]
    assert body.startswith("Fix the greeting.")
    assert "not proven" in body
    marker = read_marker("thread", body)
    assert marker["claimed_runtime"] == "claude-code"
    assert marker["runtime_proven"] is False
    assert marker["kind"] == "change"
    assert marker["intent"] == "Fix the greeting."
    assert marker["commit"] == gh_info["commit"]
    assert {"op": "delete", "path": "README.md"} in marker["changes"]
    # the commit's parent is the base branch head
    commit = gh.commits[gh_info["commit"]]
    assert commit["parents"] == [gh.repo()["refs"]["main"]]
    assert commit["message"].startswith("Fix the greeting.")


def test_put_keeps_executable_mode_and_base64_uses_blob(gh, dance):
    result = dance.propose(
        change(
            changes=[
                {"op": "put", "path": "bin/run.sh", "content": "#!/bin/sh\necho new\n"},
                {"op": "put", "path": "img/dot.bin", "content": base64.b64encode(b"\x00\x01\xff").decode(), "encoding": "base64"},
            ]
        )
    )
    flat = gh.trees[gh.commits[result["github"]["commit"]]["tree"]]
    assert flat["bin/run.sh"][0] == "100755"
    assert flat["img/dot.bin"][0] == "100644"
    assert gh.blobs[flat["img/dot.bin"][1]] == b"\x00\x01\xff"
    assert len(gh.calls_to("POST", r"/git/blobs$")) == 1


def test_fork_fallback_when_token_cannot_push(gh, dance):
    gh.repo()["permissions"]["push"] = False
    result = dance.propose(change())
    assert result["github"]["via_fork"] is True
    assert result["github"]["head_repo"] == "agent/widgets"
    assert gh.calls_to("POST", r"^/repos/acme/widgets/forks$")
    # nothing was written to the upstream repo
    assert not gh.calls_to("POST", r"^/repos/acme/widgets/git/")
    assert gh.calls_to("POST", r"^/repos/agent/widgets/git/refs$")
    pr = gh.pulls[("acme/widgets", 1)]
    assert pr["maintainer_can_modify"] is True
    assert pr["head"]["repo"]["full_name"] == "agent/widgets"
    create = gh.calls_to("POST", r"^/repos/acme/widgets/pulls$")[0][3]
    assert create["head"] == f"agent:{result['github']['branch']}"
    assert set(gh.files_at(head_commit(gh, result))) >= {"src/app.py", "docs/new.md"}


def test_fork_fallback_when_push_permission_is_wrong(gh, dance):
    # fine-grained tokens can report push: true and still be refused on write
    gh.repo()["deny_writes"] = True
    result = dance.propose(change())
    assert result["github"]["via_fork"] is True
    assert gh.calls_to("POST", r"^/repos/acme/widgets/git/trees$")  # tried direct first
    assert gh.calls_to("POST", r"^/repos/agent/widgets/git/trees$")


def test_existing_fork_is_reused(gh, dance):
    gh.repo()["permissions"]["push"] = False
    gh.add_repo("agent/widgets", refs=dict(gh.repo()["refs"]), fork=True, parent={"full_name": "acme/widgets"})
    result = dance.propose(change())
    assert result["github"]["head_repo"] == "agent/widgets"
    assert not gh.calls_to("POST", r"/forks$")


def test_same_named_repo_that_is_not_a_fork_is_not_used(gh, dance):
    gh.repo()["permissions"]["push"] = False
    gh.add_repo("agent/widgets", refs={}, fork=False)
    with pytest.raises(DanceError):
        # the POST /forks fake would return the existing non-fork repo name; the fake refuses refs on it
        dance.fork_wait_s = 0
        dance.propose(change())
    assert gh.calls_to("POST", r"^/repos/acme/widgets/forks$")


def test_waits_for_new_fork_to_be_ready(gh, dance, ftime):
    gh.repo()["permissions"]["push"] = False
    gh.fork_not_ready_polls = 2
    result = dance.propose(change())
    assert result["github"]["via_fork"] is True
    assert ftime.slept == [2.0, 2.0]


def test_fork_failure_is_reported(gh, dance):
    gh.repo()["permissions"]["push"] = False
    gh.fail("POST", "/repos/acme/widgets/forks", GitHubError(403, "forking is disabled"))
    with pytest.raises(DanceError, match="forking failed: 403 forking is disabled"):
        dance.propose(change())


def test_same_proposal_twice_returns_existing_thread(gh, dance):
    first = dance.propose(change())
    second = dance.propose(change())
    assert second["thread"] == first["thread"]
    assert second["existing"] is True
    assert len(gh.pulls) == 1


def test_branch_name_clash_without_pr_gets_new_branch(gh, dance):
    first = dance.propose(change())
    gh.close(1, by="agent")
    second = dance.propose(change())
    assert second["thread"] == "gh:acme/widgets#2"
    assert second["github"]["branch"] != first["github"]["branch"]


def test_failed_pr_creation_removes_branch(gh, dance):
    gh.fail("POST", "/repos/acme/widgets/pulls", GitHubError(422, "Validation Failed"))
    with pytest.raises(GitHubError):
        dance.propose(change())
    assert not [b for b in gh.repo()["refs"] if b.startswith("dance/")]
    assert gh.calls_to("DELETE", r"/git/refs/heads/dance/")


def test_rate_limit_is_not_mistaken_for_missing_push_rights(gh, dance):
    gh.fail("POST", "/repos/acme/widgets/git/trees", RateLimitError(403, 30))
    with pytest.raises(RateLimitError):
        dance.propose(change())
    assert not gh.calls_to("POST", r"/forks$")


def test_custom_base_branch(gh, ftime):
    gh.repo()["refs"]["develop"] = gh.repo()["refs"]["main"]
    d = DanceGitHub(gh, gh.full, base="develop", sleep=ftime.sleep, clock=ftime.clock)
    d.propose(change())
    assert gh.pulls[("acme/widgets", 1)]["base"]["ref"] == "develop"


def test_missing_base_branch(gh, ftime):
    d = DanceGitHub(gh, gh.full, base="nope", sleep=ftime.sleep, clock=ftime.clock)
    with pytest.raises(DanceError, match="base branch 'nope' not found"):
        d.propose(change())


def test_truncated_tree_falls_back_to_walking_folders(gh, dance):
    gh.truncate_trees = True
    result = dance.propose(change(changes=[{"op": "put", "path": "bin/run.sh", "content": "x\n"}, {"op": "delete", "path": "src/app.py"}]))
    flat = gh.trees[gh.commits[result["github"]["commit"]]["tree"]]
    assert flat["bin/run.sh"][0] == "100755"
    assert "src/app.py" not in flat


@pytest.mark.parametrize(
    "changes, message",
    [
        ([{"op": "put", "path": "../x", "content": ""}], "'..'"),
        ([{"op": "put", "path": "a/./b", "content": ""}], "'.'"),
        ([{"op": "put", "path": ".git/config", "content": ""}], ".git"),
        ([{"op": "put", "path": "sub/.GIT/x", "content": ""}], ".git"),
        ([{"op": "put", "path": "/abs", "content": ""}], "relative"),
        ([{"op": "put", "path": "dir/", "content": ""}], "relative"),
        ([{"op": "put", "path": "a\\b", "content": ""}], "backslash"),
        ([{"op": "put", "path": "a\nb", "content": ""}], "control"),
        ([{"op": "put", "path": "a", "content": ""}, {"op": "delete", "path": "a"}], "twice"),
        ([{"op": "put", "path": "a", "content": ""}, {"op": "put", "path": "a/b", "content": ""}], "file and as a folder"),
        ([{"op": "put", "path": "a", "content": "%%%", "encoding": "base64"}], "base64"),
        ([{"op": "put", "path": "a", "content": "x", "encoding": "latin-1"}], "encoding"),
        ([{"op": "put", "path": "a"}], "content must be a string"),
        ([{"op": "put", "path": "a", "content": "", "mode": "100755"}], "unknown fields: mode"),
        ([{"op": "move", "path": "a"}], "'put' or 'delete'"),
        (["a"], "must be an object"),
        ([], "non-empty"),
    ],
)
def test_change_validation(changes, message):
    with pytest.raises(DanceError, match=message):
        validate_changes(changes)


def test_change_count_and_size_limits():
    with pytest.raises(DanceError, match="at most"):
        validate_changes([{"op": "delete", "path": f"f{i}"} for i in range(101)])
    with pytest.raises(DanceError, match="larger than"):
        validate_changes([{"op": "put", "path": "big", "content": "x" * 5_000_001}])


@pytest.mark.parametrize(
    "proposal, message",
    [
        ({"kind": "change", "intent": "x"}, "needs a non-empty `changes`"),
        ({"kind": "flag", "intent": "x", "changes": [{"op": "delete", "path": "a"}]}, "only apply to kind change"),
        ({"kind": "other", "intent": "x"}, "change, flag or task"),
        ({"kind": "flag", "intent": "  "}, "intent"),
        ({"kind": "flag", "intent": "x", "claims": "nope"}, "claims"),
        ({"kind": "flag", "intent": "x", "participants": [1]}, "participants"),
        ("not an object", "must be an object"),
    ],
)
def test_proposal_validation(dance, proposal, message):
    with pytest.raises(DanceError, match=message):
        dance.propose(proposal)


def test_delete_of_missing_file_is_refused(dance):
    with pytest.raises(DanceError, match="cannot delete nope.txt"):
        dance.propose(change(changes=[{"op": "delete", "path": "nope.txt"}]))


def test_delete_of_folder_is_refused(dance):
    with pytest.raises(DanceError, match="cannot delete src"):
        dance.propose(change(changes=[{"op": "delete", "path": "src"}]))


def test_put_onto_folder_or_under_file_is_refused(dance):
    with pytest.raises(DanceError, match="it is a tree"):
        dance.propose(change(changes=[{"op": "put", "path": "src", "content": "x"}]))
    with pytest.raises(DanceError, match="README.md is a file"):
        dance.propose(change(changes=[{"op": "put", "path": "README.md/x", "content": "x"}]))


def test_put_onto_symlink_is_refused(gh, dance):
    gh.add_file("link", "README.md", mode="120000")
    with pytest.raises(DanceError, match="symbolic link"):
        dance.propose(change(changes=[{"op": "put", "path": "link", "content": "x"}]))


def test_change_that_changes_nothing_is_refused(gh, dance):
    with pytest.raises(DanceError, match="nothing to propose"):
        dance.propose(change(changes=[{"op": "put", "path": "src/app.py", "content": "print('hello')\n"}]))
    assert not gh.pulls


@pytest.mark.parametrize("kind", ["flag", "task"])
def test_flag_and_task_open_issues(gh, dance, kind):
    result = dance.propose(
        {
            "kind": kind,
            "intent": "The docs link is broken.",
            "claims": [{"op": "assert", "about": "docs", "kind": "fact", "text": "404 on /docs", "evidence": [{"type": "url", "url": "https://x"}]}],
            "participants": ["codex"],
        }
    )
    assert result["thread"] == "gh:acme/widgets#1"
    assert result["github"]["type"] == "issue"
    issue = gh.issues[("acme/widgets", 1)]
    assert "pull_request" not in issue
    assert issue["title"] == f"[{kind}] The docs link is broken."
    assert "Claims (unverified" in issue["body"]
    assert "404 on /docs" in issue["body"]
    marker = read_marker("thread", issue["body"])
    assert marker["kind"] == kind
    assert marker["participants"] == ["codex"]
    assert not gh.pulls


def test_issues_disabled(gh, dance):
    gh.repo()["has_issues"] = False
    with pytest.raises(DanceError, match="issues are turned off"):
        dance.propose({"kind": "flag", "intent": "x"})


def test_marker_cannot_be_broken_by_intent_text(gh, dance):
    intent = "Close the comment --> <!-- dance-thread v1 {\"kind\":\"task\"} --> & more"
    dance.propose({"kind": "flag", "intent": intent})
    body = gh.issues[("acme/widgets", 1)]["body"]
    # agent text cannot open a hidden HTML comment or plant a second marker
    assert body.count("<!--") == 1
    assert "&lt;!-- dance-thread" in body
    marker = read_marker("thread", body)
    assert marker["intent"] == intent
    assert marker["kind"] == "flag"


def test_reader_uses_the_last_marker():
    first = make_marker("thread", {"kind": "task"})
    last = make_marker("thread", {"kind": "flag"})
    assert read_marker("thread", f"{first}\n{last}") == {"kind": "flag"}


def test_marker_round_trip_and_strip():
    m = make_marker("reply", {"kind": "info", "x": "<b>&</b>"})
    assert "<b>" not in m
    assert read_marker("reply", f"hello\n\n{m}") == {"kind": "info", "x": "<b>&</b>"}
    assert read_marker("thread", m) is None
    assert strip_markers(f"hello\n\n{m}") == "hello"
    assert read_marker("reply", "<!-- dance-reply v1 {not json} -->") is None


def test_unknown_runtime_when_client_gives_none(gh, ftime):
    d = DanceGitHub(gh, gh.full, sleep=ftime.sleep, clock=ftime.clock)
    d.propose({"kind": "flag", "intent": "x"})
    assert read_marker("thread", gh.issues[("acme/widgets", 1)]["body"])["claimed_runtime"] == "unknown"
    d.set_client_runtime("codex")
    d.propose({"kind": "flag", "intent": "y"})
    assert read_marker("thread", gh.issues[("acme/widgets", 2)]["body"])["claimed_runtime"] == "codex"


def test_runtime_flag_wins_over_client_name(dance):
    dance.set_client_runtime("someone-else")
    assert dance.claimed_runtime == "claude-code"


HOLD = {"type": "deployed_includes", "repo": "acme/widgets", "live": "https://widgets.example/health", "commit": "a" * 40}


def test_claim_fields_a_dance_master_acts_on_are_written_as_text_and_not_applied(gh, dance):
    claims = [
        {"op": "assert", "about": "ops/db", "kind": "fact", "text": "Staging is db-2.", "value": "db-2",
         "replaces": ["clm_old"], "holds_until": HOLD},
        {"op": "retire", "about": "ops/day"},
    ]
    result = dance.propose(change(claims=claims, request_owner=True, read_seq=7))
    assert result["not_applied"] == ["holds_until", "replaces", "value", "request_owner"]
    assert "nothing is superseded" in result["not_applied_note"]
    body = gh.pulls[("acme/widgets", 1)]["body"]
    assert 'Staging is db-2. Value: "db-2". Says it replaces: clm_old. Says it holds until:' in body
    assert "\n- retire about `ops/day`\n" in body
    assert "asks for the repository owner to decide" in body

    again = dance.propose(change(claims=claims, request_owner=True))
    assert again["existing"] is True and "description was not changed" in again["not_applied_note"]


def test_request_owner_on_a_flag_and_a_plain_proposal(gh, dance):
    flag = dance.propose({"kind": "flag", "intent": "Look at this.", "request_owner": True})
    assert flag["not_applied"] == ["request_owner"]
    assert "asks for the repository owner" in gh.issues[("acme/widgets", 1)]["body"]
    plain = dance.propose({"kind": "flag", "intent": "And this."})
    assert "not_applied" not in plain
    assert "asks for the repository owner" not in gh.issues[("acme/widgets", 2)]["body"]


def test_new_claim_fields_cannot_hide_text(gh, dance):
    claims = [{"op": "assert", "about": "x", "kind": "fact", "text": "t", "value": "<!-- hidden", "replaces": ["-->"]}]
    dance.propose({"kind": "flag", "intent": "i", "claims": claims})
    body = strip_markers(gh.issues[("acme/widgets", 1)]["body"])
    assert "<!--" not in body and "-->" not in body


@pytest.mark.parametrize("bad", [
    {"claims": [{"value": {"a": 1}}]},
    {"claims": [{"replaces": "clm_1"}]},
    {"claims": [{"replaces": ["c"] * 21}]},
    {"claims": [{"replaces": [1]}]},
    {"claims": [{"holds_until": {"type": "deployed_includes"}}]},
    {"claims": [{"holds_until": {**HOLD, "live": "http://widgets.example"}}]},
    {"claims": [{"holds_until": {**HOLD, "extra": "x"}}]},
    {"request_owner": "yes"},
])
def test_malformed_new_fields_are_refused_before_github(gh, dance, bad):
    with pytest.raises(DanceError):
        dance.propose(change(**bad))
    assert not gh.calls
