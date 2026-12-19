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

    real = tally.inner.complete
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

    tally.inner.complete = one_then_stop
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

    tally.inner.complete = real  # the model is fine again; the user simply retries
    nid = cli.run_input(s, "third, a fresh sibling", lambda k, t: None)[0]
    assert s.log.state.nodes[nid].parent_id == good
