"""JSONL event log and the pure fold that turns it into session state (§4)."""

from __future__ import annotations

import codecs
import json
import os
import re
from functools import cached_property
from pathlib import Path

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from kaipi.files import lock_file
from kaipi.i18n import tr
from kaipi.model import (
    Compacted,
    CompactionChanged,
    EdgeAdded,
    Event,
    Node,
    NodeAborted,
    NodeArchived,
    NodeCompleted,
    NodeCreated,
    NodeRestored,
    NodeTombstoned,
    ReferenceEdge,
    SessionRenamed,
    SessionStarted,
    SessionTitleGenerated,
    SummaryGenerated,
    TrunkPinned,
    Usage,
    valid_message,
)

_event_adapter: TypeAdapter[Event] = TypeAdapter(Event)


class State(BaseModel):
    session_id: str = ""
    name: str = ""  # generated title or explicit /rename
    cwd: str = ""
    model: str = ""
    system_prompt: str = ""
    app_instructions: str = ""
    nodes: dict[str, Node] = Field(default_factory=dict)  # insertion order == creation order
    edges: list[ReferenceEdge] = Field(default_factory=list)
    trunk_pin: str | None = None
    next_seq: int = 0
    compactions: list[Compacted] = Field(default_factory=list)  # S1, S2, ... in log order
    compaction_controls: list[CompactionChanged] = Field(default_factory=list)
    # Graft and context summaries are billed independently of turns.
    summaries: list[tuple[str, Usage]] = Field(default_factory=list)
    titles: list[tuple[str, Usage]] = Field(default_factory=list)

    @cached_property
    def labels(self) -> dict[str, str]:
        """Number once per folded state. Appending replaces the state and its labels."""
        return {nid: f"N{i}" for i, nid in enumerate(self.nodes, 1)}

    def label(self, node_id: str | None) -> str:
        if node_id is None:
            return "root"
        return self.labels.get(node_id, node_id[-6:])

    def find(self, ref: str) -> str | None:
        """`N3`, `n3` or `3` by number; otherwise a prefix or suffix of the internal id."""
        m = re.fullmatch(r"[Nn]?(\d+)", ref.strip())
        if m:
            ids = list(self.nodes)
            k = int(m.group(1))
            return ids[k - 1] if 1 <= k <= len(ids) else None
        hits = [i for i in self.nodes if i == ref or i.endswith(ref) or i.startswith(ref)]
        return hits[0] if len(hits) == 1 else None

    def edges_into(self, dst_id: str) -> list[ReferenceEdge]:
        return [e for e in self.edges if e.dst_id == dst_id]


def _git_path(path: str) -> str:
    """Git quotes special characters and writes non-ASCII bytes as octal escapes."""
    if path.startswith('"') and path.endswith('"'):
        return codecs.escape_decode(path[1:-1].encode())[0].decode(errors="surrogateescape")
    return path


def fold(events: list[Event]) -> State:
    """Pure: the same event list always yields the same State (invariant 6)."""
    s = State()
    for ev in events:
        s.next_seq = max(s.next_seq, ev.seq + 1)
        match ev:
            case SessionStarted():
                s.session_id, s.cwd, s.model = ev.session_id, ev.cwd, ev.model
                s.system_prompt = ev.system_prompt
                s.app_instructions = ev.app_instructions
            case NodeCreated():
                if ev.id in s.nodes or (ev.parent_id is not None and ev.parent_id not in s.nodes):
                    raise ValueError("invalid node ancestry")
                s.nodes[ev.id] = Node(
                    id=ev.id,
                    parent_id=ev.parent_id,
                    created_at=ev.ts,
                    seq=ev.seq,
                    model=ev.model,
                    request=ev.request,
                )
            case NodeCompleted() | NodeAborted():
                n = s.nodes[ev.id]
                n.payload, n.grafts, n.usage = ev.payload, ev.grafts, ev.usage
                n.tree, n.guard_dirty = ev.tree, ev.guard_dirty
                n.paths = [_git_path(p) for p in ev.paths]
                if isinstance(ev, NodeCompleted):
                    n.context_tokens, n.dropped_thinking = ev.context_tokens, ev.dropped_thinking
                    n.checkpoint = ev.checkpoint
                    n.completed = True
                else:
                    n.status = "aborted"
                    # Older clients could save malformed model output on failed attempts.
                    n.payload = [m for m in ev.payload if valid_message(m)]
            case EdgeAdded():
                s.edges.append(ev.edge)
            case NodeArchived():
                for i in ev.ids:
                    if s.nodes[i].status == "live":
                        s.nodes[i].status = "archived"
            case NodeRestored():
                for i in ev.ids:
                    if s.nodes[i].status == "archived":
                        s.nodes[i].status = "live"
            case NodeTombstoned():
                for i in ev.ids:
                    s.nodes[i].status = "tombstone"
                    s.nodes[i].payload, s.nodes[i].grafts = [], []
            case TrunkPinned():
                s.trunk_pin = ev.node_id
            case SessionRenamed():
                s.name = ev.name
            case SessionTitleGenerated():
                if not s.name:
                    s.name = ev.name
                s.titles.append((ev.model, ev.usage))
            case Compacted():
                if ev.summary:
                    s.compactions.append(ev)
                s.summaries.append((ev.model, ev.usage))
            case CompactionChanged():
                s.compaction_controls.append(ev)
            case SummaryGenerated():
                node = s.nodes[ev.node_id]
                node.summary = ev.summary
                if ev.path_start and ev.summary:
                    node.path_summaries[ev.path_start] = ev.summary
                s.summaries.append((ev.model, ev.usage))
    # A node created but neither completed nor aborted (a crash, a kill) is a tombstone:
    # no half-frozen payloads, and nothing to bill because nothing was recorded.
    for n in s.nodes.values():
        if not n.completed and n.status not in ("tombstone", "aborted"):
            n.status = "tombstone"
        # Older clients allowed restoring descendants under an archived parent.
        # Creation order is parent-first, so one pass keeps the whole branch recoverable.
        if n.status == "live" and n.parent_id and s.nodes[n.parent_id].status == "archived":
            n.status = "archived"
    return s


