"""The bash-only agent loop (§5). One user input -> one Node; every tool call in between
belongs to that node."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import IO, Any

from kaipi import compact, context, guard
from kaipi.compact import MAX_TOOL_OUTPUT as MAX_TOOL_OUTPUT
from kaipi.compact import truncate as truncate
from kaipi.i18n import tr
from kaipi.model import (
    EdgeAdded,
    GraftBlock,
    NodeAborted,
    NodeCompleted,
    NodeCreated,
    ReferenceEdge,
    TurnRequest,
    Usage,
    new_id,
    valid_message,
)
from kaipi.providers import (
    Provider,
    RateLimited,
    Reply,
    agent_env,
    redact_chunks,
    redaction_keys,
    streaming,
)
from kaipi.store import Log

MAX_STEPS = 30
# A rate limit is a normal condition, not a failure: an entry-tier endpoint can allow as
# few as 3 requests a minute, and one turn with six commands is seven requests in as many
# seconds. Wait and retry rather than losing the turn.
RATE_LIMIT_TRIES = 6
RATE_LIMIT_MAX_WAIT = 60.0
Hook = Callable[[str, str], None]  # (kind, text); "phase" is transient UI progress only


class Failed(Exception):
    """The turn ended because the provider did, not because the user asked. The node is
    already recorded as aborted - what it spent is on the bill - when this is raised."""


class Interrupted(Exception):
    """The user stopped the turn.
    The node is already recorded as aborted when this is raised."""

    def __init__(self, node_id: str, usage: Usage) -> None:
        super().__init__(f"turn {node_id} was interrupted")
        self.node_id, self.usage = node_id, usage


def _read_output(pipe: IO[str], keys: list[str]) -> tuple[str, int]:
    """Keep each pipe's ends until we know how much of each fits in the combined result."""
    text, omitted = "", 0
    half = MAX_TOOL_OUTPUT // 2
    for chunk in redact_chunks(iter(lambda: pipe.read(64 * 1024), ""), keys):
        text += chunk
        if len(text) > MAX_TOOL_OUTPUT:
            omitted += len(text) - MAX_TOOL_OUTPUT
            text = text[:half] + text[-half:]
    return text, omitted


