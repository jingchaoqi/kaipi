from __future__ import annotations

import _thread
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest

from kaipi import agent, context, core, graph, guard, summarize
from kaipi.model import Message, ReferenceEdge, SummaryGenerated, Usage
from kaipi.providers import Reply
from kaipi.providers.openai_compat import from_openai, to_openai, usage_from
from kaipi.store import Log


class FakeProvider:
    """Scripted replies; records every request so tests can inspect cache points."""

    model = "fake"

    def __init__(self, script: list[Reply]) -> None:
        self.script = list(script)
        self.requests: list[tuple[list[Message], list[int]]] = []

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        self.requests.append(([dict(m) for m in messages], list(cache_points)))
        return self.script.pop(0)

    def count_tokens(self, text: str) -> int:
        return len(text) // 4


def text(t: str, stop: str = "end_turn", tokens: int = 50) -> Reply:
    return Reply(
        content=[{"type": "text", "text": t}],
        stop_reason=stop,
        usage=Usage(input_uncached=tokens, output=5),
    )


def call(tid: str, cmd: str, tokens: int = 50) -> Reply:
    return Reply(
        content=[
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "tool_use", "id": tid, "name": "bash", "input": {"command": cmd}},
        ],
        stop_reason="tool_use",
        usage=Usage(input_uncached=tokens, cache_read=10, output=5),
    )


def test_turn_with_tool_calls_is_one_node(log: Log, tmp_path: Path) -> None:
    p = FakeProvider([call("t1", "echo hi"), text("done", tokens=80)])
    nid = agent.run_turn(log, p, None, [], "say hi", exploration=False, cwd=tmp_path)
    n = log.state.nodes[nid]
    assert n.completed and n.status == "live"
    assert [m["role"] for m in n.payload] == ["user", "assistant", "user", "assistant"]
    assert "hi" in n.payload[2]["content"][0]["content"]
    assert n.payload[1]["content"][0]["type"] == "thinking"  # replayed verbatim later
    assert n.usage == Usage(input_uncached=130, cache_read=10, output=10)
    assert n.context_tokens == 80 + 5
    assert context.tool_calls(n) == [("t1", "echo hi")]
    # second request carried the whole first step
    assert len(p.requests[1][0]) == 3


def test_child_turn_replays_lineage_with_cache_points(log: Log, tmp_path: Path) -> None:
    p = FakeProvider([text("a"), text("b"), text("c")])
    root = agent.run_turn(log, p, None, [], "one", exploration=False, cwd=tmp_path)
    agent.run_turn(log, p, root, [], "two", exploration=False, cwd=tmp_path)
    agent.run_turn(log, p, root, [], "three", exploration=True, cwd=tmp_path)
    msgs, points = p.requests[2]
    assert msgs[:2] == log.state.nodes[root].payload
    assert points == [1]  # root is both the fork point and the lineage end
    assert msgs[2]["content"][0]["text"] == context.GUARD_TEXT  # read-only, not the release
    assert graph.fork_point(log.state, graph.trunk(log.state) or "") == root


def test_graft_edges_are_recorded_and_snapshotted(log: Log, tmp_path: Path) -> None:
    p = FakeProvider([text("a"), text("b", tokens=30), text("c", tokens=99)])
    root = agent.run_turn(log, p, None, [], "one", exploration=False, cwd=tmp_path)
    side = agent.run_turn(log, p, root, [], "side", exploration=True, cwd=tmp_path)
    e = ReferenceEdge(src_id=side, dst_id="?", depth="leaf")
    dst = agent.run_turn(log, p, root, [e], "merge", exploration=False, cwd=tmp_path)
    n = log.state.nodes[dst]
    assert log.state.edges_into(dst)[0].src_id == side
    assert n.grafts[0].src_id == side and "side" in n.grafts[0].text
    assert n.payload[0]["content"][0]["text"].startswith(context.GRAFT_TAG)


def test_truncate_keeps_head_and_tail() -> None:
    s = agent.truncate("a" * 100 + "b" * 100, limit=50)
    assert s.startswith("a" * 25) and s.endswith("b" * 25) and "omitted" in s


