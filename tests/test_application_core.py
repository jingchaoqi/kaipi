"""The product's interfaces are adapters, never alternative session implementations."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock

import pytest

from kaipi import agent, context, core, summarize, views
from kaipi.model import Message, Node, NodeAborted, NodeCreated, NodeRestored, ReferenceEdge, Usage
from kaipi.providers import Reply
from kaipi.store import Log
from tests.conftest import Builder
from tests.test_cli import Echo


def test_core_runs_without_importing_any_interface(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from kaipi import core
s = core.Session(Path(sys.argv[1]), new=True)
s.rename('headless session')
assert core.Session(s.cwd, resume=s.log.path.stem).log.state.name == 'headless session'
assert not {'kaipi.cli', 'kaipi.tui', 'kaipi.views', 'kaipi.configuration',
            'typer', 'prompt_toolkit'} & sys.modules.keys()
""",
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert not result.stdout


def test_core_and_cli_apply_the_same_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core.Session, "_build", lambda *_: Echo())
    results = []
    for surface in ("core", "cli"):
        s = core.Session(tmp_path / surface, new=True)
        b = Builder(s.log)
        root = b.node(None, "root")
        s.leaf = b.node(root, "second")
        s.save()
        previous = s.log.path
        if surface == "core":
            s.go("N1")
            s.graft("N2", "leaf", [])
            s.rename("shared conversation")
        else:
            views.cmd_go(s, "N1")
            views.cmd_graft(s, "N2", "leaf", [])
            views.cmd_rename(s, "shared conversation")
        restored = core.Session(s.cwd, resume=previous.stem)
        results.append(
            (
                restored.leaf,
                restored.pending,
                restored.log.state.name,
                restored.log.state.trunk_pin,
                restored.inspect_context("next"),
            )
        )
        before = previous.read_bytes()
        s.new()
        s.resume(previous.stem)
        assert s.log.path == previous and previous.read_bytes() == before
        assert s.leaf == root and s.pending == restored.pending
    assert results[0] == results[1]


def test_each_session_keeps_its_own_cursor_and_grafts(tmp_path: Path) -> None:
    a = core.Session(tmp_path, new=True)
    b = Builder(a.log)
    root = b.node(None, "root")
    main = b.node(root, "main", tool=("t1", "printf result", "result"))
    side = b.node(root, "explore")
    extra = b.node(root, "extra")
    a.pin(main)
    a.go(side)
    first = a.log.path
    # The v0.5.0 cursor stored one position and allowed duplicate sources.
    a.pending = [
        ReferenceEdge(src_id=main, dst_id="", depth="leaf", include_tool_outputs=["t1"]),
        ReferenceEdge(src_id=main, dst_id="", depth="branch"),
    ]
    a.cursor_path.write_text(
        core.Cursor(session=first.name, leaf=side, pending=a.pending).model_dump_json(
            exclude_unset=True
        )
    )
    other = core.Session(tmp_path, new=True)
    second = other.log.path
    root2 = Builder(other.log).node(None, "another session")
    other.go(root2)
    other.resume(first.stem)
    assert other.leaf == side and other.pending == a.pending
    assert other.inspect_context("next") == a.inspect_context("next")
    other.resume(second.stem)
    assert other.leaf == root2 and not other.pending
    reopened = core.Session(tmp_path, resume=first.stem)
    assert reopened.leaf == side and reopened.pending == a.pending
    reopened._provider = Echo()
    with pytest.raises(ValueError, match="N2"):
        reopened.graft("2", "leaf", [])
    reopened.graft(extra, "leaf", [])
    assert reopened.pending[:-1] == a.pending
    reopened.ungraft("N2")
    assert [e.src_id for e in reopened.pending] == [extra]


