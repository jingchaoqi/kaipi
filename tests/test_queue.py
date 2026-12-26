from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest
from prompt_toolkit.application import Application, run_in_terminal
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import FormattedText, fragment_list_to_text, to_formatted_text

from kaipi import attachments, command_ui, context, core, graph, ledger, tui
from kaipi.i18n import tr
from kaipi.model import Message
from kaipi.providers import Reply
from tests.conftest import Builder
from tests.test_cli import Echo
from tests.test_command_ui import terminal


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> core.Session:
    monkeypatch.setenv("TERM", "xterm-256color")
    s = core.Session(tmp_path, new=True)
    s._provider = s._cheap = Echo()
    s.leaf = Builder(s.log).node(None, "root")
    s.pricing.models["fake"] = ledger.Price(input=1, output=2)
    s.save()
    return s


async def until(check: Callable[[], bool]) -> None:
    async def wait() -> None:
        while not check():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout=3)


@pytest.mark.parametrize("split_input", [False, True])
def test_command_entered_during_failure_redraw_is_not_lost(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, split_input: bool
) -> None:
    class Offline(Echo):
        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            raise ConnectionError("offline")

    session._provider = Offline()
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)
        t.pending.append(tui.QueuedInput("A", {}))

        async def redraw(func: Callable[[], None]) -> None:
            await run_in_terminal(func)
            if t.paused and not t.running:
                if split_input:
                    pipe.send_text("/re")
                    asyncio.get_running_loop().call_later(0.1, lambda: pipe.send_text("try\r"))
                else:
                    pipe.send_text("/retry\r")
                    await until(lambda: t.session.app.is_done)

        monkeypatch.setattr(tui, "run_in_terminal", redraw)
        assert t.turn("T") == "/retry"
        assert t.paused and [i.text for i in t.pending] == ["A"]


@pytest.mark.parametrize("paused", [False, True])
def test_capacity_recall_attachments_and_original_up(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, paused: bool
) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("original snapshot")
    item = attachments.Attachment.read(source)
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)
        t.running = not paused
        t.paused = paused

        async def keys() -> None:
            task = asyncio.create_task(t.session.prompt_async())
            try:
                await until(lambda: t.session.app.is_running)
                pipe.send_text("A\rB\r")
                await until(lambda: len(t.pending) == 2)
                t.add_attachments([item])
                pipe.send_text("C\r")
                await until(lambda: len(t.pending) == 3)
                source.unlink()
                t.add_attachments([item])
                pipe.send_text("draft\r")
                await until(lambda: t.notice == tr(tui.QUEUE_FULL))
                assert t.session.default_buffer.text == "[file1]draft"
                assert t.attachments == {"[file1]": item}
                assert len(session.log.state.nodes) == 1, "queuing must not create nodes"
                pipe.send_text("x")
                await until(lambda: not t.notice)
                assert t.session.default_buffer.text == "[file1]draftx"
                pipe.send_text("\r")
                await until(lambda: t.notice == tr(tui.QUEUE_FULL))

                pipe.send_text("\x1b[A")
                await until(lambda: len(t.pending) == 2)
                assert t.session.default_buffer.text == "[file1]C"
                assert t.attachments == {"[file1]": item}
                t.add_attachments([item])
                assert "[file2]" in t.session.default_buffer.text
                assert item.raw() == b"original snapshot"
                pipe.send_text("\x1b[A")
                await until(lambda: len(t.pending) == 1)
                assert t.session.default_buffer.text == "B" and not t.attachments
                pipe.send_text("\x1b[A")
                await until(lambda: not t.pending)
                assert t.session.default_buffer.text == "A"
                pipe.send_text("\x1b[A")
                await until(lambda: t.session.default_buffer.text != "A")
                assert t.session.default_buffer.text == "[file1]C", "Up returns to input history"
            finally:
                t.session.app.exit(result="")
                await task

        asyncio.run(keys())