@pytest.mark.parametrize("exit_code", [0, 7])
@pytest.mark.parametrize(
    "command, expected",
    [
        (r"printf '12345678901234567890123456\202'", "12345678901234567890123456�"),
        (r"printf '\202' >&2", "\n�"),
        (r"printf '\202'; printf '\377' >&2", "�\n�"),
        ("printf 'English 中文\\n'", "English 中文\n"),
        ("printf 'English 中文\\n' >&2", "\nEnglish 中文\n"),
    ],
)
def test_run_bash_decodes_output(
    tmp_path: Path, command: str, expected: str, exit_code: int
) -> None:
    suffix = f"\n[exit {exit_code}]" if exit_code else ""
    assert agent.run_bash(f"{command}; exit {exit_code}", tmp_path) == expected + suffix


@pytest.mark.parametrize("reason", ["timeout", "stop"])
def test_invalid_output_preserves_command_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    stop = threading.Event()
    timer = threading.Timer(0.2, stop.set)
    killed: list[subprocess.Popen[str]] = []
    kill = agent._kill

    def record_kill(process: subprocess.Popen[str]) -> None:
        killed.append(process)
        kill(process)

    monkeypatch.setattr(agent, "_kill", record_kill)
    if reason == "stop":
        timer.start()
    try:
        out = agent.run_bash(
            r"printf 'out\202'; printf 'err\377' >&2; sleep 30 & wait",
            tmp_path,
            timeout=1,
            stop=stop if reason == "stop" else None,
        )
        note = "stopped by the user" if reason == "stop" else "command timed out after 1s"
        assert out == f"out�\nerr�\n[kaipi: {note}]"
        assert len(killed) == 1 and killed[0].poll() is not None
        processes = subprocess.check_output(["ps", "-A", "-o", "pgid=,stat="], text=True)
        assert not any(
            row.split()[0] == str(killed[0].pid) and not row.split()[1].startswith("Z")
            for row in processes.splitlines()
        ), "command processes survived cancellation"
    finally:
        timer.cancel()
        if timer.ident is not None:
            timer.join()


def test_invalid_output_is_still_redacted_and_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "sk-output-regression-0123456789"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    out = agent.run_bash(
        rf"printf '\202{secret}'; printf '%020000d' 0; printf '{secret}\377' >&2",
        tmp_path,
    )
    assert secret not in out
    assert out.startswith("�[kaipi: API key redacted]")
    assert out.endswith("[kaipi: API key redacted]�")
    assert "chars omitted]" in out
    assert len(out) < agent.MAX_TOOL_OUTPUT + 100


