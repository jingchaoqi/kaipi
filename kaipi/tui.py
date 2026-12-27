"""The terminal surface when stdin is a tty. The layout is the one people already know from
Claude Code and Kimi Code: everything the agent prints scrolls above, and a fixed area at the
bottom - a rule, the input line, a rule, the status bar - stays put. While a turn runs the
area stays, the bar says so, Esc stops the turn, and a line typed meanwhile is queued as the
next input. Typing `/` opens completion over the slash commands, with their usage; after a
command that takes a node id, over the session's nodes. Without a tty (a pipe, the tests)
`cli.interactive` uses a plain `input()` loop."""

from __future__ import annotations

import asyncio
import re
import select
import threading
import time
from collections.abc import Callable, Iterable
from copy import copy
from dataclasses import dataclass
from functools import lru_cache, partial
from io import StringIO
from pathlib import Path
from queue import Empty, SimpleQueue
from typing import Any, cast

import typer
from prompt_toolkit import PromptSession, print_formatted_text
from prompt_toolkit.application import Application, get_app, get_app_session, run_in_terminal
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Always, Condition
from prompt_toolkit.formatted_text import ANSI, FormattedText, to_formatted_text
from prompt_toolkit.history import FileHistory
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Float, FloatContainer, HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import Label
from rich.console import Console
from rich.markdown import Markdown
from rich.padding import Padding

from kaipi import (
    agent,
    attachments,
    cli,
    command_ui,
    context,
    core,
    graph,
    history,
    ledger,
    menus,
    update,
    views,
)
from kaipi.display import DIM, RED, RESET
from kaipi.i18n import tr
from kaipi.store import kaipi_dir

FPS = 60
FADE_SECONDS = 0.5
IDLE_COLOR = (112, 122, 130)
PHASES = (
    "就绪",
    "准备中",
    "等待模型",
    "执行命令",
    "处理结果",
    "等待重试",
    "整理回答",
    "整理结果",
    "生成标题",
    "压缩历史",
    "正在停止",
    "已完成",
    "已停止",
    "未完成",
)
PHASE_WIDTH = 8  # Chinese uses four full-width characters; English is measured at render time.
EDITOR_ROWS = 5  # Two prompt rows and the three-line toolbar.
QUEUE_LIMIT = 3
QUEUE_FULL = "最多可排队 3 条消息，当前输入已保留 · ↑ 撤回最新排队消息"


def markdown(text: str, width: int, *, color: bool = True, indent: int = 0) -> str:
    stream = StringIO()
    Console(
        file=stream,
        width=max(1, width),
        force_terminal=color,
        color_system="truecolor" if color else None,
    ).print(
        Padding(
            Markdown(text, code_theme="monokai", inline_code_theme="ansi_dark"),
            (0, 0, 0, indent),
        ),
        end="",
    )
    return stream.getvalue()


def live_markdown(text: str, width: int, rows: int) -> FormattedText:
    """Limit Rich's work to the visible tail, preserving an open code fence."""
    lines = text.rsplit("\n", rows * 2)
    if len(lines) > rows * 2:
        prefix = lines.pop(0)
        opening = marker = ""
        for match in re.finditer(r"^ {0,3}(`{3,}|~{3,})(.*)$", prefix, re.M):
            run, info = match.groups()
            if not marker:
                opening, marker = match[0], run
            elif run.startswith(marker) and not info.strip():
                opening = marker = ""
        if opening:
            lines.insert(0, opening)
    body = "\n".join(line[-width * rows :] for line in lines)
    rendered = markdown(body, width, indent=min(2, width - 1))
    preview = to_formatted_text(ANSI("\n".join(rendered.splitlines()[-rows:])))
    # Keep the newest line visible when the queue takes space from the preview.
    preview.append(("[SetCursorPosition]", ""))
    return preview


def short_line(text: str, width: int, *, collapse: bool = True) -> str:
    if collapse:
        text = " ".join(text.split())
    text = "".join(c for c in text if c.isprintable())
    if get_cwidth(text) <= width:
        return text
    out, used = "", 0
    for char in text:
        size = get_cwidth(char)
        if used + size > width - 1:
            break
        out += char
        used += size
    return out + "…"


def command_summary(command: str) -> str:
    """An action label when the model supplied no explanation, not invented reasoning."""
    program = command.strip().split(maxsplit=1)[0] if command.strip() else ""
    if program in {"cat", "sed", "head", "tail", "rg", "grep", "find", "ls", "pwd", "wc"}:
        return tr("查看项目文件与代码")
    if program in {"pytest", "ruff", "mypy", "uv", "python", "python3", "npm", "pnpm", "make"}:
        return tr("运行项目命令与检查")
    if program == "git":
        return tr("执行 Git 操作")
    return tr("执行命令")


