"""Behaviour that only shows up when the real provider code talks to a real endpoint.

These run against scripts/mockapi.py, which validates request shapes strictly and implements
a byte-keyed prefix cache with the documented 20-position lookback.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kaipi import core

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import mockapi  # noqa: E402
import smoke  # noqa: E402

from kaipi import agent, cli, context, graph, ledger, providers  # noqa: E402
from kaipi.model import ReferenceEdge  # noqa: E402


@pytest.mark.parametrize(
    "model", [None, "claude-opus-5", "gpt-5.6-terra", "gemini-3.7-flash", "deepseek-v4-flash"]
)
def test_smoke_script(tmp_path: Path, model: str | None) -> None:
    """Run the offline harness and all four protocols against the local mock."""
    args = ["--mock", "--model", model] if model else ["--fake"]
    result = subprocess.run(
        [sys.executable, smoke.__file__, *args, "--dir", str(tmp_path / "repo")],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")},
    )
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-3000:]
    assert "0 failed" in result.stdout


def test_mock_starts_without_reverse_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "gethostbyaddr", lambda ip: pytest.fail(f"Reverse lookup: {ip}"))
    with mockapi.MockServer(0) as server:
        assert server.server_address == ("127.0.0.1", server.server_port)


@pytest.fixture(autouse=True)
def _clean_env() -> Iterator[None]:
    """These tests point provider presets at the mock through <PROVIDER>_BASE_URL; that must
    not leak into the tests that check the real defaults."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def endpoint() -> Iterator[tuple[mockapi.MockServer, str]]:
    srv, url = mockapi.start()
    yield srv, url
    srv.shutdown()


def session_on(url: str, model: str, provider_env: str, path: str = "/v1") -> tuple[Any, Any, Path]:
    root = Path(tempfile.mkdtemp(prefix="kaipi-proto-"))
    smoke.make_repo(root)
    os.environ[f"{provider_env}_BASE_URL"] = url + path
    os.environ[f"{provider_env}_API_KEY"] = "mock-key"
    # the preset decides which variable the key comes from, and for a gateway that is the
    # vendor's own (MOONSHOT_API_KEY for kimi-anthropic), not one named after the preset
    preset = providers.BUILTIN.get(model.split("/")[0])
    if preset and preset.api_key_env:
        os.environ[preset.api_key_env] = "mock-key"
    os.environ["KAIPI_MODEL"] = model
    s = core.Session(root, new=True)
    tally = smoke.Tally(s._build(model))
    s._provider = tally
    s._cheap = tally
    return s, tally, root


PROTOCOLS = [
    ("claude-opus-5", "ANTHROPIC", ""),
    ("openai/gpt-5.6-terra", "OPENAI", "/v1"),
    ("deepseek/deepseek-v4-flash", "DEEPSEEK", "/v1"),
    ("gemini/gemini-3.7-flash", "GEMINI", "/v1beta"),
]


@pytest.mark.parametrize("model,env,path", PROTOCOLS)
def test_retry_sends_the_original_request_over_every_protocol(
    endpoint: tuple[mockapi.MockServer, str], model: str, env: str, path: str
) -> None:
    srv, url = endpoint

    class Answers(mockapi.Brain):
        def act(self, turn: mockapi.Turn) -> dict[str, Any]:
            return {"text": f"ANSWER-{len(srv.api.requests)}"}

    srv.api.brain = Answers()
    s, _, _ = session_on(url, model, env, path)
    s.rename("protocol retry")
    original, _ = core.run_input(s, "original question")
    first = srv.api.requests[-1]["body"]
    replacement, _ = s.retry()
    assert replacement != original and s.log.state.nodes[replacement].parent_id is None
    assert srv.api.requests[-1]["body"] == first
    assert graph.trunk(s.log.state) == replacement


