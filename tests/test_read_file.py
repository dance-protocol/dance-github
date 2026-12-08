"""read_file and list_paths: reading the base branch, for a caller (a dance
master) whose agents have no GitHub access of their own."""

from __future__ import annotations

import pytest

from dance_github.adapter import MAX_READ_BYTES, DanceError


def test_reads_a_text_file_at_the_base_branch(gh, dance):
    head = gh.add_file("docs/new.md", "héllo\n")
    out = dance.read_file("docs/new.md")
    assert out == {"path": "docs/new.md", "ref": "main", "commit": gh.repo()["refs"]["main"],
                   "size": 7, "content": "héllo\n"}
    assert head


def test_lists_regular_files_only(gh, dance):
    gh.add_file("src/a.py", "x = 1\n")
    gh.add_file("link", "src/a.py", mode="120000")
    out = dance.list_paths()
    assert "src/a.py" in out["paths"] and "link" not in out["paths"] and "src" not in out["paths"]
    assert out["ref"] == "main" and out["truncated"] is False


def test_the_tree_is_read_once_per_base_commit(gh, dance):
    gh.add_file("a.md", "a\n")
    dance.list_paths()
    dance.read_file("a.md")
    dance.list_paths()
    assert len(gh.calls_to("GET", r"/git/trees/")) == 1 and len(gh.calls_to("GET", r"/git/commits/")) == 1
    gh.add_file("b.md", "b\n")  # the branch moves
    assert "b.md" in dance.list_paths()["paths"]
    assert dance.read_file("b.md")["content"] == "b\n"
    assert len(gh.calls_to("GET", r"/git/trees/")) == 2


@pytest.mark.parametrize("path, content, mode, why", [
    ("big.txt", "x" * (MAX_READ_BYTES + 1), "100644", "too large"),
    ("bin.dat", b"\xff\xfe\x00", "100644", "not UTF-8 text"),
    ("nul.txt", "a\x00b", "100644", "not UTF-8 text"),
    ("link", "docs", "120000", "symbolic link"),
])
def test_what_it_will_not_read(gh, dance, path, content, mode, why):
    gh.add_file(path, content, mode=mode)
    with pytest.raises(DanceError, match=why):
        dance.read_file(path)


def test_a_file_of_exactly_the_limit_is_read(gh, dance):
    gh.add_file("edge.txt", "x" * MAX_READ_BYTES)
    assert dance.read_file("edge.txt")["size"] == MAX_READ_BYTES


@pytest.mark.parametrize("path", ["", "/etc/passwd", "../x", "a/../b", ".git/config", "a\\b"])
def test_bad_paths_never_reach_github(gh, dance, path):
    with pytest.raises(DanceError):
        dance.read_file(path)
    assert not gh.calls_to("GET", r"/git/")


@pytest.mark.parametrize("truncated", [False, True])
def test_missing_paths_and_folders(gh, dance, truncated):
    gh.add_file("docs/a.md", "a\n")
    gh.truncate_trees = truncated
    for path in ("nope.md", "docs/nope.md", "docs/a.md/x"):  # a file is not a folder
        with pytest.raises(DanceError, match="not a file"):
            dance.read_file(path)
    with pytest.raises(DanceError, match="a folder"):
        dance.read_file("docs")
    assert dance.read_file("docs/a.md")["content"] == "a\n"
    assert dance.list_paths()["truncated"] is truncated
