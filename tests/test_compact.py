from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from kaipi import (
    agent,
    cli,
    command_ui,
    compact,
    configuration,
    context,
    core,
    graph,
    history,
    ledger,
    settings,
    views,
)
from kaipi.i18n import tr
from kaipi.model import Message, ReferenceEdge
from kaipi.providers import Reply
from kaipi.store import Log
from tests.conftest import Builder
from tests.test_agent import FakeProvider, call, text
from tests.test_command_ui import primary_screen, terminal


def handoff(goal: str, stop: str = "end_turn", tokens: int = 50) -> Reply:
    body = json.dumps({"goal": goal, "progress": "done", "next": "none"})
    return text(body, stop, tokens)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> core.Session:
    monkeypatch.setenv("KAIPI_MODEL", "fake")
    s = core.Session(tmp_path, new=True, app_instructions="private app prompt")
    s.pricing.models["fake"] = ledger.Price(context=4000, input=2, output=5)
    s.rename("test")
    return s


def test_compact_n5_only_replaces_its_own_path_and_round_trips(session: core.Session) -> None:
    b = Builder(session.log)
    n1 = b.node(None, "ROOT")
    n2 = b.node(n1, "COMMON")
    n3 = b.node(n2, "OTHER")
    n4 = b.node(n3, "STAGED")
    n5 = b.node(n2, "SIDE", tool=("t1", "pwd", "/project"), notice=context.GUARD_TEXT)
    session.pin(n4)
    session.go(n5)
    session.stage([ReferenceEdge(src_id=n4, dst_id="", depth="leaf")])
    before, cursor = session.log.path.read_bytes(), session.cursor_path.read_bytes()
    original, nodes = session.inspect_context("next"), session.log.state.nodes
    session._provider = p = FakeProvider([handoff("handoff")])
    assert session.compact().active == 1
    assert (
        session.log.path.read_bytes().startswith(before)
        and session.cursor_path.read_bytes() == cursor
    )
    assert session.log.state.nodes == nodes and session.leaf == n5
    body = str(p.requests[0])
    assert all(x in body for x in ["ROOT", "COMMON", "SIDE", "pwd", "/project"])
    assert not any(x in body for x in ["OTHER", "STAGED", "private app prompt", "kaipi:guard"])
    ctx = session.inspect_context("next")
    assert ctx.checkpoint == 1 and ctx.cache_points == [0]
    assert "handoff" in str(ctx.messages[0]) and context.GUARD_TEXT in str(ctx.messages[0])
    assert ctx.messages[1:] == original.messages[original.payload_start :]
    assert ctx.system == original.system
    assert json.loads(session.export_context("next").read_text()) == {
        "system": ctx.system,
        "messages": ctx.messages,
    }
    assert "handoff" in "\n".join(views.cmd_raw(session))
    usage = next(row for row in views.cmd_status(session) if row.lstrip().startswith(tr("上下文")))
    assert tr("已压缩") in usage and "S1" not in usage
    resumed = core.Session(session.cwd)
    assert resumed.inspect_context("next") == ctx
    restored = []
    history.replay(resumed, lambda _, q: restored.append(q), lambda *_: None)
    assert restored == ["ROOT", "COMMON", "SIDE"]
    resumed.stage([])
    resumed.go(n4)
    assert resumed.checkpoints().active == 0 and "handoff" not in str(resumed.inspect_context(""))
    resumed.go(n2)
    assert "COMMON" in str(resumed.inspect_context(""))
    resumed.pin(n5)
    assert context.RELEASE_TEXT in str(resumed.inspect_context("next").messages[-1])
    assert len(p.requests) == 1


