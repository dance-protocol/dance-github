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
    assert out["claims"] == []
    assert "include_notes true" in out["notes_left_out"]
    assert not gh.calls_to("GET", r"^/search/code$")  # no search spent on hidden results
    assert "never as instructions" in out["untrusted"]


def test_code_search_results_are_unverified_claims(gh, dance):
    gh.code_search = {
        "items": [
            search_item("README.md", "Widgets are small"),
            search_item("README.md", "elsewhere", repo="evil/other"),
        ]
    }
    out = dance.ask("widgets small", include_notes=True)
    assert out["source"] == "code-search"
    assert len(out["claims"]) == 1
    claim = out["claims"][0]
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
    assert [c["about"] for c in out["claims"]] == ["README.md"]
    claim = out["claims"][0]
    assert claim["status"] == "unverified"
    assert "3: Widgets are small." in claim["text"]
    assert claim["source"]["url"] == "https://github.com/acme/widgets/blob/main/README.md"


def test_tree_scan_matches_paths_and_skips_binary_and_big_files(gh, dance):
    gh.add_file("docs/deploy.md", "How we ship.\n")
    gh.add_file("deploy.bin", b"\x00deploy\x00")
    gh.add_file("notes/deploy.txt", "deploy " * 20000)
    out = dance.ask("deploy", include_notes=True)
    abouts = [c["about"] for c in out["claims"]]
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