def test_retry_preserves_repeated_grafts_from_v050(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.pin(root)
    s.pending = [ReferenceEdge(src_id=side, dst_id="", depth="leaf")] * 2
    expected = s.inspect_context("question").grafts
    stop = threading.Event()
    stop.set()
    with pytest.raises(agent.Interrupted):
        core.run_input(s, "question", stop=stop)

    restored = core.Session(tmp_path)
    restored._provider = Echo()
    nid, _ = restored.retry()
    assert restored.log.state.nodes[nid].grafts == expected
    assert not restored.pending


def test_independent_writers_cannot_append_from_stale_state(tmp_path: Path) -> None:
    a = core.Session(tmp_path, new=True)
    b = core.Session(tmp_path)
    a.rename("first")
    before = a.log.path.read_bytes()
    with pytest.raises(core.BusyError):
        b.rename("stale")
    assert a.log.path.read_bytes() == before
    fresh = core.Session(tmp_path)
    fresh.rename("second")
    assert [ev.seq for ev in Log(a.log.path).events] == [0, 1, 2]


def test_process_exit_releases_workspace_writer(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    script = """
from pathlib import Path
from kaipi.core import Session
s = Session(Path.cwd())
s.claim()
print("locked", flush=True)
input()
"""
    with subprocess.Popen(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as child:
        try:
            assert child.stdout and child.stdout.readline() == b"locked\n"
            with pytest.raises(core.BusyError):
                s.rename("conflict")
            with pytest.raises(core.BusyError):
                core.Session(tmp_path, new=True)  # must not clean up the writer's empty log
        finally:
            child.kill()
    s.rename("recovered")
    assert core.Session(tmp_path).log.state.name == "recovered"


def test_independent_cursor_writes_detect_stale_grafts(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.go(root)
    stale = core.Session(tmp_path)
    s.stage([ReferenceEdge(src_id=side, dst_id="")])
    with pytest.raises(core.BusyError):
        stale.save()
    stale.close()
    assert core.Session(tmp_path).pending == s.pending
    assert stale.resume(s.log.path.stem) and stale.pending == s.pending
    assert not stale.resume(s.log.path.stem)


def test_stale_client_can_reload_or_leave_without_overwriting(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    stale = core.Session(tmp_path)
    s._provider = s._cheap = Echo()
    nid, _ = core.run_input(s, "from another client")
    before = s.log.path.read_bytes(), s.cursor_path.read_bytes()
    with pytest.raises(core.BusyError):
        stale.go(nid)
    stale.close()  # the empty log this client remembers is now in use
    assert (s.log.path.read_bytes(), s.cursor_path.read_bytes()) == before
    assert stale.resume(s.log.path.stem) and stale.leaf == nid
    s.rename("updated")
    s.new()
    assert stale.resume(s.log.path.stem) and stale.log.path == s.log.path


@pytest.mark.parametrize("outcome", ["completed", "exploration", "retry", "cancelled"])
def test_recover_turn_after_cursor_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    s = core.Session(tmp_path, new=True)
    s._provider = s._cheap = Echo()
    root, _ = core.run_input(s, "root")
    side, _ = core.run_input(s, "side", explore=True)
    s.go(root)
    s.graft(side, "leaf", [])
    if outcome in ("retry", "cancelled"):
        core.run_input(s, "original")
    before = s.cursor_path.read_bytes()
    stop = threading.Event()
    if outcome == "cancelled":
        stop.set()
    with monkeypatch.context() as m:
        m.setattr(core, "atomic_write", Mock(side_effect=OSError("full")))
        with pytest.raises(OSError, match="full"):
            core.run_input(
                s,
                "next",
                explore=outcome == "exploration",
                stop=stop,
                retry=outcome in ("retry", "cancelled"),
            )
    reopened = core.Session(tmp_path)
    assert reopened.cursor_path.read_bytes() == before
    assert (reopened.leaf, reopened.pending) == (s.leaf, s.pending)
    assert reopened.can_retry
    assert bool(reopened.pending) == (outcome == "cancelled")
    reopened.go(root)
    assert core.Session(tmp_path).leaf == root  # a later explicit move wins


@pytest.mark.parametrize("aborted", [False, True])
def test_discarded_nodes_are_not_navigation_or_restore_targets(
    tmp_path: Path, aborted: bool
) -> None:
    s = core.Session(tmp_path, new=True)
    root = Builder(s.log).node(None, "root")
    s.go(root)
    s.log.append(NodeCreated(id="dead", parent_id=root, model="fake"))
    if aborted:
        s.log.append(NodeAborted(id="dead", payload=[], usage=Usage()))
    before = s.log.path.read_bytes(), s.cursor_path.read_bytes()
    for cmd in ("/trunk pin N2", "/go N2", "/restore N2", "/archive N2"):
        with pytest.raises(ValueError, match="N2"):
            views.verb(s, views.parse_slash(cmd))
    assert (s.log.path.read_bytes(), s.cursor_path.read_bytes()) == before
    assert s.set_status(root, restore=False) == [root]
    with pytest.raises(ValueError, match="N1"):
        s.pin(root)
    assert s.set_status(root, restore=True) == [root]
    assert s.pin(root) == root


def test_missing_tool_outputs_reject_the_whole_selection(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    s._provider = Echo()
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side", tool=("t1", "echo ok", "result"))
    s.go(root)
    s.graft(b.node(root, "other"), "leaf", [])
    before = s.cursor_path.read_bytes(), list(s.pending)
    tools = ["t1", "missing"]
    with pytest.raises(ValueError, match="missing"):
        s.preview(side, tools)
    with pytest.raises(ValueError, match="missing"):
        s.graft(side, "branch", tools)
    with pytest.raises(ValueError, match="missing"):
        s.stage([ReferenceEdge(src_id="N2", dst_id="", include_tool_outputs=tools)])
    assert (s.cursor_path.read_bytes(), s.pending) == before


@pytest.mark.parametrize("reply", ["text", "tool"])
def test_core_owns_busy_stop_and_persistence(tmp_path: Path, reply: str) -> None:
    entered, release = threading.Event(), threading.Event()

    class Blocked(Echo):
        def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
            entered.set()
            assert release.wait(5)
            if reply == "text":
                return Reply(
                    content=[{"type": "text", "text": "late answer"}],
                    stop_reason="end_turn",
                    usage=Usage(output=5),
                )
            return Reply(
                content=[
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "bash",
                        "input": {"command": "touch must-not-run"},
                    }
                ],
                stop_reason="tool_use",
                usage=Usage(input_uncached=100, output=5),
            )

    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    s.leaf = root
    side = b.node(root, "side finding")
    s.pin(root)
    s.stage([ReferenceEdge(src_id=side, dst_id="", depth="leaf")])
    s._provider = s._cheap = Blocked()
    events: list[core.Event] = []
    finished: list[bool] = []

    def emit(ev: core.Event) -> None:
        events.append(ev)
        if ev.kind == "aborted":
            finished.append(s.busy and Log(s.log.path).state.nodes[ev.node_id].status == "aborted")

    worker = s.start("work", emit)
    try:
        assert entered.wait(5), events
        before = s.log.path.read_bytes(), s.cursor_path.read_bytes()
        for action in (
            lambda: s.go("N1"),
            s.new,
            lambda: s.stage([]),
            lambda: s.rename("racing name"),
            lambda: core.run_input(s, "racing turn"),
        ):
            with pytest.raises(core.BusyError):
                action()
        other = core.Session(tmp_path, resume=s.log.path.stem)
        with pytest.raises(core.BusyError):
            other.rename("racing client")
        with pytest.raises(core.BusyError):
            other.start("racing turn", events.append)
        assert before == (s.log.path.read_bytes(), s.cursor_path.read_bytes())
        s.stop()
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and finished == [True]
    assert not (tmp_path / "must-not-run").exists()
    restored = core.Session(tmp_path, resume=s.log.path.stem)
    assert restored.leaf == root and restored.pending == s.pending and s.pending
    dead = next(reversed(restored.log.state.nodes.values()))
    assert dead.usage.output == 5 and restored.can_retry
    assert events[-1].kind == "aborted" and not any(ev.kind == "completed" for ev in events)
    if reply == "text":
        assert context.final_answer(dead) == "late answer"
        assert not any(ev.kind == "text" for ev in events)
        assert "late answer" not in str(restored.inspect_context("next").messages)
    assert all("\033" not in ev.text for ev in events)


def test_failure_before_node_creation_keeps_pending_grafts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.leaf = root
    edges = [ReferenceEdge(src_id=side, dst_id="", depth="leaf")]
    s.stage(edges)

    def fail(*_: object) -> Echo:
        raise ValueError("missing provider configuration")

    monkeypatch.setattr(s, "_build", fail)
    with pytest.raises(agent.Failed, match="missing provider"):
        core.run_input(s, "continue")
    restored = core.Session(tmp_path, resume=s.log.path.stem)
    assert not s.busy and restored.pending == edges and restored.leaf == root


def test_completed_event_is_emitted_after_save(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    s._provider = s._cheap = Echo()
    seen = []

    def emit(ev: core.Event) -> None:
        if ev.kind == "completed":
            resumed = core.Session(tmp_path, resume=s.log.path.stem)
            seen.append((resumed.leaf, s.busy, resumed.log.state.nodes[ev.node_id].completed))

    node, _ = core.run_input(s, "hello", emit)
    assert seen == [(node, True, True)]
    assert not s.busy


@pytest.mark.parametrize("outcome", ["completed", "aborted", "error"])
def test_final_event_precedes_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    s = core.Session(tmp_path, new=True)
    s.rename("event ordering")
    s._provider = s._cheap = Echo()
    if outcome == "error":
        s._provider = None
        monkeypatch.setattr(s, "_build", Mock(side_effect=ValueError("missing provider")))
    entered, release, attempting = threading.Event(), threading.Event(), threading.Event()
    events: list[str] = []

    expected = "aborted" if outcome == "error" else outcome

    def emit(ev: core.Event) -> None:
        if ev.kind == "start" and outcome == "aborted":
            s.stop()
        if ev.kind == expected:
            entered.set()
            assert release.wait(5)
            # Reentrant callbacks may read the result, but cannot change the session.
            with pytest.raises(core.BusyError):
                s.new()
            events.append("first:" + ev.kind)

    def next_turn() -> None:
        attempting.set()
        core.run_input(s, "second", lambda ev: events.append("second:" + ev.kind))

    first = s.start("first", emit)
    second = threading.Thread(target=next_turn)
    try:
        assert entered.wait(5)
        assert s.busy and not s.idle.is_set()
        s._provider = Echo()
        second.start()
        assert attempting.wait(5)
        assert not events
    finally:
        release.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert events.index("first:" + expected) < events.index("second:start")
    assert events[-1] == "second:completed" and not s.busy


def test_staged_aliases_survive_reload_and_export(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.go(root)
    s._provider = Echo()
    preview = s.preview("N2", [])
    assert set(preview["sizes"]) == {"leaf", "leaf+summary", "branch"}
    edge = ReferenceEdge(src_id="N2", dst_id="", depth="leaf")
    s.stage([edge])
    assert edge.src_id == "N2"  # do not rewrite the caller's object
    saved = s.cursor_path.read_bytes()
    with pytest.raises(ValueError, match="missing"):
        s.stage([edge, ReferenceEdge(src_id="missing", dst_id="")])
    assert s.cursor_path.read_bytes() == saved and s.pending[0].src_id == side
    restored = core.Session(tmp_path, resume=s.log.path.stem)
    assert restored.pending[0].src_id == side
    assert restored.inspect_context("next") == s.inspect_context("next")
    assert "side" in restored.export_context("next").read_text()
    with pytest.raises(ValueError, match="N2"):
        restored.stage([edge, ReferenceEdge(src_id=side, dst_id="")])
    assert restored.cursor_path.read_bytes() == saved


def test_cursor_operations_save_once_and_queries_do_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.go(root)
    previous = s.log.path.stem
    save = Mock(wraps=s.save)
    monkeypatch.setattr(s, "save", save)
    s._provider = Echo()
    for action in (
        lambda: s.go(root),
        lambda: s.graft(side, "leaf", []),
        lambda: s.stage([]),
        lambda: s.set_status(side, restore=False),
        lambda: s.set_status(side, restore=True),
        lambda: s.pin(root),
        s.new,
        lambda: s.resume(previous),
    ):
        save.reset_mock()
        action()
        save.assert_called_once_with()
    save.reset_mock()
    s.rename("renamed")
    s.resume(previous)  # already here
    s.export_context("next")
    s.refresh_configuration()
    s.state()
    save.assert_not_called()
    assert core.Session(tmp_path).log.state.name == "renamed"


def test_state_keeps_one_snapshot_while_a_turn_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = core.Session(tmp_path, new=True)
    root = Builder(s.log).node(None, "root")
    s.go(root)
    s._provider = s._cheap = Echo()
    started, proceed, reading, release = [threading.Event() for _ in range(4)]
    original = context.user_input

    def emit(ev: core.Event) -> None:
        if ev.kind == "start":
            started.set()
            assert proceed.wait(5)

    def read_input(node: Node) -> str:
        if threading.current_thread().name == "snapshot-reader":
            reading.set()
            assert release.wait(5)
        return original(node)

    monkeypatch.setattr(context, "user_input", read_input)
    snapshots = []
    reader = threading.Thread(target=lambda: snapshots.append(s.state()), name="snapshot-reader")
    worker = s.start("next", emit)
    try:
        assert started.wait(5)
        reader.start()
        assert reading.wait(5)
        proceed.set()
        worker.join(5)
        assert not worker.is_alive()  # rendering the old snapshot must not hold the turn lock
    finally:
        proceed.set()
        release.set()
        worker.join(5)
        if reader.ident is not None:
            reader.join(5)
    snapshot = snapshots[0]
    assert snapshot["leaf"] == root
    assert {n["id"] for n in snapshot["nodes"]} == {root}
    assert s.leaf != root and len(s.state()["nodes"]) == 2


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
def test_summary_preparation_failure_preserves_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[BaseException]
) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root, side = b.node(None, "root"), b.node(None, "side")
    s.go(root)
    edges = [ReferenceEdge(src_id=side, dst_id="", depth="leaf+summary")]
    s.stage(edges)
    s._provider = s._cheap = Echo()
    original_summary = summarize.ensure_summary
    monkeypatch.setattr(summarize, "ensure_summary", Mock(side_effect=failure("interrupted")))

    def emit(ev: core.Event) -> None:
        if ev.kind == "summary_failed":
            raise RuntimeError("client callback failed before the turn")

    with pytest.raises(agent.Interrupted if failure is KeyboardInterrupt else agent.Failed):
        core.run_input(s, "next", emit)
    restored = core.Session(tmp_path)
    assert s.pending == restored.pending == edges and not s.busy
    assert s.leaf == restored.leaf == root and len(restored.log.state.nodes) == 3
    assert restored.can_retry
    monkeypatch.setattr(summarize, "ensure_summary", original_summary)
    core.run_input(s, "retry")
    assert s.pending == [] and s.log.state.nodes[s.leaf or ""].grafts[0].src_id == side


@pytest.mark.parametrize("operation", ["go", "stage", "new", "resume"])
@pytest.mark.parametrize("failure_point", ["fsync", "replace"])
def test_cursor_write_failure_keeps_previous_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, failure_point: str
) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root, side = b.node(None, "root"), b.node(None, "side")
    s.go(root)
    previous = s.log.path.stem
    s.new()
    other = s.log.path.stem
    s.resume(previous)
    s.go(root)
    before = s.log, s.leaf, s.pending, s.cursor_path.read_bytes()
    monkeypatch.setattr(os, failure_point, Mock(side_effect=OSError("write failed")))
    actions: dict[str, Callable[[], object]] = {
        "go": lambda: s.go(side),
        "stage": lambda: s.stage([ReferenceEdge(src_id=side, dst_id="", depth="leaf")]),
        "new": s.new,
        "resume": lambda: s.resume(other),
    }
    with pytest.raises(OSError, match="write failed"):
        actions[operation]()
    assert (s.log, s.leaf, s.pending, s.cursor_path.read_bytes()) == before
    assert not list(s.cursor_path.parent.glob(".cursor-*"))
    assert core.Session(tmp_path).leaf == root


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("broken", [b'{"session":', b"\xff"])
def test_corrupt_cursor_does_not_block_history_recovery(
    tmp_path: Path, resume: bool, broken: bytes
) -> None:
    s = core.Session(tmp_path, new=True)
    root = Builder(s.log).node(None, "root")
    s.go(root)
    history = s.log.path.read_bytes()
    s.cursor_path.write_bytes(broken)
    restored = core.Session(tmp_path, resume=s.log.path.stem if resume else None)
    assert restored.leaf == root and restored.log.path.read_bytes() == history
    backups = list(s.cursor_path.parent.glob("cursor.corrupt-*.json"))
    assert len(backups) == 1 and backups[0].read_bytes() == broken
    restored.save()
    assert core.Session(tmp_path).leaf == root and backups[0].read_bytes() == broken


@pytest.mark.parametrize("target", ["ancestor", "aborted", "tombstone"])
def test_stage_and_graft_reject_the_same_invalid_nodes(tmp_path: Path, target: str) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.go(root)
    s._provider = Echo()
    invalid = root
    if target != "ancestor":
        invalid = "invalid"
        s.log.append(NodeCreated(id=invalid, parent_id=root, model="fake"))
        if target == "aborted":
            s.log.append(NodeAborted(id=invalid, payload=[], usage=Usage()))
    valid = ReferenceEdge(src_id=side, dst_id="", depth="leaf")
    s.stage([valid])
    before = s.cursor_path.read_bytes()
    with pytest.raises(ValueError) as graft_error:
        s.graft(invalid, "leaf", [])
    with pytest.raises(ValueError) as stage_error:
        s.stage([valid, ReferenceEdge(src_id=invalid, dst_id="", depth="leaf")])
    assert str(graft_error.value) == str(stage_error.value)
    assert s.pending == [valid] and s.cursor_path.read_bytes() == before


def test_restore_requires_the_archived_ancestor_first(tmp_path: Path) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    parent = b.node(root, "middle")
    child = b.node(parent, "child")
    s.go(child)
    s.set_status(parent, restore=False)
    before = s.log.path.read_bytes(), s.cursor_path.read_bytes()
    with pytest.raises(ValueError, match="N2"):
        s.set_status(child, restore=True)
    assert (s.log.path.read_bytes(), s.cursor_path.read_bytes()) == before
    assert s.leaf == root

    # Old clients could restore just the child. Keep that branch recoverable.
    s.log.append(NodeRestored(ids=[child]))
    s = core.Session(tmp_path)
    assert s.log.state.nodes[child].status == "archived"
    s.set_status(parent, restore=True)
    s.go(child)
    assert "middle" in str(s.inspect_context("next").messages)


def test_failed_cursor_save_does_not_reactivate_an_archived_leaf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = core.Session(tmp_path, new=True)
    root = Builder(s.log).node(None, "root")
    s.go(root)
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("write failed")))
    with pytest.raises(OSError):
        s.set_status(root, restore=False)
    assert s.log.state.nodes[root].status == "archived"
    assert s.leaf is None and core.Session(tmp_path).leaf is None


@pytest.mark.parametrize("operation", ["go", "pin", "stage", "new", "resume"])
@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_cursor_commit_matches_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    error: type[BaseException],
    committed: bool,
) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(root, "side")
    s.go(root)
    previous = s.log.path.stem
    s.new()
    other = s.log.path.stem
    s.resume(previous)
    s.go(root)
    before = s.cursor_path.read_bytes()
    replace = os.replace

    def interrupted(src: str, dst: Path) -> None:
        if committed:
            replace(src, dst)
        raise error("interrupted commit")

    monkeypatch.setattr(os, "replace", interrupted)
    actions: dict[str, Callable[[], object]] = {
        "go": lambda: s.go(side),
        "pin": lambda: s.pin(side),
        "stage": lambda: s.stage([ReferenceEdge(src_id=side, dst_id="", depth="leaf")]),
        "new": s.new,
        "resume": lambda: s.resume(other),
    }
    with pytest.raises(error, match="interrupted commit"):
        actions[operation]()
    restored = core.Session(tmp_path)
    assert (s.log.path, s.leaf, s.pending) == (restored.log.path, restored.leaf, restored.pending)
    assert (s.cursor_path.read_bytes() != before) == committed
    assert not list(s.cursor_path.parent.glob(".cursor-*"))


@pytest.mark.parametrize("operation", ["go", "pin", "archive", "restore"])
def test_navigation_refuses_graft_conflicts_before_any_side_effect(
    tmp_path: Path, operation: str
) -> None:
    s = core.Session(tmp_path, new=True)
    b = Builder(s.log)
    root = b.node(None, "root")
    side = b.node(None, "side")
    s.go(root)
    if operation == "restore":
        s.set_status(root, restore=False)
        s.set_status(side, restore=False)
    s._provider = s._cheap = Echo()
    s.graft(side, "leaf", [])
    before = s.log.path.read_bytes(), s.cursor_path.read_bytes(), s.leaf, list(s.pending)
    actions: dict[str, Callable[[], object]] = {
        "go": lambda: s.go(side),
        "pin": lambda: s.pin(side),
        "archive": lambda: s.set_status(root, restore=False),
        "restore": lambda: s.set_status(side, restore=True),
    }
    with pytest.raises(ValueError, match="already in this lineage"):
        actions[operation]()
    assert (s.log.path.read_bytes(), s.cursor_path.read_bytes(), s.leaf, s.pending) == before
    core.run_input(s, "continue")
    assert not s.pending and s.log.state.nodes[s.leaf or ""].grafts[0].src_id == side
