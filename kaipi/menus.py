"""Shared terminal menus. Callers own the values and decide when to persist them."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TypeVar

from prompt_toolkit.application import Application
from prompt_toolkit.formatted_text import AnyFormattedText
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import HSplit, Layout
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Label, RadioList

from kaipi.display import columns
from kaipi.i18n import tr

T = TypeVar("T")
MARK = "▸"
MAX_ROWS = 10
HIGHLIGHT = "bg:#30343b fg:#f3f4f6"
STYLE = Style.from_dict({"cursor-line": HIGHLIGHT, "radio-selected": HIGHLIGHT + " bold"})


def _choices(rows: Sequence[tuple[T, AnyFormattedText]], current: T | None = None) -> RadioList[T]:
    return RadioList(
        rows,
        default=current,
        select_on_focus=True,
        open_character="",
        select_character=MARK,
        close_character="",
        show_cursor=False,
    )


def _run(
    title: AnyFormattedText,
    choices: RadioList[T],
    keys: KeyBindings,
    *footer: AnyFormattedText,
    max_rows: int | None = MAX_ROWS,
) -> None:
    # Without a cursor position report, a maximum alone reserves no rows.
    height = Dimension(max=max_rows, preferred=len(choices.values))
    body = HSplit([choices], height=height) if max_rows else choices
    panel = HSplit([Label(title), body, *(Label(line) for line in footer)])
    app: Application[None] = Application(
        layout=Layout(panel, focused_element=choices),
        key_bindings=keys,
        style=STYLE,
        erase_when_done=True,
    )
    app.ttimeoutlen = 0.1
    app.run()


def cancel(event: KeyPressEvent) -> None:
    """Cancel the whole configuration prompt, including any enclosing menu."""
    event.app.exit(exception=KeyboardInterrupt())


def select(title: str, rows: Sequence[tuple[T, AnyFormattedText]], current: T, hint: str) -> T:
    """Enter accepts the highlighted row. Cancellation unwinds the enclosing prompt."""
    choices = _choices(rows, current)
    choices.show_scrollbar = len(rows) > MAX_ROWS
    keys = KeyBindings()

    @keys.add("enter", eager=True)
    def accept(event: KeyPressEvent) -> None:
        event.app.exit()

    keys.add("escape", eager=True)(cancel)
    keys.add("c-c")(cancel)
    keys.add("c-d")(cancel)

    _run(title, choices, keys, hint, max_rows=min(len(rows), MAX_ROWS))
    return choices.current_value


def adjust(
    title: str,
    rows: Callable[[], dict[str, tuple[str, str]]],
    change: Callable[[str, int], None],
    *,
    notice: str,
    hint: str,
    save: Callable[[], None] | None = None,
    max_rows: int | None = None,
) -> None:
    """Apply arrows immediately, or edit a draft and commit it on Esc when save is given."""

    def labels() -> list[tuple[str, str]]:
        items = rows()
        return list(zip(items, columns(list(items.values())), strict=True))

    choices = _choices(labels())
    keys = KeyBindings()
    message = notice

    @keys.add("left")
    @keys.add("right")
    def move(event: KeyPressEvent) -> None:
        nonlocal message
        try:
            change(choices.current_value, 1 if event.key_sequence[-1].key == "right" else -1)
        except OSError:
            message = "保存失败，设置未修改；请检查配置目录权限后重试"
            return
        choices.values = labels()
        if save is None:
            message = notice

    @keys.add("escape", eager=True)
    def back(event: KeyPressEvent) -> None:
        nonlocal message
        if save is not None:
            try:
                save()
            except OSError:
                message = "保存失败，尚未退出；请重试，或 Ctrl+C 取消修改"
                return
        event.app.exit()

    @keys.add("c-c")
    @keys.add("c-d")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit()

    try:
        _run(
            lambda: tr(title),
            choices,
            keys,
            lambda: tr(message),
            lambda: tr(hint),
            max_rows=max_rows,
        )
    except (EOFError, KeyboardInterrupt):
        pass
