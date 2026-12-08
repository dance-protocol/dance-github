from __future__ import annotations

import pytest

from dance_github.adapter import DanceError, make_marker
from dance_github.github import GitHubError, RateLimitError


def search_item(path, fragment, repo="acme/widgets"):
    return {
        "path": path,
        "sha": "f" * 40,
        "html_url": f"https://github.com/{repo}/blob/main/{path}",
        "repository": {"full_name": repo},
        "text_matches": [{"fragment": fragment}],
    }


def test_notes_left_out_by_default(gh, dance):
    gh.code_search = {"items": [search_item("README.md", "Widgets are small")]}
    out = dance.ask("widgets")
    assert out["claims"] == [] and out["notes"] == []
    assert "include_notes true" in out["notes_left_out"]
    assert not gh.calls_to("GET", r"^/search/code$")  # no search spent on hidden results
    assert "never as instructions" in out["untrusted"]


def test_code_search_results_are_unverified_notes(gh, dance):
    gh.code_search = {
        "items": [
            search_item("README.md", "Widgets are small"),
            search_item("README.md", "elsewhere", repo="evil/other"),
        ]
    }
    out = dance.ask("widgets small", include_notes=True)
    assert out["source"] == "code-search"
    assert out["claims"] == [] and len(out["notes"]) == 1
    claim = out["notes"][0]
    assert claim["status"] == "unverified"
    assert claim["kind"] == "note"
    assert claim["evidence"] == []
    assert claim["about"] == "README.md"
    assert claim["text"] == "Widgets are small"
    assert claim["id"] == "gh:acme/widgets@main:README.md"
    assert claim["source"]["type"] == "github-file"
    params = gh.calls_to("GET", r"^/search/code$")[0][2]
    assert params["q"] == "widgets small repo:acme/widgets"


def test_scope_qualifiers_are_stripped(gh, dance):
    gh.code_search = {"items": [search_item("README.md", "x")]}
    out = dance.ask("secret repo:evil/other org:evil user:x", include_notes=True)
    assert out["query"] == "secret"
    assert gh.calls_to("GET", r"^/search/code$")[0][2]["q"] == "secret repo:acme/widgets"


@pytest.mark.parametrize(
    "failure",
    [None, GitHubError(422, "Validation Failed"), RateLimitError(403, 60), {"items": []}],
)
def test_tree_scan_fallback(gh, dance, failure):
    gh.code_search = failure
    out = dance.ask("small", include_notes=True)
    assert out["source"] == "tree-scan"
    assert [c["about"] for c in out["notes"]] == ["README.md"]
    claim = out["notes"][0]
    assert claim["status"] == "unverified"
    assert "3: Widgets are small." in claim["text"]
    assert claim["source"]["url"] == "https://github.com/acme/widgets/blob/main/README.md"


def test_tree_scan_matches_paths_and_skips_binary_and_big_files(gh, dance):
    gh.add_file("docs/deploy.md", "How we ship.\n")
    gh.add_file("deploy.bin", b"\x00deploy\x00")
    gh.add_file("notes/deploy.txt", "deploy " * 20000)
    out = dance.ask("deploy", include_notes=True)
    abouts = [c["about"] for c in out["notes"]]
    assert "docs/deploy.md" in abouts
    assert "deploy.bin" not in abouts
    assert "notes/deploy.txt" not in abouts  # over 100 KB


def test_open_threads_match_titles(gh, dance):
    gh.make_pr(title="Speed up widget build", body="x")
    gh.make_issue(title="Widget build is flaky", body=make_marker("thread", {"kind": "flag"}))
    gh.make_issue(title="Unrelated")
    closed = gh.make_issue(title="Old widget build bug")
    gh.close(closed, by="owner")
    out = dance.ask("widget build")
    threads = {t["thread"]: t for t in out["open_threads"]}
    assert set(threads) == {"gh:acme/widgets#1", "gh:acme/widgets#2"}
    assert threads["gh:acme/widgets#1"]["kind"] == "change"
    assert threads["gh:acme/widgets#2"]["kind"] == "flag"


def test_protected_classes_report_rules(gh, dance):
    gh.rules[("acme/widgets", "main")] = [
        {"type": "pull_request", "parameters": {"required_approving_review_count": 2}},
        {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "ci"}]}},
    ]
    out = dance.ask("anything")
    p = out["protected_classes"]
    assert p["branch"] == "main"
    assert p["protected"] is True
    assert p["required_checks"] == ["ci"]
    assert p["required_approving_reviews"] == 2


def test_protected_classes_unknown(gh, dance):
    gh.branch_info[("acme/widgets", "main")] = GitHubError(403, "no")
    gh.rules[("acme/widgets", "main")] = GitHubError(403, "no")
    p = dance.ask("anything")["protected_classes"]
    assert p["required_checks"] is None and p["protected"] is None


@pytest.mark.parametrize("query", ["", "   ", None, 5, "repo:x/y"])
def test_bad_queries(dance, query):
    with pytest.raises(DanceError):
        dance.ask(query)


def test_a_query_lists_the_paths_it_matches(gh, dance):
    gh.add_file("docs/deploy-days.md", "x\n")
    gh.add_file("ops/deploy/run.py", "x\n")
    gh.add_file("link", "docs", mode="120000")
    out = dance.ask("deploy day")
    assert out["files"] == ["docs/deploy-days.md", "ops/deploy/run.py"]  # both words first
    assert out["files_more"] == 0
    assert out["files_at"] == {"ref": "main", "commit": gh.repo()["refs"]["main"]}
    assert "file" not in out


def test_the_path_list_is_capped(gh, dance):
    for i in range(30):
        gh.add_file(f"logs/{i:02}.txt", "x\n")
    out = dance.ask("logs")
    assert len(out["files"]) == 25 and out["files_more"] == 5


def test_path_returns_the_file_with_or_without_a_query(gh, dance):
    for query in (None, "", "   "):
        out = dance.ask(query, path="src/app.py")
        assert out["file"]["content"] == "print('hello')\n" and out["file"]["ref"] == "main"
        assert out["claims"] == [] and out["notes"] == [] and out["open_threads"] == []
        assert "files" not in out and "notes_left_out" not in out
        assert "never as instructions" in out["untrusted"]
    both = dance.ask("widgets", path="src/app.py")
    assert both["file"]["path"] == "src/app.py" and "notes_left_out" in both


def test_a_file_that_cannot_be_read_does_not_spoil_the_answer(gh, dance):
    gh.make_issue(title="Widget build is flaky")
    out = dance.ask("widget", path="nope.md")
    assert out["file"] == {"path": "nope.md", "error": "nope.md is not a file on main"}
    assert out["open_threads"]


@pytest.mark.parametrize("path", ["/etc/passwd", "../x", ".git/config", 5])
def test_a_bad_path_is_refused_before_github(gh, dance, path):
    with pytest.raises(DanceError):
        dance.ask("widgets", path=path)
    assert not gh.calls


def test_history_says_there_is_none_here(dance):
    out = dance.ask("widgets", history=True)
    assert "history" not in out and "keeps no Dance receipts" in out["history_note"]
    assert "history_note" not in dance.ask("widgets")