@pytest.mark.parametrize("model,env,path", PROTOCOLS)
def test_changed_prefix_replays_only_valid_reasoning(
    endpoint: tuple[mockapi.MockServer, str], model: str, env: str, path: str
) -> None:
    srv, url = endpoint

    class CompactBrain(mockapi.Brain):
        def act(self, turn: mockapi.Turn) -> dict[str, Any]:
            if turn.last_user_text.startswith("<transcript>"):
                return {"text": '{"goal":"brief summary","progress":"done","next":"none"}'}
            if not turn.commands_this_turn:
                return {"command": "echo result"}
            return {"text": "finished"}

    srv.api.brain = CompactBrain()
    s, tally, _ = session_on(url, model, env, path)
    s.rename("prefix changes")
    n1, _ = core.run_input(s, "first question")
    n2, _ = core.run_input(s, "second question")
    original = s.log.state.nodes[n2].model_dump_json()
    s.go(n1)
    s.compact()
    s.go(n2)
    core.run_input(s, "after summary")
    assert "brief summary" in str(srv.api.requests[-1]["body"])
    s.compact("undo")
    core.run_input(s, "after undo")
    wire = str(srv.api.requests[-1]["body"])
    assert "first question" in wire and "brief summary" not in wire
    assert s.log.state.nodes[n2].model_dump_json() == original
    assert ledger.report(s.log.state, s.pricing).usage == tally.usage


def test_a_long_tool_loop_does_not_break_the_next_turn_cache(endpoint) -> None:  # type: ignore[no-untyped-def]
    """A turn with many sequential bash calls adds far more than 20 cache positions. It stays
    safe because kaipi always marks the lineage end, which sits one position after the
    previous turn's last request - inside the lookback window however long the loop was."""
    srv, url = endpoint

    class LoopBrain(mockapi.Brain):
        def act(self, turn: mockapi.Turn) -> dict[str, Any]:
            n = len(turn.commands_this_turn)
            if "LOOP" in turn.last_user_text and n < 14:
                return {"command": f"echo step {n}"}
            if n < 1:
                return {"command": "echo hi"}
            return {"text": f"done after {n} commands"}

    srv.api.brain = LoopBrain()
    s, tally, root = session_on(url, "claude-opus-5", "ANTHROPIC", path="")
    os.chdir(root)

    reads: list[tuple[int, int]] = []
    prev_ctx = 0
    for prompt in ["first", "LOOP many steps", "after the loop"]:
        first = len(tally.replies)
        cli.run_input(s, prompt, lambda k, t: None)
        reads.append((tally.replies[first].usage.cache_read, prev_ctx))
        prev_ctx = s.log.state.nodes[s.leaf or ""].context_tokens

    loop_requests = len(tally.turns) if tally.turns else 0
    assert loop_requests >= 0  # (turns is only populated by smoke.turn; not used here)
    read_after_loop, ctx_of_loop_turn = reads[2]
    assert ctx_of_loop_turn > 500, "the loop turn should have built a large context"
    # everything except the final assistant message, which no earlier request ever carried
    assert read_after_loop >= ctx_of_loop_turn * 0.9, (
        f"only {read_after_loop} of {ctx_of_loop_turn} was read back: the long loop pushed the "
        "previous turn out of the cache lookback window"
    )