def pick_node(s: core.Session, *, graft: bool = False) -> str | None:
    """Browse live nodes for /tree, /go and /graft. Only Enter commits a choice."""

    @lru_cache(maxsize=1)
    def rows(width: int) -> list[tuple[str, str]]:
        tree = views.tree_rows(s, compact=True, live_only=True, width=width)
        return [(nid, short_line(views.plain(line), width, collapse=False)) for nid, line in tree]

    def visible_rows() -> list[tuple[str, str]]:
        return rows(max(1, get_app_session().output.get_size().columns - 3))

    ids = [nid for nid, _ in visible_rows()]
    if not ids:
        print(tr("还没有可选择的节点"))
        return None
    st = s.log.state
    index = ids.index(s.leaf) if s.leaf in ids else len(ids) - 1
    blocked: set[str] = set()
    if graft:
        blocked = {e.src_id for e in s.pending}
        if s.leaf:
            blocked.update(n.id for n in graph.lineage(st, s.leaf))
        index = next((i for i, nid in enumerate(ids) if nid not in blocked), -1)
        if index < 0:
            raise ValueError(tr("没有可嫁接的其他节点"))
    trunk = graph.trunk(st)
    trunk_ids = {n.id for n in graph.lineage(st, trunk)} if trunk else set()
    remembered: dict[str, str] = {}
    kb = KeyBindings()

    def select(nid: str) -> None:
        nonlocal index
        if nid in ids:
            index = ids.index(nid)

    @kb.add("up")
    @kb.add("down")
    def vertical(event: Any) -> None:
        nonlocal index
        step = -1 if event.key_sequence[-1].key == "up" else 1
        index = max(0, min(len(ids) - 1, index + step))

    @kb.add("left")
    def parent(event: Any) -> None:
        nid = ids[index]
        pid = st.nodes[nid].parent_id
        if pid in ids:
            remembered[pid] = nid
            select(pid)

    @kb.add("right")
    def child(event: Any) -> None:
        nid = ids[index]
        children = graph.children(st, nid)
        if children:
            target = remembered.get(nid) or next(
                (n.id for n in children if n.id in trunk_ids), children[-1].id
            )
            select(target)

    @kb.add("enter", eager=True)
    def accept(event: Any) -> None:
        if ids[index] not in blocked:
            event.app.exit(result=ids[index])

    @kb.add("escape", eager=True)
    @kb.add("c-c")
    @kb.add("c-d")
    def cancel(event: Any) -> None:
        event.app.exit(result=None)

    def content() -> FormattedText:
        fragments = []
        for i, (_, text) in enumerate(visible_rows()):
            fragments.append(("", (menus.MARK + " " if i == index else "  ") + text))
            if i < len(ids) - 1:
                fragments.append(("", "\n"))
        return FormattedText(fragments)

    def details() -> str:
        n = st.nodes[ids[index]]
        width = max(1, get_app().output.get_size().columns - 1)
        own = ledger.fmt(ledger.own_tokens(st, n.id))
        cost = s.pricing.price(n.model).cost(n.usage)
        grafts = ", ".join(s.name(g.src_id) for g in n.grafts) or tr("无")
        role = tr("主线") if n.id == trunk else tr("探索分支：下一句从此分叉")
        if graft:
            role = (
                tr("已在当前路径或待嫁接列表中")
                if n.id in blocked
                else tr("嫁接到下一条消息，当前位置不变")
            )
        return "\n".join(
            short_line(line, width)
            for line in [
                f"{s.name(n.id)} · {context.user_input(n)}",
                "↳ " + (context.final_answer(n) or tr("无")),
                tr(
                    "{own} tokens · ${cost:.4f} · 嫁接：{grafts}", own=own, cost=cost, grafts=grafts
                ),
                role,
            ]
        )

    control = FormattedTextControl(
        content,
        focusable=True,
        key_bindings=kb,
        get_cursor_position=lambda: Point(x=0, y=index),
        show_cursor=False,
    )
    app: Application[str | None] = Application(
        layout=Layout(
            HSplit(
                [
                    Label(tr("会话树 · 选择嫁接来源") if graft else tr("会话树 · 选择继续的位置")),
                    Window(
                        control,
                        height=Dimension(max=menus.MAX_ROWS),
                        dont_extend_height=True,
                        cursorline=True,
                    ),
                    Window(height=1),
                    Label(details),
                    Label(
                        tr("↑↓ 浏览 · ←父节点 →子节点 · Enter ")
                        + (tr("嫁接") if graft else tr("从此继续"))
                        + tr(" · Esc 取消")
                    ),
                ]
            ),
            focused_element=control,
        ),
        style=menus.STYLE,
        full_screen=False,
        erase_when_done=True,
    )
    try:
        return app.run()
    except (EOFError, KeyboardInterrupt):
        return None


def pick_session(s: core.Session) -> str | None:
    """An inline, scrolling session menu; opening or cancelling it changes nothing."""
    rows = views.session_rows(s.cwd, s.log.path.name)
    if not rows:
        print(tr("这个目录里还没有对话"))
        return None

    def label(line: str) -> str:
        return short_line(line, max(1, get_app().output.get_size().columns - 5))

    try:
        return menus.select(
            tr("这个目录里的对话"),
            [(p.stem, partial(label, line)) for p, line in rows],
            s.log.path.stem,
            tr("↑↓ 选择 · Enter 进入 · Esc 取消"),
        )
    except (EOFError, KeyboardInterrupt):
        return None


def _is_question(text: str) -> bool:
    return not text.startswith("/") or views.slash_parts(text)[0] == "explore"


