"""Replay stored conversation content for display, without requests or tool execution."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from kaipi import context, graph, views
from kaipi.i18n import render_batch
from kaipi.model import blocks

if TYPE_CHECKING:
    from kaipi.core import Session


@render_batch()
def replay(
    session: Session,
    question: Callable[[str, str], None],
    emit: Callable[[str, str], None],
) -> None:
    if session.leaf is None:
        return
    st = session.log.state
    trunk = graph.trunk_ids(st)
    for node in graph.lineage(st, session.leaf):
        if not node.payload:
            continue
        question(session.name(node.parent_id), context.user_input(node))
        for message in node.payload:
            if message["role"] != "assistant":
                continue
            for block in blocks(message["content"]):
                if block.get("type") == "text":
                    emit("text", block["text"])
                elif block.get("type") == "tool_use":
                    emit("cmd", str(block.get("input", {}).get("command", "")))
        emit("ledger", views.turn_line(session, node.id, trunk=trunk))
