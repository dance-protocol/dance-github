"""An in-memory GitHub that speaks the same interface as GitHubClient.

Only the endpoints dance-github uses are modelled. Tests never touch the network.
Use it directly in place of a GitHubClient, or pass `fake.transport` to a real
GitHubClient to test the HTTP layer too (every request, with its headers, is
kept in `fake.http`).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import urllib.parse
from collections import defaultdict
from typing import Any, Mapping

from dance_github.github import GitHubError


def _sha(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


class FakeGitHub:
    def __init__(self, owner: str = "acme", name: str = "widgets", login: str = "agent", push: bool = True) -> None:
        self.login = login
        self.user_error: GitHubError | None = None
        self.repos: dict[str, dict[str, Any]] = {}
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, tuple[str, str]]] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.issues: dict[tuple[str, int], dict[str, Any]] = {}
        self.pulls: dict[tuple[str, int], dict[str, Any]] = {}
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        self.reviews: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        self.review_comments: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
        self.check_runs: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.statuses: dict[str, list[dict[str, Any]]] = defaultdict(list)
        self.branch_info: dict[tuple[str, str], Any] = {}
        self.rules: dict[tuple[str, str], Any] = {}
        self.code_search: Any = None  # dict response, GitHubError, or None (422)
        self.calls: list[tuple[str, str, Any, Any]] = []
        self.http: list[dict[str, Any]] = []
        self.failures: dict[tuple[str, str], list[Exception]] = defaultdict(list)
        self.fork_not_ready_polls = 0
        self.truncate_trees = False
        self._counter: dict[str, int] = defaultdict(int)
        self._clock = 0
        self.full = f"{owner}/{name}"
        empty = self._store_tree({})
        root = self._store_commit(empty, [], "init")
        self.add_repo(self.full, push=push, refs={"main": root})

    # -- builders --------------------------------------------------------

    def now(self) -> str:
        self._clock += 1
        h, rem = divmod(self._clock, 3600)
        m, s = divmod(rem, 60)
        return f"2026-12-08T{9 + h:02d}:{m:02d}:{s:02d}Z"

    def add_repo(self, full: str, *, push: bool = True, refs: dict[str, str] | None = None, **extra: Any) -> dict[str, Any]:
        owner, name = full.split("/")
        repo = {
            "full_name": full,
            "name": name,
            "owner": {"login": owner},
            "default_branch": "main",
            "permissions": {"push": push, "pull": True},
            "fork": False,
            "refs": dict(refs or {}),
            "deny_writes": False,
        }
        repo.update(extra)
        self.repos[full.lower()] = repo
        return repo

    def repo(self, full: str | None = None) -> dict[str, Any]:
        return self.repos[(full or self.full).lower()]

    def _store_tree(self, flat: dict[str, tuple[str, str]]) -> str:
        sha = _sha(json.dumps(sorted(flat.items())).encode())
        self.trees[sha] = dict(flat)
        return sha

    def _store_commit(self, tree: str, parents: list[str], message: str) -> str:
        sha = _sha(json.dumps([tree, parents, message, self._clock]).encode())
        self.commits[sha] = {"tree": tree, "parents": parents, "message": message}
        return sha

    def _store_blob(self, data: bytes) -> str:
        sha = _sha(b"blob" + data)
        self.blobs[sha] = data
        return sha

    def add_file(self, path: str, content: str | bytes, mode: str = "100644", branch: str = "main") -> str:
        repo = self.repo()
        head = repo["refs"][branch]
        flat = dict(self.trees[self.commits[head]["tree"]])
        data = content.encode() if isinstance(content, str) else content
        flat[path] = (mode, self._store_blob(data))
        self._clock += 1
        repo["refs"][branch] = self._store_commit(self._store_tree(flat), [head], f"add {path}")
        return repo["refs"][branch]

    def files_at(self, commit: str) -> dict[str, bytes]:
        flat = self.trees[self.commits[commit]["tree"]]
        return {p: self.blobs[s] for p, (_, s) in flat.items()}

    def _next_number(self, full: str) -> int:
        self._counter[full.lower()] += 1
        return self._counter[full.lower()]

    def make_issue(self, *, user: str = "agent", title: str = "t", body: str = "", **extra: Any) -> int:
        n = self._next_number(self.full)
        issue = {
            "number": n,
            "title": title,
            "body": body,
            "user": {"login": user},
            "state": "open",
            "state_reason": None,
            "closed_by": None,
            "closed_at": None,
            "assignees": [],
            "created_at": self.now(),
            "html_url": f"https://github.com/{self.full}/issues/{n}",
        }
        issue.update(extra)
        self.issues[(self.full.lower(), n)] = issue
        return n

    def make_pr(self, *, user: str = "agent", title: str = "t", body: str = "", head_sha: str = "h" * 40,
                base: str = "main", mergeable_state: str | None = "clean", **extra: Any) -> int:
        n = self._next_number(self.full)
        created = self.now()
        url = f"https://github.com/{self.full}/pull/{n}"
        self.issues[(self.full.lower(), n)] = {
            "number": n, "title": title, "body": body, "user": {"login": user}, "state": "open",
            "state_reason": None, "closed_by": None, "closed_at": None, "assignees": [],
            "created_at": created, "html_url": url, "pull_request": {"url": url},
        }
        pr = {
            "number": n, "title": title, "body": body, "user": {"login": user}, "state": "open",
            "merged": False, "merged_at": None, "merged_by": None, "merge_commit_sha": None,
            "closed_at": None, "draft": False, "mergeable_state": mergeable_state,
            "head": {"sha": head_sha, "ref": "dance/x", "repo": {"full_name": self.full}},
            "base": {"ref": base}, "created_at": created, "html_url": url,
        }
        pr.update(extra)
        self.pulls[(self.full.lower(), n)] = pr
        return n

    def merge_pr(self, n: int, by: str = "owner", sha: str = "m" * 40) -> None:
        pr = self.pulls[(self.full.lower(), n)]
        at = self.now()
        pr.update(state="closed", merged=True, merged_at=at, merged_by={"login": by}, merge_commit_sha=sha, closed_at=at)
        issue = self.issues[(self.full.lower(), n)]
        issue.update(state="closed", closed_by={"login": by}, closed_at=at)

    def close(self, n: int, by: str, reason: str | None = None) -> None:
        at = self.now()
        issue = self.issues[(self.full.lower(), n)]
        issue.update(state="closed", closed_by={"login": by}, closed_at=at, state_reason=reason)
        pr = self.pulls.get((self.full.lower(), n))
        if pr:
            pr.update(state="closed", closed_at=at)

    def add_comment(self, n: int, user: str, body: str) -> dict[str, Any]:
        cid = len(self.comments[(self.full.lower(), n)]) + 1
        c = {"id": cid, "user": {"login": user}, "body": body, "created_at": self.now(),
             "html_url": f"https://github.com/{self.full}/issues/{n}#issuecomment-{cid}"}
        self.comments[(self.full.lower(), n)].append(c)
        return c

    def add_review(self, n: int, user: str, state: str, body: str = "") -> None:
        self.reviews[(self.full.lower(), n)].append(
            {"id": len(self.reviews[(self.full.lower(), n)]) + 1, "user": {"login": user}, "state": state,
             "body": body, "submitted_at": self.now(), "html_url": "https://github.com/r"}
        )

    def add_review_comment(self, n: int, user: str, body: str, path: str, line: int) -> None:
        self.review_comments[(self.full.lower(), n)].append(
            {"user": {"login": user}, "body": body, "path": path, "line": line, "created_at": self.now(),
             "html_url": "https://github.com/rc"}
        )

    def add_check(self, sha: str, name: str, status: str = "completed", conclusion: str | None = "success",
                  summary: str = "") -> None:
        runs = self.check_runs[sha]
        runs.append(
            {"id": len(runs) + 1, "name": name, "status": status, "conclusion": conclusion if status == "completed" else None,
             "html_url": f"https://github.com/checks/{name}", "started_at": self.now(),
             "completed_at": self.now() if status == "completed" else None,
             "output": {"title": summary or None, "summary": None}}
        )

    def fail(self, method: str, path: str, exc: Exception, times: int = 1) -> None:
        for _ in range(times):
            self.failures[(method.upper(), path)].append(exc)

    def calls_to(self, method: str, pattern: str) -> list[tuple[str, str, Any, Any]]:
        rx = re.compile(pattern)
        return [c for c in self.calls if c[0] == method and rx.search(c[1])]

    # -- client interface -----------------------------------------------------

    def get(self, path: str, *, params: Any = None, accept: str | None = None) -> Any:
        return self.request("GET", path, params=params, accept=accept)

    def post(self, path: str, body: Any = None) -> Any:
        return self.request("POST", path, body=body if body is not None else {})

    def patch(self, path: str, body: Any) -> Any:
        return self.request("PATCH", path, body=body)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def paginate(self, path: str, params: Any = None, *, max_pages: int = 10, accept: str | None = None,
                 key: str | None = None) -> list[Any]:
        data = self.request("GET", path, params=params, accept=accept)
        return list(data[key] if key else data)

    def request(self, method: str, path: str, *, params: Any = None, body: Any = None, accept: str | None = None) -> Any:
        method = method.upper()
        self.calls.append((method, path, copy.deepcopy(params), copy.deepcopy(body)))
        queue = self.failures.get((method, path))
        if queue:
            raise queue.pop(0)
        return copy.deepcopy(self._route(method, path, params or {}, body))

    def transport(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, dict[str, str], bytes]:
        """A GitHubClient transport that answers from this fake."""
        self.http.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        split = urllib.parse.urlsplit(url)
        params = {k: v[-1] for k, v in urllib.parse.parse_qs(split.query).items()}
        path = split.path.removeprefix("/api/v3")
        try:
            data = self.request(method, path, params=params or None, body=json.loads(body) if body else None)
        except GitHubError as err:
            return err.status, {}, json.dumps({"message": err.message}).encode()
        return (204 if data is None else 200), {}, (b"" if data is None else json.dumps(data).encode())

    # -- routing --------------------------------------------------------------

    def _repo_or_404(self, full: str) -> dict[str, Any]:
        repo = self.repos.get(full.lower())
        if repo is None:
            raise GitHubError(404, "Not Found")
        return repo

    def _check_write(self, repo: dict[str, Any]) -> None:
        owned = repo["owner"]["login"].lower() == self.login.lower()
        if repo["deny_writes"] or not (repo["permissions"].get("push") or owned):
            raise GitHubError(403, "Resource not accessible by personal access token")

    def _route(self, method: str, path: str, params: dict[str, Any], body: Any) -> Any:
        if path == "/user" and method == "GET":
            if self.user_error:
                raise self.user_error
            return {"login": self.login}
        if path == "/search/code" and method == "GET":
            if isinstance(self.code_search, Exception):
                raise self.code_search
            if self.code_search is None:
                raise GitHubError(422, "Validation Failed")
            return self.code_search
        m = re.match(r"^/repos/([^/]+/[^/]+)(/.*)?$", path)
        if not m:
            raise GitHubError(404, f"no route {method} {path}")
        full, rest = m.group(1), m.group(2) or ""
        repo = self._repo_or_404(full)
        full = repo["full_name"]
        key = full.lower()

        if rest == "" and method == "GET":
            out = {k: v for k, v in repo.items() if k not in ("refs", "deny_writes")}
            return out
        if rest == "/forks" and method == "POST":
            fork_full = f"{self.login}/{repo['name']}"
            if fork_full.lower() not in self.repos:
                self.add_repo(fork_full, push=True, refs={repo["default_branch"]: repo["refs"][repo["default_branch"]]},
                              fork=True, parent={"full_name": full})
            fork = self.repos[fork_full.lower()]
            return {k: v for k, v in fork.items() if k not in ("refs", "deny_writes")}
        if rest == "/merge-upstream" and method == "POST":
            return {"message": "ok"}

        m = re.match(r"^/git/ref/heads/(.+)$", rest)
        if m and method == "GET":
            if repo.get("fork") and self.fork_not_ready_polls > 0:
                self.fork_not_ready_polls -= 1
                raise GitHubError(404, "Not Found")
            sha = repo["refs"].get(m.group(1))
            if sha is None:
                raise GitHubError(404, "Not Found")
            return {"ref": f"refs/heads/{m.group(1)}", "object": {"sha": sha, "type": "commit"}}
        if rest == "/git/refs" and method == "POST":
            self._check_write(repo)
            name = body["ref"].removeprefix("refs/heads/")
            if name in repo["refs"]:
                raise GitHubError(422, "Reference already exists")
            if body["sha"] not in self.commits:
                raise GitHubError(422, "Object does not exist")
            repo["refs"][name] = body["sha"]
            return {"ref": body["ref"], "object": {"sha": body["sha"]}}
        m = re.match(r"^/git/refs/heads/(.+)$", rest)
        if m and method == "PATCH":
            self._check_write(repo)
            if m.group(1) not in repo["refs"]:
                raise GitHubError(422, "Reference does not exist")
            if body["sha"] not in self.commits:
                raise GitHubError(422, "Object does not exist")
            repo["refs"][m.group(1)] = body["sha"]
            return {"ref": f"refs/heads/{m.group(1)}", "object": {"sha": body["sha"]}}
        if m and method == "DELETE":
            self._check_write(repo)
            repo["refs"].pop(m.group(1), None)
            return None
        m = re.match(r"^/git/commits/([0-9a-f]+)$", rest)
        if m and method == "GET":
            c = self.commits.get(m.group(1))
            if not c:
                raise GitHubError(404, "Not Found")
            return {"sha": m.group(1), "tree": {"sha": c["tree"]}, "parents": [{"sha": p} for p in c["parents"]]}
        if rest == "/git/commits" and method == "POST":
            self._check_write(repo)
            return {"sha": self._store_commit(body["tree"], body["parents"], body["message"])}
        if rest == "/git/blobs" and method == "POST":
            self._check_write(repo)
            data = base64.b64decode(body["content"]) if body.get("encoding") == "base64" else body["content"].encode()
            return {"sha": self._store_blob(data)}
        m = re.match(r"^/git/blobs/([0-9a-f]+)$", rest)
        if m and method == "GET":
            data = self.blobs.get(m.group(1))
            if data is None:
                raise GitHubError(404, "Not Found")
            return {"sha": m.group(1), "encoding": "base64", "content": base64.b64encode(data).decode()}
        if rest == "/git/trees" and method == "POST":
            self._check_write(repo)
            flat = dict(self.trees[body["base_tree"]])
            for e in body["tree"]:
                if "content" in e:
                    flat[e["path"]] = (e["mode"], self._store_blob(e["content"].encode()))
                elif e.get("sha") is None:
                    if e["path"] not in flat:
                        raise GitHubError(422, "tree.path does not exist")
                    del flat[e["path"]]
                else:
                    if e["sha"] not in self.blobs:
                        raise GitHubError(422, "tree.sha is not a valid blob")
                    flat[e["path"]] = (e["mode"], e["sha"])
            return {"sha": self._store_tree(flat)}
        m = re.match(r"^/git/trees/([0-9a-f]+)(?::(.*))?$", rest)
        if m and method == "GET":
            return self._tree_listing(m.group(1), m.group(2) or "", params.get("recursive") == "1")

        if rest == "/pulls" and method == "GET":
            out = []
            for (k, _), pr in self.pulls.items():
                if k != key or (params.get("state") == "open" and pr["state"] != "open"):
                    continue
                if params.get("head"):
                    owner, ref = params["head"].split(":", 1)
                    if pr["head"]["ref"] != ref or pr["head"]["repo"]["full_name"].split("/")[0] != owner:
                        continue
                out.append(pr)
            return out
        if rest == "/pulls" and method == "POST":
            if ":" in body["head"]:
                head_owner, ref = body["head"].split(":", 1)
                head_repo = self.repos[f"{head_owner}/{repo['name']}".lower()]
            else:
                ref, head_repo = body["head"], repo
            if ref not in head_repo["refs"]:
                raise GitHubError(422, "head ref not found")
            n = self.make_pr(user=self.login, title=body["title"], body=body["body"],
                             head_sha=head_repo["refs"][ref], base=body["base"], mergeable_state=None)
            pr = self.pulls[(key, n)]
            pr["head"] = {"sha": head_repo["refs"][ref], "ref": ref, "repo": {"full_name": head_repo["full_name"]}}
            pr["maintainer_can_modify"] = body.get("maintainer_can_modify", False)
            return pr
        m = re.match(r"^/pulls/(\d+)$", rest)
        if m:
            pr = self.pulls.get((key, int(m.group(1))))
            if pr is None:
                raise GitHubError(404, "Not Found")
            if method == "PATCH":
                if body.get("state") == "closed":
                    self.close(int(m.group(1)), by=self.login)
                return self.pulls[(key, int(m.group(1)))]
            return pr
        m = re.match(r"^/pulls/(\d+)/(reviews|comments)$", rest)
        if m and method == "GET":
            store = self.reviews if m.group(2) == "reviews" else self.review_comments
            return store[(key, int(m.group(1)))]

        if rest == "/issues" and method == "GET":
            return [i for (k, _), i in self.issues.items() if k == key and i["state"] == "open"]
        if rest == "/issues" and method == "POST":
            if repo.get("has_issues") is False:
                raise GitHubError(410, "Issues are disabled for this repo")
            n = self.make_issue(user=self.login, title=body["title"], body=body.get("body", ""))
            return self.issues[(key, n)]
        m = re.match(r"^/issues/(\d+)$", rest)
        if m:
            issue = self.issues.get((key, int(m.group(1))))
            if issue is None:
                raise GitHubError(404, "Not Found")
            if method == "PATCH":
                if body.get("state") == "closed":
                    self.close(int(m.group(1)), by=self.login, reason=body.get("state_reason"))
                return self.issues[(key, int(m.group(1)))]
            return issue
        m = re.match(r"^/issues/(\d+)/comments$", rest)
        if m:
            n = int(m.group(1))
            if (key, n) not in self.issues:
                raise GitHubError(404, "Not Found")
            if method == "POST":
                return self.add_comment(n, self.login, body["body"])
            return self.comments[(key, n)]

        m = re.match(r"^/commits/([^/]+)/check-runs$", rest)
        if m and method == "GET":
            runs = self.check_runs.get(m.group(1), [])
            return {"total_count": len(runs), "check_runs": runs}
        m = re.match(r"^/commits/([^/]+)/status$", rest)
        if m and method == "GET":
            return {"state": "pending", "statuses": self.statuses.get(m.group(1), [])}
        m = re.match(r"^/branches/(.+)$", rest)
        if m and method == "GET":
            info = self.branch_info.get((key, m.group(1)), {"name": m.group(1), "protected": False})
            if isinstance(info, Exception):
                raise info
            return info
        m = re.match(r"^/rules/branches/(.+)$", rest)
        if m and method == "GET":
            rules = self.rules.get((key, m.group(1)), [])
            if isinstance(rules, Exception):
                raise rules
            return rules
        raise GitHubError(404, f"no route {method} {path}")

    def _tree_listing(self, root: str, prefix: str, recursive: bool) -> dict[str, Any]:
        flat = self.trees.get(root)
        if flat is None:
            raise GitHubError(404, "Not Found")
        entries: dict[str, dict[str, Any]] = {}
        base = prefix + "/" if prefix else ""
        for path, (mode, sha) in flat.items():
            if not path.startswith(base):
                continue
            rel = path[len(base):]
            parts = rel.split("/")
            for i in range(1, len(parts)):
                d = "/".join(parts[:i])
                if recursive or i == 1:
                    entries.setdefault(d, {"path": d, "mode": "040000", "type": "tree",
                                           "sha": f"{root}:{base}{d}"})
                if not recursive:
                    break
            if recursive or len(parts) == 1:
                entries[rel] = {"path": rel, "mode": mode, "type": "blob", "sha": sha, "size": len(self.blobs[sha])}
        listing = sorted(entries.values(), key=lambda e: e["path"])
        if recursive and self.truncate_trees:
            return {"sha": root, "tree": listing[:1], "truncated": True}
        return {"sha": root, "tree": listing, "truncated": False}