def run_bash(cmd: str, cwd: Path, timeout: int = 300, stop: threading.Event | None = None) -> str:
    """The command runs in its own process group, so a stop kills the whole command rather
    than just the shell: pressing Esc during a 30-second test run has to end it now."""
    keys = redaction_keys()
    p = subprocess.Popen(
        cmd,
        shell=True,
        cwd=cwd,
        env=agent_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    deadline, note = time.monotonic() + timeout, ""
    with p, ThreadPoolExecutor(max_workers=2) as readers:
        try:
            assert p.stdout is not None and p.stderr is not None
            stdout = readers.submit(_read_output, p.stdout, keys)
            stderr = readers.submit(_read_output, p.stderr, keys)
            while True:
                done, pending = wait((stdout, stderr), timeout=0.1)
                for reader in done:
                    reader.result()  # propagate a read error before the other pipe can stall
                if not pending:
                    try:
                        p.wait(timeout=0.1)  # the command may close both pipes early
                        break
                    except subprocess.TimeoutExpired:
                        pass
                if stop is not None and stop.is_set():
                    note = "\n[kaipi: stopped by the user]"
                elif time.monotonic() > deadline:
                    note = f"\n[kaipi: command timed out after {timeout}s]"
                else:
                    continue
                _kill(p)
                break
        except BaseException:
            # Kill before joining the readers, or a child holding a pipe can block Ctrl-C.
            _kill(p)
            raise
    out, skipped_out = stdout.result()
    err, skipped_err = stderr.result()
    text = out + (("\n" + err) if err else "")
    if p.returncode and not note:
        text += f"\n[exit {p.returncode}]"
    return truncate((text or "(no output)") + note, omitted=skipped_out + skipped_err)


def _kill(p: subprocess.Popen[str]) -> None:
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except OSError:
        p.kill()


def _complete(
    progress: streaming.Request,
    ctx: context.Context,
    hook: Hook,
) -> Reply:
    """Retry only before the stream starts, never repeat a tool step."""
    attempt = 0
    while True:
        hook("phase", "等待模型")
        try:
            return progress.send(ctx.system, ctx.messages, ctx.cache_points)
        except Exception as err:
            if progress.started:
                raise
            if isinstance(err, RateLimited):
                tries = RATE_LIMIT_TRIES - 1
                delay = min(err.retry_after or 2 ** (attempt + 1), RATE_LIMIT_MAX_WAIT)
                reason = tr("被限流")
            elif streaming.transient(err):
                tries, delay = 2, 2**attempt
                reason = tr("网络或服务暂时不可用")
            else:
                raise
            if attempt >= tries:
                raise
        attempt += 1
        hook(
            "wait",
            tr(
                "{reason}，{delay:.0f} 秒后重试（第 {n}/{total} 次）",
                reason=reason,
                delay=delay,
                n=attempt,
                total=tries,
            ),
        )
        if progress.connection.stop.wait(delay):
            return progress.partial()


def run_turn(
    log: Log,
    provider: Provider,
    leaf_id: str | None,
    edges: list[ReferenceEdge],
    text: str,
    *,
    exploration: bool,
    cwd: Path,
    hook: Hook = lambda _k, _t: None,
    max_steps: int = MAX_STEPS,
    stop: threading.Event | None = None,
    request: TurnRequest | None = None,
    grafts: list[GraftBlock] | None = None,
    model_spec: str | None = None,
    window: int = 0,
    auto_compact: bool = True,
) -> str:
    """Create, run and freeze one node under leaf_id. Returns the new node id.
    `stop` interrupts provider I/O, retry waits and tool execution."""
    stop = stop or threading.Event()
    model = model_spec or provider.model
    history = context.History(log.state, leaf_id)
    ctx = history.request(edges, text, guard=exploration, grafts=grafts)
    node_id = new_id()
    log.append(NodeCreated(id=node_id, parent_id=leaf_id, model=model, request=request))
    for e in edges:
        log.append(EdgeAdded(edge=e.model_copy(update={"dst_id": node_id})))

    # Only the turn's own payload is frozen. The prefix may change between tool calls.
    payload = ctx.messages[ctx.payload_start :]
    budget = compact.Window(log, history, provider, model, window, stop, auto=auto_compact)
    outgoing = ctx
    usage, last, dropped, dirty = Usage(), Usage(), 0, False
    baseline: bytes | None = None

    def check_workspace() -> bool:
        nonlocal dirty, baseline
        before, baseline = baseline, None
        if before is None or guard.fingerprint(cwd) == before:
            return False
        dirty = True
        hook("guard", "working tree changed during exploration")
        return True

    def record(reply: Reply) -> None:
        nonlocal usage
        usage = usage + reply.usage
        if reply.content:
            message = {"role": "assistant", "content": reply.content}
            if not valid_message(message):
                raise Failed(tr("模型返回了无效的消息"))
            payload.append(message)

    def abort() -> Interrupted:
        """Keep the interrupted turn for display and billing only."""
        check_workspace()
        log.append(
            NodeAborted(
                id=node_id,
                payload=payload,
                usage=usage,
                grafts=ctx.grafts,
                guard_dirty=dirty,
            )
        )
        return Interrupted(node_id, usage)

    connection = streaming.Connection(provider, stop, lambda text: hook("text_delta", text))
    try:
        for _ in range(max_steps):
            if stop.is_set():
                raise abort()
            outgoing = budget.prepare(node_id, outgoing, payload, last, hook)
            if stop.is_set():
                raise abort()
            progress = streaming.Request(connection)
            try:
                reply = _complete(progress, outgoing, hook)
            except (Exception, KeyboardInterrupt):
                record(progress.partial())
                raise
            record(reply)
            last, dropped = reply.usage, dropped + reply.dropped_thinking
            # Keep a late reply for history and billing, but never publish or act on it.
            if stop.is_set():
                raise abort()
            for b in reply.content:
                if b.get("type") == "text" and b["text"].strip():
                    hook("text", b["text"])
            if reply.stop_reason in ("max_tokens", "refusal"):
                raise Failed(reply.stop_reason)
            calls = [b for b in reply.content if b.get("type") == "tool_use"]
            if reply.stop_reason == "end_turn" and not calls:
                break
            if reply.stop_reason != "tool_use":
                raise Failed(tr("模型回复中断，未执行未完成的命令"))
            if not calls or any(
                not call.get("id")
                or call.get("name") != "bash"
                or not isinstance(call["input"].get("command"), str)
                for call in calls
            ):
                raise Failed(tr("模型返回了无效的工具调用"))
            results: list[dict[str, Any]] = []
            if exploration and not dirty:
                baseline = guard.fingerprint(cwd)
            for call in calls:
                # Checked per command, not once per step: a stop that arrives while the
                # model is answering must not then run `rm -rf build` because the reply
                # happened to contain it.
                if stop.is_set():
                    raise abort()
                cmd = call["input"]["command"]
                hook("cmd", cmd)
                out = run_bash(cmd, cwd, stop=stop)
                hook("out", out)
                results.append({"type": "tool_result", "tool_use_id": call["id"], "content": out})
            if check_workspace():
                results.append({"type": "text", "text": guard.WARNING})
            payload.append({"role": "user", "content": results})
        else:
            if stop.is_set():
                raise abort()
            raise Failed("max_steps")
    except Failed as err:
        abort()
        hook("stop", str(err))
        raise
    except Interrupted:  # the user's own stop, already recorded: it is not a failure
        raise
    except KeyboardInterrupt:  # Ctrl-C, which can land in the middle of a model call
        raise abort() from None
    except Exception as e:
        # The vendor refused, the network died, the key expired. The turn is over either
        # way; what must not happen is losing the tokens it already burned and taking the
        # whole session down with a traceback, so it ends as an aborted node like any
        # other and the caller gets a sentence.
        if stop.is_set():
            raise abort() from None
        abort()
        raise Failed(f"{type(e).__name__}: {e}".split("\n")[0][:300]) from None

    finally:
        connection.close()

    log.append(
        NodeCompleted(
            id=node_id,
            payload=payload,
            grafts=ctx.grafts,
            usage=usage,
            context_tokens=last.context + last.output,
            checkpoint=None if budget.shortened else outgoing.checkpoint,
            dropped_thinking=dropped,
            guard_dirty=dirty,
        )
    )
    return node_id