def test_core_completes_and_reloads_history_after_invalid_command_output(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    s.rename("output decoding")  # title generation is unrelated to this regression
    command = r"printf '12345678901234567890123456\202'; printf '中文\377' >&2"
    expected = "12345678901234567890123456�\n中文�"
    provider = FakeProvider([call("t1", command), text("完成"), text("继续完成")])
    s._provider = provider
    events: list[core.Event] = []
    nid, _ = core.run_input(s, "执行命令", events.append)
    assert not s.busy and events[-1].kind == "completed"
    assert not any(ev.kind in ("aborted", "error") for ev in events)
    assert ("out", expected) in [(ev.kind, ev.text) for ev in events]
    assert provider.requests[1][0][-1]["content"][0]["content"] == expected

    restored = core.Session(tmp_path, resume=s.log.path.stem)
    node = restored.log.state.nodes[nid]
    assert restored.leaf == nid and node.completed and node.status == "live"
    assert node.payload == s.log.state.nodes[nid].payload
    assert node.payload[2]["content"][0]["content"] == expected
    assert context.final_answer(node) == "完成"
    restored._provider = provider
    child, _ = core.run_input(restored, "继续")
    assert restored.log.state.nodes[child].parent_id == nid
    assert provider.requests[2][0][:4] == node.payload


def test_max_steps_and_refusal(log: Log, tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []
    p = FakeProvider([call("t1", "true"), call("t2", "true"), call("t3", "true")])
    agent.run_turn(
        log,
        p,
        None,
        [],
        "loop",
        exploration=False,
        cwd=tmp_path,
        max_steps=2,
        hook=lambda k, t: seen.append((k, t)),
    )
    assert ("stop", "max_steps") in seen
    p2 = FakeProvider([text("no", stop="refusal")])
    agent.run_turn(
        log,
        p2,
        None,
        [],
        "x",
        exploration=False,
        cwd=tmp_path,
        hook=lambda k, t: seen.append((k, t)),
    )
    assert ("stop", "refusal") in seen


def test_snapshots_work_without_a_configured_git_identity(
    log: Log, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git commit-tree` refuses to run where no user.email is set, which would leave every
    snapshot unpinned and rewind broken. kaipi signs its own snapshots."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "nonexistent"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "nonexistent"))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "a.txt").write_text("one")

    tree = guard.snapshot(tmp_path)
    assert tree
    guard.keep(tmp_path, "s/n", tree)
    pinned = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", "refs/kaipi/s/n"], cwd=tmp_path, capture_output=True
    )
    assert pinned.returncode == 0, "the snapshot was not pinned, so gc could prune it"


def test_a_stop_prevents_the_commands_of_the_reply_it_arrived_during(
    log: Log, tmp_path: Path
) -> None:
    """The dangerous case: the stop lands while the model is answering. Its reply already
    contains commands, and none of them may run."""
    marker = tmp_path / "must-not-exist.txt"
    stop = threading.Event()

    class StopsWhileAnswering:
        model = "fake"

        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            stop.set()  # the user hits Esc while this reply is being produced
            return Reply(
                content=[
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "bash",
                        "input": {"command": f"touch {marker}"},
                    }
                ],
                stop_reason="tool_use",
                usage=Usage(output=1),
            )

        def count_tokens(self, text: str) -> int:
            return 1

    with pytest.raises(agent.Interrupted):
        agent.run_turn(
            log, StopsWhileAnswering(), None, [], "go", exploration=False, cwd=tmp_path, stop=stop
        )
    assert not marker.exists(), "a command from the stopped reply was executed anyway"


def test_a_stopped_command_does_not_outlive_the_turn(log: Log, tmp_path: Path) -> None:
    """Ctrl-C must not leave the command running: it is in its own process group, so
    nothing else would ever kill it."""
    pidfile = tmp_path / "pid"
    stop = threading.Event()

    class CtrlCDuringTheCommand:
        model = "fake"

        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            return Reply(
                content=[
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "bash",
                        "input": {
                            "command": f"sleep 30 >/dev/null 2>&1 & echo $$ > {pidfile}; wait"
                        },
                    }
                ],
                stop_reason="tool_use",
                usage=Usage(output=1),
            )

        def count_tokens(self, text: str) -> int:
            return 1

    def interrupt() -> None:
        while not pidfile.exists():
            time.sleep(0.05)
        time.sleep(0.2)
        _thread.interrupt_main()

    threading.Thread(target=interrupt, daemon=True).start()
    with pytest.raises(agent.Interrupted):
        agent.run_turn(
            log, CtrlCDuringTheCommand(), None, [], "go", exploration=False, cwd=tmp_path, stop=stop
        )
    pid = int(pidfile.read_text().strip())
    try:
        deadline = time.monotonic() + 2
        while True:
            # Containers may not reap orphaned zombies. They cannot execute; check
            # every member's state instead of treating killpg(pid, 0) as liveness.
            processes = subprocess.check_output(["ps", "-A", "-o", "pgid=,stat="], text=True)
            running = [
                row
                for row in processes.splitlines()
                if row.split()[0] == str(pid) and not row.split()[1].startswith("Z")
            ]
            if not running or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        assert not running, f"command processes survived the stop: {running}"
    finally:
        # A failing assertion must not leave the test's command running either.
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_a_rate_limit_is_waited_out_not_lost(log: Log, tmp_path: Path) -> None:
    """3 requests a minute is a real entry-tier limit, and one turn is several requests in
    as many seconds. Hitting it must cost a wait, not the turn."""
    from kaipi.providers import RateLimited

    said: list[str] = []

    class LimitedTwice:
        model = "fake"
        calls = 0

        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            self.calls += 1
            if self.calls <= 2:
                raise RateLimited("max RPM: 3", retry_after=0.05)
            return Reply(
                content=[{"type": "text", "text": "done"}],
                stop_reason="end_turn",
                usage=Usage(output=1),
            )

        def count_tokens(self, text: str) -> int:
            return 1

    p = LimitedTwice()
    nid = agent.run_turn(
        log,
        p,
        None,
        [],
        "go",
        exploration=False,
        cwd=tmp_path,
        hook=lambda k, t: said.append(k),
    )
    assert p.calls == 3, "it retried rather than giving up"
    assert log.state.nodes[nid].completed, "and the turn finished normally"
    assert said.count("wait") == 2, "each wait is announced, or it looks like a hang"
    assert said.count("phase") == 3, "each retry must leave the waiting-to-retry phase"


def test_a_rate_limit_wait_is_interruptible(log: Log, tmp_path: Path) -> None:
    """Waiting 60 seconds for a vendor is exactly when a user reaches for Esc."""
    from kaipi.providers import RateLimited

    stop = threading.Event()

    class AlwaysLimited:
        model = "fake"

        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            stop.set()  # the user gives up while the first wait is running
            raise RateLimited("max RPM: 3", retry_after=30)

        def count_tokens(self, text: str) -> int:
            return 1

    start = time.monotonic()
    with pytest.raises(agent.Failed):
        agent.run_turn(
            log, AlwaysLimited(), None, [], "go", exploration=False, cwd=tmp_path, stop=stop
        )
    assert time.monotonic() - start < 5, "it waited out the full retry-after despite the stop"


def test_a_provider_that_refuses_ends_the_turn_without_taking_the_session(
    log: Log, tmp_path: Path
) -> None:
    """A 401, a dead network, an expired key: the turn is over, but the tokens it already
    burned are on the bill and the session survives to be told about it."""

    class Refuses:
        model = "fake"
        calls = 0

        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            self.calls += 1
            if self.calls == 1:
                return Reply(
                    content=[
                        {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "ls"}}
                    ],
                    stop_reason="tool_use",
                    usage=Usage(output=7),
                )
            raise RuntimeError("upstream said no\nwith a second line nobody needs")

        def count_tokens(self, text: str) -> int:
            return 1

    with pytest.raises(agent.Failed) as caught:
        agent.run_turn(log, Refuses(), None, [], "go", exploration=False, cwd=tmp_path)
    assert "upstream said no" in str(caught.value)
    assert "\n" not in str(caught.value), "one line, not a traceback"
    dead = next(n for n in log.state.nodes.values() if n.status == "aborted")
    assert dead.usage.output == 7, "what it burned before failing is still billed"


def _git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "i",
        ],
        cwd=path,
        check=True,
    )


def test_guard_warns_when_exploration_dirties_tree(log: Log, tmp_path: Path) -> None:
    _git_repo(tmp_path)
    seen: list[str] = []
    p = FakeProvider([call("t1", "echo x > new.txt"), text("oops")])
    nid = agent.run_turn(
        log,
        p,
        None,
        [],
        "explore",
        exploration=True,
        cwd=tmp_path,
        hook=lambda k, t: seen.append(k),
    )
    assert "guard" in seen
    node = log.state.nodes[nid]
    assert guard.WARNING in str(node.payload)  # the model is told, in the turn itself
    assert node.guard_dirty  # and the fact is recorded, so no caller has to grep for it
    assert log.state.nodes[nid].paths == ["new.txt"]  # recorded even on an exploration
    guard.reset(tmp_path)
    assert not (tmp_path / "new.txt").exists()


def test_guard_silent_on_trunk(log: Log, tmp_path: Path) -> None:
    _git_repo(tmp_path)
    seen: list[str] = []
    p = FakeProvider([call("t1", "echo x > new.txt"), text("fine")])
    nid = agent.run_turn(
        log, p, None, [], "write", exploration=False, cwd=tmp_path, hook=lambda k, t: seen.append(k)
    )
    assert "guard" not in seen
    assert not log.state.nodes[nid].guard_dirty


def test_summary_is_generated_once(log: Log, tmp_path: Path) -> None:
    p = FakeProvider([text("a"), text("b"), text("SUMMARY TEXT")])
    root = agent.run_turn(log, p, None, [], "one", exploration=False, cwd=tmp_path)
    side = agent.run_turn(log, p, root, [], "side", exploration=True, cwd=tmp_path)
    assert summarize.ensure_summary(log, p, side, root) == "SUMMARY TEXT"
    assert summarize.ensure_summary(log, p, side, root) == "SUMMARY TEXT"  # no second call
    assert p.script == []
    assert "one" not in p.requests[2][0][0]["content"][0]["text"]  # LCA excluded from path


def test_graft_summaries_are_reused_only_for_the_same_path(log: Log, tree: dict[str, str]) -> None:
    source = tree["a1"]
    edge = ReferenceEdge(src_id=source, dst_id="")
    log.append(SummaryGenerated(node_id=source, summary="unknown path", usage=Usage(output=9)))
    old = log.path.read_bytes()
    p = FakeProvider([text("short summary"), text("long summary")])
    assert summarize.ensure_summary(log, p, source, tree["a"]) == "short summary"
    assert "go a\n" not in p.requests[0][0][0]["content"][0]["text"]
    assert "(no summary available)" in context.render_graft(log.state, edge, tree["b"]).text
    assert summarize.ensure_summary(log, p, source, tree["b"]) == "long summary"
    assert "go a\n" in p.requests[1][0][0]["content"][0]["text"]
    log = Log(log.path)
    assert summarize.ensure_summary(log, p, source, tree["root"]) == "long summary"
    assert summarize.ensure_summary(log, p, source, tree["a"]) == "short summary"
    assert "short summary" in context.render_graft(log.state, edge, tree["a"]).text
    assert log.path.read_bytes().startswith(old) and len(log.state.summaries) == 3


def test_openai_conversion_roundtrip() -> None:
    msgs: list[Message] = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "s"},
                {"type": "tool_use", "id": "c1", "name": "bash", "input": {"command": "ls"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "a.py"}],
        },
    ]
    out = to_openai("SYS", msgs)
    assert [m["role"] for m in out] == ["system", "user", "assistant", "tool"]
    assert out[2]["tool_calls"][0]["function"]["arguments"] == '{"command": "ls"}'
    assert "thinking" not in str(out)
    content, stop = from_openai(
        {
            "finish_reason": "tool_calls",
            "message": {
                "content": None,
                "tool_calls": [
                    {"id": "c2", "function": {"name": "bash", "arguments": '{"command":"pwd"}'}}
                ],
            },
        }
    )
    assert stop == "tool_use" and content[0]["input"] == {"command": "pwd"}
    u = usage_from(
        {
            "prompt_tokens": 100,
            "completion_tokens": 7,
            "prompt_tokens_details": {"cached_tokens": 60},
        }
    )
    assert u == Usage(input_uncached=40, cache_read=60, output=7)


def test_anthropic_request_shape() -> None:
    import os

    from kaipi.providers.anthropic import AnthropicProvider

    os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
    p = AnthropicProvider("claude-opus-5")
    msgs: list[Message] = [
        {"role": "user", "content": [{"type": "text", "text": "a"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "b"}]},
        {"role": "user", "content": [{"type": "text", "text": "c"}]},
    ]
    body = p._request("SYS", msgs, [0])
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    marked = [i for i, m in enumerate(body["messages"]) if "cache_control" in m["content"][-1]]
    assert marked == [0, 2]
    assert msgs[0]["content"][0].get("cache_control") is None  # never mutates the payload
    assert body["thinking"]["block_binding"]["prefix_mismatch_behavior"] == "drop_block"
    assert body["tools"] == [{"type": "bash_20250124", "name": "bash"}]


def test_rewind_restores_only_agent_touched_files(log: Log, tmp_path: Path) -> None:

    _git_repo(tmp_path)
    (tmp_path / "mine.txt").write_text("user v1")
    p = FakeProvider(
        [
            call("t1", "printf one > a.txt"),
            text("made a"),
            call("t2", "printf two > a.txt; mkdir -p sub; printf c > sub/c.txt"),
            text("changed a, made c"),
        ]
    )
    n1 = agent.run_turn(log, p, None, [], "make a", exploration=False, cwd=tmp_path)
    (tmp_path / "mine.txt").write_text("user v2")  # a manual edit between turns
    n2 = agent.run_turn(log, p, n1, [], "change", exploration=False, cwd=tmp_path)
    st = log.state
    assert st.nodes[n1].paths == ["a.txt"] and st.nodes[n1].tree
    assert st.nodes[n2].paths == ["a.txt", "sub/c.txt"]
    assert core.rewind_paths(st, n1) == ["a.txt", "sub/c.txt"]
    assert core.rewind_paths(st, n2) == []
    restored = core.rewind_code(st, tmp_path, n1)
    assert restored == ["a.txt", "sub/c.txt"]
    assert (tmp_path / "a.txt").read_text() == "one"
    assert not (tmp_path / "sub" / "c.txt").exists()
    assert (tmp_path / "mine.txt").read_text() == "user v2"  # never touched by the agent

    def ref(name: str) -> int:
        return subprocess.run(
            ["git", "rev-parse", "--verify", "-q", name], cwd=tmp_path, capture_output=True
        ).returncode

    assert ref("refs/kaipi/undo") == 0  # pre-rewind state pinned for an undo
    assert ref(f"refs/kaipi/s/{n1}") == 0  # every node tree survives git gc (per session)
    assert (tmp_path / ".kaipi" / "index").exists()  # kaipi's private index, not the user's


def test_rewind_literal_git_paths_survive_reload(log: Log, tmp_path: Path) -> None:
    _git_repo(tmp_path)
    path = tmp_path / "计划 [1].md"
    path.write_text("before")
    extra = tmp_path / '新增\n"备注".txt'
    p = FakeProvider(
        [
            text("ready"),
            call("t1", f"echo after > '{path.name}'; touch '{extra.name}'"),
            text("done"),
        ]
    )
    target = agent.run_turn(log, p, None, [], "one", exploration=False, cwd=tmp_path)
    agent.run_turn(log, p, target, [], "two", exploration=False, cwd=tmp_path)
    assert extra.exists() and path.read_text() != "before"
    st = Log(log.path).state
    assert core.rewind_paths(st, target) == sorted([path.name, extra.name])
    core.rewind_code(st, tmp_path, target)
    assert path.read_text() == "before" and not extra.exists()


def test_guard_notices_a_commit_on_an_exploration(log: Log, tmp_path: Path) -> None:
    _git_repo(tmp_path)
    seen: list[str] = []
    p = FakeProvider(
        [
            call("t1", "git -c user.email=t@t -c user.name=t commit -q --allow-empty -m wip"),
            text("x"),
        ]
    )
    agent.run_turn(
        log,
        p,
        None,
        [],
        "explore",
        exploration=True,
        cwd=tmp_path,
        hook=lambda k, t: seen.append(k),
    )
    assert "guard" in seen  # the tree is identical, but HEAD moved


def test_rewind_from_a_subdirectory_restores_at_the_repo_root(log: Log, tmp_path: Path) -> None:

    _git_repo(tmp_path)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "f.txt").write_text("v0")
    p = FakeProvider(
        [call("t1", "printf v1 > f.txt"), text("a"), call("t2", "printf v2 > f.txt"), text("b")]
    )
    n1 = agent.run_turn(log, p, None, [], "one", exploration=False, cwd=sub)
    n2 = agent.run_turn(log, p, n1, [], "two", exploration=False, cwd=sub)
    assert log.state.nodes[n2].paths == ["sub/f.txt"]  # repo-root relative
    core.rewind_code(log.state, sub, n1)
    assert (sub / "f.txt").read_text() == "v1"
    assert not (sub / "sub").exists()  # no stray sub/sub/f.txt


def test_restore_refuses_a_missing_snapshot(tmp_path: Path) -> None:
    _git_repo(tmp_path)
    (tmp_path / "keep.txt").write_text("k")
    with pytest.raises(ValueError):
        guard.restore(tmp_path, "0" * 40, ["keep.txt"])
    assert (tmp_path / "keep.txt").exists()