@pytest.mark.parametrize(
    ("model", "env", "path"),
    [
        ("kimi-anthropic/kimi-k3[1m]", "KIMI_ANTHROPIC", ""),
        ("glm-anthropic/glm-5.2[1m]", "GLM_ANTHROPIC", ""),
        ("deepseek-anthropic/deepseek-v4-pro", "DEEPSEEK_ANTHROPIC", ""),
        ("opencode-anthropic/claude-opus-5", "OPENCODE_ANTHROPIC", ""),
    ],
)
def test_anthropic_compatible_gateways(
    endpoint: tuple[mockapi.MockServer, str],
    model: str,
    env: str,
    path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `*-anthropic` presets must send kaipi's cache breakpoints but omit the
    preserved-thinking parameters, which only Anthropic itself understands."""
    srv, url = endpoint
    headers_seen: list[dict[str, str]] = []
    original = srv.api.anthropic

    def capture(body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        headers_seen.append(headers)
        return original(body, headers)

    monkeypatch.setattr(srv.api, "anthropic", capture)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-token")
    s, tally, root = session_on(url, model, env, path)
    os.chdir(root)
    cli.run_input(s, "Inspect app.py and tell me the bug.", lambda k, t: None)
    assert headers_seen[0]["authorization"] == "Bearer mock-key"
    if "x-api-key" in headers_seen[0]:  # older SDKs emit this too
        assert headers_seen[0]["x-api-key"] == "mock-key"

    body = srv.api.requests[0]["body"]
    assert "thinking" not in body, "a compat gateway must not be sent thinking.block_binding"
    marked = [
        m
        for m in body["messages"]
        if isinstance(m.get("content"), list) and "cache_control" in m["content"][-1]
    ]
    assert marked, "cache breakpoints are still useful on a compat gateway"
    # Not the server-side `bash_20250124`: a gateway has never heard of it, hands the model
    # no tool at all, and the model answers "I will look into that" and stops - which is
    # exactly what a Moonshot session did before this was fixed.
    tool = body["tools"][0]
    assert "type" not in tool, "a gateway gets an ordinary custom tool, not Anthropic's builtin"
    assert tool["name"] == "bash" and tool["description"]
    assert tool["input_schema"]["properties"]["command"]["type"] == "string"
    assert s.log.state.nodes[s.leaf or ""].usage.output > 0


def test_oversized_tool_output_is_truncated_before_it_is_frozen(endpoint) -> None:  # type: ignore[no-untyped-def]
    """The only automatic compression kaipi does. It has to happen before the payload freezes,
    or the node keeps a megabyte of build log forever."""
    srv, url = endpoint

    class NoisyBrain(mockapi.Brain):
        def act(self, turn: mockapi.Turn) -> dict[str, Any]:
            if not turn.commands_this_turn:
                return {"command": "python3 -c \"print('x' * 200000)\""}
            return {"text": "that was a lot of output"}

    srv.api.brain = NoisyBrain()
    s, tally, root = session_on(url, "claude-opus-5", "ANTHROPIC", path="")
    os.chdir(root)
    cli.run_input(s, "run the noisy thing", lambda k, t: None)

    node = s.log.state.nodes[s.leaf or ""]
    results = [
        b
        for m in node.payload
        if isinstance(m.get("content"), list)
        for b in m["content"]
        if b.get("type") == "tool_result"
    ]
    assert results, "the tool result should be in the frozen payload"
    body = str(results[0]["content"])
    assert len(body) <= 17_000, f"tool output was frozen at {len(body)} chars, untruncated"
    assert "omitted" in body and body.startswith("x" * 100)


def test_an_interrupted_turn_is_discarded_but_still_billed(endpoint) -> None:  # type: ignore[no-untyped-def]
    """Interrupting leaves an aborted node: out of every future context, still on the bill,
    and the cursor back on its parent so the next input opens a sibling (§8)."""
    srv, url = endpoint
    s, tally, root = session_on(url, "claude-opus-5", "ANTHROPIC", path="")
    os.chdir(root)
    cli.run_input(s, "first, which completes", lambda k, t: None)
    good = s.leaf
    spent_before = ledger.total_cost(s.log.state, s.pricing)

    real = tally.complete
    calls = {"n": 0}

    def one_then_stop(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] > 1:  # the model answered once; the user hits Esc during step two
            raise KeyboardInterrupt
        return real(*a, **k)

    # something worth grafting, off to the side, so the staged edge is a real one
    root = next(iter(s.log.state.nodes))
    s.leaf = root
    side, _ = cli.run_input(s, "a look from the root", lambda k, t: None, explore=True)
    s.leaf = good

    tally.complete = one_then_stop
    staged = [ReferenceEdge(src_id=side, dst_id="", depth="leaf")]
    s.pending = list(staged)
    with pytest.raises(agent.Interrupted) as caught:
        cli.run_input(s, "second, which the user stops", lambda k, t: None)

    st = s.log.state
    dead = st.nodes[caught.value.node_id]
    assert s.pending == staged, "the grafts the user staged come back with them"
    assert dead.status == "aborted" and not dead.completed
    assert dead.payload, "what the model produced is kept, for the user to look at"
    assert dead.usage.output > 0, "the tokens it burned were really spent"
    assert ledger.total_cost(st, s.pricing) > spent_before, "an aborted turn is still billed"
    assert graph.trunk(st) == good, "the trunk falls back to the last completed node"
    assert s.leaf == good, "the cursor sits on the parent: the next input is a sibling"

    # and none of it reaches the model again
    ctx = context.build(st, s.leaf, [], "third")
    assert not any(dead.id in str(m) for m in ctx.messages)
    assert all(m not in ctx.messages for m in dead.payload)

    tally.complete = real  # the model is fine again; the user simply retries
    nid = cli.run_input(s, "third, a fresh sibling", lambda k, t: None)[0]
    assert s.log.state.nodes[nid].parent_id == good


@pytest.mark.parametrize("model,env,path", PROTOCOLS)
def test_stream_publishes_only_user_facing_text(
    endpoint: tuple[mockapi.MockServer, str], model: str, env: str, path: str
) -> None:
    srv, url = endpoint

    class Answer(mockapi.Brain):
        def act(self, turn: mockapi.Turn) -> dict[str, Any]:
            return {"text": "你好 **kaipi**"}

    srv.api.brain = Answer()
    s, tally, _ = session_on(url, model, env, path)
    s._provider = tally.inner
    s.rename("stream")
    seen: list[core.Event] = []
    nid, _ = core.run_input(s, "question", seen.append)
    answer = context.final_answer(s.log.state.nodes[nid])
    assert answer == "你好 **kaipi**"
    assert "".join(e.text for e in seen if e.kind == "text_delta") == answer
    assert [e.text for e in seen if e.kind == "text"] == [answer]
    assert seen[-1].kind == "completed"
    assert s.log.state.nodes[nid].usage.output > 0


@pytest.mark.parametrize("index,send_text", [(i, False) for i in range(4)] + [(2, True)])
def test_stop_closes_the_connection_before_headers_or_between_chunks(
    endpoint: tuple[mockapi.MockServer, str],
    monkeypatch: pytest.MonkeyPatch,
    index: int,
    send_text: bool,
) -> None:
    import threading

    pending, closed, visible = threading.Event(), threading.Event(), threading.Event()

    def stall(handler: mockapi.Handler) -> None:
        handler.rfile.read(int(handler.headers["Content-Length"]))
        if send_text:
            handler._stream(
                [{"choices": [{"delta": {"content": "part"}}], "usage": {"completion_tokens": 3}}]
            )
        pending.set()
        handler.connection.settimeout(4)
        if not handler.connection.recv(1):
            closed.set()

    monkeypatch.setattr(mockapi.Handler, "do_POST", stall)
    _, url = endpoint
    s, tally, root = session_on(url, *PROTOCOLS[index])
    s._provider = tally.inner
    seen: list[core.Event] = []

    def receive(event: core.Event) -> None:
        seen.append(event)
        if event.kind == "text_delta":
            visible.set()

    worker = s.start("stop me", receive)
    assert pending.wait(3)
    if send_text:
        assert visible.wait(2)
    s.stop()
    worker.join(1)
    assert not worker.is_alive() and closed.wait(1)
    assert not any(e.kind in ("cmd", "completed", "text", "wait") for e in seen)
    assert seen[-1].kind == "aborted" and not seen[-1].text
    restored = core.Session(root, resume=s.log.path.stem)
    node = restored.log.state.nodes[seen[-1].node_id]
    assert node.status == "aborted" and restored.leaf is None
    assert context.final_answer(node) == ("part" if send_text else "")
    assert node.usage.output == (3 if send_text else 0)


def test_split_tool_and_interrupted_stream_do_not_replay_commands(
    endpoint: tuple[mockapi.MockServer, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = []

    def handle(handler: mockapi.Handler) -> None:
        attempts.append(handler.rfile.read(int(handler.headers["Content-Length"])))
        if len(attempts) == 1:
            handler._send({}, 503)
            return
        call = {"id": "c1", "index": 0, "function": {"name": "bash", "arguments": '{"comm'}}
        tail = {"index": 0, "function": {"arguments": 'and":"echo ok >> runs"}'}}
        chunks: list[dict[str, Any]] = [
            {"choices": [{"delta": {"tool_calls": [part]}}]} for part in (call, tail)
        ]
        if len(attempts) == 2:
            chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]})
        else:
            chunks.insert(0, {"choices": [{"delta": {"content": "unfinished"}}]})
        handler._stream(chunks)

    monkeypatch.setattr(mockapi.Handler, "do_POST", handle)
    _, url = endpoint
    s, tally, root = session_on(url, *PROTOCOLS[2])
    s._provider = tally.inner
    events: list[core.Event] = []
    with pytest.raises(agent.Failed):
        core.run_input(s, "run once", events.append)
    assert [e.kind for e in events].count("wait") == 1
    assert len(attempts) == 3 and attempts[0] == attempts[1]
    assert (root / "runs").read_text() == "ok\n"
    assert events[-1].kind == "aborted" and s.leaf is None
    assert "unfinished" not in str(s.inspect_context("next").messages)


@pytest.mark.parametrize("error", ["unknown parameter stream_options", "upstream rejected request"])
def test_stream_options_rejected_by_legacy_gateway(
    error: str,
    endpoint: tuple[mockapi.MockServer, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    requests = []

    def handle(handler: mockapi.Handler) -> None:
        body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        requests.append(body)
        if body.get("stream"):
            handler._send({"error": error}, 400)
        else:
            handler._send(
                {"choices": [{"message": {"content": "legacy reply"}, "finish_reason": "stop"}]}
            )

    monkeypatch.setattr(mockapi.Handler, "do_POST", handle)
    _, url = endpoint
    s, tally, _ = session_on(url, *PROTOCOLS[2])
    s._provider = tally.inner
    s.rename("compat")
    if error.startswith("upstream"):
        with pytest.raises(agent.Failed):
            core.run_input(s, "question")
        assert len(requests) == 1
        return
    cli.run_input(s, "question")
    assert len(requests) == 2 and "stream_options" not in requests[-1]
    assert capsys.readouterr().out.count("legacy reply") == 1


def test_anthropic_rejects_unclosed_tool_json(
    endpoint: tuple[mockapi.MockServer, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = mockapi.sse_events

    def truncated(msg: dict[str, Any]) -> list[str]:
        # The SDK can recover the command string even when the object never closed.
        import json

        events = original(msg)
        for i, line in enumerate(events):
            if '"partial_json"' in line:
                header, data = line.split("data: ")
                packet = json.loads(data)
                packet["delta"]["partial_json"] = packet["delta"]["partial_json"][:-1]
                events[i] = header + "data: " + json.dumps(packet) + "\n\n"
        return events

    monkeypatch.setattr(mockapi, "sse_events", truncated)
    monkeypatch.setattr(agent, "run_bash", lambda *a, **kw: pytest.fail("ran truncated call"))
    _, url = endpoint
    s, tally, _ = session_on(url, *PROTOCOLS[0])
    s._provider = tally.inner
    with pytest.raises(agent.Failed):
        core.run_input(s, "Check the project")
    assert s.retry_node().usage.input_uncached + s.retry_node().usage.cache_write > 0


@pytest.mark.parametrize("reason", ["error", "unknown"])
def test_chat_finish_error_is_not_a_completed_turn(
    endpoint: tuple[mockapi.MockServer, str], monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    def handle(handler: mockapi.Handler) -> None:
        handler.rfile.read(int(handler.headers["Content-Length"]))
        handler._stream(
            [
                {"choices": [{"delta": {"content": "half a sentence"}}]},
                {"choices": [{"finish_reason": reason, "delta": {}}]},
            ]
        )

    monkeypatch.setattr(mockapi.Handler, "do_POST", handle)
    _, url = endpoint
    s, tally, _ = session_on(url, *PROTOCOLS[2])
    s._provider = tally.inner
    s.rename("failure")
    seen: list[core.Event] = []
    with pytest.raises(agent.Failed):
        core.run_input(s, "ask", seen.append)
    assert seen[-1].kind == "aborted" and s.leaf is None
    assert "half a sentence" not in str(s.inspect_context("next").messages)


def test_stop_does_not_wait_for_dns(
    endpoint: tuple[mockapi.MockServer, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    started, release = threading.Event(), threading.Event()

    def resolve(*args: object, **kwargs: object) -> None:
        started.set()
        release.wait(5)
        raise socket.gaierror("offline")

    _, url = endpoint
    s, tally, _ = session_on(url.replace("127.0.0.1", "localhost"), *PROTOCOLS[2])
    s._provider = tally.inner
    seen: list[core.Event] = []
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    worker = s.start("ask", seen.append)
    try:
        assert started.wait(3)
        s.stop()
        worker.join(1)
        assert not worker.is_alive() and seen[-1].kind == "aborted"
    finally:
        release.set()
        worker.join(3)


def test_tool_steps_share_one_connection_even_inside_an_event_loop(
    endpoint: tuple[mockapi.MockServer, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    connections = []

    def handle(handler: mockapi.Handler) -> None:
        handler.rfile.read(int(handler.headers["Content-Length"]))
        connections.append(handler.client_address)
        if len(connections) == 1:
            call = {"id": "c1", "function": {"name": "bash", "arguments": '{"command":"true"}'}}
            choice = {"message": {"tool_calls": [call]}, "finish_reason": "tool_calls"}
        else:
            choice = {"message": {"content": "done"}, "finish_reason": "stop"}
        handler._send({"choices": [choice]})

    monkeypatch.setattr(mockapi.Handler, "protocol_version", "HTTP/1.1")
    monkeypatch.setattr(mockapi.Handler, "do_POST", handle)
    _, url = endpoint
    s, tally, _ = session_on(url, *PROTOCOLS[2])
    s._provider = tally.inner
    s.rename("pool")

    async def run() -> None:
        core.run_input(s, "ask")

    asyncio.run(run())
    assert len(connections) == 2 and connections[0] == connections[1]
