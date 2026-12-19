"""Deterministic context assembly from the live lineage and its checkpoints (§4)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import NamedTuple

from pydantic import BaseModel, Field

from kaipi import graph
from kaipi.attachments import TAG as ATTACHMENT_TAG
from kaipi.attachments import Input
from kaipi.model import Compacted, GraftBlock, Message, Node, ReferenceEdge, blocks, text_of, texts
from kaipi.store import State

GRAFT_TAG = "<kaipi:graft"
GUARD_TAG = "<kaipi:guard>"
GUARD_TEXT = (
    f"{GUARD_TAG}This branch is an exploration: it is read-only. Inspect and reason, but do "
    "not create, modify or delete files, and do not run commands that change the working "
    "tree.</kaipi:guard>"
)
# Frozen payloads carry the notice that was true when they were written, and re-pinning the
# trunk changes which branch may write without touching a byte of them (§3.1). So the change
# is announced the only way that keeps the prefix identical: appended to the new input, where
# the newest notice wins. It costs once - the turn after it, the lineage already says so.
RELEASE_TEXT = (
    f"{GUARD_TAG}This branch is the trunk now, so the read-only notice earlier in this "
    "conversation no longer applies: you may create, modify and delete files again. The "
    "latest notice is the one in force.</kaipi:guard>"
)


class Context(BaseModel):
    system: str
    checkpoint: int = 0
    messages: list[Message]
    cache_points: list[int] = Field(default_factory=list)  # message indices (fork, lineage end)
    grafts: list[GraftBlock] = Field(default_factory=list)
    payload_start: int  # index in `messages` where the new node's own payload begins


# --- reading a frozen node -------------------------------------------------


def classify(text: str) -> str:
    """Classify user text as input, graft, guard notice, or an attachment snapshot.
    The tags are the only thing that distinguishes them, so only this function reads them."""
    if text.startswith(GRAFT_TAG):
        return "graft"
    if text.startswith(ATTACHMENT_TAG):
        return "attachment"
    return "guard" if text.startswith(GUARD_TAG) else "user"


def user_input(node: Node) -> str:
    for m in node.payload:
        if m["role"] != "user":
            continue
        said = [t for t in texts(m["content"]) if classify(t) not in ("guard", "attachment")]
        if said and classify(said[0]) == "user":
            return "\n".join(said)
    return ""


def has_attachments(node: Node) -> bool:
    return any(
        block.get("type") in ("image", "document")
        or (block.get("type") == "text" and classify(block["text"]) == "attachment")
        for message in node.payload
        if message["role"] == "user"
        for block in blocks(message["content"])
    )


def final_answer(node: Node) -> str:
    for m in reversed(node.payload):
        if m["role"] == "assistant":
            return text_of(m["content"])
    return ""


def tool_calls(node: Node) -> list[tuple[str, str]]:
    """(tool_use id, command) for every bash call in the turn."""
    out: list[tuple[str, str]] = []
    for m in node.payload:
        if m["role"] == "assistant":
            for b in blocks(m["content"]):
                if b.get("type") == "tool_use":
                    out.append((b["id"], str(b.get("input", {}).get("command", ""))))
    return out


def tool_outputs(node: Node, ids: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in node.payload:
        if m["role"] == "user":
            for b in blocks(m["content"]):
                if b.get("type") == "tool_result" and b.get("tool_use_id") in ids:
                    out.append((b["tool_use_id"], text_of(b.get("content", ""))))
    return out


# --- grafts -------------------------------------------------------------------


def leaf_text(n: Node) -> str:
    return f"[user]\n{user_input(n)}\n[assistant]\n{final_answer(n)}"


def render_graft(state: State, edge: ReferenceEdge, leaf_id: str | None) -> GraftBlock:
    src = state.nodes[edge.src_id]
    if src.status in ("tombstone", "aborted"):
        # Grafting an aborted node would put back exactly what stopping it discarded.
        raise ValueError(f"cannot graft {src.status} node {edge.src_id}")
    if leaf_id is not None and graph.is_ancestor(state, edge.src_id, leaf_id):
        raise ValueError(f"{edge.src_id} is already in this lineage; nothing to graft")
    parts: list[str] = [f"{GRAFT_TAG} src={src.id} depth={edge.depth}>"]
    if edge.depth == "branch":
        for n in graph.path_below_lca(state, src.id, leaf_id):
            parts.append(f"<node id={n.id}>\n{leaf_text(n)}\n</node>")
    else:
        parts.append(leaf_text(src))
        if edge.depth == "leaf+summary":
            summary = graph.path_summary(state, src.id, leaf_id)
            parts.append(f"[path summary]\n{summary or '(no summary available)'}")
    for tid, out in tool_outputs(src, edge.include_tool_outputs):
        parts.append(f"<tool_output id={tid}>\n{out}\n</tool_output>")
    parts.append("</kaipi:graft>")
    return GraftBlock(
        src_id=src.id,
        depth=edge.depth,
        include_tool_outputs=list(edge.include_tool_outputs),
        text="\n".join(parts),
    )


def graft_message(grafts: list[GraftBlock]) -> Message:
    """All grafts in ONE user message so they occupy a single cache position."""
    return {"role": "user", "content": [{"type": "text", "text": g.text} for g in grafts]}


def input_message(text: str, *, notice: str = "") -> Message:
    blocks: list[dict[str, object]] = []
    if notice:
        blocks.append({"type": "text", "text": notice})
    blocks.append({"type": "text", "text": str(text)})
    if isinstance(text, Input):
        blocks.extend(text.blocks())
    return {"role": "user", "content": blocks}


def standing_notice(messages: list[Message]) -> str:
    """The last guard notice in what has been said so far - what the model currently believes
    about writing to disk. User role only, like every other tag reader here: a model that
    quotes the notice back, or a `cat` of this file, must not count as kaipi saying it."""
    for m in reversed(messages):
        if m["role"] != "user":
            continue
        for t in texts(m["content"]):
            if classify(t) == "guard":
                return t
    return ""


# --- assembly -------------------------------------------------------------------


class Checkpoints(NamedTuple):
    enabled: bool
    records: dict[int, Compacted]
    active: int


def summary_message(text: str, notice: str) -> Message:
    return input_message(f"<kaipi:summary>\n{text}\n</kaipi:summary>", notice=notice)


def _replay(node: Node, checkpoint: int) -> list[Message]:
    """Signed reasoning is only valid over the exact prefix that produced it."""
    if node.checkpoint == checkpoint:
        return node.payload
    out = []
    for m in node.payload:
        if m["role"] == "user":
            out.append(m)
            continue
        content = [
            {k: v for k, v in b.items() if k != "signature"}
            for b in blocks(m["content"])
            if b["type"] in ("text", "tool_use")
        ]
        if content:
            out.append({**m, "content": content})
    return out


class History:
    """One live path, shared by request assembly, summarization and accounting."""

    def __init__(self, state: State, leaf: str | None, *, pending: str | None = None) -> None:
        self.state, self.leaf = state, leaf
        if leaf and state.nodes[leaf].status != "live":
            raise ValueError(f"{leaf} is not live")
        self.path = graph.live_lineage(state, leaf) if leaf else []
        ids = {n.id for n in self.path}
        enabled, undone = True, set[int]()
        for change in state.compaction_controls:
            if change.node_id not in ids:
                continue
            if change.action == "undo":
                undone.add(change.target)
            else:
                enabled = change.action == "on"
        records = {
            i: r
            for i, r in enumerate(state.compactions, 1)
            if (r.node_id in ids or r.node_id == pending) and r.through in ids and i not in undone
        }
        # Prefer the deepest covered prefix, then the newest summary at that depth.
        active = max(records, key=lambda i: (state.nodes[records[i].through].seq, i), default=0)
        self.checkpoints = Checkpoints(enabled, records, active if enabled else 0)

    def turns(self) -> Iterator[tuple[str, list[Message]]]:
        path = self.path
        if active := self.checkpoints.active:
            record = self.checkpoints.records[active]
            cut = next(i + 1 for i, n in enumerate(path) if n.id == record.through)
            notice = standing_notice([m for n in path[:cut] for m in n.payload])
            yield record.through, [summary_message(record.summary, notice)]
            path = path[cut:]
        for node in path:
            yield node.id, _replay(node, self.checkpoints.active)

    def prefix(self) -> Context:
        messages: list[Message] = []
        active = self.checkpoints.active
        points = {0} if active else set()
        fork = graph.fork_point(self.state, self.leaf) if self.leaf else None
        for nid, payload in self.turns():
            messages.extend(payload)
            if nid in (fork, self.leaf) and messages:
                points.add(len(messages) - 1)
        return Context(
            system=self.state.system_prompt,
            messages=messages,
            checkpoint=active,
            cache_points=sorted(points)[-2:],
            payload_start=len(messages),
        )

    def request(
        self,
        edges: list[ReferenceEdge],
        text: str,
        *,
        guard: bool = False,
        grafts: list[GraftBlock] | None = None,
    ) -> Context:
        ctx = self.prefix()
        # What the lineage last said about writing, and what is true now. Any standing notice
        # that is not already the release is one to overrule - not only today's exact wording:
        # payloads are frozen, so a session resumed from an older version carries whatever that
        # version said, and comparing for equality would leave it read-only for good.
        standing = standing_notice(ctx.messages)
        notice = (
            GUARD_TEXT if guard else (RELEASE_TEXT if standing and standing != RELEASE_TEXT else "")
        )
        ctx.grafts = (
            [render_graft(self.state, e, self.leaf) for e in edges] if grafts is None else grafts
        )
        if ctx.grafts:
            ctx.messages.append(graft_message(ctx.grafts))
        ctx.messages.append(input_message(text, notice=notice))
        return ctx


def build(
    state: State,
    leaf_id: str | None,
    edges: list[ReferenceEdge],
    text: str,
    *,
    guard: bool = False,
    grafts: list[GraftBlock] | None = None,
) -> Context:
    return History(state, leaf_id).request(edges, text, guard=guard, grafts=grafts)
