from __future__ import annotations

import json
import urllib.request
from types import SimpleNamespace

import pytest

from dance_github.github import (
    GitHubClient,
    GitHubError,
    RateLimitError,
    _SameHostRedirect,
    discover_token,
)

TOKEN = "ghp_secretTOKEN123"


class Transport:
    """Scripted HTTP: each call pops the next (status, headers, body)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        status, headers, payload = self.responses.pop(0)
        if not isinstance(payload, bytes):
            payload = json.dumps(payload).encode()
        return status, headers, payload


class Clock:
    def __init__(self):
        self.now = 1_700_000_000.0
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s


def client(transport, clock=None, **kw):
    clock = clock or Clock()
    return GitHubClient(TOKEN, transport=transport, sleep=clock.sleep, clock=clock.time, **kw), clock


def test_headers_and_json():
    t = Transport((200, {}, {"login": "agent"}))
    c, _ = client(t)
    assert c.get("/user") == {"login": "agent"}
    req = t.requests[0]
    assert req["url"] == "https://api.github.com/user"
    assert req["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert req["headers"]["Accept"] == "application/vnd.github+json"
    assert req["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert req["headers"]["User-Agent"].startswith("dance-github/")


def test_post_sends_json_body():
    t = Transport((201, {}, {"number": 1}))
    c, _ = client(t)
    assert c.post("/repos/a/b/issues", {"title": "x"}) == {"number": 1}
    assert json.loads(t.requests[0]["body"]) == {"title": "x"}
    assert t.requests[0]["headers"]["Content-Type"] == "application/json"


def test_token_is_not_in_repr_or_errors():
    t = Transport((401, {}, {"message": "Bad credentials"}))
    c, _ = client(t)
    assert TOKEN not in repr(c)
    with pytest.raises(GitHubError) as info:
        c.get("/user")
    assert info.value.status == 401
    assert TOKEN not in str(info.value)
    assert "Bad credentials" in str(info.value)


def test_etag_conditional_request_uses_cache():
    t = Transport(
        (200, {"etag": '"v1"'}, {"n": 1}),
        (304, {}, b""),
        (200, {"etag": '"v2"'}, {"n": 2}),
    )
    c, _ = client(t)
    assert c.get("/repos/a/b/issues/1") == {"n": 1}
    assert c.get("/repos/a/b/issues/1") == {"n": 1}
    assert t.requests[1]["headers"]["If-None-Match"] == '"v1"'
    assert c.get("/repos/a/b/issues/1") == {"n": 2}
    assert t.requests[2]["headers"]["If-None-Match"] == '"v1"'


def test_etag_not_sent_for_writes():
    t = Transport((200, {"etag": '"v1"'}, {}), (200, {}, {}))
    c, _ = client(t)
    c.get("/x")
    c.patch("/x", {"a": 1})
    assert "If-None-Match" not in t.requests[1]["headers"]


def test_cache_is_bounded():
    t = Transport(*[(200, {"etag": f'"{i}"'}, {"i": i}) for i in range(5)])
    c, _ = client(t, cache_size=2)
    for i in range(5):
        c.get(f"/x/{i}")
    assert len(c._cache) == 2


def test_pagination_follows_link_header():
    t = Transport(
        (200, {"link": '<https://api.github.com/repos/a/b/issues?page=2>; rel="next", <https://api.github.com/repos/a/b/issues?page=2>; rel="last"'}, [1, 2]),
        (200, {}, [3]),
    )
    c, _ = client(t)
    assert c.paginate("/repos/a/b/issues") == [1, 2, 3]
    assert "per_page=100" in t.requests[0]["url"]
    assert t.requests[1]["url"] == "https://api.github.com/repos/a/b/issues?page=2"


def test_pagination_with_key_and_page_cap():
    t = Transport(*[(200, {"link": f'<https://api.github.com/c?page={i + 2}>; rel="next"'}, {"check_runs": [i]}) for i in range(5)])
    c, _ = client(t)
    assert c.paginate("/c", key="check_runs", max_pages=3) == [0, 1, 2]


def test_refuses_to_send_token_to_other_host():
    t = Transport()
    c, _ = client(t)
    with pytest.raises(GitHubError, match="refusing"):
        c.get("https://evil.example/steal")
    with pytest.raises(GitHubError, match="refusing"):
        c.get("http://api.github.com/user")
    assert t.requests == []


def test_short_retry_after_is_waited_then_retried():
    t = Transport((429, {"retry-after": "3"}, {"message": "slow down"}), (200, {}, {"ok": True}))
    c, clock = client(t)
    assert c.get("/x") == {"ok": True}
    assert clock.slept == [3.0]


def test_long_retry_after_raises_rate_limit():
    t = Transport((403, {"retry-after": "120"}, {"message": "You have exceeded a secondary rate limit"}))
    c, clock = client(t)
    with pytest.raises(RateLimitError) as info:
        c.get("/x")
    assert info.value.retry_after == 120
    assert clock.slept == []


def test_primary_limit_uses_reset_and_blocks_later_calls():
    clock = Clock()
    reset = int(clock.now) + 600
    t = Transport((403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(reset), "x-ratelimit-resource": "core"},
                   {"message": "API rate limit exceeded"}))
    c, _ = client(t, clock)
    with pytest.raises(RateLimitError) as info:
        c.get("/x")
    assert info.value.retry_after == pytest.approx(600)
    with pytest.raises(RateLimitError):
        c.get("/y")
    assert len(t.requests) == 1  # the second call never went out


def test_exhausted_limit_with_short_reset_waits():
    clock = Clock()
    t = Transport(
        (200, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(clock.now) + 5)}, {"a": 1}),
        (200, {"x-ratelimit-remaining": "4999", "x-ratelimit-reset": str(int(clock.now) + 3600)}, {"b": 2}),
    )
    c, _ = client(t, clock)
    c.get("/a")
    assert c.get("/b") == {"b": 2}
    assert clock.slept == [pytest.approx(5)]


def test_search_limit_does_not_block_core():
    clock = Clock()
    t = Transport(
        (403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(clock.now) + 50), "x-ratelimit-resource": "code_search"},
         {"message": "rate limit"}),
        (200, {}, {"core": True}),
    )
    c, _ = client(t, clock)
    with pytest.raises(RateLimitError):
        c.get("/search/code", params={"q": "x"})
    assert c.get("/repos/a/b") == {"core": True}


def test_secondary_limit_without_headers_waits_a_minute():
    t = Transport((403, {}, {"message": "You have exceeded a secondary rate limit."}))
    c, _ = client(t)
    with pytest.raises(RateLimitError) as info:
        c.get("/x")
    assert info.value.retry_after == 60


def test_plain_403_is_not_a_rate_limit():
    t = Transport((403, {"x-ratelimit-remaining": "4000"}, {"message": "Resource not accessible"}))
    c, _ = client(t)
    with pytest.raises(GitHubError) as info:
        c.get("/x")
    assert not isinstance(info.value, RateLimitError)
    assert info.value.status == 403


def test_server_errors_are_retried():
    t = Transport((502, {}, b"bad gateway"), (200, {}, {"ok": 1}))
    c, clock = client(t)
    assert c.get("/x") == {"ok": 1}
    assert clock.slept == [2.0]


def test_validation_error_message_includes_details():
    t = Transport((422, {}, {"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]}))
    c, _ = client(t)
    with pytest.raises(GitHubError, match="A pull request already exists"):
        c.post("/repos/a/b/pulls", {})


def test_api_url_must_be_https():
    with pytest.raises(ValueError):
        GitHubClient(TOKEN, "http://github.example/api/v3")
    with pytest.raises(ValueError):
        GitHubClient("", "https://api.github.com")


def test_enterprise_api_url():
    t = Transport((200, {}, {}))
    c = GitHubClient(TOKEN, "https://ghe.example/api/v3/", transport=t)
    c.get("/repos/a/b")
    assert t.requests[0]["url"] == "https://ghe.example/api/v3/repos/a/b"


def test_redirect_keeps_token_only_on_same_host():
    handler = _SameHostRedirect()
    req = urllib.request.Request("https://api.github.com/repos/a/b")
    req.add_unredirected_header("Authorization", "Bearer t")
    same = handler.redirect_request(req, None, 301, "Moved", {}, "https://api.github.com/repositories/1")
    assert same.unredirected_hdrs.get("Authorization") == "Bearer t"
    other = handler.redirect_request(req, None, 302, "Found", {}, "https://objects.example/blob")
    assert "Authorization" not in other.unredirected_hdrs
    post = urllib.request.Request("https://api.github.com/x", data=b"{}", method="POST")
    assert handler.redirect_request(post, None, 307, "Moved", {}, "https://api.github.com/y") is None


def test_discover_token_order():
    assert discover_token({"GH_TOKEN": "a", "GITHUB_TOKEN": "b"}) == "a"
    assert discover_token({"GH_TOKEN": " ", "GITHUB_TOKEN": "b"}) == "b"


def test_discover_token_from_gh_cli():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="gho_fromgh\n")

    assert discover_token({}, which=lambda _: "/usr/bin/gh", run=run) == "gho_fromgh"
    assert calls == [["/usr/bin/gh", "auth", "token"]]
    discover_token({}, api_url="https://ghe.example/api/v3", which=lambda _: "/usr/bin/gh", run=run)
    assert calls[-1] == ["/usr/bin/gh", "auth", "token", "--hostname", "ghe.example"]


def test_discover_token_none():
    assert discover_token({}, which=lambda _: None) is None
    failing = lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="")  # noqa: E731
    assert discover_token({}, which=lambda _: "/usr/bin/gh", run=failing) is None

    def boom(cmd, **kw):
        raise OSError("no exec")

    assert discover_token({}, which=lambda _: "/usr/bin/gh", run=boom) is None
