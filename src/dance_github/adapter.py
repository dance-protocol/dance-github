"""The Dance tools mapped onto one GitHub repository.

A pull request is a proposal, the repository's CI and rulesets are the judge,
a required review is the owner's approval and a merge is the receipt.
Everything read from GitHub is untrusted data.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any, Callable

from . import __version__
from .github import GitHubError, RateLimitError
from .tools import MAX_CHANGES, MAX_FILE_BYTES, MAX_TOTAL_BYTES, UNTRUSTED_NOTICE

KINDS = ("change", "flag", "task")
REPLY_KINDS = ("info", "answer", "withdraw")
TERMINAL_STATES = {"accepted", "accepted_modified", "declined", "withdrawn", "expired", "done", "failed", "returned"}
MAX_WATCH_S = 55.0  # the published Dance schema caps timeout_s at 55
DEFAULT_WATCH_S = 25.0

_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
_THREAD_RE = re.compile(r"^(?:gh:(?P<repo>[^#\s]+)#|#)?(?P<num>[0-9]{1,10})$")
_MARKER_RE = re.compile(r"<!--\s*dance-(?P<tag>thread|reply) v1 (?P<json>\{.*?\})\s*-->", re.S)
_WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_QUALIFIER_RE = re.compile(r"\b(?:repo|org|user|owner)\s*:\s*\S+", re.I)

_FAIL_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
_PASS_CONCLUSIONS = {"success", "neutral", "skipped"}

_TEXT_LIMIT = 4000
MAX_READ_BYTES = 200_000  # the largest file read_file returns
MAX_ASK_FILES = 25  # paths `ask` lists for a query
_TREE_CACHE = 4  # base commits whose trees are kept
_BODY_LIMIT = 60000
_STOPWORDS = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "it", "what", "how", "does"}
_TEXT_EXTS = {
    "", ".md", ".txt", ".rst", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".yml", ".yaml", ".toml",
    ".cfg", ".ini", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp",
    ".cs", ".swift", ".sh", ".html", ".css", ".scss", ".sql", ".xml", ".mdx", ".lock", ".env.example",
}


class DanceError(Exception):
    """A request the adapter refuses or cannot map. The message is shown to the agent."""


def parse_repo(value: str) -> tuple[str, str]:
    value = (value or "").strip().removeprefix("https://github.com/").removesuffix(".git").strip("/")
    if not _REPO_RE.match(value):
        raise ValueError(f"repository must look like owner/name, got {value!r}")
    owner, name = value.split("/", 1)
    return owner, name


def _canonical(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def make_marker(tag: str, data: dict[str, Any]) -> str:
    text = _canonical(data).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    return f"<!-- dance-{tag} v1 {text} -->"


def read_marker(tag: str, text: str | None) -> dict[str, Any] | None:
    """Parse the last hidden dance marker (the adapter appends its own at the end).

    Its content is a claim, never proof.
    """
    if not text:
        return None
    for match in reversed(list(_MARKER_RE.finditer(text))):
        if match.group("tag") != tag:
            continue
        try:
            data = json.loads(match.group("json"))
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def visible(text: str) -> str:
    """Stop agent text from hiding content in HTML comments that people would not see."""
    return text.replace("<!--", "&lt;!--").replace("-->", "--&gt;")


def strip_markers(text: str | None) -> str:
    return _MARKER_RE.sub("", text or "").strip()


def _clip(text: str | None, limit: int = _TEXT_LIMIT) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _one_line(text: str, limit: int) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _path_terms(text: str) -> set[str]:
    """Words for matching a query against file paths: lower case, split on anything
    that is not a letter or digit, a final "s" ignored unless it follows another."""
    words = re.split(r"[^a-z0-9]+", text.lower())
    return {w[:-1] if len(w) > 2 and w.endswith("s") and not w.endswith("ss") else w
            for w in words if w and w not in _STOPWORDS}


def _login(obj: Any) -> str:
    if isinstance(obj, dict):
        return str(obj.get("login") or "ghost")
    return "ghost"


def _q(segment: str) -> str:
    return urllib.parse.quote(segment, safe="/")


def _validate_path(path: Any) -> str:
    if not isinstance(path, str) or not path:
        raise DanceError("each change needs a non-empty string path")
    if len(path) > 4096:
        raise DanceError(f"path too long: {path[:80]}…")
    if any(ord(c) < 32 or c == "\x7f" for c in path) or "\\" in path:
        raise DanceError(f"path has control characters or a backslash: {path!r}")
    if path.startswith("/") or path.endswith("/"):
        raise DanceError(f"path must be relative with no leading or trailing '/': {path!r}")
    for seg in path.split("/"):
        if seg in ("", ".", ".."):
            raise DanceError(f"path has an empty, '.' or '..' segment: {path!r}")
        if seg.lower() == ".git":
            raise DanceError(f"path may not touch .git: {path!r}")
    return path


def validate_changes(changes: Any) -> list[dict[str, Any]]:
    """Check the `changes` field and return normalised items with decoded bytes."""
    if not isinstance(changes, list) or not changes:
        raise DanceError("changes must be a non-empty list")
    if len(changes) > MAX_CHANGES:
        raise DanceError(f"at most {MAX_CHANGES} changes per proposal")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for i, item in enumerate(changes):
        if not isinstance(item, dict):
            raise DanceError(f"changes[{i}] must be an object")
        op = item.get("op")
        if op == "put":
            allowed = {"op", "path", "content", "encoding"}
        elif op == "delete":
            allowed = {"op", "path"}
        else:
            raise DanceError(f"changes[{i}].op must be 'put' or 'delete'")
        extra = set(item) - allowed
        if extra:
            raise DanceError(f"changes[{i}] has unknown fields: {', '.join(sorted(extra))}")
        path = _validate_path(item.get("path"))
        if path in seen:
            raise DanceError(f"path appears twice in changes: {path}")
        seen.add(path)
        norm: dict[str, Any] = {"op": op, "path": path}
        if op == "put":
            content = item.get("content")
            if not isinstance(content, str):
                raise DanceError(f"changes[{i}].content must be a string")
            encoding = item.get("encoding", "utf-8")
            if encoding == "utf-8":
                raw = content.encode("utf-8")
            elif encoding == "base64":
                try:
                    raw = base64.b64decode(content, validate=True)
                except (binascii.Error, ValueError):
                    raise DanceError(f"changes[{i}].content is not valid base64") from None
            else:
                raise DanceError(f"changes[{i}].encoding must be 'utf-8' or 'base64'")
            if len(raw) > MAX_FILE_BYTES:
                raise DanceError(f"{path} is larger than {MAX_FILE_BYTES} bytes")
            total += len(raw)
            norm["encoding"] = encoding
            norm["content"] = content
            norm["bytes"] = raw
        out.append(norm)
    if total > MAX_TOTAL_BYTES:
        raise DanceError(f"changes add up to more than {MAX_TOTAL_BYTES} bytes")
    for path in seen:
        parts = path.split("/")
        for n in range(1, len(parts)):
            if "/".join(parts[:n]) in seen:
                raise DanceError(f"{'/'.join(parts[:n])} is used both as a file and as a folder")
    return out


def _check_claim_fields(claims: list[dict[str, Any]]) -> list[str]:
    """Check the claim fields a dance master acts on, and name those present."""
    present: set[str] = set()
    for i, c in enumerate(claims):
        if "value" in c:
            if c["value"] is not None and not isinstance(c["value"], (str, int, float, bool)):
                raise DanceError(f"claims[{i}].value must be a string, number, boolean or null")
            present.add("value")
        if "replaces" in c:
            ids = c["replaces"]
            if not isinstance(ids, list) or len(ids) > 20 or not all(isinstance(x, str) for x in ids):
                raise DanceError(f"claims[{i}].replaces must be a list of at most 20 claim ids")
            if ids:
                present.add("replaces")
        if "holds_until" in c:
            h = c["holds_until"]
            required = {"type", "repo", "live", "commit"}
            if (
                not isinstance(h, dict)
                or not required <= set(h) <= required | {"path"}
                or not all(isinstance(v, str) for v in h.values())
                or h["type"] != "deployed_includes"
                or not h["live"].startswith("https://")
            ):
                raise DanceError(
                    f"claims[{i}].holds_until must be {{type: deployed_includes, repo, live: https://…, commit, path?}}"
                )
            present.add("holds_until")
    return sorted(present)


class DanceGitHub:
    """Implements ask, propose, reply, status and watch on one repository."""

    def __init__(
        self,
        client: Any,
        repo: str,
        *,
        base: str | None = None,
        runtime_name: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        poll_interval: float = 5.0,
        fork_wait_s: float = 60.0,
    ) -> None:
        self.client = client
        self.owner, self.name = parse_repo(repo)
        self.full = f"{self.owner}/{self.name}"
        self.base = base
        self.claimed_runtime = runtime_name
        self._runtime_fixed = runtime_name is not None
        self._sleep = sleep
        self._clock = clock
        self.poll_interval = max(0.5, float(poll_interval))
        self.fork_wait_s = fork_wait_s
        self._repo_cache: dict[str, Any] | None = None
        self._login_cache: str | None = None
        # commit -> (tree sha, path index, truncated). A commit never changes.
        self._trees: OrderedDict[str, tuple[str, dict[str, dict[str, Any]], bool]] = OrderedDict()
        self._trees_lock = threading.Lock()

    # -- identity and repo -------------------------------------------------

    @property
    def floor(self) -> str:
        return f"gh:{self.full}"

    @property
    def _r(self) -> str:
        return f"/repos/{self.owner}/{self.name}"

    def set_client_runtime(self, name: Any) -> None:
        """Record the runtime name the MCP client gave. It is a claim, not identity."""
        if not self._runtime_fixed and isinstance(name, str) and name.strip():
            self.claimed_runtime = name.strip()[:100]

    def thread_id(self, number: int) -> str:
        return f"gh:{self.full}#{number}"

    def _repo(self) -> dict[str, Any]:
        if self._repo_cache is None:
            self._repo_cache = self.client.get(self._r)
        return self._repo_cache

    def _token_login(self) -> str:
        if self._login_cache is None:
            try:
                user = self.client.get("/user")
            except RateLimitError:
                raise
            except GitHubError as err:
                raise DanceError(
                    "could not read the token's GitHub account (GET /user failed: "
                    f"{err.status} {err.message}). App installation tokens have no account; use a user token."
                ) from None
            self._login_cache = _login(user)
        return self._login_cache

    def _parse_thread(self, thread: Any) -> int:
        if isinstance(thread, int) and not isinstance(thread, bool):
            thread = str(thread)
        if not isinstance(thread, str):
            raise DanceError("thread must be a string like gh:owner/repo#123")
        match = _THREAD_RE.match(thread.strip())
        if not match:
            raise DanceError(f"not a GitHub thread id: {thread!r}; expected gh:{self.full}#<number>")
        repo = match.group("repo")
        if repo and repo.lower() != self.full.lower():
            raise DanceError(f"this server serves the floor gh:{self.full}, not gh:{repo}")
        return int(match.group("num"))

    # -- propose -----------------------------------------------------------

    def propose(self, proposal: Any) -> dict[str, Any]:
        if not isinstance(proposal, dict):
            raise DanceError("proposal must be an object")
        kind = proposal.get("kind")
        if kind not in KINDS:
            raise DanceError("proposal.kind must be change, flag or task")
        intent = proposal.get("intent")
        if not isinstance(intent, str) or not intent.strip():
            raise DanceError("proposal.intent must be a non-empty string")
        intent = intent.strip()
        if len(intent) > 4000:
            raise DanceError("proposal.intent is longer than 4000 characters")
        claims = proposal.get("claims") or []
        if not isinstance(claims, list) or not all(isinstance(c, dict) for c in claims):
            raise DanceError("proposal.claims must be a list of objects")
        participants = proposal.get("participants") or []
        if not isinstance(participants, list) or not all(isinstance(p, str) for p in participants):
            raise DanceError("proposal.participants must be a list of strings")
        request_owner = proposal.get("request_owner", False)
        if not isinstance(request_owner, bool):
            raise DanceError("proposal.request_owner must be true or false")
        not_applied = _check_claim_fields(claims) + (["request_owner"] if request_owner else [])
        changes = proposal.get("changes")
        if kind == "change":
            if not changes:
                raise DanceError(
                    "on GitHub, kind change needs a non-empty `changes` list (files to put or delete). "
                    "To record claims or a report without file changes, use kind flag."
                )
            out = self._propose_change(intent, validate_changes(changes), claims, participants, request_owner)
        elif changes:
            raise DanceError("changes only apply to kind change")
        else:
            out = self._propose_issue(kind, intent, claims, participants, request_owner)
        if not_applied:
            where = (
                "This pull request already existed and its description was not changed."
                if out.get("existing")
                else "They are written in the description as unverified text."
            )
            out["not_applied"] = not_applied
            out["not_applied_note"] = (
                "This GitHub floor keeps no claims: nothing is superseded, expired or recorded as asserted, and no "
                f"owner hold is added. The repository's reviewers decide. {where}"
            )
        return out

    def _thread_marker(self, kind: str, intent: str, participants: list[str], **extra: Any) -> dict[str, Any]:
        data = {
            "v": 1,
            "kind": kind,
            "intent": intent,
            "claimed_runtime": self.claimed_runtime or "unknown",
            "runtime_proven": False,
            "participants": participants[:8],
            "adapter": f"dance-github/{__version__}",
        }
        data.update(extra)
        return data

    def _body(
        self,
        intent: str,
        claims: list[dict[str, Any]],
        marker: dict[str, Any],
        changes: list[dict[str, Any]] | None = None,
        request_owner: bool = False,
    ) -> str:
        login = self._safe_login()
        lines = [visible(intent), "", "---", ""]
        lines.append("Proposed by an AI agent through the [Dance protocol](https://letsdance.dev), via dance-github.")
        who = f"GitHub account `{login}`" if login else "the GitHub account that opened this"
        lines.append(
            f"Opened by {who}, which GitHub proves. The agent says its runtime is "
            f"`{_one_line(self.claimed_runtime or 'unknown', 100)}`; that name is a claim and is not proven."
        )
        if request_owner:
            lines += ["", "The agent asks for the repository owner to decide this. Nothing here enforces that."]
        if changes:
            lines += ["", "Changes:"]
            for ch in changes[:50]:
                if ch["op"] == "put":
                    lines.append(f"- put `{ch['path']}` ({len(ch['bytes'])} bytes)")
                else:
                    lines.append(f"- delete `{ch['path']}`")
            if len(changes) > 50:
                lines.append(f"- … and {len(changes) - 50} more")
        if claims:
            lines += ["", "Claims (unverified: GitHub does not check Dance evidence):"]
            for c in claims[:20]:
                op = _one_line(str(c.get("op", "assert")), 20)
                ck = _one_line(str(c.get("kind", "" if op == "retire" else "note")), 20)
                about = _one_line(str(c.get("about", "")), 200)
                text = _one_line(str(c.get("text", "")), 1000)
                line = f"- {op} {ck + ' ' if ck else ''}about `{about}`" + (f": {text}" if text else "")
                if "value" in c:
                    line += f" Value: {_one_line(_canonical(c['value']), 200)}."
                if c.get("replaces"):
                    line += f" Says it replaces: {_one_line(', '.join(c['replaces']), 500)}."
                if "holds_until" in c:
                    line += f" Says it holds until: {_one_line(_canonical(c['holds_until']), 500)}."
                if c.get("evidence"):
                    line += f" Evidence given: {_one_line(_canonical(c['evidence']), 500)}"
                lines.append(visible(line))
        body = "\n".join(lines)
        tail = "\n\n" + make_marker("thread", marker)
        if len(body) + len(tail) > _BODY_LIMIT:
            body = body[: _BODY_LIMIT - len(tail) - 20] + "\n\n(cut short)"
        return body + tail

    def _safe_login(self) -> str | None:
        try:
            return self._token_login()
        except (DanceError, GitHubError):
            return None

    def _propose_issue(
        self, kind: str, intent: str, claims: list[dict[str, Any]], participants: list[str], request_owner: bool = False
    ) -> dict[str, Any]:
        marker = self._thread_marker(kind, intent, participants)
        title = f"[{kind}] {_one_line(intent, 200)}"
        try:
            body = self._body(intent, claims, marker, request_owner=request_owner)
            issue = self.client.post(f"{self._r}/issues", {"title": title, "body": body})
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status == 410:
                raise DanceError(f"issues are turned off on {self.full}, so a {kind} cannot be raised here") from None
            raise
        number = int(issue["number"])
        return {
            "thread": self.thread_id(number),
            "outcome": "open",
            "state": "open",
            "url": issue.get("html_url"),
            "github": {"type": "issue", "number": number},
            "note": "No judge runs on issues. People on the repository decide. Follow with status or watch.",
        }

    def _tree_index(self, tree_sha: str) -> tuple[dict[str, dict[str, Any]], bool]:
        data = self.client.get(f"{self._r}/git/trees/{tree_sha}", params={"recursive": "1"})
        index = {e["path"]: e for e in data.get("tree", []) if isinstance(e, dict) and "path" in e}
        return index, bool(data.get("truncated"))

    def _lookup_path(self, tree_sha: str, path: str, *, strict: bool = False) -> dict[str, Any] | None:
        """Walk the tree one folder at a time (used when the recursive tree was cut short).
        A file where a folder was expected is returned, or with `strict` is no match."""
        current = tree_sha
        parts = path.split("/")
        for i, part in enumerate(parts):
            data = self.client.get(f"{self._r}/git/trees/{current}")
            entry = next((e for e in data.get("tree", []) if e.get("path") == part), None)
            if entry is None:
                return None
            if i == len(parts) - 1:
                return entry
            if entry.get("type") != "tree":
                return None if strict else entry  # a file where a folder was expected
            current = entry["sha"]
        return None

    def _push_target(self) -> tuple[str, bool]:
        perms = self._repo().get("permissions") or {}
        if perms.get("push"):
            return self.full, False
        return self._ensure_fork(), True

    def _ensure_fork(self) -> str:
        login = self._token_login()
        fork: dict[str, Any] | None = None
        try:
            candidate = self.client.get(f"/repos/{login}/{self.name}")
            parent = (candidate.get("parent") or {}).get("full_name", "")
            if candidate.get("fork") and parent.lower() == self.full.lower():
                fork = candidate
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status != 404:
                raise
        if fork is None:
            try:
                fork = self.client.post(f"{self._r}/forks", {"default_branch_only": True})
            except RateLimitError:
                raise
            except GitHubError as err:
                raise DanceError(
                    f"this token cannot push to {self.full}, and forking failed: {err.status} {err.message}"
                ) from None
        fork_full = fork["full_name"]
        default = fork.get("default_branch") or self._repo().get("default_branch") or "main"
        deadline = self._clock() + self.fork_wait_s
        while True:
            try:
                self.client.get(f"/repos/{fork_full}/git/ref/heads/{_q(default)}")
                break
            except RateLimitError:
                raise
            except GitHubError as err:
                if err.status not in (404, 409) or self._clock() >= deadline:
                    raise DanceError(f"the fork {fork_full} is not ready yet; try again in a minute") from None
                self._sleep(2.0)
        try:  # best effort: bring the fork's default branch up to date
            self.client.post(f"/repos/{fork_full}/merge-upstream", {"branch": default})
        except RateLimitError:
            raise
        except GitHubError:
            pass
        return fork_full

    def _write_commit(
        self,
        target: str,
        base_sha: str,
        base_tree: str,
        entries: list[dict[str, Any]],
        binary: list[tuple[int, bytes]],
        message: str,
    ) -> str:
        entries = [dict(e) for e in entries]
        for idx, raw in binary:
            blob = self.client.post(
                f"/repos/{target}/git/blobs",
                {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"},
            )
            entries[idx]["sha"] = blob["sha"]
        tree = self.client.post(f"/repos/{target}/git/trees", {"base_tree": base_tree, "tree": entries})
        if tree["sha"] == base_tree:
            raise DanceError("these changes leave the files exactly as they are on the base branch; nothing to propose")
        commit = self.client.post(
            f"/repos/{target}/git/commits",
            {"message": message, "tree": tree["sha"], "parents": [base_sha]},
        )
        return str(commit["sha"])

    def _base_head(self) -> tuple[str, str]:
        """The base branch and the commit it points at now."""
        base_branch = self.base or self._repo().get("default_branch") or "main"
        try:
            ref = self.client.get(f"{self._r}/git/ref/heads/{_q(base_branch)}")
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status == 404:
                raise DanceError(f"base branch {base_branch!r} not found on {self.full}") from None
            raise
        return base_branch, ref["object"]["sha"]

    def _tree_at(self, commit: str) -> tuple[str, dict[str, dict[str, Any]], bool]:
        """(tree sha, path index, truncated) of a commit, read once. Callers do not change the index."""
        with self._trees_lock:
            got = self._trees.get(commit)
            if got is not None:
                self._trees.move_to_end(commit)
                return got
        tree_sha = self.client.get(f"{self._r}/git/commits/{commit}")["tree"]["sha"]
        got = (tree_sha, *self._tree_index(tree_sha))
        with self._trees_lock:
            self._trees[commit] = got
            while len(self._trees) > _TREE_CACHE:
                self._trees.popitem(last=False)
        return got

    # -- reading files -------------------------------------------------------

    def list_paths(self) -> dict[str, Any]:
        """The regular files on the base branch: {ref, commit, paths, truncated}.
        `truncated` means GitHub cut the listing short."""
        ref, commit = self._base_head()
        _, index, truncated = self._tree_at(commit)
        paths = sorted(p for p, e in index.items() if e.get("type") == "blob" and e.get("mode") != "120000")
        return {"ref": ref, "commit": commit, "paths": paths, "truncated": truncated}

    def read_file(self, path: Any, max_bytes: int = MAX_READ_BYTES) -> dict[str, Any]:
        """One text file on the base branch: {path, ref, commit, size, content}.
        Raises DanceError for a missing path, a folder, a symbolic link, a
        submodule, a file over `max_bytes` or one that is not UTF-8 text."""
        path = _validate_path(path)
        ref, commit = self._base_head()
        tree_sha, index, truncated = self._tree_at(commit)
        entry = index.get(path)
        if entry is None and truncated:
            entry = self._lookup_path(tree_sha, path, strict=True)
        if entry is None:
            raise DanceError(f"{path} is not a file on {ref}")
        if entry.get("type") != "blob" or entry.get("mode") == "120000":
            kind = "a symbolic link" if entry.get("mode") == "120000" else \
                "a folder" if entry.get("type") == "tree" else "a submodule"
            raise DanceError(f"{path} is {kind} on {ref}, not a file")
        too_large = f"{path} is over {max_bytes} bytes, too large to read here"
        if (entry.get("size") or 0) > max_bytes:
            raise DanceError(too_large)
        blob = self.client.get(f"{self._r}/git/blobs/{entry['sha']}")
        try:
            raw = base64.b64decode(blob.get("content") or "")
            if len(raw) > max_bytes:
                raise DanceError(too_large)
            content = raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            content = None
        if content is None or "\x00" in content:
            raise DanceError(f"{path} is not UTF-8 text")
        return {"path": path, "ref": ref, "commit": commit, "size": len(raw), "content": content}

    def _base_entries(
        self, changes: list[dict[str, Any]]
    ) -> tuple[str, str, str, list[dict[str, Any]], list[tuple[int, bytes]]]:
        """Read the base branch and turn validated changes into tree entries.

        Returns (base_branch, base_sha, base_tree, entries, binary)."""
        base_branch, base_sha = self._base_head()
        base_tree, index, truncated = self._tree_at(base_sha)

        entries: list[dict[str, Any]] = []
        binary: list[tuple[int, bytes]] = []
        for ch in changes:
            path = ch["path"]
            info = index.get(path)
            if info is None and truncated:
                info = self._lookup_path(base_tree, path)
            if ch["op"] == "delete":
                if info is None or info.get("type") != "blob":
                    raise DanceError(f"cannot delete {path}: it is not a file on {base_branch}")
                entries.append({"path": path, "mode": info["mode"], "type": "blob", "sha": None})
                continue
            if info is not None and info.get("type") != "blob":
                raise DanceError(f"cannot put {path}: it is a {info.get('type')} on {base_branch}, not a file")
            if info is not None and info.get("mode") == "120000":
                raise DanceError(f"cannot put {path}: it is a symbolic link on {base_branch}")
            mode = info["mode"] if info is not None else "100644"
            entry = {"path": path, "mode": mode, "type": "blob"}
            if ch["encoding"] == "utf-8":
                entry["content"] = ch["content"]
            else:
                binary.append((len(entries), ch["bytes"]))
            entries.append(entry)
            # a parent folder that is a file on the base branch would make GitHub fail later
            parts = path.split("/")
            for n in range(1, len(parts)):
                parent = index.get("/".join(parts[:n]))
                if parent is not None and parent.get("type") != "tree":
                    raise DanceError(f"cannot put {path}: {'/'.join(parts[:n])} is a file on {base_branch}")
        return base_branch, base_sha, base_tree, entries, binary

    def open_pull_request(
        self,
        changes: Any,
        *,
        branch: str,
        title: str,
        body: str,
        message: str,
    ) -> dict[str, Any]:
        """Commit `changes` to `branch` in this repository and open a pull request.

        For a caller that holds the write credential itself (a dance master)
        and writes its own title, body and commit message. No fork, no hidden
        marker, no MCP layer. Safe to call again for the same branch: if a pull
        request from it exists (open or closed) that one is returned with
        `existing: true`; a branch left behind without a pull request is moved
        to the new commit. Raises DanceError when the change cannot be made
        (the caller should decline it) and GitHubError when GitHub failed (the
        caller may retry).
        """
        if not isinstance(branch, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,200}", branch) or ".." in branch:
            raise DanceError(f"not a usable branch name: {branch!r}")
        found = self.client.get(f"{self._r}/pulls", params={"state": "all", "head": f"{self.owner}:{branch}"})
        if found:
            pr = found[0]
            return self._opened(pr, branch, (pr.get("base") or {}).get("ref"), None, existing=True)
        if not (self._repo().get("permissions") or {}).get("push"):
            raise DanceError(f"this token cannot push to {self.full}; a dance master needs its own write credential")
        checked = validate_changes(changes)
        base_branch, base_sha, base_tree, entries, binary = self._base_entries(checked)
        commit = self._write_commit(self.full, base_sha, base_tree, entries, binary, message)
        try:
            self.client.post(f"{self._r}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status != 422:
                raise
            # our own branch from an earlier attempt that never got its pull request
            self.client.patch(f"{self._r}/git/refs/heads/{_q(branch)}", {"sha": commit, "force": True})
        pr = self.client.post(
            f"{self._r}/pulls", {"title": _one_line(title, 200), "head": branch, "base": base_branch, "body": body}
        )
        return self._opened(pr, branch, base_branch, base_sha, commit=commit)

    @staticmethod
    def _opened(
        pr: dict[str, Any], branch: str, base: str | None, base_sha: str | None, *, commit: str | None = None,
        existing: bool = False,
    ) -> dict[str, Any]:
        out = {
            "number": int(pr["number"]),
            "url": pr.get("html_url"),
            "branch": branch,
            "base": base,
            "base_sha": base_sha,
            "head_commit": commit or (pr.get("head") or {}).get("sha"),
            "state": "merged" if pr.get("merged") or pr.get("merged_at") else pr.get("state"),
        }
        if existing:
            out["existing"] = True
        return out

    def _propose_change(
        self,
        intent: str,
        changes: list[dict[str, Any]],
        claims: list[dict[str, Any]],
        participants: list[str],
        request_owner: bool = False,
    ) -> dict[str, Any]:
        base_branch, base_sha, base_tree, entries, binary = self._base_entries(changes)

        digest_src = {
            "base": base_sha,
            "intent": intent,
            "changes": [
                {"op": c["op"], "path": c["path"], "sha256": hashlib.sha256(c.get("bytes", b"")).hexdigest()}
                for c in changes
            ],
        }
        digest = hashlib.sha256(_canonical(digest_src).encode("utf-8")).hexdigest()
        branch = f"dance/{digest[:10]}"
        title_line = _one_line(intent, 72)
        message = title_line if title_line == intent else f"{title_line}\n\n{intent}"
        message += "\n\nProposed through the Dance protocol via dance-github."

        target, via_fork = self._push_target()
        try:
            commit = self._write_commit(target, base_sha, base_tree, entries, binary, message)
        except RateLimitError:
            raise
        except GitHubError as err:
            if via_fork or err.status not in (403, 404):
                raise
            target, via_fork = self._ensure_fork(), True
            commit = self._write_commit(target, base_sha, base_tree, entries, binary, message)

        head_owner = target.split("/", 1)[0]
        try:
            self.client.post(f"/repos/{target}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status != 422:
                raise
            existing = self.client.get(
                f"{self._r}/pulls", params={"state": "open", "head": f"{head_owner}:{branch}"}
            )
            if existing:
                pr = existing[0]
                return self._proposal_result(pr, branch, target, via_fork, None, existing=True)
            branch = f"dance/{hashlib.sha256((digest + str(time.time_ns())).encode()).hexdigest()[:10]}"
            self.client.post(f"/repos/{target}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})

        marker = self._thread_marker(
            "change",
            intent,
            participants,
            base=base_branch,
            base_sha=base_sha,
            commit=commit,
            changes=[{"op": c["op"], "path": c["path"]} for c in changes][:100],
        )
        payload: dict[str, Any] = {
            "title": _one_line(intent, 200),
            "head": f"{head_owner}:{branch}" if via_fork else branch,
            "base": base_branch,
            "body": self._body(intent, claims, marker, changes, request_owner),
        }
        if via_fork:
            payload["maintainer_can_modify"] = True
        try:
            pr = self.client.post(f"{self._r}/pulls", payload)
        except GitHubError:
            try:  # do not leave a stray branch behind
                self.client.delete(f"/repos/{target}/git/refs/heads/{_q(branch)}")
            except GitHubError:
                pass
            raise
        return self._proposal_result(pr, branch, target, via_fork, commit)

    def _proposal_result(
        self, pr: dict[str, Any], branch: str, target: str, via_fork: bool, commit: str | None, existing: bool = False
    ) -> dict[str, Any]:
        number = int(pr["number"])
        result: dict[str, Any] = {
            "thread": self.thread_id(number),
            "outcome": "open",
            "state": "open",
            "url": pr.get("html_url"),
            "github": {
                "type": "pull_request",
                "number": number,
                "branch": branch,
                "head_repo": target,
                "via_fork": via_fork,
                "commit": commit or (pr.get("head") or {}).get("sha"),
            },
            "note": (
                "The repository's CI, rulesets and reviewers decide. GitHub does not screen this text for "
                "injected instructions unless the repository adds that. Follow with status or watch."
            ),
        }
        if existing:
            result["existing"] = True
            result["note"] = "The same proposal is already open; returning that thread. " + result["note"]
        return result

    # -- status --------------------------------------------------------------

    def status(self, thread: Any) -> dict[str, Any]:
        number = self._parse_thread(thread)
        try:
            issue = self.client.get(f"{self._r}/issues/{number}")
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status in (404, 410):
                raise DanceError(f"no pull request or issue #{number} on {self.full}") from None
            raise
        marker = read_marker("thread", issue.get("body"))
        if issue.get("pull_request"):
            return self._pr_status(number, issue, marker)
        return self._issue_status(number, issue, marker)

    def _from(self, login: str, claimed: Any = None) -> dict[str, Any]:
        frm: dict[str, Any] = {"runtime": f"github:{login}", "person": login}
        if isinstance(claimed, str) and claimed:
            frm["claimed_who"] = _one_line(claimed, 100)
        return frm

    def _comment_messages(self, comments: list[dict[str, Any]], author: str) -> list[dict[str, Any]]:
        out = []
        for c in comments:
            login = _login(c.get("user"))
            rm = read_marker("reply", c.get("body")) or {}
            body: dict[str, Any] = {"text": _clip(strip_markers(c.get("body"))), "github": {"type": "comment", "url": c.get("html_url")}}
            if rm.get("kind") in REPLY_KINDS:
                body["reply_kind"] = rm["kind"]
            out.append(
                {
                    "kind": "answer" if login.lower() == author.lower() else "question",
                    "from": self._from(login, rm.get("claimed_runtime")),
                    "at": c.get("created_at") or "",
                    "body": body,
                }
            )
        return out

    def _base_thread(self, number: int, issue: dict[str, Any], marker: dict[str, Any] | None, kind: str) -> dict[str, Any]:
        author = _login(issue.get("user"))
        marker = marker or {}
        intent = marker.get("intent") if isinstance(marker.get("intent"), str) else issue.get("title") or ""
        proposer = self._from(author, marker.get("claimed_runtime"))
        return {
            "thread": self.thread_id(number),
            "floor": self.floor,
            "kind": kind,
            "state": "open",
            "reason": "",
            "intent": _clip(intent),
            "proposer": proposer,
            "identity_note": (
                "runtime and person name the GitHub account, which GitHub proves. claimed_who is what the "
                "agent said its runtime was; it is not proven."
            ),
            "opened_at": issue.get("created_at"),
            "url": issue.get("html_url"),
            "untrusted": UNTRUSTED_NOTICE,
        }

    def _finish(self, result: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
        messages.sort(key=lambda m: m["at"] or "")
        for seq, msg in enumerate(messages):
            msg["seq"] = seq
        result["messages"] = messages
        result["last_seq"] = len(messages) - 1
        return result

    def _issue_status(self, number: int, issue: dict[str, Any], marker: dict[str, Any] | None) -> dict[str, Any]:
        kind = marker.get("kind") if marker and marker.get("kind") in ("flag", "task") else "task"
        result = self._base_thread(number, issue, marker, kind)
        author = _login(issue.get("user"))
        comments = self.client.paginate(f"{self._r}/issues/{number}/comments")
        messages = [
            {
                "kind": "proposal",
                "from": result["proposer"],
                "at": issue.get("created_at") or "",
                "body": {"text": _clip(strip_markers(issue.get("body"))), "title": issue.get("title")},
            }
        ]
        messages += self._comment_messages(comments, author)
        if issue.get("state") == "open":
            if kind == "task" and issue.get("assignees"):
                result["state"] = "working"
                result["reason"] = "assigned to " + ", ".join(_login(a) for a in issue["assignees"])
            else:
                result["reason"] = "open issue; waits for people on the repository"
        else:
            closer = _login(issue.get("closed_by"))
            reason = issue.get("state_reason") or "completed"
            if closer.lower() == author.lower() and issue.get("closed_by"):
                result["state"] = "withdrawn"
                result["reason"] = "closed by the account that opened it"
            elif reason in ("not_planned", "duplicate"):
                result["state"] = "declined"
                result["reason"] = f"closed as {reason}"
            else:
                result["state"] = "done"
                result["reason"] = "closed as completed"
                result["receipt"] = {
                    "type": "github-receipt",
                    "closed_by": closer,
                    "closed_at": issue.get("closed_at"),
                    "state_reason": reason,
                    "issue_url": issue.get("html_url"),
                }
            closing = self._closing_comment(comments, closer, issue.get("closed_at"))
            if closing and result["state"] == "declined":
                result["closing_comment"] = closing
            messages.append(
                {
                    "kind": "decision",
                    "from": self._from(closer),
                    "at": issue.get("closed_at") or "",
                    "body": {"text": f"Closed as {reason}.", "state_reason": reason},
                }
            )
        return self._finish(result, messages)

    @staticmethod
    def _closing_comment(comments: list[dict[str, Any]], closer: str, closed_at: str | None) -> dict[str, Any] | None:
        best = None
        for c in comments:
            if _login(c.get("user")).lower() != closer.lower():
                continue
            if closed_at and (c.get("created_at") or "") > closed_at:
                continue
            best = c
        if best is None:
            return None
        return {"by": closer, "at": best.get("created_at"), "text": _clip(strip_markers(best.get("body"))), "url": best.get("html_url")}

    def _checks(self, sha: str) -> list[dict[str, Any]]:
        checks: dict[str, dict[str, Any]] = {}
        try:
            runs = self.client.paginate(f"{self._r}/commits/{sha}/check-runs", key="check_runs", max_pages=3)
        except RateLimitError:
            raise
        except GitHubError:
            runs = []
        for run in sorted(runs, key=lambda r: r.get("id") or 0):
            status = run.get("status")
            conclusion = run.get("conclusion")
            if status != "completed":
                state = "pending"
            elif conclusion in _PASS_CONCLUSIONS:
                state = "pass"
            else:
                state = "fail"
            output = run.get("output") or {}
            checks[run.get("name") or "?"] = {
                "name": run.get("name") or "?",
                "state": state,
                "conclusion": conclusion,
                "url": run.get("html_url") or run.get("details_url"),
                "at": run.get("completed_at") or run.get("started_at") or "",
                "summary": _clip(" ".join(x for x in (output.get("title"), output.get("summary")) if x), 1000),
                "source": "check-run",
            }
        try:
            combined = self.client.get(f"{self._r}/commits/{sha}/status")
        except RateLimitError:
            raise
        except GitHubError:
            combined = {}
        for st in (combined or {}).get("statuses") or []:
            name = st.get("context") or "?"
            raw = st.get("state")
            state = "pass" if raw == "success" else "pending" if raw == "pending" else "fail"
            checks.setdefault(
                name,
                {
                    "name": name,
                    "state": state,
                    "conclusion": raw,
                    "url": st.get("target_url"),
                    "at": st.get("updated_at") or "",
                    "summary": _clip(st.get("description"), 1000),
                    "source": "status",
                },
            )
        return sorted(checks.values(), key=lambda c: c["name"])

    def _branch_rules(self, branch: str) -> dict[str, Any]:
        """What GitHub enforces on a branch, as far as this token may see. None means unknown."""
        required: set[str] = set()
        known = False
        protected: bool | None = None
        reviews: int | None = None
        try:
            info = self.client.get(f"{self._r}/branches/{_q(branch)}")
            protected = bool(info.get("protected"))
            prot = info.get("protection") or {}
            rsc = prot.get("required_status_checks") or {}
            if rsc.get("enforcement_level", "on") != "off":
                required |= {c for c in rsc.get("contexts") or [] if isinstance(c, str)}
                required |= {c.get("context") for c in rsc.get("checks") or [] if isinstance(c, dict) and c.get("context")}
            known = (not protected) or bool(prot)
        except RateLimitError:
            raise
        except GitHubError:
            pass
        try:
            rules = self.client.get(f"{self._r}/rules/branches/{_q(branch)}")
            for rule in rules or []:
                params = rule.get("parameters") or {}
                if rule.get("type") == "required_status_checks":
                    for c in params.get("required_status_checks") or []:
                        if isinstance(c, dict) and c.get("context"):
                            required.add(c["context"])
                elif rule.get("type") == "pull_request":
                    count = params.get("required_approving_review_count")
                    if isinstance(count, int):
                        reviews = max(reviews or 0, count)
            if rules:
                protected = True
        except RateLimitError:
            raise
        except GitHubError:
            pass
        return {
            "branch": branch,
            "protected": protected,
            "required_checks": sorted(required) if known or required else None,
            "required_approving_reviews": reviews,
        }

    def _pr_status(self, number: int, issue: dict[str, Any], marker: dict[str, Any] | None) -> dict[str, Any]:
        result = self._base_thread(number, issue, marker, "change")
        pr = self.client.get(f"{self._r}/pulls/{number}")
        author = _login(pr.get("user"))
        comments = self.client.paginate(f"{self._r}/issues/{number}/comments")
        reviews = self.client.paginate(f"{self._r}/pulls/{number}/reviews")
        review_comments = self.client.paginate(f"{self._r}/pulls/{number}/comments")
        head_sha = (pr.get("head") or {}).get("sha") or ""
        base_ref = (pr.get("base") or {}).get("ref") or ""

        messages: list[dict[str, Any]] = [
            {
                "kind": "proposal",
                "from": result["proposer"],
                "at": pr.get("created_at") or issue.get("created_at") or "",
                "body": {
                    "text": _clip(strip_markers(pr.get("body"))),
                    "title": pr.get("title"),
                    "github": {"type": "pull_request", "head": head_sha, "base": base_ref},
                },
            }
        ]
        messages += self._comment_messages(comments, author)

        latest: dict[str, dict[str, Any]] = {}
        for rv in reviews:
            state = rv.get("state")
            login = _login(rv.get("user"))
            if state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                latest[login.lower()] = rv
            if state == "PENDING" or (state in ("COMMENTED", "DISMISSED") and not (rv.get("body") or "").strip()):
                continue
            messages.append(
                {
                    "kind": {"CHANGES_REQUESTED": "question", "APPROVED": "decision"}.get(state, "question")
                    if login.lower() != author.lower()
                    else "answer",
                    "from": self._from(login),
                    "at": rv.get("submitted_at") or "",
                    "body": {
                        "text": _clip(strip_markers(rv.get("body"))),
                        "review_state": state,
                        "github": {"type": "review", "url": rv.get("html_url")},
                    },
                }
            )
        for rc in review_comments:
            login = _login(rc.get("user"))
            messages.append(
                {
                    "kind": "answer" if login.lower() == author.lower() else "question",
                    "from": self._from(login),
                    "at": rc.get("created_at") or "",
                    "body": {
                        "text": _clip(strip_markers(rc.get("body"))),
                        "path": rc.get("path"),
                        "line": rc.get("line") or rc.get("original_line"),
                        "github": {"type": "review_comment", "url": rc.get("html_url")},
                    },
                }
            )

        checks = self._checks(head_sha) if head_sha else []
        for chk in checks:
            if chk["state"] == "fail":
                text = f"Check {chk['name']} ended with {chk['conclusion']}."
                if chk["summary"]:
                    text += f" {chk['summary']}"
                messages.append(
                    {
                        "kind": "result",
                        "from": {"runtime": "github:checks", "person": "github"},
                        "at": chk["at"],
                        "body": {"text": _clip(text), "check": chk["name"], "conclusion": chk["conclusion"], "url": chk["url"]},
                    }
                )

        merged = bool(pr.get("merged") or pr.get("merged_at"))
        if merged:
            merged_by = _login(pr.get("merged_by"))
            commit = (marker or {}).get("commit")
            modified = bool(commit) and commit != head_sha
            result["state"] = "accepted_modified" if modified else "accepted"
            result["reason"] = (
                "merged after others pushed commits to the branch" if modified else f"merged into {base_ref}"
            )
            result["receipt"] = {
                "type": "github-receipt",
                "merge_commit": pr.get("merge_commit_sha"),
                "merged_by": merged_by,
                "merged_at": pr.get("merged_at"),
                "pr_url": pr.get("html_url"),
            }
            messages.append(
                {
                    "kind": "decision",
                    "from": self._from(merged_by),
                    "at": pr.get("merged_at") or "",
                    "body": {"text": f"Merged into {base_ref} as {(pr.get('merge_commit_sha') or '')[:12]}."},
                }
            )
        elif pr.get("state") == "closed":
            closer = _login(issue.get("closed_by"))
            if issue.get("closed_by") and closer.lower() == author.lower():
                result["state"] = "withdrawn"
                result["reason"] = "closed by the account that opened it"
            else:
                result["state"] = "declined"
                result["reason"] = "closed without merging"
                closing = self._closing_comment(comments, closer, pr.get("closed_at"))
                if closing:
                    result["closing_comment"] = closing
            messages.append(
                {
                    "kind": "decision",
                    "from": self._from(closer),
                    "at": pr.get("closed_at") or "",
                    "body": {"text": "Closed without merging."},
                }
            )
        else:
            self._open_pr_state(result, pr, checks, latest, base_ref)

        result["checks"] = {
            "passing": [c["name"] for c in checks if c["state"] == "pass"],
            "failing": [c["name"] for c in checks if c["state"] == "fail"],
            "pending": [c["name"] for c in checks if c["state"] == "pending"],
        }
        result["github"] = {
            "type": "pull_request",
            "number": number,
            "head_sha": head_sha,
            "base": base_ref,
            "mergeable_state": pr.get("mergeable_state"),
            "draft": bool(pr.get("draft")),
        }
        return self._finish(result, messages)

    def _open_pr_state(
        self,
        result: dict[str, Any],
        pr: dict[str, Any],
        checks: list[dict[str, Any]],
        latest_reviews: dict[str, dict[str, Any]],
        base_ref: str,
    ) -> None:
        rules = self._branch_rules(base_ref) if base_ref else {"required_checks": None, "required_approving_reviews": None}
        required = rules.get("required_checks")
        result["checks_required"] = required
        mstate = pr.get("mergeable_state")
        failing = [c for c in checks if c["state"] == "fail"]
        pending = [c for c in checks if c["state"] == "pending"]
        if required is not None:
            failing_required = [c for c in failing if c["name"] in required]
            missing = [name for name in required if name not in {c["name"] for c in checks}]
        elif mstate in ("clean", "unstable", "has_hooks"):
            failing_required = []  # GitHub says the required checks pass
            missing = []
        else:
            failing_required = failing  # cannot see which are required: treat every failure as required
            missing = []

        needs: list[str] = []
        for rv in latest_reviews.values():
            if rv.get("state") == "CHANGES_REQUESTED":
                needs.append(f"changes requested by {_login(rv.get('user'))}")
        for c in failing_required:
            needs.append(f"required check failed: {c['name']}")
        if mstate == "dirty":
            needs.append("merge conflict with the base branch")
        if mstate == "behind":
            needs.append("branch is behind the base branch and must be updated")

        approvals = sum(1 for rv in latest_reviews.values() if rv.get("state") == "APPROVED")
        if needs:
            result["state"] = "needs_info"
            result["reason"] = "; ".join(needs)
            result["needs"] = needs
        elif pr.get("draft"):
            result["state"] = "open"
            result["reason"] = "draft pull request"
        elif pending or missing:
            result["state"] = "open"
            names = [c["name"] for c in pending] + missing
            result["reason"] = "checks pending or running: " + ", ".join(sorted(set(names)))
        elif mstate in (None, "unknown"):
            result["state"] = "open"
            result["reason"] = "GitHub is still working out whether this can merge"
        elif mstate == "blocked":
            result["state"] = "held"
            need = rules.get("required_approving_reviews")
            if need is not None:
                result["reason"] = f"waits for a required review ({approvals} of {need} approvals)"
            else:
                result["reason"] = "waits for a required review or another repository rule"
        else:
            result["state"] = "held"
            result["reason"] = "checks pass and nothing blocks the merge; waits for a maintainer to merge"

    # -- reply ---------------------------------------------------------------

    def reply(self, thread: Any, kind: Any, body: Any = None) -> dict[str, Any]:
        number = self._parse_thread(thread)
        if kind not in REPLY_KINDS:
            raise DanceError("kind must be info, answer or withdraw")
        body = body if body is not None else {}
        if not isinstance(body, dict):
            raise DanceError("body must be an object such as {\"text\": \"...\"}")
        if "invite" in body:
            raise DanceError(
                "body.invite has no GitHub equivalent: GitHub threads have no runtime participants. "
                "Anyone who can read the repository can read and comment. To ask a person, name their "
                "GitHub account in the text."
            )
        text = body.get("text")
        if text is not None and not isinstance(text, str):
            raise DanceError("body.text must be a string")
        text = (text or "").strip()
        if len(text) > _BODY_LIMIT - 500:
            raise DanceError(f"body.text is longer than {_BODY_LIMIT - 500} characters")
        try:
            issue = self.client.get(f"{self._r}/issues/{number}")
        except RateLimitError:
            raise
        except GitHubError as err:
            if err.status in (404, 410):
                raise DanceError(f"no pull request or issue #{number} on {self.full}") from None
            raise
        is_pr = bool(issue.get("pull_request"))
        marker = make_marker("reply", {"v": 1, "kind": kind, "claimed_runtime": self.claimed_runtime or "unknown", "runtime_proven": False})

        if kind in ("info", "answer"):
            if not text:
                raise DanceError(f"a {kind} reply needs body.text")
            comment = self.client.post(f"{self._r}/issues/{number}/comments", {"body": f"{visible(text)}\n\n{marker}"})
            return {"thread": self.thread_id(number), "posted": True, "kind": kind, "url": comment.get("html_url")}

        login = self._token_login()
        author = _login(issue.get("user"))
        if author.lower() != login.lower():
            raise DanceError(
                f"only the account that opened this thread may withdraw it: it was opened by {author}, "
                f"and this token belongs to {login}"
            )
        if issue.get("state") == "closed":
            raise DanceError("this thread is already closed")
        comment_url = None
        if text:
            comment = self.client.post(f"{self._r}/issues/{number}/comments", {"body": f"Withdrawn: {visible(text)}\n\n{marker}"})
            comment_url = comment.get("html_url")
        if is_pr:
            self.client.patch(f"{self._r}/pulls/{number}", {"state": "closed"})
        else:
            self.client.patch(f"{self._r}/issues/{number}", {"state": "closed", "state_reason": "not_planned"})
        return {
            "thread": self.thread_id(number),
            "state": "withdrawn",
            "kind": "withdraw",
            "url": comment_url or issue.get("html_url"),
            "note": "Closed. The branch is left in place." if is_pr else "Closed as not planned.",
        }

    # -- watch ---------------------------------------------------------------

    @staticmethod
    def _fingerprint(snap: dict[str, Any]) -> str:
        data = {
            "state": snap.get("state"),
            "reason": snap.get("reason"),
            "checks": snap.get("checks"),
            "messages": [(m["kind"], m["at"], m["from"].get("person"), m["body"].get("text")) for m in snap.get("messages", [])],
        }
        return hashlib.sha256(_canonical(data).encode("utf-8")).hexdigest()

    def watch(self, thread: Any, after: Any = 0, timeout_s: Any = DEFAULT_WATCH_S) -> dict[str, Any]:
        self._parse_thread(thread)
        if after is None:
            after = 0
        if isinstance(after, bool) or not isinstance(after, int):
            raise DanceError("after must be an integer")
        if timeout_s is None:
            timeout_s = DEFAULT_WATCH_S
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise DanceError("timeout_s must be a number")
        timeout = min(max(float(timeout_s), 0.0), MAX_WATCH_S)
        deadline = self._clock() + timeout
        baseline: str | None = None
        snap: dict[str, Any] | None = None
        poll_now = True
        while True:
            if not poll_now:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    return self._watch_result(thread, snap, after, timed_out=True)
                self._sleep(min(self.poll_interval, remaining))
            poll_now = False
            try:
                current = self.status(thread)
            except RateLimitError as err:
                remaining = deadline - self._clock()
                if err.retry_after < remaining:
                    self._sleep(max(err.retry_after, 0.1))
                    poll_now = True  # GitHub said when to come back; do so right away
                    continue
                return self._watch_result(thread, snap, after, timed_out=True, retry_after=err.retry_after)
            new = [m for m in current["messages"] if m["seq"] > after]
            fingerprint = self._fingerprint(current)
            if new or current["state"] in TERMINAL_STATES:
                return self._watch_result(thread, current, after, timed_out=False, changed=baseline is not None)
            if baseline is not None and fingerprint != baseline:
                return self._watch_result(thread, current, after, timed_out=False, changed=True)
            baseline = fingerprint
            snap = current

    def _watch_result(
        self,
        thread: Any,
        snap: dict[str, Any] | None,
        after: int,
        *,
        timed_out: bool,
        changed: bool = False,
        retry_after: float | None = None,
    ) -> dict[str, Any]:
        if snap is None:
            out: dict[str, Any] = {
                "thread": thread,
                "state": None,
                "messages": [],
                "last_seq": after,
                "timed_out": True,
                "closed": False,
            }
        else:
            out = {
                "thread": snap["thread"],
                "state": snap["state"],
                "reason": snap.get("reason"),
                "messages": [m for m in snap["messages"] if m["seq"] > after],
                "last_seq": snap["last_seq"],
                "timed_out": timed_out,
                "closed": snap["state"] in TERMINAL_STATES,
                "changed": changed,
                "untrusted": UNTRUSTED_NOTICE,
            }
            for key in ("receipt", "needs", "checks"):
                if key in snap:
                    out[key] = snap[key]
        if retry_after is not None:
            out["rate_limited"] = {"retry_after_s": round(retry_after, 1)}
        return out

    # -- ask -----------------------------------------------------------------

    @staticmethod
    def _words(query: str) -> list[str]:
        words = [w.lower() for w in _WORD_RE.findall(query)]
        kept = [w for w in words if w not in _STOPWORDS and ":" not in w]
        return list(dict.fromkeys(kept or words))

    def ask(self, query: Any = None, include_notes: Any = False, history: Any = False, path: Any = None) -> dict[str, Any]:
        if path is not None and not isinstance(path, str):
            raise DanceError("path must be a string")
        if path:
            path = _validate_path(path)
            query = "" if query is None else query  # a path alone is a whole question
        if not isinstance(query, str) or not (query.strip() or path):
            raise DanceError("query must be a non-empty string")
        searched = bool(query.strip())
        query = _QUALIFIER_RE.sub(" ", query).strip()[:256]
        words = self._words(query)
        if searched and not words:
            raise DanceError("query has no searchable words")
        result: dict[str, Any] = {
            "query": query,
            "floor": self.floor,
            "claims": [],  # nothing on GitHub is verified, asserted or supported
            "notes": [],
            "open_threads": self._open_threads(words) if words else [],
            "protected_classes": self._protected_classes(),
            "untrusted": UNTRUSTED_NOTICE,
        }
        if words:
            result.update(self._matching_paths(query))
            if include_notes is True:
                result["notes"], result["source"] = self._search_files(query, words)
            else:
                result["notes_left_out"] = (
                    "GitHub content carries no Dance evidence, so every file match is an unverified note and is "
                    "left out. Call ask again with include_notes true to see them."
                )
        if path:
            result["file"] = self._file_for_ask(path)
        if history is True:
            result["history_note"] = (
                "This GitHub floor keeps no Dance receipts, so there is no history to return. It does not mean "
                "nothing happened: see the repository's closed pull requests and commits."
            )
        return result

    def _matching_paths(self, query: str) -> dict[str, Any]:
        """files, files_more and files_at: the base branch's paths the query matches, best first."""
        terms = _path_terms(query)
        if not terms:
            return {}
        try:
            listing = self.list_paths()
        except RateLimitError:
            raise
        except (DanceError, GitHubError) as err:
            return {"files_note": f"the repository's files could not be listed: {err}"}
        scored = []
        for p in listing["paths"]:
            have = _path_terms(p)
            score = sum(1 for t in terms if t in have or (len(t) >= 4 and any(h.startswith(t) for h in have)))
            if score:
                scored.append((-score, p))
        found = [p for _, p in sorted(scored)]
        out = {
            "files": found[:MAX_ASK_FILES],
            "files_more": max(0, len(found) - MAX_ASK_FILES),
            "files_at": {"ref": listing["ref"], "commit": listing["commit"]},
        }
        if listing["truncated"]:
            out["files_note"] = "GitHub cut the file listing short: other files may match"
        return out

    def _file_for_ask(self, path: str) -> dict[str, Any]:
        """The file, or {path, error}: a file that cannot be read does not spoil the rest of `ask`."""
        try:
            return self.read_file(path)
        except RateLimitError:
            raise
        except DanceError as err:
            return {"path": path, "error": str(err)}
        except GitHubError as err:
            return {"path": path, "error": f"GitHub {err.status}: {err.message}"}

    def _protected_classes(self) -> dict[str, Any] | None:
        try:
            branch = self.base or self._repo().get("default_branch") or "main"
            rules = self._branch_rules(branch)
        except RateLimitError:
            return None
        except GitHubError:
            return None
        rules["note"] = (
            "Only what the repository's branch protection and rulesets enforce, as far as this token can see. "
            "null means unknown. Every change here goes through a pull request."
        )
        return rules

    def _open_threads(self, words: list[str]) -> list[dict[str, Any]]:
        try:
            items = self.client.get(
                f"{self._r}/issues", params={"state": "open", "per_page": 100, "sort": "updated", "direction": "desc"}
            )
        except RateLimitError:
            raise
        except GitHubError:
            return []
        scored = []
        for it in items or []:
            title = str(it.get("title") or "")
            low = title.lower()
            score = sum(1 for w in words if w in low)
            if score:
                scored.append((score, it))
        scored.sort(key=lambda s: -s[0])
        out = []
        for _, it in scored[:20]:
            marker = read_marker("thread", it.get("body")) or {}
            is_pr = bool(it.get("pull_request"))
            kind = "change" if is_pr else (marker.get("kind") if marker.get("kind") in ("flag", "task") else "task")
            out.append(
                {
                    "thread": self.thread_id(int(it["number"])),
                    "kind": kind,
                    "intent": _clip(str(it.get("title") or ""), 300),
                    "opened_by": _login(it.get("user")),
                    "url": it.get("html_url"),
                    "github_state": "open",
                    "note": "Call status for the Dance state.",
                }
            )
        return out

    def _claim(self, path: str, text: str, url: str | None, ref: str, blob_sha: str | None) -> dict[str, Any]:
        return {
            "id": f"gh:{self.full}@{ref}:{path}",
            "about": path,
            "kind": "note",
            "text": _clip(text, 1500),
            "status": "unverified",
            "evidence": [],
            "source": {"type": "github-file", "repo": self.full, "ref": ref, "path": path, "url": url, "blob_sha": blob_sha},
        }

    def _search_files(self, query: str, words: list[str]) -> tuple[list[dict[str, Any]], str]:
        ref = self._repo().get("default_branch") or "main"
        try:
            data = self.client.get(
                "/search/code",
                params={"q": f"{query} repo:{self.full}", "per_page": 20},
                accept="application/vnd.github.text-match+json",
            )
            claims = []
            for item in (data or {}).get("items") or []:
                repo_name = ((item.get("repository") or {}).get("full_name") or "").lower()
                if repo_name != self.full.lower():
                    continue
                fragments = [m.get("fragment", "") for m in item.get("text_matches") or [] if isinstance(m, dict)]
                text = "\n…\n".join(f for f in fragments if f) or f"matched path {item.get('path')}"
                claims.append(self._claim(item.get("path") or "", text, item.get("html_url"), ref, item.get("sha")))
            if claims:
                return claims, "code-search"
        except GitHubError:
            pass  # code search can be rate limited, off or not indexed: fall back
        return self._scan_tree(ref, words), "tree-scan"

    def _scan_tree(self, ref: str, words: list[str], max_files: int = 30, max_size: int = 100_000) -> list[dict[str, Any]]:
        sha = self.client.get(f"{self._r}/git/ref/heads/{_q(ref)}")["object"]["sha"]
        tree_sha = self.client.get(f"{self._r}/git/commits/{sha}")["tree"]["sha"]
        index, _ = self._tree_index(tree_sha)

        def ext(path: str) -> str:
            name = path.rsplit("/", 1)[-1].lower()
            return "." + name.rsplit(".", 1)[-1] if "." in name else ""

        files = [e for e in index.values() if e.get("type") == "blob" and (e.get("size") or 0) <= max_size and ext(e["path"]) in _TEXT_EXTS]

        def rank(e: dict[str, Any]) -> tuple[int, int, int]:
            low = e["path"].lower()
            return (-sum(1 for w in words if w in low), 0 if ext(e["path"]) in (".md", ".txt", ".rst", "") else 1, e.get("size") or 0)

        files.sort(key=rank)
        found: list[tuple[int, dict[str, Any]]] = []
        for e in files[:max_files]:
            try:
                blob = self.client.get(f"{self._r}/git/blobs/{e['sha']}")
                raw = base64.b64decode(blob.get("content") or "")
                text = raw.decode("utf-8")
            except (GitHubError, ValueError, binascii.Error, UnicodeDecodeError):
                continue
            if "\x00" in text:
                continue
            path_low = e["path"].lower()
            hits = []
            matched: set[str] = {w for w in words if w in path_low}
            for n, line in enumerate(text.splitlines(), 1):
                low = line.lower()
                line_words = {w for w in words if w in low}
                if line_words:
                    matched |= line_words
                    if len(hits) < 3:
                        hits.append(f"{n}: {_one_line(line, 200)}")
            if not matched:
                continue
            snippet = "\n".join(hits) or f"matched path {e['path']}"
            url = f"https://github.com/{self.full}/blob/{_q(ref)}/{_q(e['path'])}"
            found.append((len(matched), self._claim(e["path"], snippet, url, ref, e.get("sha"))))
        found.sort(key=lambda f: -f[0])
        return [c for _, c in found[:20]]