@pytest.mark.parametrize("language", ["zh", "en"])
def test_queue_previews_are_single_lines_and_commands_cannot_queue(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from kaipi import settings

    settings.save({"language": language})
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)
        t.running = True

        async def keys() -> None:
            task = asyncio.create_task(t.session.prompt_async())
            try:
                await until(lambda: t.session.app.is_running)
                pipe.send_text("/new\r")
                await until(lambda: bool(t.notice))
                assert not t.pending and t.session.default_buffer.text == "/new"
                pipe.send_text("\x15/explore question\r")
                await until(lambda: bool(t.pending))
                assert t.pending[0].text == "/explore question"
                t.pending.append(tui.QueuedInput("长行" * 200 + "\nsecond line", {}))
                rows = fragment_list_to_text(t.queue_rows()).splitlines()
                assert len(rows) == 3 and rows[-1].endswith("…")
                assert rows[0].strip() == tr("待发送 · 本轮结束后依次执行")
                assert "second line" not in rows[-1]
                # Queue recall takes precedence even when slash completion is open.
                pipe.send_text("/go \x1b[A")
                await until(lambda: len(t.pending) == 1)
                assert t.session.default_buffer.text.endswith("\nsecond line")
            finally:
                t.session.app.exit(result="")
                await task

        asyncio.run(keys())


@pytest.mark.parametrize("language", ["zh", "en"])
def test_queue_grows_above_the_editor_and_keeps_the_latest_preview(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    from kaipi import settings

    settings.save({"language": language})
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)
        app = t.session.app
        monkeypatch.setattr(app.output, "get_size", lambda: Size(rows=12, columns=90))

        async def check() -> None:
            drawn = asyncio.Event()
            app.after_render += lambda _: drawn.set()
            task = asyncio.create_task(t.session.prompt_async())

            async def draw() -> list[str]:
                drawn.clear()
                app.invalidate()
                await asyncio.wait_for(drawn.wait(), 3)
                screen = app.renderer.last_rendered_screen
                assert screen is not None
                # The layout grows upward, so compare absolute terminal rows.
                cursor = screen.get_cursor_position(t.session.layout.current_window)
                assert app.renderer.rows_above_layout + cursor.y == app.output.get_size().rows - 4
                return [
                    "".join(screen.data_buffer[y][x].char for x in range(90)).strip()
                    for y in range(cursor.y - 1)
                ]

            try:
                await until(lambda: app.is_running)
                app.renderer.report_absolute_cursor_row(8)
                assert await draw() == []  # No reserved rows after a completed answer.
                t.hook("text_delta", "line  \n" * 16 + "latest")
                await draw()
                await until(lambda: bool(t._preview))
                states = ((0, False), (1, False), (2, False), (3, False), (3, True), (0, True))
                for count, paused in states:
                    t.pending = [tui.QueuedInput(f"message {i}", {}) for i in range(count)]
                    t.paused = paused
                    rows = fragment_list_to_text(t.queue_rows())
                    expected_rows = ["latest", *(row.strip() for row in rows.splitlines())]
                    assert (await draw())[-len(expected_rows) :] == expected_rows
                    hint = fragment_list_to_text(to_formatted_text(t.toolbar()))
                    assert all(f"{n}/3" not in rows + hint for n in range(4))
                    if count:
                        expected = (
                            tr("待发送 · 已暂停") if paused else tr("待发送 · 本轮结束后依次执行")
                        )
                        assert rows.splitlines()[0].strip() == expected
                        assert len(rows.splitlines()) == count + 1
                    else:
                        assert not rows
                t.pending = [tui.QueuedInput("queued", {})] * 3
                pipe.send_text("/")
                await until(lambda: t.session.default_buffer.complete_state is not None)
                assert "latest" in await draw()
                monkeypatch.setattr(app.output, "get_size", lambda: Size(rows=9, columns=90))
                assert "/help" in (await draw())[0]
            finally:
                app.exit(result="")
                await task

        asyncio.run(check())


