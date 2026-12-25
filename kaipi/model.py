"""Data model: nodes, edges, usage, and the append-only event log (CONCEPTS.md §2, §4)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field
from ulid import ULID

# `aborted`: the user stopped the turn. Its payload is kept so they can see what was
# thrown away, and its usage is billed, but it never enters context again and nothing
# continues from it - the next input opens a sibling under the same parent (§8).
Status = Literal["live", "archived", "tombstone", "aborted"]
Depth = Literal["leaf", "leaf+summary", "branch"]
Message = dict[str, Any]  # one API message: {"role": ..., "content": [...]} with raw blocks


def blocks(content: Any) -> list[dict[str, Any]]:
    """A message's (or tool_result's) content as blocks. kaipi always writes block lists;
    a bare string is what some endpoints hand back, so every reader goes through here."""
    return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)


def valid_message(message: Message) -> bool:
    """Check the common replay fields without restricting provider-specific blocks."""
    content = message.get("content")
    if message.get("role") not in ("user", "assistant"):
        return False
    if isinstance(content, str):
        return True
    return isinstance(content, list) and all(
        isinstance(b, dict)
        and isinstance(b.get("type"), str)
        and b["type"]
        and (b["type"] != "text" or isinstance(b.get("text"), str))
        and (b["type"] != "tool_use" or isinstance(b.get("input"), dict))
        for b in content
    )


def texts(content: Any) -> list[str]:
    return [b["text"] for b in blocks(content) if b.get("type") == "text"]


def text_of(content: Any) -> str:
    return "\n".join(texts(content))


def new_id() -> str:
    return str(ULID())


def now() -> datetime:
    return datetime.now(UTC)


class Usage(BaseModel):
    input_uncached: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(
            input_uncached=self.input_uncached + other.input_uncached,
            cache_write=self.cache_write + other.cache_write,
            cache_read=self.cache_read + other.cache_read,
            output=self.output + other.output,
        )

    @property
    def context(self) -> int:
        """Everything the model read on this request: the size of the context."""
        return self.input_uncached + self.cache_write + self.cache_read


class GraftBlock(BaseModel):
    """A materialised reference edge, snapshotted into the destination node."""

    src_id: str
    depth: Depth
    include_tool_outputs: list[str] = Field(default_factory=list)
    text: str


class ReferenceEdge(BaseModel):
    src_id: str
    dst_id: str
    depth: Depth = "leaf+summary"
    include_tool_outputs: list[str] = Field(default_factory=list)


class TurnRequest(BaseModel):
    """Original submission, independent of replies and tool results."""

    input: Message
    edges: list[ReferenceEdge] = Field(default_factory=list)
    exploration: bool
    trunk_id: str | None = None


class Node(BaseModel):
    id: str
    parent_id: str | None
    created_at: datetime
    seq: int  # position of node_created in the log; ordering authority for invariant 2
    status: Status = "live"
    model: str
    request: TurnRequest | None = None
    payload: list[Message] = Field(default_factory=list)
    grafts: list[GraftBlock] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)  # summed over every request of the turn
    checkpoint: int | None = 0  # 0 for original history, None for shortened tool results
    context_tokens: int = 0  # context size measured by the API on the turn's last request
    # Read-only metadata from older session logs.
    tree: str | None = None
    paths: list[str] = Field(default_factory=list)
    dropped_thinking: int = 0  # thinking blocks the API dropped (prefix-binding mismatch)
    guard_dirty: bool = False  # an exploration turn that changed the working tree (§6)
    summary: str | None = None  # last generated text, kept for existing clients
    path_summaries: dict[str, str] = Field(default_factory=dict)
    completed: bool = False


# --- events -----------------------------------------------------------------


class _Ev(BaseModel):
    seq: int = 0
    ts: datetime = Field(default_factory=now)


class SessionStarted(_Ev):
    type: Literal["session_started"] = "session_started"
    session_id: str
    cwd: str
    model: str
    system_prompt: str  # frozen for the whole session (AGENTS.md is snapshotted here)
    app_instructions: str = ""


class NodeCreated(_Ev):
    type: Literal["node_created"] = "node_created"
    id: str
    parent_id: str | None
    model: str
    request: TurnRequest | None = None


class NodeCompleted(_Ev):
    type: Literal["node_completed"] = "node_completed"
    id: str
    payload: list[Message]
    grafts: list[GraftBlock] = Field(default_factory=list)
    usage: Usage
    context_tokens: int = 0
    checkpoint: int | None = 0
    dropped_thinking: int = 0
    tree: str | None = None
    paths: list[str] = Field(default_factory=list)
    guard_dirty: bool = False


class NodeAborted(_Ev):
    """The user interrupted the turn. Everything the model produced after their input is
    discarded from context; the tokens it burned are not, they were really spent."""

    type: Literal["node_aborted"] = "node_aborted"
    id: str
    payload: list[Message]  # kept for display only: never assembled into a request
    usage: Usage
    grafts: list[GraftBlock] = Field(default_factory=list)
    tree: str | None = None
    paths: list[str] = Field(default_factory=list)
    guard_dirty: bool = False


class EdgeAdded(_Ev):
    type: Literal["edge_added"] = "edge_added"
    edge: ReferenceEdge


class NodeArchived(_Ev):
    type: Literal["node_archived"] = "node_archived"
    ids: list[str]  # the whole subtree, resolved when the command ran (atomic)


class NodeRestored(_Ev):
    type: Literal["node_restored"] = "node_restored"
    ids: list[str]


class NodeTombstoned(_Ev):
    type: Literal["node_tombstoned"] = "node_tombstoned"
    ids: list[str]


class TrunkPinned(_Ev):
    type: Literal["trunk_pinned"] = "trunk_pinned"
    node_id: str | None


class SessionRenamed(_Ev):
    type: Literal["session_renamed"] = "session_renamed"
    name: str


class SessionTitleGenerated(_Ev):
    type: Literal["session_title_generated"] = "session_title_generated"
    name: str
    model: str
    usage: Usage = Field(default_factory=Usage)


class SummaryGenerated(_Ev):
    type: Literal["summary_generated"] = "summary_generated"
    node_id: str
    path_start: str | None = None  # first node after the shared ancestor, absent in old logs
    summary: str
    model: str = ""  # the cheap model, priced separately from the node's own model
    usage: Usage = Field(default_factory=Usage)


class Compacted(_Ev):
    """An alternative prefix for this branch. Empty summaries account for failed calls."""

    type: Literal["compacted"] = "compacted"
    node_id: str  # visible from here down
    through: str  # last whole node replaced, possibly earlier than node_id
    summary: str
    model: str
    usage: Usage
    before: int
    after: int


class CompactionChanged(_Ev):
    type: Literal["compaction_changed"] = "compaction_changed"
    node_id: str
    action: Literal["undo", "off", "on"]
    target: int = 0  # summary number for undo


Event = Annotated[
    SessionStarted
    | NodeCreated
    | NodeCompleted
    | NodeAborted
    | EdgeAdded
    | NodeArchived
    | NodeRestored
    | NodeTombstoned
    | TrunkPinned
    | SessionRenamed
    | SessionTitleGenerated
    | SummaryGenerated
    | Compacted
    | CompactionChanged,
    Field(discriminator="type"),
]