def test_undo_in_layers_and_disable_only_one_branch(session: core.Session) -> None:
    b = Builder(session.log)
    n1 = b.node(None, "ROOT" * 200)
    session.pin(n1)
    session._provider = p = FakeProvider([handoff("first"), handoff("second")])
    assert session.compact().active == 1
    n2 = b.node(n1, "BRANCH" * 100)
    sibling = b.node(n1, "SIBLING")
    session.pin(n2)
    first = session.inspect_context("next")
    assert session.compact().active == 2
    assert "first" in str(p.requests[1]) and "ROOT" not in str(p.requests[1])
    second = session.inspect_context("next")
    assert session.compact("off").active == 0
    assert "ROOT" in str(session.inspect_context("next")) and "second" not in str(
        session.inspect_context("")
    )
    with pytest.raises(ValueError, match="暂停压缩"):
        session.compact()
    session.compact("on")
    assert session.inspect_context("next") == second
    session.compact("undo")
    assert session.inspect_context("next") == first
    session.compact("undo")
    with pytest.raises(ValueError, match="撤销"):
        session.compact("undo")
    assert not core.Session(session.cwd).compact("list").records
    session.go(sibling)
    assert session.checkpoints().active == 1 and "SIBLING" in str(session.inspect_context(""))
    assert len(p.requests) == 2


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_compact_menu_round_trip(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, lang: str
) -> None:
    settings.save({"language": lang})
    b = Builder(session.log)
    session.pin(b.node(None, "first " * 200, tokens=1200))
    session._provider = p = FakeProvider([handoff("first"), handoff("second")])

    def select(keys: str) -> str:
        with terminal(monkeypatch) as (pipe, stream):
            pipe.send_text(keys)
            assert command_ui.run(session, views.parse_slash("/compact"))
            assert tr("当前用量") in stream.getvalue()
            assert tr("当前用量") not in primary_screen(stream)
            assert "S1" not in stream.getvalue()
            return stream.getvalue()

    menu = select("\r")
    assert tr("压缩当前上下文") in menu and "1,200 / 4,000" in menu
    assert tr("撤销上一次压缩") not in menu and session.checkpoints().active == 1
    session.pin(b.node(session.leaf, "next " * 120))
    menu = select("\r")
    assert tr("再次压缩") in menu and tr("已节省约") in menu
    assert session.checkpoints().active == 2
    select("\x1b[B\x1b[B\x1b[A\r")
    assert session.checkpoints().active == 1
    menu = select("\x1b[B\x1b[B\r")
    assert tr("恢复全部原文") in menu and not session.checkpoints().enabled
    assert "first " * 200 in str(session.inspect_context(""))
    assert tr("重新启用压缩") in select("\r")
    assert session.checkpoints().active == 1 and len(p.requests) == 2


def test_compact_accepts_no_slash_arguments(session: core.Session) -> None:
    assert views.COMMANDS["compact"].usage("compact") == "/compact"
    for arg in ("list", "undo", "off", "on"):
        with pytest.raises(ValueError, match="不带参数"):
            cli.slash(session, views.parse_slash(f"/compact {arg}"))


