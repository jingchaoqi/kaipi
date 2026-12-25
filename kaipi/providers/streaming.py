"""Interruptible provider I/O. Only a final, validated reply can contain tool calls."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import AsyncIterator, Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, AsyncExitStack, closing
from typing import Any, TypeVar, cast

import httpx

from kaipi.model import Message, Usage
from kaipi.providers import Provider, Reply, check_status


def transient(error: Exception) -> bool:
    if isinstance(error, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
        return True
    response = getattr(error, "response", None)
    return getattr(response, "status_code", None) in (408, 500, 502, 503, 504)


T = TypeVar("T")


class Request:
    """Visible text and usage for one model step. Never shared across tool steps."""

    def __init__(self, connection: Connection) -> None:
        self.connection = connection
        self.started = False
        self.parts: list[str] = []
        self.usage = Usage()

    def delta(self, text: str) -> None:
        if not isinstance(text, str):
            raise ValueError("invalid model text")
        if text and not self.connection.stop.is_set():
            self.started = True
            self.parts.append(text)
            self.connection.publish(text)

    def partial(self) -> Reply:
        content = [{"type": "text", "text": "".join(self.parts)}] if self.parts else []
        return Reply(content=content, usage=self.usage, stop_reason="incomplete_stream")

    def send(self, system: str, messages: list[Message], points: list[int]) -> Reply:
        provider = self.connection.provider
        if self.connection.stop.is_set():
            return self.partial()
        stream = getattr(provider, "stream", None)
        if stream is None:
            return provider.complete(system, messages, points)
        return self.connection.run(self._receive(stream(system, messages, points, self)))

    async def _receive(self, coro: Coroutine[Any, Any, Reply]) -> Reply:
        task = asyncio.create_task(coro)
        while not task.done():
            if self.connection.stop.is_set():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                return self.partial()
            await asyncio.wait([task], timeout=0.04)
        return task.result()


class Connection:
    """One provider and connection pool per turn. Each attempt has fresh progress."""

    def __init__(
        self, provider: Provider, stop: threading.Event, publish: Callable[[str], None]
    ) -> None:
        self.provider, self.stop, self.publish = provider, stop, publish
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stack = AsyncExitStack()
        self._worker: ThreadPoolExecutor | None = None
        self._client: object | None = None

    async def client(self, factory: Callable[[], AbstractAsyncContextManager[T]]) -> T:
        if self._client is None:
            self._client = await self._stack.enter_async_context(factory())
        return cast(T, self._client)

    async def _shutdown(self) -> None:
        # Ctrl-C may have interrupted the loop in the middle of a read.
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.get_running_loop().shutdown_asyncgens()
        await self._stack.aclose()

    def close(self) -> None:
        if loop := self._loop:
            try:
                self.run(self._shutdown())
            finally:
                # Unlike asyncio.run(), close() does not wait for a cancelled DNS lookup.
                loop.close()
                if self._worker:
                    self._worker.shutdown()

    def run(self, coro: Coroutine[Any, Any, T]) -> T:
        if self._loop is None:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                pass
            else:  # A synchronous call inside an application's event loop.
                self._worker = ThreadPoolExecutor(max_workers=1)
            self._loop = asyncio.new_event_loop()
        run = self._loop.run_until_complete
        return self._worker.submit(run, coro).result() if self._worker else run(coro)


def request(
    provider: Provider,
    system: str,
    messages: list[Message],
    points: list[int],
    stop: threading.Event | None = None,
    publish: Callable[[str], None] = lambda _: None,
) -> Reply:
    with closing(Connection(provider, stop or threading.Event(), publish)) as connection:
        return Request(connection).send(system, messages, points)


async def events(
    client: httpx.Client, path: str, body: dict[str, Any], progress: Request
) -> AsyncIterator[dict[str, Any]]:
    """SSE for the three REST protocols. Some compatible servers return ordinary JSON."""
    http = await progress.connection.client(
        lambda: httpx.AsyncClient(
            base_url=client.base_url,
            headers=client.headers,
            timeout=client.timeout,
            trust_env=client.trust_env,
        )
    )
    async with http.stream("POST", path, json=body) as response:
        if response.status_code in (400, 422) and body.get("stream"):
            # Gateways may explicitly reject streaming or usage options.
            await response.aread()
            if re.search(r"\bstream(?:_options|ing)?\b", response.text, re.I):
                plain = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
                response = await http.post(path, json=plain)
        check_status(response)
        if "application/json" in response.headers.get("content-type", ""):
            await response.aread()
            progress.started = True
            yield response.json()
            return
        lines = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                lines.append(line[5:].lstrip())
            elif not line and lines:
                data = "\n".join(lines)
                lines.clear()
                if data == "[DONE]":
                    return
                progress.started = True
                packet = json.loads(data)
                if packet.get("error"):
                    raise ValueError("stream error")
                yield packet
