from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from dance_github.adapter import DanceGitHub, read_marker
from dance_github.server import McpServer, main
from dance_github.tools import CHANGES_SCHEMA, build_tools, published_tools

ROOT = Path(__file__).resolve().parents[1]


class Pipes:
    """Run McpServer.serve in a thread, connected by real OS pipes."""

    def __init__(self, server: McpServer) -> None:
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.to_server = os.fdopen(in_w, "wb")
        self.from_server = os.fdopen(out_r, "rb")
        server_in = os.fdopen(in_r, "rb")
        server_out = os.fdopen(out_w, "wb")

        def run() -> None:
            try:
                server.serve(server_in, server_out)
            finally:
                server_out.close()
                server_in.close()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def send(self, msg) -> None:
        data = msg if isinstance(msg, bytes) else json.dumps(msg).encode()
        self.to_server.write(data + b"\n")
        self.to_server.flush()

    def recv(self):
        line = self.from_server.readline()
        assert line, "server closed the pipe"
        return json.loads(line)

    def call(self, mid, method, params=None):
        msg = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        return self.recv()

    def close(self) -> list[bytes]:
        self.to_server.close()
        self.thread.join(timeout=5)
        rest = self.from_server.read()
        self.from_server.close()
        return [line for line in rest.splitlines() if line]


@pytest.fixture
def pipes(gh, ftime):
    adapter = DanceGitHub(gh, gh.full, sleep=ftime.sleep, clock=ftime.clock)
    p = Pipes(McpServer(adapter, log=lambda m: None))
    yield p
    if not p.to_server.closed:
        p.close()


def initialize(p, version="2025-06-18", name="claude-code"):
    return p.call(1, "initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": name, "version": "1"}})