def test_compact_plain_choice_requires_confirmation(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.pin(Builder(session.log).node(None, "question " * 100))
    session._provider = p = FakeProvider([handoff("first")])
    monkeypatch.setenv("KAIPI_PLAIN", "1")
    answers = iter([0, 1, 2])
    monkeypatch.setattr("typer.prompt", lambda *a, **kw: next(answers))
    command = views.parse_slash("/compact")
    cli.slash(session, command)
    assert not p.requests
    cli.slash(session, command)
    assert session.checkpoints().active
    cli.slash(session, command)
    assert not session.checkpoints().active and len(p.requests) == 1


def test_old_log_with_attachments_grafts_and_reasoning_restores_exactly(
    session: core.Session,
) -> None:
    old = (Path(__file__).parent / "fixtures/v0.1.2.jsonl").read_bytes()
    session.log.path.write_bytes(old)
    session = core.Session(session.cwd)
    before = session.inspect_context("next")
    session._provider = p = FakeProvider([handoff("简短摘要")])
    session.compact()
    request = str(p.requests)
    assert "已冻结的摘要" in request and "附件正文" in request
    assert not any(x in request for x in ["frozen thought", "iVBOR", "JVBER", "中断的输出"])
    session.compact("off")
    assert core.Session(session.cwd).inspect_context("next") == before
    session.compact("on")
    session.compact("undo")
    assert core.Session(session.cwd).inspect_context("next") == before
    assert session.log.path.read_bytes().startswith(old)


def test_auto_keeps_recent_turn_and_is_scoped_to_new_child(session: core.Session) -> None:
    b = Builder(session.log)
    old = b.node(None, "old " * 2900)
    recent = b.node(old, "recent", tool=("t1", "pwd", "/recent"), tokens=3480)
    session.pin(recent)
    session._provider = p = FakeProvider(
        [handoff("brief"), text("answer"), handoff("brief2"), text("again")]
    )
    assert "\033[33m" in views.status(session, 400)
    events: list[core.Event] = []
    child, _ = core.run_input(session, "question", events.append, explore=True)
    assert "recent" not in str(p.requests[0]) and "question" not in str(p.requests[0])
    sent, marks = p.requests[1]
    assert "brief" in str(sent[0]) and "old " not in str(sent)
    assert sent[1:-1] == session.log.state.nodes[recent].payload
    assert context.GUARD_TEXT in str(sent[-1]) and marks == [0, len(sent) - 2]
    assert any(e.kind == "compacted" for e in events)
    assert session.checkpoints().records[1].through == old
    assert (
        graph.trunk(session.log.state) == recent and ledger.trunk_burden(session.log.state) == 3480
    )
    assert session.state()["burden"] == 55 and "\033[33m" not in views.status(session, 400)
    assert session.log.state.nodes[child].checkpoint == 1
    replacement, _ = session.retry()
    assert session.log.state.nodes[replacement].parent_id == recent
    assert "answer" not in str(p.requests[2:]) and "brief2" in str(p.requests[-1])
    assert session.compact("undo").active == 0
    assert "old " in str(session.inspect_context("")) and "answer" not in str(
        session.inspect_context("").messages
    )
    session.go(child)
    assert session.checkpoints().active == 1


@pytest.mark.parametrize(
    "reply",
    [
        text(""),
        text("OK"),
        text('{"goal":"a","progress":" ","next":"b"}'),
        handoff("partial", "max_tokens"),
        handoff("x" * 300),
        call("x", "touch BAD"),
    ],
)
def test_rejected_summary_is_billed_but_never_used(session: core.Session, reply: Reply) -> None:
    session.pin(Builder(session.log).node(None, "original" * 12))
    session._provider = FakeProvider([reply])
    before, report = session.inspect_context(""), ledger.report(session.log.state, session.pricing)
    with pytest.raises(ValueError, match="原上下文"):
        session.compact()
    st = Log(session.log.path).state
    assert not st.compactions and not session.busy and not (session.cwd / "BAD").exists()
    assert session.inspect_context("") == before
    after = ledger.report(st, session.pricing)
    assert after.usage == report.usage + reply.usage
    assert after.total_cost == pytest.approx(
        report.total_cost + session.pricing.price("fake").cost(reply.usage)
    )


def test_auto_failure_falls_back_only_if_safe_and_cancel_is_billed(session: core.Session) -> None:
    n = Builder(session.log).node(None, "safe" * 300, tokens=3460)
    session.pin(n)
    session._provider = p = FakeProvider([text("", "refusal"), text("ok"), text("", "refusal")])
    core.run_input(session, "fits")
    assert "safe" in str(p.requests[-1])
    session.go(n)
    with pytest.raises(agent.Failed, match="/compact"):
        core.run_input(session, "太长" * 180)
    assert session.leaf == n and session.can_retry and len(p.requests) == 3
    assert not session.checkpoints().records

    class Cancel(FakeProvider):
        def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
            assert system == compact.PROMPT and session.busy
            with pytest.raises(core.BusyError):
                session.go(n)
            session.stop()
            return super().complete(system, messages, cache_points)

    session._provider = cancelled = Cancel([handoff("ignored", tokens=99)])
    with pytest.raises(agent.Interrupted):
        session.retry()
    assert session.log.state.summaries[-1][1].context == 99
    assert not session.checkpoints().records and not session.busy and len(cancelled.requests) == 1


def test_preflight_respects_config_and_unknown_models(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text("\x1b[B\x1b[B\x1b[D\x1b")
        configuration.config()
    assert not settings.auto_compact()
    session.pin(Builder(session.log).node(None, "question", tokens=3500))
    session._provider = p = FakeProvider([text("ok")])
    with pytest.raises(agent.Failed, match="空间不足"):
        core.run_input(session, "新" * 200)
    assert session.can_retry and not p.requests
    session.pricing.models["fake"].context = 0
    session.retry()
    assert len(p.requests) == 1 and "新" * 200 in str(p.requests)


def test_oversized_input_and_graft_are_not_sent_or_dropped(session: core.Session) -> None:
    b = Builder(session.log)
    main = b.node(None, "main")
    other = b.node(main, "OTHER" * 3000)
    session.pin(main)
    edge = ReferenceEdge(src_id=other, dst_id="", depth="leaf")
    session.stage([edge])
    session._provider = p = FakeProvider([])
    with pytest.raises(agent.Failed, match="空间不足"):
        core.run_input(session, "question")
    dead = session.retry_node()
    assert dead.grafts and "OTHER" in dead.grafts[0].text
    assert not p.requests and session.pending == [edge]
    session.stage([])
    with pytest.raises(agent.Failed, match="空间不足"):
        core.run_input(session, "x" * 20000)
    assert not p.requests and "x" * 20000 in str(session.retry_node().payload)


def test_tool_results_shortened_only_in_request_keep_pairs_and_raw_output(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = "result" * 2800
    monkeypatch.setattr(agent, "run_bash", lambda *a, **kw: result)
    session._provider = p = FakeProvider([call("t1", "cmd"), call("t2", "cmd"), text("done")])
    child, _ = core.run_input(session, "do it")
    assert len(p.requests) == 3
    assert p.requests[1][0] == p.requests[2][0][:3]
    for i in [2, 4]:
        entry = p.requests[-1][0][i]["content"][0]
        assert entry["tool_use_id"] == f"t{i // 2}" and "omitted" in entry["content"]
    node = Log(session.log.path).state.nodes[child]
    assert context.tool_outputs(node, ["t1", "t2"]) == [("t1", result), ("t2", result)]
    assert result in str(session.inspect_context(""))


def test_stop_before_manual_summary_and_busy_guard(session: core.Session) -> None:
    session.pin(Builder(session.log).node(None, "old" * 100))
    session._provider = p = FakeProvider([])
    stop = threading.Event()
    stop.set()
    with pytest.raises(ValueError, match="取消"):
        session.compact(stop=stop)
    assert not p.requests and not session.busy
    session.claim()
    try:
        with pytest.raises(core.BusyError):
            session.compact()
    finally:
        session.idle.set()


def test_unsigned_tool_step_can_compact_without_touching_the_turn(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.pin(Builder(session.log).node(None, "history" * 800))
    step = call("t1", "print logs", tokens=3000)
    step.content = step.content[1:]  # A tool call with no bound reasoning.
    output = "log " * 700
    monkeypatch.setattr(agent, "run_bash", lambda *a, **kw: output)
    session._provider = p = FakeProvider([step, handoff("brief"), text("done")])
    node, _ = core.run_input(session, "latest")
    assert "latest" not in str(p.requests[1]) and "log " not in str(p.requests[1])
    assert "brief" in str(p.requests[2][0][0])
    assert p.requests[2][0][1:] == session.log.state.nodes[node].payload[:-1]
    assert context.tool_outputs(session.log.state.nodes[node], ["t1"]) == [("t1", output)]
    assert session.log.state.nodes[node].checkpoint == 1


def test_large_optional_graft_summary_falls_back_before_network(session: core.Session) -> None:
    b = Builder(session.log)
    main = b.node(None, "main")
    branch = b.node(main, "branch-only material" * 1200)
    child = b.node(branch, "short conclusion")
    session.pin(main)
    session.stage([ReferenceEdge(src_id=child, dst_id="")])
    session._cheap = session._provider = p = FakeProvider([text("done")])
    events: list[core.Event] = []
    node, _ = core.run_input(session, "apply", events.append)
    assert len(p.requests) == 1 and "branch-only material" not in str(p.requests)
    assert session.log.state.nodes[node].grafts[0].depth == "leaf"
    assert any(e.kind == "summary_failed" for e in events)


def test_auto_uses_output_limit_and_disabled_path_has_no_calls(session: core.Session) -> None:
    class WithReserve(FakeProvider):
        max_output_tokens = 1000

    session.pin(Builder(session.log).node(None, "body" * 500, tokens=3050))
    session._provider = p = WithReserve([handoff("short"), text("answer")])
    session.compact("off")
    with pytest.raises(agent.Failed, match="空间不足"):
        core.run_input(session, "work")
    assert not p.requests
    session.compact("on")
    session.retry()
    assert session.checkpoints().active and len(p.requests) == 2


def test_capacity_estimate_includes_binary_attachments(session: core.Session) -> None:
    from kaipi.attachments import Input

    session._provider = p = FakeProvider([])
    message = context.input_message("[image1][file1]")
    for kind in ("image", "document"):
        message["content"].append({"type": kind, "source": {"data": "AA=="}})
    with pytest.raises(agent.Failed, match="空间不足"):
        core.run_input(session, Input.from_blocks(message))
    assert not p.requests and session.retry_node().payload == [message]
