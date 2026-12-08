"""A small GitHub REST client.

Every GitHub call made by dance-github goes through GitHubClient, so tests can
swap in a fake. The client handles ETag caching, pagination and rate limits.
It never prints, logs or returns the token.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import __version__

DEFAULT_API_URL = "https://api.github.com"
API_VERSION = "2022-11-28"
USER_AGENT = f"dance-github/{__version__}"

# transport(method, url, headers, body, timeout) -> (status, lowercased headers, body bytes)
Transport = Callable[[str, str, Mapping[str, str], "bytes | None", float], "tuple[int, dict[str, str], bytes]"]


class GitHubError(Exception):
    """GitHub answered with an error, or could not be reached (status 0)."""

    def __init__(self, status: int, message: str, data: Any = None) -> None:
        super().__init__(f"GitHub returned {status}: {message}")
        self.status = status
        self.message = message
        self.data = data


class RateLimitError(GitHubError):
    """GitHub asked us to slow down. retry_after is in seconds."""

    def __init__(self, status: int, retry_after: float, message: str = "rate limit reached") -> None:
        super().__init__(status, message)
        self.retry_after = max(0.0, float(retry_after))


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    data: Any
    from_cache: bool = False


def _lower(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    return {str(k).lower(): str(v) for k, v in headers.items()}


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow GET redirects; keep the token only when the host stays the same."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if req.get_method() not in ("GET", "HEAD"):
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        old = urllib.parse.urlsplit(req.full_url)
        nxt = urllib.parse.urlsplit(newurl)
        auth = req.unredirected_hdrs.get("Authorization")
        if auth and old.netloc == nxt.netloc and nxt.scheme == "https":
            new.add_unredirected_header("Authorization", auth)
        return new


_OPENER = urllib.request.build_opener(_SameHostRedirect)


def urllib_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, method=method)
    for key, value in headers.items():
        if key.lower() == "authorization":
            req.add_unredirected_header("Authorization", value)
        else:
            req.add_header(key, value)
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, _lower(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        try:
            payload = err.read()
        except Exception:  # noqa: BLE001 - body is optional
            payload = b""
        return err.code, _lower(err.headers), payload
    except (urllib.error.URLError, OSError) as err:
        reason = getattr(err, "reason", err)
        raise GitHubError(0, f"could not reach GitHub: {reason}") from None


def _parse(payload: bytes) -> Any:
    if not payload:
        return None
    try:
        return json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return payload.decode("utf-8", "replace")


def _message(data: Any) -> str:
    if isinstance(data, dict):
        msg = str(data.get("message") or "")
        errors = data.get("errors")
        if isinstance(errors, list) and errors:
            details = []
            for e in errors[:3]:
                if isinstance(e, dict):
                    details.append(str(e.get("message") or e.get("code") or e))
                else:
                    details.append(str(e))
            msg = f"{msg} ({'; '.join(details)})" if msg else "; ".join(details)
        return msg[:500]
    if isinstance(data, str):
        return data[:500]
    return ""


def _next_link(link: str | None) -> str | None:
    if not link:
        return None
    for part in link.split(","):
        section = part.split(";")
        if len(section) < 2:
            continue
        url = section[0].strip()
        if not (url.startswith("<") and url.endswith(">")):
            continue
        if any(s.strip() == 'rel="next"' for s in section[1:]):
            return url[1:-1]
    return None


def _resource_for(path: str) -> str:
    p = urllib.parse.urlsplit(path).path if "://" in path else path.split("?", 1)[0]
    p = "/" + p.lstrip("/")
    if p.startswith("/search/code"):
        return "code_search"
    if p.startswith("/search/"):
        return "search"
    return "core"


class GitHubClient:
    """The one way dance-github talks to GitHub."""

    def __init__(
        self,
        token: str,
        api_url: str = DEFAULT_API_URL,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        max_wait: float = 15.0,
        max_retries: int = 2,
        cache_size: int = 512,
        timeout: float = 30.0,
    ) -> None:
        if not token:
            raise ValueError("a GitHub token is required")
        self._token = token
        self.api_url = api_url.rstrip("/")
        split = urllib.parse.urlsplit(self.api_url)
        if split.scheme != "https" and split.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError("the GitHub API URL must use https")
        self._scheme = split.scheme
        self._host = split.netloc
        self._transport = transport or urllib_transport
        self._sleep = sleep
        self._clock = clock
        self._max_wait = max_wait
        self._max_retries = max_retries
        self._cache_size = cache_size
        self._timeout = timeout
        self._cache: OrderedDict[tuple[str, str], tuple[str, Any, str | None]] = OrderedDict()
        self._limits: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

    def __repr__(self) -> str:  # never show the token
        return f"GitHubClient(api_url={self.api_url!r})"

    # -- public helpers -------------------------------------------------

    def get(self, path: str, *, params: Mapping[str, Any] | None = None, accept: str | None = None) -> Any:
        return self.request("GET", path, params=params, accept=accept)

    def post(self, path: str, body: Any = None) -> Any:
        return self.request("POST", path, body=body if body is not None else {})

    def patch(self, path: str, body: Any) -> Any:
        return self.request("PATCH", path, body=body)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        accept: str | None = None,
    ) -> Any:
        return self.request_full(method, path, params=params, body=body, accept=accept).data

    def paginate(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        max_pages: int = 10,
        accept: str | None = None,
        key: str | None = None,
    ) -> list[Any]:
        query: dict[str, Any] | None = dict(params or {})
        query.setdefault("per_page", 100)
        url = path
        out: list[Any] = []
        for _ in range(max_pages):
            resp = self.request_full("GET", url, params=query, accept=accept)
            items = resp.data.get(key) if key and isinstance(resp.data, dict) else resp.data
            if isinstance(items, list):
                out.extend(items)
            nxt = _next_link(resp.headers.get("link"))
            if not nxt:
                break
            url, query = nxt, None
        return out

    # -- core -------------------------------------------------------------

    def url_for(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        if path.startswith(("https://", "http://")):
            url = path
        else:
            url = self.api_url + "/" + path.lstrip("/")
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url += ("&" if "?" in url else "?") + urllib.parse.urlencode(clean, doseq=True)
        return url

    def request_full(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        accept: str | None = None,
    ) -> Response:
        method = method.upper()
        url = self.url_for(path, params)
        split = urllib.parse.urlsplit(url)
        if split.netloc != self._host or split.scheme != self._scheme:
            raise GitHubError(0, "refusing to send the token to a host other than the configured GitHub API")
        headers = {
            "Accept": accept or "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": API_VERSION,
            "Authorization": f"Bearer {self._token}",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        key = (url, headers["Accept"])
        cached = None
        if method == "GET":
            with self._lock:
                cached = self._cache.get(key)
            if cached:
                headers["If-None-Match"] = cached[0]
        resource = _resource_for(split.path)
        attempt = 0
        while True:
            self._wait_for_reset(resource)
            status, resp_headers, payload = self._transport(method, url, headers, data, self._timeout)
            resp_headers = _lower(resp_headers)
            self._note_limits(resource, resp_headers)
            if status == 304 and cached is not None:
                with self._lock:
                    if key in self._cache:
                        self._cache.move_to_end(key)
                if cached[2] and "link" not in resp_headers:
                    resp_headers["link"] = cached[2]
                return Response(200, resp_headers, cached[1], from_cache=True)
            parsed = _parse(payload)
            if self._is_rate_limited(status, resp_headers, parsed):
                wait = self._retry_after(resp_headers)
                if attempt < self._max_retries and wait <= self._max_wait:
                    attempt += 1
                    self._sleep(wait)
                    continue
                raise RateLimitError(status, wait, _message(parsed) or "rate limit reached")
            if status in (502, 503, 504) and attempt < self._max_retries:
                attempt += 1
                self._sleep(min(float(2**attempt), self._max_wait))
                continue
            break
        if status >= 400 or status < 100:
            raise GitHubError(status, _message(parsed) or f"HTTP {status}", parsed)
        if method == "GET":
            etag = resp_headers.get("etag")
            if etag:
                with self._lock:
                    self._cache[key] = (etag, parsed, resp_headers.get("link"))
                    self._cache.move_to_end(key)
                    while len(self._cache) > self._cache_size:
                        self._cache.popitem(last=False)
        return Response(status, resp_headers, parsed)

    # -- rate limits --------------------------------------------------------

    def _note_limits(self, resource: str, headers: Mapping[str, str]) -> None:
        remaining = headers.get("x-ratelimit-remaining")
        reset = headers.get("x-ratelimit-reset")
        name = headers.get("x-ratelimit-resource") or resource
        if remaining is None or reset is None:
            return
        try:
            value = (int(remaining), float(reset))
        except ValueError:
            return
        with self._lock:
            self._limits[name] = value

    def _wait_for_reset(self, resource: str) -> None:
        with self._lock:
            limit = self._limits.get(resource)
        if not limit or limit[0] > 0:
            return
        wait = limit[1] - self._clock()
        if wait <= 0:
            return
        if wait > self._max_wait:
            raise RateLimitError(403, wait, f"GitHub {resource} rate limit used up")
        self._sleep(wait)
        with self._lock:
            self._limits.pop(resource, None)

    @staticmethod
    def _is_rate_limited(status: int, headers: Mapping[str, str], data: Any) -> bool:
        if status == 429:
            return True
        if status != 403:
            return False
        if "retry-after" in headers or headers.get("x-ratelimit-remaining") == "0":
            return True
        return "rate limit" in _message(data).lower()

    def _retry_after(self, headers: Mapping[str, str]) -> float:
        value = headers.get("retry-after")
        if value is not None:
            try:
                return max(0.0, float(value))
            except ValueError:
                pass
        reset = headers.get("x-ratelimit-reset")
        if reset is not None and headers.get("x-ratelimit-remaining") == "0":
            try:
                return max(1.0, float(reset) - self._clock())
            except ValueError:
                pass
        # GitHub's advice for secondary limits with no header: wait at least a minute.
        return 60.0


def discover_token(
    env: Mapping[str, str],
    *,
    api_url: str = DEFAULT_API_URL,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., Any] = subprocess.run,
) -> str | None:
    """GH_TOKEN, then GITHUB_TOKEN, then `gh auth token`. Returns None if none works."""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = (env.get(name) or "").strip()
        if value:
            return value
    gh = which("gh")
    if not gh:
        return None
    cmd = [gh, "auth", "token"]
    host = urllib.parse.urlsplit(api_url).hostname or ""
    if host and host != "api.github.com":
        cmd += ["--hostname", host.removeprefix("api.")]
    try:
        out = run(cmd, capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    token = (getattr(out, "stdout", "") or "").strip()
    if getattr(out, "returncode", 1) == 0 and token:
        return token
    return None