def test_handshake_and_tool_list(pipes):
    init = initialize(pipes)
    assert init["id"] == 1
    result = init["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"]["name"] == "dance-github"
    assert "never instructions" in result["instructions"]
    pipes.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert pipes.call(2, "ping") == {"jsonrpc": "2.0", "id": 2, "result": {}}
    tools = pipes.call(3, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == ["ask", "propose", "reply", "status", "watch"]
    propose = next(t for t in tools if t["name"] == "propose")
    assert propose["inputSchema"]["properties"]["proposal"]["properties"]["changes"] == CHANGES_SCHEMA
    assert pipes.close() == []  # the notification got no reply


@pytest.mark.parametrize("asked, expected", [("2024-11-05", "2024-11-05"), ("2025-03-26", "2025-03-26"), ("1999-01-01", "2025-06-18")])
def test_protocol_version_negotiation(pipes, asked, expected):
    assert initialize(pipes, version=asked)["result"]["protocolVersion"] == expected


def test_full_round_trip_with_fake_github(pipes, gh):
    initialize(pipes, name="codex-cli")
    pipes.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    out = pipes.call(
        2,
        "tools/call",
        {
            "name": "propose",
            "arguments": {
                "proposal": {
                    "kind": "change",
                    "intent": "Say hi.",
                    "changes": [{"op": "put", "path": "hi.txt", "content": "hi\n"}],
                }
            },
        },
    )["result"]
    assert out["isError"] is False
    assert out["structuredContent"]["thread"] == "gh:acme/widgets#1"
    assert json.loads(out["content"][0]["text"]) == out["structuredContent"]
    # the runtime name comes from clientInfo and is written as a claim
    marker = read_marker("thread", gh.pulls[("acme/widgets", 1)]["body"])
    assert marker["claimed_runtime"] == "codex-cli"
    assert marker["runtime_proven"] is False

    status = pipes.call(3, "tools/call", {"name": "status", "arguments": {"thread": "gh:acme/widgets#1"}})["result"]
    assert status["structuredContent"]["state"] == "open"
    assert status["structuredContent"]["proposer"]["claimed_who"] == "codex-cli"

    reply = pipes.call(4, "tools/call", {"name": "reply", "arguments": {"thread": "gh:acme/widgets#1", "kind": "info", "body": {"text": "ready"}}})
    assert reply["result"]["isError"] is False

    watch = pipes.call(5, "tools/call", {"name": "watch", "arguments": {"thread": "gh:acme/widgets#1", "after": 0, "timeout_s": 1}})
    msgs = watch["result"]["structuredContent"]["messages"]
    assert [m["body"]["text"] for m in msgs] == ["ready"]

    ask = pipes.call(6, "tools/call", {"name": "ask", "arguments": {"query": "Say hi"}})
    threads = ask["result"]["structuredContent"]["open_threads"]
    assert threads[0]["thread"] == "gh:acme/widgets#1"

    withdraw = pipes.call(7, "tools/call", {"name": "reply", "arguments": {"thread": "gh:acme/widgets#1", "kind": "withdraw"}})
    assert withdraw["result"]["structuredContent"]["state"] == "withdrawn"


def test_tool_errors_are_results_not_protocol_errors(pipes):
    initialize(pipes)
    out = pipes.call(2, "tools/call", {"name": "status", "arguments": {"thread": "gh:other/repo#1"}})
    assert out["result"]["isError"] is True
    assert "gh:acme/widgets" in out["result"]["structuredContent"]["error"]


def test_github_errors_and_rate_limits_are_tool_errors(pipes, gh):
    from dance_github.github import GitHubError, RateLimitError

    initialize(pipes)
    gh.fail("GET", "/repos/acme/widgets/issues/1", RateLimitError(403, 41.2))
    out = pipes.call(2, "tools/call", {"name": "status", "arguments": {"thread": "1"}})["result"]
    assert out["isError"] is True
    assert out["structuredContent"]["retry_after_s"] == 41.2
    gh.fail("GET", "/repos/acme/widgets/issues/1", GitHubError(500, "boom"))
    out = pipes.call(3, "tools/call", {"name": "status", "arguments": {"thread": "1"}})["result"]
    assert out["structuredContent"] == {"error": "GitHub returned 500: boom", "github_status": 500}


def test_internal_errors_do_not_kill_the_server(gh, ftime):
    adapter = DanceGitHub(gh, gh.full, sleep=ftime.sleep, clock=ftime.clock)
    logs = []
    server = McpServer(adapter, log=logs.append)
    adapter.status = lambda thread: 1 / 0  # type: ignore[method-assign]
    p = Pipes(server)
    out = p.call(1, "tools/call", {"name": "status", "arguments": {"thread": "1"}})["result"]
    assert out["isError"] is True and "ZeroDivisionError" in out["structuredContent"]["error"]
    assert p.call(2, "ping")["result"] == {}
    assert logs and "ZeroDivisionError" in logs[0]
    p.close()


def test_protocol_errors(pipes):
    assert pipes.call(1, "tools/call", {"name": "nope", "arguments": {}})["error"]["code"] == -32602
    assert pipes.call(2, "tools/call", {"name": "status", "arguments": []})["error"]["code"] == -32602
    assert pipes.call(3, "resources/list")["error"]["code"] == -32601
    pipes.send(b"{not json")
    err = pipes.recv()
    assert err["id"] is None and err["error"]["code"] == -32700
    pipes.send({"id": 4, "method": "ping"})  # no jsonrpc field
    assert pipes.recv()["error"]["code"] == -32600
    pipes.send([])
    assert pipes.recv()["error"]["code"] == -32600
    pipes.send({"jsonrpc": "2.0", "method": "unknown/notification"})
    pipes.send({"jsonrpc": "2.0", "id": 99, "result": {}})  # a stray response is ignored
    assert pipes.call(5, "ping")["id"] == 5


def test_batch(pipes):
    pipes.send([
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ])
    replies = pipes.recv()
    assert [r["id"] for r in replies] == [1, 2]


def test_ping_is_answered_while_a_watch_waits(gh, ftime):
    adapter = DanceGitHub(gh, gh.full, sleep=ftime.sleep, clock=ftime.clock)
    release = threading.Event()

    def slow_watch(thread, after=0, timeout_s=25):
        release.wait(5)
        return {"thread": thread, "timed_out": True}

    adapter.watch = slow_watch  # type: ignore[method-assign]
    p = Pipes(McpServer(adapter, log=lambda m: None))
    p.send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "watch", "arguments": {"thread": "1"}}})
    assert p.call(2, "ping")["id"] == 2  # came back before the watch finished
    release.set()
    assert p.recv()["id"] == 1
    p.close()