def dumps(ev: Event) -> str:
    # Keep explicit legacy snapshot metadata when round-tripping old events.
    omit = {"tree", "paths"} - ev.model_fields_set
    data = _event_adapter.dump_python(ev, mode="json", exclude=omit)
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def loads(line: str | bytes) -> Event:
    return _event_adapter.validate_json(line)


class Log:
    """Append-only JSONL file. `append` stamps `seq` and keeps `state` in sync."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.events: list[Event] = []
        self._tail: tuple[int, bytes] | None = None
        self._size = 0
        if path.exists():
            with path.open("rb") as f:
                for line in f:
                    if not line.strip():
                        continue
                    if line.endswith(b"\n"):
                        self.events.append(loads(line))
                    else:
                        self._read_tail(line, f.tell())
                self._size = f.tell()
        self.state = fold(self.events)

    def changed(self) -> bool:
        """Reject edits based on a log another writer has already extended."""
        try:
            return self.path.stat().st_size != self._size
        except FileNotFoundError:
            return True

    @property
    def empty(self) -> bool:
        return not self.state.nodes and self._tail is None

    @classmethod
    def open(cls, path: Path) -> Log:
        """Read an existing session without exposing raw log data in errors."""
        try:
            log = cls(path)
            if not log.state.session_id or not isinstance(log.events[0], SessionStarted):
                raise ValueError("missing session header")
            if any(not valid_message(m) for n in log.state.nodes.values() for m in n.payload):
                raise ValueError("invalid session message")
            return log
        except (OSError, ValueError, TypeError, KeyError):
            raise ValueError(tr("无法读取会话 {file}，原文件已保留", file=path.name)) from None

    def _read_tail(self, line: bytes, end: int) -> None:
        """Defer repairs until append. A missing newline alone loses no event."""
        try:
            self.events.append(loads(line))
        except ValidationError as err:
            detail = err.errors(include_input=False)[0]
            if not self.events or not line.lstrip().startswith(b"{"):
                raise
            if detail["type"] != "json_invalid" or not detail["ctx"]["error"].startswith("EOF "):
                raise
            self._tail = (end - len(line), line)
        else:
            self._tail = (end, b"")

    def append(self, ev: Event) -> None:
        ev.seq = self.state.next_seq
        self.path.parent.mkdir(parents=True, exist_ok=True)
        record = (dumps(ev) + "\n").encode()
        with lock_file(self.path) as f:
            if f.seek(0, os.SEEK_END) != self._size:
                raise OSError("session log changed before append")
            if self._tail is not None:
                offset, tail = self._tail
                f.seek(offset)
                if f.read() != tail:
                    raise OSError("session log changed during recovery")
                if tail:
                    f.truncate(offset)
                    f.seek(offset)
                else:
                    f.write(b"\n")
                self._tail = None
            f.write(record)
            self._size = f.tell()
        self.events.append(ev)
        self.state = fold(self.events)


def kaipi_dir(cwd: Path) -> Path:
    """`.kaipi/` holds session logs and the cursor. It ignores itself, so
    a kaipi session never shows up as untracked noise in the user's `git status`."""
    d = cwd / ".kaipi"
    if not d.exists():
        d.mkdir(parents=True, exist_ok=True)
        (d / ".gitignore").write_text("*\n")
    return d


def sessions_dir(cwd: Path) -> Path:
    return kaipi_dir(cwd) / "sessions"


def list_sessions(cwd: Path) -> list[Path]:
    d = cwd / ".kaipi" / "sessions"  # read-only: never create the directory just to look
    return sorted(d.glob("*.jsonl"), key=lambda p: p.lstat().st_mtime)