class SlashCompleter(Completer):
    """`/` and a prefix: the commands, each with its arguments as the meta column. A
    node-taking command followed by a space: the live nodes, newest first, each with the
    question that opened it, so an id is picked by what it was about rather than remembered."""

    def __init__(self, s: core.Session) -> None:
        self.s = s

    def get_completions(
        self, document: Document, complete_event: CompleteEvent
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or (len(text) > 1 and not text[1].isalpha()):
            return
        commands = views.TUI_COMMANDS
        head, space, rest = text[1:].partition(" ")
        if not space:  # still typing the command itself
            names = sorted(commands, key=lambda n: n != "help") if not head else commands
            for name in names:
                if name.startswith(head):
                    spec = commands[name]
                    yield Completion(
                        f"/{name} " if spec.args else f"/{name}",
                        start_position=-len(text),
                        display=spec.usage(name),
                        display_meta=tr(spec.description),
                    )
            return
        if head not in commands or " " in rest.strip():
            return
        target = commands[head].target
        if target == "session":
            for p, line in views.session_rows(self.s.cwd, self.s.log.path.name):
                sid = views.short(p.stem)
                if sid.startswith(rest) or p.stem.startswith(rest):
                    yield Completion(
                        sid, start_position=-len(rest), display=sid, display_meta=line[8:]
                    )
            return
        if target == "node":
            state = self.s.log.state
            for n in sorted(state.nodes.values(), key=lambda n: n.seq, reverse=True):
                if n.status not in ("live", "archived"):
                    continue
                sid = state.label(n.id)
                if sid.lower().startswith(rest.lower()) or n.id.startswith(rest):
                    tag = "" if n.status == "live" else tr(" [已归档]")
                    yield Completion(
                        sid,
                        start_position=-len(rest),
                        display=sid,
                        display_meta=(context.user_input(n)[:48] + tag) or "(root)",
                    )


@dataclass
class QueuedInput:
    text: str
    attachments: dict[str, attachments.Attachment]


@dataclass
class _Paste:
    jobs: list[tuple[list[Path] | None, str | None]]
    submit: bool = False


def _read_paste(paths: list[Path] | None) -> tuple[list[attachments.Attachment], str]:
    if paths is None:
        items, text = attachments.clipboard()
        if items:
            return items, ""
        if not text:
            raise ValueError(tr("剪贴板为空"))
        paths = attachments.pasted_paths(text)
        if not paths:
            return [], text
    return [attachments.Attachment.read(p) for p in paths], ""


@dataclass
class _PromptInput:
    """Pause previews while prompt_toolkit disambiguates Esc from e.g. an arrow."""

    source: Input
    pending: bool = False

    def read_keys(self) -> list[KeyPress]:
        # Even a batch of complete keys can end in an undecoded Esc.
        self.pending = True
        return self.source.read_keys()

    def flush_keys(self) -> list[KeyPress]:
        self.pending = False
        return self.source.flush_keys()

    def readable(self) -> bool:
        """A repaint can run before the event loop dispatches input."""
        try:
            return bool(select.select([self.source], [], [], 0)[0])
        except (OSError, ValueError, NotImplementedError):
            return False  # Some terminals have no selectable descriptor.

    def __getattr__(self, name: str) -> Any:
        return getattr(self.source, name)


class _Editor(HSplit):
    """Keep the prompt and toolbar intact when the preview and menu compete for space."""

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        height = super().preferred_height(width, max_available_height)
        height.min = min(EDITOR_ROWS, height.preferred)
        return height


class Terminal:
    def __init__(self, s: core.Session) -> None:
        self.s = s
        self.running = False
        self.pending: list[QueuedInput] = []
        self.paused = False
        self._continue_explore = False
        self._draft = ""
        self.phase = "就绪"
        self.started_at = 0.0
        self.finished_at: float | None = None
        self._fade_started_at: float | None = None
        self._track_colors = [(45, 65, 75)] * 12
        self._text_colors = [(125, 145, 155)]
        self._bar = ""
        self._bar_at = 0.0
        self._bar_width = 0
        self._title = ""
        self._text: list[str] = []
        self._draft_answer = ""
        self._preview = self._prepared = FormattedText()
        self._preview_key = ("", 0, 0)
        self._rendering = False
        self._intent = ""
        self._tool_section = False
        self._output: SimpleQueue[str] | None = None
        self.stop = threading.Event()
        self.done = threading.Event()
        self.completer = SlashCompleter(s)
        self._selecting = False
        self.attachments: dict[str, attachments.Attachment] = {}
        self._attachment_seq = {"image": 0, "file": 0}
        self.notice = ""
        self._exit_requested_at: float | None = None
        self._paste: _Paste | None = None
        self._setup_prompt()

    def _key_bindings(self) -> KeyBindings:
        kb = KeyBindings()

        @kb.add(Keys.BracketedPaste)
        def _paste(event: Any) -> None:
            if paths := attachments.pasted_paths(event.data):
                self._start_paste(paths)
            else:
                self._insert_text(event.data)

        @kb.add("c-v", eager=True)
        def _clipboard(event: Any) -> None:
            self._start_paste()

        @kb.add("backspace")
        def _backspace(event: Any) -> None:
            if self._paste:
                self._paste = None
                self.notice = tr("已取消添加附件")
                return
            buffer = event.current_buffer
            marker = next(
                (m for m in self.attachments if buffer.document.text_before_cursor.endswith(m)), ""
            )
            if marker:
                buffer.delete_before_cursor(len(marker))
                self.attachments.pop(marker)
            else:
                buffer.delete_before_cursor()

        @kb.add("enter")
        def _enter(event: Any) -> None:
            if self._paste:
                self._paste.submit = True
            else:
                self._submit(event.current_buffer)

        has_candidates = Condition(lambda: self.session.default_buffer.complete_state is not None)

        @kb.add("up", filter=has_candidates)
        @kb.add("down", filter=has_candidates)
        def _choose(event: Any) -> None:
            buffer = event.current_buffer
            state = buffer.complete_state
            if state:
                step = -1 if event.key_sequence[-1].key == "up" else 1
                index = (state.complete_index or 0) + step
                state.go_to_index(max(0, min(len(state.completions) - 1, index)))
                buffer.on_completions_changed.fire()

        @kb.add("up", filter=Condition(lambda: bool(self.pending)), eager=True)
        def _withdraw(event: Any) -> None:
            if self._pasting:
                return
            item = self.pending.pop()
            self.attachments = item.attachments
            self._attachment_seq = {
                kind: max(
                    (
                        int(m[len(kind) + 1 : -1])
                        for m in self.attachments
                        if m.startswith(f"[{kind}")
                    ),
                    default=0,
                )
                for kind in ("image", "file")
            }
            self.notice = ""
            event.current_buffer.document = Document(str(item.text), len(item.text))

        @kb.add("tab", filter=has_candidates)
        def _tab(event: Any) -> None:
            buffer = event.current_buffer
            state = buffer.complete_state
            if state:
                index = state.complete_index or 0
                if buffer.document != state.original_document:
                    index = (index + 1) % len(state.completions)
                self._selecting = True
                try:
                    buffer.go_to_completion(index)
                finally:
                    self._selecting = False

        @kb.add("escape", eager=True)
        def _esc(event: Any) -> None:
            if self.running:
                self.stop.set()

        @kb.add("c-c")
        def _ctrl_c(event: Any) -> None:
            if self.running:
                self.stop.set()
            else:
                now = time.monotonic()
                if self._exit_requested_at is not None and now - self._exit_requested_at < 3:
                    event.app.exit(exception=KeyboardInterrupt())
                    return
                self._exit_requested_at = now
                self.notice = tr("再按一次 Ctrl+C 退出（3 秒内）；继续输入可取消")

                def expire() -> None:
                    if self._exit_requested_at == now:
                        self.cancel_exit_confirmation()
                        event.app.invalidate()

                event.app.loop.call_later(3, expire)

        return kb

    def _setup_prompt(self) -> None:
        self._keys = _PromptInput(get_app_session().input)
        self.session: PromptSession[str] = PromptSession(
            input=cast(Input, self._keys),
            message=self.message,
            history=FileHistory(str(kaipi_dir(self.s.cwd) / "history")),
            bottom_toolbar=self.toolbar,
            completer=self.completer,
            complete_while_typing=False,
            reserve_space_for_menu=0,  # one line at rest; the menu makes room when it opens
            key_bindings=self._key_bindings(),
            # the bar carries its own colours; the default reverse video would fight them
            style=Style.from_dict({"bottom-toolbar": "noreverse"}),
            refresh_interval=0,  # a timer is needed only while a turn runs
            # the prompt erases itself on Enter and kaipi echoes the line once, cleanly,
            # so the scrollback reads input / output / input rather than stale prompts
            erase_when_done=True,
        )
        # PromptSession normally gives the input window all remaining height. Keep
        # it compact and put spare space above it, so output cannot move the input.
        self.session.layout.current_window.dont_extend_height = Always()
        prompt_layout = self.session.layout.container
        floats: list[Float] = []
        for container in self.session.layout.walk():
            if isinstance(container, FloatContainer):
                floats.extend(f for f in container.floats if not f.ycursor)
                container.floats = []

        self.session.layout.container = FloatContainer(
            HSplit(
                [
                    Window(
                        FormattedTextControl(lambda: self._preview),
                        height=lambda: Dimension(max=self._preview_key[2]),
                        dont_extend_height=True,
                        wrap_lines=False,
                    ),
                    Window(),
                    CompletionsMenu(max_height=menus.MAX_ROWS, scroll_offset=1),
                    Window(FormattedTextControl(self.queue_rows), height=self._queue_height),
                    _Editor([prompt_layout]),
                ]
            ),
            floats,
        )
        self.session.app.before_render += self.update_title
        self.session.app.before_render += self._refresh_preview
        self.session.default_buffer.on_text_changed += self.refresh_completions
        self.session.default_buffer.on_cursor_position_changed += self.refresh_completions

    def _submit(self, buffer: Buffer) -> None:
        state = buffer.complete_state
        if state and state.current_completion:
            # Enter accepts the highlighted command or argument before submitting.
            self._selecting = True
            try:
                buffer.apply_completion(state.current_completion)
            finally:
                self._selecting = False
        text = buffer.text.strip()
        if not text:
            if not self.running:
                buffer.validate_and_handle()
            return
        question = _is_question(text)
        if self.running and not question:
            self.notice = tr("请等待当前轮次结束后再执行命令；Esc 可停止")
            return
        queueing = question and (self.running or self.paused or bool(self.pending))
        if queueing and len(self.pending) >= QUEUE_LIMIT:
            self.notice = tr(QUEUE_FULL)
            return
        # Some terminal emulators insert dragged file paths without bracketed paste.
        # An entire file selection still counts as an explicit attachment gesture.
        items = {m: a for m, a in self.attachments.items() if m in text}
        if not items and (paths := attachments.pasted_paths(buffer.text)):
            self._start_paste(paths, replace=buffer.text)
            return
        if items and not question:
            self.notice = tr("附件请随问题发送；也可使用 /explore 问题")
            return
        if queueing:
            self.pending.append(QueuedInput(self.collect_input(text), items))
            buffer.reset(append_to_history=True)
            return
        buffer.validate_and_handle()

    @property
    def _pasting(self) -> bool:
        return self._paste is not None

    def _start_paste(self, paths: list[Path] | None = None, *, replace: str | None = None) -> None:
        if self._paste:
            self._paste.jobs.append((paths, replace))
            return
        self._paste = _Paste([(paths, replace)], submit=replace is not None)
        self.notice = tr("正在读取附件…")
        self.session.app.create_background_task(self._read_pastes(self._paste))

    async def _read_pastes(self, batch: _Paste) -> None:
        failure = None
        try:
            while batch.jobs and self._paste is batch:
                paths, original = batch.jobs.pop(0)
                try:
                    items, text = await asyncio.to_thread(_read_paste, paths)
                    # Backspace can discard the whole batch while the worker is reading.
                    if self._paste is not batch:
                        return
                    if items:
                        self.add_attachments(items, replace=original)
                    else:
                        self._insert_text(text)
                except (ValueError, OSError) as exc:
                    failure = str(exc)
        finally:
            active = self._paste is batch
            if active:
                self._paste = None
                self.session.app.invalidate()
        if not active:
            return
        if failure is not None:
            self.notice = failure
        elif batch.submit:
            self._submit(self.session.default_buffer)

    def _insert_text(self, text: str) -> None:
        self.notice = ""
        self.session.default_buffer.insert_text(text.replace("\r\n", "\n").replace("\r", "\n"))

    def add_attachments(
        self, items: list[attachments.Attachment], *, replace: str | None = None
    ) -> None:
        # Read/validate the whole batch first, so a bad file cannot leave a half-paste.
        buffer = self.session.default_buffer
        active = {m: a for m, a in self.attachments.items() if m in buffer.text}
        attachments.validate([*active.values(), *items])
        if buffer.text == replace:
            buffer.text = ""
        self.attachments = active
        for item in items:
            kind = item.kind
            self._attachment_seq[kind] += 1
            chip = f"[{kind}{self._attachment_seq[kind]}]"
            self.attachments[chip] = item
            buffer.insert_text(chip)
        self.notice = items[-1].name + " · " + items[-1].summary + tr(" · 回车发送 · 退格移除")

    def collect_input(self, text: str) -> str:
        markers = sorted((m for m in self.attachments if m in text), key=text.index)
        items = [self.attachments[m] for m in markers]
        if not text:
            return text  # a turn may finish while the next draft is still being edited
        self.attachments.clear()
        self._attachment_seq = {"image": 0, "file": 0}
        self.notice = ""
        return attachments.Input(text, items) if items else text

    def refresh_completions(self, buffer: Buffer) -> None:
        self.cancel_exit_confirmation()
        if self.notice == tr(QUEUE_FULL):
            self.notice = ""
        if self._selecting:
            return
        candidates = (
            list(self.completer.get_completions(buffer.document, CompleteEvent()))
            if buffer.cursor_position == len(buffer.text)
            else []
        )
        buffer.complete_state = (
            CompletionState(buffer.document, candidates, complete_index=0) if candidates else None
        )
        buffer.on_completions_changed.fire()

    def cancel_exit_confirmation(self) -> None:
        if self._exit_requested_at is not None:
            self._exit_requested_at = None
            if self.notice.startswith(tr("再按一次 Ctrl+C")):
                self.notice = ""

    def columns(self) -> int:
        try:
            return int(self.session.output.get_size().columns)
        except Exception:  # noqa: BLE001 - no running app: a sane default
            return 80

    def update_title(self, app: Application[str]) -> None:
        title = cli.terminal_title(self.s)
        if title != self._title:
            app.output.set_title(title)
            self._title = title

    def rule(self) -> str:
        return f"{DIM}{'─' * self.columns()}{RESET}"

    def label(self) -> str:
        return f"{self.s.name(self.s.leaf)}> "

    def message(self) -> ANSI:
        return ANSI(f"{self.rule()}\n{self.label()}")

    def _queue_height(self) -> int:
        if not self.pending:
            return 0
        available = self.session.output.get_size().rows - EDITOR_ROWS
        if self.session.default_buffer.complete_state is not None:
            available -= 1  # Even a short terminal needs one row for the selected command.
        return min(len(self.pending) + 1, max(0, available))

    def queue_rows(self) -> FormattedText:
        if not self.pending:
            return FormattedText([])
        title = tr("待发送 · 已暂停") if self.paused else tr("待发送 · 本轮结束后依次执行")
        return FormattedText(
            [
                ("fg:#9ba4ab", "  " + short_line(title, self.columns() - 3) + "\n"),
                *[
                    (
                        "fg:#707a82",
                        "  " + short_line(f"{i + 1}. {item.text}", self.columns() - 3) + "\n",
                    )
                    for i, item in enumerate(self.pending)
                ],
            ]
        )

    def toolbar(self) -> ANSI:
        now, width = time.monotonic(), self.columns()
        # The ledger folds are much slower than drawing a frame. Keep their refresh
        # separate from the animation, and always refresh after a turn or resize.
        if not self._bar_at or now - self._bar_at >= 0.5 or width != self._bar_width:
            self._bar = views.status(self.s, width)
            self._bar_at, self._bar_width = now, width
        elapsed = (
            max(0.0, (self.finished_at if self.finished_at is not None else now) - self.started_at)
            if self.started_at
            else 0.0
        )
        phase = tr("正在停止" if self.running and self.stop.is_set() else self.phase)
        phase_width = max(get_cwidth(tr(label)) for label in PHASES)
        if self.running:
            head = (elapsed * 8) % 12
            self._track_colors = []
            for i in range(12):
                distance = (head - i) % 12
                if distance > 6:
                    distance -= 12
                glow = max(0.0, 1 - distance / 4 if distance >= 0 else 1 + distance)
                self._track_colors.append(
                    (int(45 + 100 * glow), int(65 + 180 * glow), int(75 + 180 * glow))
                )
            sweep = (elapsed * 7) % (len(phase) + 6) - 3
            self._text_colors = []
            for i in range(len(phase)):
                glow = max(0.0, 1 - abs(i - sweep) / 3)
                self._text_colors.append(
                    (int(125 + 110 * glow), int(145 + 110 * glow), int(155 + 100 * glow))
                )
        fade = (
            0.0
            if self.running
            else (
                min(1.0, max(0.0, (now - self._fade_started_at) / FADE_SECONDS))
                if self._fade_started_at is not None
                else 1.0
            )
        )
        fade = fade * fade * (3 - 2 * fade)  # smooth start and stop, with no sudden color change

        def paint(text: str, source: tuple[int, int, int]) -> str:
            r, g, b = (round(a + (z - a) * fade) for a, z in zip(source, IDLE_COLOR, strict=True))
            return f"\033[38;2;{r};{g};{b}m{text}{RESET}"

        track = "".join(paint("•", color) for color in self._track_colors)
        shimmer = "".join(
            paint(char, self._text_colors[min(i, len(self._text_colors) - 1)])
            for i, char in enumerate(phase)
        )
        padding = max(0, phase_width - get_cwidth(phase))
        shimmer = " " * (padding // 2) + shimmer + " " * (padding - padding // 2)
        hint = self.notice or (tr("Esc 停止") if self.running else tr("等待输入"))
        if not self.notice and (self.pending or self.paused):
            hint = (
                tr("/retry 重试本轮 · /continue 跳过本轮，执行排队消息 · ↑ 撤回最新排队消息")
                if self.paused
                else tr("↑ 撤回最新排队消息") + (tr(" · Esc 停止") if self.running else "")
            )
        reserved = 14 + phase_width + get_cwidth(f" · {elapsed:.3f}s · ")
        hint = short_line(hint, max(1, width - reserved - 1))
        tail = paint(f" · {elapsed:.3f}s · {hint}", (220, 229, 231))
        activity = f"{track}  {shimmer}{tail}"
        return ANSI(f"{self.rule()}\n{activity}\n{self._bar}")

    def fading(self) -> bool:
        return (
            not self.running
            and self._fade_started_at is not None
            and time.monotonic() - self._fade_started_at < FADE_SECONDS
        )

    async def fade_out(self, app: Application[str]) -> None:
        while self.fading():
            app.invalidate()
            await asyncio.sleep(1 / FPS)
        app.invalidate()

    def _paint_preview(self, app: Application[str]) -> None:
        """Keep a new frame off the tty until layout and screen diff are complete."""
        previous, self._preview = self._preview, self._prepared
        if not isinstance(app.output, Vt100_Output):
            return
        # A discarded diff must also leave the renderer at the last visible frame.
        renderer = copy(app.renderer)
        frame = StringIO()
        app.renderer.output = Vt100_Output(frame, app.output.get_size)

        def publish(app: Application[str]) -> None:
            app.after_render -= publish
            app.renderer.output = renderer.output
            if self._keys.readable() or self._preview_paused:
                app.renderer, self._preview = renderer, previous
                return
            app.output.write_raw(frame.getvalue())
            app.output.flush()

        app.after_render += publish

    def _refresh_preview(self, app: Application[str]) -> None:
        """Repaint just the visible tail. Only the final answer enters scrollback."""
        text = self._draft_answer
        if not text:
            if self._preview_key[2]:
                self._preview = self._prepared = FormattedText()
                self._preview_key = ("", 0, 0)
            return
        if self._preview_paused:
            return
        if self._preview is not self._prepared:
            self._paint_preview(app)
        size = app.output.get_size()
        width, rows = max(1, size.columns - 1), max(1, size.rows - EDITOR_ROWS)
        key = (text, width, rows)
        if key == self._preview_key or self._rendering:
            return

        async def render() -> None:
            try:
                preview = await asyncio.to_thread(live_markdown, text, width, rows)
                if self._draft_answer.startswith(text):
                    self._prepared, self._preview_key = preview, key
                    app.invalidate()
                await asyncio.sleep(0.05)
            finally:
                self._rendering = False

        self._rendering = True
        app.create_background_task(render())

    @property
    def _preview_paused(self) -> bool:
        return self._keys.pending or self.stop.is_set()

    def hook(self, kind: str, text: str) -> None:
        if kind == "phase":
            if text == "生成标题":
                self.flush_answer()
            self.phase = text
            self._intent = ""
        else:
            self.phase = {
                "cmd": "执行命令",
                "out": "处理结果",
                "wait": "等待重试",
                "text": "整理回答",
                "ledger": "整理结果",
            }.get(kind, self.phase)
            if kind == "text_delta":
                self.phase = "整理回答"
                self._draft_answer += text
            elif kind == "text":
                # Text before a tool call is its explanation; text at the end of the
                # turn is the answer. Hold it until we know which one it is.
                self._text.append(text)
            elif kind == "cmd":
                self._draft_answer = ""
                self._tool_section = True
                if self._text:
                    self._intent = markdown("\n\n".join(self._text), 120, color=False)
                    self._text.clear()
                indent = min(2, max(0, self.columns() - 2))
                row_width = max(1, self.columns() - indent - 1)
                width = min(120, row_width)
                intent = self._intent or command_summary(text)
                for style, content in [
                    ("\033[38;2;177;188;186m", f"· {intent}"),
                    ("\033[38;2;147;159;158m", "$ " + text),
                ]:
                    line = short_line(content, width)
                    padding = " " * (row_width - get_cwidth(line))
                    self.write(" " * indent + f"\033[48;2;59;66;64m{style}{line}{padding}{RESET}")
            elif kind != "out":  # Tool output stays in the node.
                if kind == "ledger":
                    self.flush_answer()
                    self.write("")
                cli.print_hook(kind, text, emit=self.write)
                if kind == "ledger":
                    self.write("")

    def write(self, text: str, end: str = "\n") -> None:
        if self._output is None:
            print(text, end=end)
        else:
            self._output.put(text + end)

    def drain_output(self) -> None:
        chunks: list[str] = []
        if self._output is not None:
            while True:
                try:
                    chunks.append(self._output.get_nowait())
                except Empty:
                    break
        if chunks:
            output = self.session.output
            output.enable_autowrap()
            output.write_raw("".join(chunks).replace("\n", "\r\n"))
            output.flush()

    def flush_answer(self) -> None:
        if self._text:
            text = "\n\n".join(self._text)
            self._text.clear()
            if self._tool_section:
                self.write("")
                self._tool_section = False
            self.write(
                markdown(text, self.columns() - 1, indent=min(2, max(0, self.columns() - 2))),
                end="",
            )
        self._draft_answer = ""

    def replay(self) -> None:
        def question(node: str, text: str) -> None:
            self._intent = ""
            self._tool_section = False
            self.echo(text, label=f"{node}> ")

        history.replay(self.s, question, self.hook)
        self.phase = "就绪"
        self._intent = ""
        self._tool_section = False

    def echo(self, line: str, *, label: str | None = None) -> None:
        if label is None and not _is_question(line):
            return
        width = max(1, self.columns() - 1)
        rows: list[str] = []
        row, used = "", 0
        for char in (f"  {label if label is not None else self.label()}{line}  ").expandtabs(4):
            size = get_cwidth(char)
            if char == "\n" or used + size > width:
                rows.append(row + " " * (width - used))
                row, used = "", 0
            if char != "\n" and size <= width:
                row += char
                used += size
        rows.append(row + " " * (width - used))
        panel = "\n".join([" " * width, *rows, " " * width])
        print_formatted_text(
            FormattedText([("", "\n"), ("bg:#30343b fg:#f3f4f6", panel), ("", "\n")])
        )

    def prompt(self, *, default: str = "") -> str:
        def start_fade() -> None:
            if self.fading():
                get_app().create_background_task(self.fade_out(get_app()))

        with patch_stdout(raw=True):
            line = self.read_prompt(start_fade, default=default)
        if line:
            self.echo(line)
        return line

    def read_prompt(self, start: Callable[[], None], *, default: str = "") -> str:
        line = self.session.prompt(default=default or self._draft, pre_run=start).strip()
        self._draft = "" if line else self.session.default_buffer.text
        return self.collect_input(line)

    def turn(self, text: str, *, explore: bool = False, retry: bool = False) -> str:
        """Run one turn in a worker thread, keeping the bottom area alive meanwhile.
        On normal completion the prompt stays alive until the next submission.
        Queued submissions stay in this terminal; returns an input submitted after completion."""
        outcome: dict[str, Any] = {}
        explore = explore or self._continue_explore
        node = self.s.retry_node() if retry else None
        exploration = (
            node.request.exploration
            if node and node.request
            else graph.is_exploration(self.s.log.state, self.s.leaf, force=explore)
        )

        def work() -> None:
            try:
                outcome["ok"] = cli.run_input(
                    self.s, text, hook=self.hook, explore=explore, stop=self.stop, retry=retry
                )
            except BaseException as e:  # noqa: BLE001 - re-raised on the main thread
                outcome["err"] = e
            finally:
                try:
                    self.flush_answer()
                finally:
                    self.done.set()

        self.stop.clear()
        self.done.clear()
        self._keys.pending = False
        # Allow split escape sequences without the default half-second wait.
        idle_timeout = self.session.app.ttimeoutlen
        self.session.app.ttimeoutlen = 0.02
        self.running = True
        self.phase = "准备中"
        self._text.clear()
        self._intent = ""
        self.started_at = time.monotonic()
        self._tool_section = False
        self.finished_at = None
        self._fade_started_at = None
        self._bar_at = 0.0
        self._output = SimpleQueue()
        started = False

        def finish() -> None:
            self.session.app.ttimeoutlen = idle_timeout
            self.running = False
            self.paused = "err" in outcome and (self.paused or bool(self.pending))
            self._continue_explore = exploration if self.paused else False
            self.finished_at = time.monotonic()
            self._fade_started_at = self.finished_at
            self._bar_at = 0.0
            err = outcome.get("err")
            self.phase = (
                "已完成"
                if "ok" in outcome
                else "已停止"
                if isinstance(err, agent.Interrupted) or self.stop.is_set()
                else "未完成"
            )
            # Keep the editor alive on failure. Restarting it can lose keys typed
            # between the final redraw and the next prompt, especially after Esc.
            if isinstance(err, (agent.Failed, agent.Interrupted)):
                cli.after_abort(self.s, err, emit=self.write)
                outcome["reported"] = True

        async def redraw(app: Application[str]) -> None:
            while self.running or self.fading():
                await asyncio.sleep(1 / FPS)
                finished = self.running and self.done.is_set() and not self._pasting
                if finished:
                    finish()
                if self._output is not None and not self._output.empty():
                    # Drain model output on the UI loop before switching to idle.
                    # One batch avoids separate hide/redraw cycles for each line.
                    output = self.session.output
                    output.write_raw("\033[?2026h")
                    output.flush()
                    try:
                        await run_in_terminal(self.drain_output)
                        # run_in_terminal redraws once before the terminal answers
                        # its cursor-position query. Keep that provisional layout
                        # hidden until the final available height is known.
                        if output.responds_to_cpr:
                            await app.renderer.wait_for_cpr_responses()
                        if finished:
                            self._fade_started_at = time.monotonic()
                        app._redraw()
                    finally:
                        output.write_raw("\033[?2026l")
                        output.flush()
                app.invalidate()
                if finished and (
                    ("err" in outcome and not outcome.get("reported"))
                    or ("ok" in outcome and self.pending)
                ):
                    app.exit(result="")

        def start() -> None:
            nonlocal started
            get_app().create_background_task(redraw(get_app()))
            if not started:
                started = True
                threading.Thread(target=work, daemon=True).start()

        try:
            with patch_stdout(raw=True):
                line = self.read_prompt(start)
        finally:
            if self.finished_at is None:
                finish()
            self.drain_output()
            self._output = None
        if "err" in outcome and not outcome.get("reported"):
            raise outcome["err"]
        return line


def loop(s: core.Session) -> None:
    t = Terminal(s)
    if s.leaf:
        t.replay()
    update.background(lambda text: print(f"\n{DIM}{text}{RESET}\n"))
    line = ""
    while True:
        try:
            if not line:
                if t.pending and not t.paused:
                    line = t.pending.pop(0).text
                    t.notice = ""
                    t.echo(line)
                else:
                    line = t.prompt()
            else:
                t.echo(line)
        except (EOFError, KeyboardInterrupt):
            return
        if not line:
            continue
        following = ""
        try:
            if line.startswith("/"):
                log_id = id(s.log)  # avoid retaining the old transcript after a switch
                cmd = views.parse_slash(line)
                name = cmd.name
                if name == "update" and (
                    t.pending or t.attachments or t._pasting or t._draft.strip()
                ):
                    print(tr("还有排队消息或附件草稿，请处理完后再输入 /update。"))
                    line = ""
                    continue
                if name == "continue":
                    cmd.no_args()
                    t.paused = False
                    if not t.pending:
                        t._continue_explore = False
                        t.notice = tr("没有待发送消息")
                    line = ""
                    continue
                if (t.pending or t.paused) and cmd.spec.requires_empty_queue:
                    raise ValueError(tr("请先处理待发送队列，再切换会话或修改节点"))
                if name == "retry":
                    cmd.no_args()
                    node = s.retry_node()
                    assert node.request is not None
                    t.echo(
                        str(attachments.Input.from_blocks(node.request.input)),
                        label=s.name(node.parent_id) + "> ",
                    )
                    following = t.turn("", retry=True)
                elif name == "explore":
                    question = cmd.body
                    if isinstance(line, attachments.Input):
                        question = attachments.Input(question, line.attachments)
                    following = t.turn(question, explore=True)
                elif not command_ui.run(s, cmd):
                    return
                elif name == "new":
                    t = Terminal(s)
                elif id(s.log) != log_id:
                    cli.clear_terminal()
                    t = Terminal(s)
                    t.replay()
                elif name in ("statusline", "compact"):
                    t._bar_at = 0.0
            else:
                following = t.turn(line)
        except (EOFError, KeyboardInterrupt):
            return
        except (typer.BadParameter, ValueError) as e:
            print(f"{RED}{e}{RESET}")
        line = following