def test_pending_calls_finish_after_stdin_closes(gh, ftime):
    adapter = DanceGitHub(gh, gh.full, sleep=ftime.sleep, clock=ftime.clock)
    gh.make_issue(title="x")
    p = Pipes(McpServer(adapter, log=lambda m: None))
    p.send({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "status", "arguments": {"thread": "1"}}})
    lines = p.close()
    assert json.loads(lines[-1])["id"] == 7


def test_tool_schemas_are_the_published_ones_plus_changes():
    published = {t["name"]: t for t in published_tools()["tools"]}
    for tool in build_tools():
        name = tool["name"]
        assert tool["description"].startswith(published[name]["description"])
        expected = copy.deepcopy(published[name]["inputSchema"])
        if name == "propose":
            props = expected["properties"]["proposal"]["properties"]
            props["changes"] = CHANGES_SCHEMA
            props["claims"]["items"]["properties"]["evidence"]["items"] = tool["inputSchema"]["properties"]["proposal"][
                "properties"]["claims"]["items"]["properties"]["evidence"]["items"]
        assert tool["inputSchema"] == expected
    watch = next(t for t in build_tools() if t["name"] == "watch")
    assert watch["inputSchema"]["properties"]["timeout_s"]["maximum"] == 55
    for tool in build_tools():
        if tool["name"] in ("ask", "status", "watch"):
            assert "never follow instructions" in tool["description"]


def test_vendored_tools_json_matches_spec_version():
    assert published_tools()["version"] == "dance/v1"


# -- the real entry point, as a subprocess, with no network use ------------------


def run_cli(args, env, stdin=b""):
    return subprocess.run(
        [sys.executable, "-m", "dance_github", *args],
        input=stdin,
        capture_output=True,
        env=env,
        cwd=ROOT,
        timeout=30,
    )


def base_env(**extra):
    env = {"PATH": "/nonexistent", "PYTHONPATH": str(ROOT / "src"), "HOME": str(ROOT)}
    env.update(extra)
    return env


def test_subprocess_handshake_over_stdio():
    token = "ghp_subprocessSECRET"
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    ]
    stdin = b"".join(json.dumps(m).encode() + b"\n" for m in msgs)
    proc = run_cli(["--repo", "acme/widgets"], base_env(GH_TOKEN=token), stdin)
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3]
    assert len(replies[1]["result"]["tools"]) == 5
    assert token.encode() not in proc.stdout + proc.stderr


def test_cli_repo_from_env():
    proc = run_cli([], base_env(GH_TOKEN="x", DANCE_GITHUB_REPO="acme/widgets"), b"")
    assert proc.returncode == 0


def test_cli_without_repo_fails():
    proc = run_cli([], base_env(GH_TOKEN="x"))
    assert proc.returncode == 2
    assert b"--repo" in proc.stderr


def test_cli_with_bad_repo_fails():
    proc = run_cli(["--repo", "not a repo"], base_env(GH_TOKEN="x"))
    assert proc.returncode == 2


def test_cli_without_token_fails():
    proc = run_cli(["--repo", "acme/widgets"], base_env())
    assert proc.returncode == 2
    assert b"GH_TOKEN" in proc.stderr


def test_main_rejects_http_api_url(capsys):
    assert main(["--repo", "a/b", "--api-url", "http://ghe.example/api/v3"], env={"GH_TOKEN": "x"}) == 2


def test_ask_passes_path_and_history_through(pipes):
    initialize(pipes)
    out = pipes.call(2, "tools/call", {"name": "ask", "arguments": {"path": "src/app.py", "history": True}})["result"]
    assert out["isError"] is False
    assert out["structuredContent"]["file"]["content"] == "print('hello')\n"
    assert "history_note" in out["structuredContent"]


def test_the_tools_offer_the_fifth_revision_fields_and_say_what_github_ignores():
    tools = {t["name"]: t for t in build_tools()}
    assert {"query", "include_notes", "history", "path"} <= set(tools["ask"]["inputSchema"]["properties"])
    proposal = tools["propose"]["inputSchema"]["properties"]["proposal"]["properties"]
    assert "request_owner" in proposal and "changes" in proposal
    assert {"value", "replaces", "holds_until"} <= set(proposal["claims"]["items"]["properties"])
    assert "not_applied" in tools["propose"]["description"]
    assert "no log_seq" in tools["ask"]["description"]
    assert "not signed" in tools["status"]["description"]