@pytest.mark.parametrize("source", ["clipboard", "path"])
@pytest.mark.parametrize("running", [False, True])
def test_backspace_cancels_deferred_enter(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, source: str, running: bool
) -> None:
    path = session.cwd / "notes.txt"
    path.write_text("private notes")
    item = attachments.Attachment.read(path)
    reads = 0

    def read(path: Path) -> attachments.Attachment:
        nonlocal reads
        reads += 1
        return item

    monkeypatch.setattr(attachments.Attachment, "read", read)
    monkeypatch.setattr(attachments, "clipboard", lambda: ([read(path)], ""))
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)
        t.running = running
        draft = f'"{path}"' if source == "path" else "draft"

        async def keys() -> None:
            task = asyncio.create_task(t.session.prompt_async())
            try:
                await until(lambda: t.session.app.is_running)
                paste = "" if source == "path" else "\x16"
                pipe.send_text(draft + paste + "\r\x7f")
                await until(lambda: task.done() or (bool(t.pending or t.notice) and not t._pasting))
                assert not task.done() and not t.session.app.is_done and not t.pending
                assert t.session.default_buffer.text == draft and not t.attachments
                assert reads <= 1
                assert t.notice == tr("已取消添加附件")
            finally:
                if t.session.app.is_running and not t.session.app.is_done:
                    t.session.app.exit(result="")
                await task

        asyncio.run(keys())


def test_turn_completion_waits_for_attachment_draft(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "draft.txt"
    source.write_text("attachment snapshot")
    item = attachments.Attachment.read(source)
    model_started, model_release = threading.Event(), threading.Event()
    paste_started, paste_release = threading.Event(), threading.Event()

    class Provider(Echo):
        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            model_started.set()
            if not model_release.wait(3):
                raise RuntimeError("test input timed out")
            return super().complete(system, messages, points)

    def clipboard() -> tuple[list[attachments.Attachment], str]:
        paste_started.set()
        if not paste_release.wait(3):
            raise RuntimeError("test clipboard timed out")
        return [item], ""

    monkeypatch.setattr(attachments, "clipboard", clipboard)
    session._provider = Provider()
    stage = 0
    saw_finished_paste = False
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)

        def rendered(app: Application[str]) -> None:
            nonlocal stage, saw_finished_paste
            if stage == 0 and model_started.is_set():
                pipe.send_text("A\r\x16")
                stage = 1
            elif stage == 1 and paste_started.is_set():
                model_release.set()
                stage = 2
            elif stage == 2 and t.done.is_set():
                saw_finished_paste = t._pasting
                paste_release.set()
                stage = 3

        t.session.app.after_render += rendered
        assert t.turn("T") == ""
        assert saw_finished_paste and t.phase == "已完成"
        assert t._draft == "[file1]" and t.attachments == {"[file1]": item}
        assert [i.text for i in t.pending] == ["A"]


def test_fifo_across_turns_keeps_unsent_draft_and_attachment(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = tmp_path / "draft.txt"
    source.write_text("draft attachment")
    item = attachments.Attachment.read(source)
    release = threading.Event()
    requests: list[list[Message]] = []
    questions: list[str] = []

    class Provider(Echo):
        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            questions.append(messages[-1]["content"][0]["text"])
            requests.append(messages)
            if questions[-1] in ("T", "A"):
                release.clear()
                if not release.wait(3):
                    raise RuntimeError("test input timed out")
            return super().complete(system, messages, points)

    session._provider = Provider()
    created: list[tui.Terminal] = []
    drafts: list[str] = []
    phase = 0
    with terminal(monkeypatch) as (pipe, _):
        original = tui.Terminal

        def build(s: core.Session) -> tui.Terminal:
            t = original(s)
            created.append(t)

            def rendered(app: Application[str]) -> None:
                nonlocal phase
                if phase == 0:
                    pipe.send_text("T\r")
                    phase = 1
                elif phase == 1 and questions == ["T"]:
                    pipe.send_text("A\rB\rC\r")
                    phase = 2
                elif phase == 2 and len(t.pending) == 3:
                    release.set()
                    phase = 3
                elif phase == 3 and questions[-1] == "A":
                    pipe.send_text("D\r")
                    phase = 4
                elif phase == 4 and [i.text for i in t.pending] == ["B", "C", "D"]:
                    t.add_attachments([item])
                    t.session.default_buffer.insert_text("unsent draft")
                    source.unlink()
                    release.set()
                    phase = 5
                elif phase == 5 and t.running and questions[-1] in ("B", "C", "D"):
                    drafts.append(app.current_buffer.text)
                elif phase == 5 and not t.running and questions[-1] == "D":
                    drafts.append(app.current_buffer.text)
                    t.attachments.clear()
                    pipe.send_text("\x15/quit\r")
                    phase = 6

            t.session.app.after_render += rendered
            return t

        monkeypatch.setattr(tui, "Terminal", build)
        tui.loop(session)
    assert phase == 6 and questions == ["T", "A", "B", "C", "D"]
    assert drafts and set(drafts) == {"[file1]unsent draft"}
    nodes = list(session.log.state.nodes.values())
    assert [context.user_input(n) for n in nodes] == ["root", *questions]
    assert all(n.parent_id == p.id for p, n in zip(nodes, nodes[1:], strict=False))
    for index, request in enumerate(requests):
        inputs = [m["content"][0]["text"] for m in request if m["role"] == "user"]
        assert inputs == ["root", *questions[: index + 1]]


@pytest.mark.parametrize("explore", [False, True])
@pytest.mark.parametrize("action", ["continue", "retry"])
@pytest.mark.parametrize("failure", ["network", "escape", "max_tokens"])
def test_failure_pauses_then_resumes_without_failed_context(
    session: core.Session,
    monkeypatch: pytest.MonkeyPatch,
    explore: bool,
    action: str,
    failure: str,
) -> None:
    root = session.leaf
    requests: list[list[Message]] = []
    release = threading.Event()

    class Provider(Echo):
        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            requests.append(messages)
            if len(requests) == 1:
                if not release.wait(3):
                    raise RuntimeError("test input timed out")
                if failure == "network":
                    raise RuntimeError("offline")
                if failure == "max_tokens":
                    return Reply(content=[], stop_reason=failure)
                raise KeyboardInterrupt  # a cancellable provider/tool observes Esc
            return super().complete(system, messages, points)

    session._provider = Provider()
    phase = 0
    paused: list[list[str]] = []
    with terminal(monkeypatch) as (pipe, _):
        original = tui.Terminal

        def build(s: core.Session) -> tui.Terminal:
            t = original(s)

            def rendered(app: Application[str]) -> None:
                nonlocal phase
                if phase == 0:
                    pipe.send_text(("/explore T" if explore else "T") + "\r")
                    phase = 1
                elif phase == 1 and requests:
                    pipe.send_text("A\rB\rC\r")
                    phase = 2
                elif phase == 2 and len(t.pending) == 3:
                    if failure == "escape":
                        pipe.send_text("\x1b")
                    else:
                        release.set()
                    phase = 3
                elif phase == 3 and failure == "escape" and t.stop.is_set():
                    release.set()
                if phase == 3 and t.paused and not t.running:
                    paused.append([i.text for i in t.pending])
                    pipe.send_text(f"/{action}\r")
                    phase = 4
                elif (
                    phase == 4
                    and not t.running
                    and len(requests) == (5 if action == "retry" else 4)
                ):
                    pipe.send_text("/quit\r")
                    phase = 5

            t.session.app.after_render += rendered
            return t

        monkeypatch.setattr(tui, "Terminal", build)
        tui.loop(session)
    assert phase == 5 and paused and all(items == ["A", "B", "C"] for items in paused)
    nodes = list(session.log.state.nodes.values())
    dead = nodes[1]
    assert dead.status == "aborted" and dead.parent_id == root
    first = nodes[2]
    assert first.parent_id == root, "continue/retry creates a sibling of the failed turn"
    assert first.request and first.request.exploration == explore
    assert graph.trunk(session.log.state) == (root if explore else session.leaf)
    assert [context.user_input(n) for n in nodes[2:]] == (["T"] if action == "retry" else []) + [
        "A",
        "B",
        "C",
    ]
    # Only an explicit retry repeats T; continuing must not send its failed input.
    resumed_inputs = [
        b["text"]
        for m in requests[1]
        if m["role"] == "user"
        for b in m["content"]
        if b["type"] == "text" and context.classify(b["text"]) == "user"
    ]
    assert resumed_inputs == ["root", "T" if action == "retry" else "A"]
    restored = core.Session(session.cwd, resume=session.log.path.stem)
    assert restored.leaf == session.leaf and len(restored.log.state.nodes) == len(nodes)


def test_paused_queue_blocks_navigation_but_allows_reading_trunk(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session.leaf = Builder(session.log).node(session.leaf, "second")
    blocked = [
        "/tree",
        "/go N1",
        "/ go N1",
        "/\tgo N1",
        "/graft N1",
        "/archive N1",
        "/restore N1",
        "/resume old",
        "/trunk pin N1",
    ]
    inputs = iter([*blocked, "/trunk", "/help", "/quit"])
    pending = [tui.QueuedInput("next", {})]
    terminal = SimpleNamespace(
        paused=True, pending=pending, prompt=inputs.__next__, replay=lambda: None
    )
    monkeypatch.setattr(tui, "Terminal", lambda _: terminal)
    pages: dict[str, list[str]] = {}
    monkeypatch.setattr(command_ui, "view", pages.__setitem__)
    tui.loop(session)
    assert session.name(session.leaf) == "N2"
    assert list(pages) == ["/trunk", "/help"]
    assert any("/continue" in row for row in pages["/help"])
    assert capsys.readouterr().out.count("请先处理待发送队列") == len(blocked)
    assert terminal.paused and [item.text for item in pending] == ["next"]


def test_queued_explore_preserves_indentation_and_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "notes.txt"
    source.write_text("snapshot")
    item = attachments.Attachment.read(source)
    body = "检查 [file1]\n    a  +  b"
    line = attachments.Input("/  explore   " + body, [item])
    pending = [tui.QueuedInput(line, {"[file1]": item})]
    submitted: list[str] = []

    def turn(text: str, *, explore: bool) -> str:
        assert explore and isinstance(text, attachments.Input)
        assert text.blocks() == line.blocks()
        submitted.append(text)
        return "/exit"

    t = SimpleNamespace(paused=False, pending=pending, echo=lambda _: None, turn=turn)
    monkeypatch.setattr(tui, "Terminal", lambda _: t)
    tui.loop(core.Session(tmp_path))
    assert submitted == [body]


def test_live_markdown_preview_preserves_draft_and_editor_position(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    with terminal(monkeypatch) as (_, stream):
        t = tui.Terminal(session)

        async def check() -> None:
            app = t.session.app
            drawn = asyncio.Event()
            app.after_render += lambda _: drawn.set()
            task = asyncio.create_task(t.session.prompt_async(default="draft"))

            async def screen_text() -> tuple[int, str]:
                drawn.clear()
                app.invalidate()
                await asyncio.wait_for(drawn.wait(), 3)
                screen = app.renderer.last_rendered_screen
                assert screen
                pos = screen.get_cursor_position(t.session.layout.current_window)
                return pos.y, "\n".join(
                    "".join(screen.data_buffer[y][x].char for x in range(90)) for y in range(24)
                )

            try:
                await until(lambda: app.is_running)
                app.renderer.report_absolute_cursor_row(2)
                y, _ = await screen_text()
                rendered_on = []
                original = tui.markdown

                def render(*args: object, **kwargs: object) -> str:
                    rendered_on.append(threading.get_ident())
                    return original(*args, **kwargs)  # type: ignore[arg-type]

                monkeypatch.setattr(tui, "markdown", render)
                t.hook("text_delta", "**live")
                t.hook("text_delta", " answer**")
                await screen_text()
                await until(lambda: bool(t._preview))
                assert rendered_on and threading.get_ident() not in rendered_on
                pos, body = await screen_text()
                assert pos == y and "live answer" in body and "**" not in body
                assert "draft" in body
                t.hook("text", "**live answer**")
                t.flush_answer()
                pos, body = await screen_text()
                assert pos == y and "live answer" not in body and "draft" in body
                assert "live answer" in stream.getvalue()
            finally:
                app.exit(result="")
                await task

        asyncio.run(check())


def test_split_arrow_pauses_preview_without_cancelling(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    with terminal(monkeypatch) as (pipe, _):
        t = tui.Terminal(session)
        pipe.send_text("\x1b")
        assert not t.session.input.read_keys() and t._preview_paused
        pipe.send_text("[A")
        assert [k.key for k in t.session.input.read_keys()] == ["up"]
        assert not t.session.input.flush_keys()
        assert not t._preview_paused and not t.stop.is_set()


@pytest.mark.parametrize("prefix", ["", "draft"])
def test_esc_freezes_the_last_painted_preview(
    session: core.Session, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    with terminal(monkeypatch) as (pipe, stream):
        t = tui.Terminal(session)
        app = t.session.app
        t.running = True
        app.ttimeoutlen = 0.02

        async def check() -> None:
            task = asyncio.create_task(t.session.prompt_async())
            try:
                await until(lambda: app.is_running)
                t.hook("text_delta", "visible")
                app.invalidate()
                await until(lambda: "visible" in stream.getvalue() and not t._rendering)

                # Press Esc during layout, after the next preview is ready.
                def press(_: Application[str]) -> None:
                    if "late" in fragment_list_to_text(t._preview):
                        app.before_render -= press
                        pipe.send_text(prefix + "\x1b")

                app.before_render += press
                t.hook("text_delta", " late")
                app.invalidate()
                await until(t.stop.is_set)
                assert t.session.default_buffer.text == prefix
                assert "late" not in stream.getvalue()
                assert fragment_list_to_text(t._preview).strip() == "visible"
            finally:
                app.exit(result="")
                await task

        asyncio.run(check())


def test_esc_stops_mid_render_without_publishing_late_text(
    session: core.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()
    stopped = []

    class Streaming(Echo):
        def complete(self, system: str, messages: list[Message], points: list[int]) -> Reply:
            t.hook("text_delta", "late preview")
            release.wait(3)
            return super().complete(system, messages, points)

    session._provider = Streaming()
    with terminal(monkeypatch) as (pipe, stream):
        t = tui.Terminal(session)
        idle_timeout = t.session.app.ttimeoutlen
        original = tui.live_markdown

        def render(text: str, width: int, rows: int) -> FormattedText:
            pipe.send_text("ab\x1b[DX\x1b")  # Move left, insert X, then press Esc.
            stopped.append(t.stop.wait(0.25))
            return original(text, width, rows)

        def rendered(app: Application[str]) -> None:
            if stopped and not t._rendering:
                release.set()
            if not t.running and not app.is_done:
                app.exit(result="")

        monkeypatch.setattr(tui, "live_markdown", render)
        t.session.app.after_render += rendered
        t.turn("question")
        assert stopped == [True] and t.phase == "已停止"
        assert "late preview" not in stream.getvalue()
        assert t._draft == "aXb"
        assert t.session.app.ttimeoutlen == idle_timeout


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_long_code_preview_keeps_highlighting(fence: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    source = f"{fence}python\n" + "print('hello')\n" * 500 + "print(123)"
    preview = tui.live_markdown(source, 88, 10)
    assert "123" in fragment_list_to_text(preview)
    assert any("bg:" in style for style, *_ in preview)
    tail = tui.live_markdown(source + f"\n{fence}\n**end**", 88, 10)
    assert "end" in fragment_list_to_text(tail) and "**" not in fragment_list_to_text(tail)
