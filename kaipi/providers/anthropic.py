"""Anthropic Messages API: fixed cache breakpoints, usage extraction, preserved-thinking guard."""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx

from kaipi.ledger import estimate_tokens
from kaipi.model import Message, Usage
from kaipi.providers import (
    BASH_PARAMETERS,
    BASH_TOOL_DESCRIPTION,
    RateLimited,
    Reply,
    _retry_after,
    use_proxy,
)
from kaipi.providers.streaming import Request, request

BINDING_BETA = "thinking-binding-controls-2026-08-01"
MAX_TOKENS = 32_000
# kaipi never edits history; if it ever did, the API drops the affected thinking blocks
# instead of failing the request, and the ledger counts them.
PREFIX_MISMATCH = "drop_block"
# First-party Anthropic implements bash as a server-side tool, declared by type and
# schema-less. A compatible gateway does not: it sees a tool type it has never heard of,
# hands the model nothing, and the model answers "I will look into it" and stops. So a
# gateway gets the ordinary custom tool that every Messages implementation understands.
BASH_TOOL: dict[str, Any] = {"type": "bash_20250124", "name": "bash"}
BASH_TOOL_COMPAT: dict[str, Any] = {
    "name": "bash",
    "description": BASH_TOOL_DESCRIPTION,
    "input_schema": BASH_PARAMETERS,
}


class AnthropicProvider:
    max_output_tokens = MAX_TOKENS

    def __init__(
        self,
        model: str,
        *,
        adaptive_thinking: bool = True,
        base_url: str | None = None,
        api_key: str | None = None,
        compat: bool = False,
    ) -> None:
        """`compat`: a third-party Anthropic-compatible gateway (Kimi, GLM, DeepSeek, OpenCode
        Zen). They accept cache_control and report Anthropic-shaped usage, but not the
        preserved-thinking beta or `thinking.block_binding`, so those are left out and the
        gateway's own thinking default applies."""
        self.model = model
        # SDK credentials are mutually exclusive. Keep gateway Bearer compatibility
        # in an ordinary header, not a second SDK credential.
        self.options: dict[str, Any] = dict(
            base_url=base_url,
            api_key=api_key or None,
            default_headers={"Authorization": f"Bearer {api_key}"} if compat and api_key else None,
        )
        self.client = anthropic.Anthropic(**self.options)
        self.compat = compat
        # Preserved thinking is first-party Anthropic only, and per-model (pricing.toml).
        self.thinking = adaptive_thinking and not compat

    def _request(self, system: str, messages: list[Message], cache_points: list[int]) -> Any:
        # Copy-on-write: only the <= 4 marked messages are rebuilt, the rest are shared.
        msgs = list(messages)
        for i in sorted({*cache_points, len(msgs) - 1}):  # <= 3 fixed + the moving end = 4 max
            blocks = msgs[i]["content"]
            if isinstance(blocks, list) and blocks:
                marked = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
                msgs[i] = {**msgs[i], "content": [*blocks[:-1], marked]}
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_output_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "tools": [BASH_TOOL_COMPAT if self.compat else BASH_TOOL],
            "messages": msgs,
        }
        if self.thinking:
            body["thinking"] = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": PREFIX_MISMATCH},
            }
        return body

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        return request(self, system, messages, cache_points)

    async def stream(
        self, system: str, messages: list[Message], cache_points: list[int], progress: Request
    ) -> Reply:
        body = self._request(system, messages, cache_points)
        sdk = {k: body.pop(k) for k in ("model", "max_tokens", "messages")}
        client = await progress.connection.client(
            lambda: anthropic.AsyncAnthropic(
                **self.options,
                max_retries=0,
                http_client=anthropic.DefaultAsyncHttpxClient(
                    trust_env=use_proxy(str(self.client.base_url)), timeout=600
                ),
            )
        )
        try:
            async with client.messages.stream(
                **sdk,
                extra_body=body,
                extra_headers={"anthropic-beta": BINDING_BETA} if self.thinking else {},
            ) as stream:
                msg = None
                # The SDK snapshot tolerates partial JSON. Verify the original fragments.
                arguments: dict[int, list[str]] = {}
                async for event in stream:
                    progress.started = True
                    if event.type == "text":
                        progress.delta(event.text)
                    elif (
                        event.type == "content_block_delta"
                        and event.delta.type == "input_json_delta"
                    ):
                        arguments.setdefault(event.index, []).append(event.delta.partial_json)
                    elif event.type in ("message_start", "message_delta"):
                        u = stream.current_message_snapshot.usage
                        progress.usage = Usage(
                            input_uncached=u.input_tokens,
                            cache_write=u.cache_creation_input_tokens or 0,
                            cache_read=u.cache_read_input_tokens or 0,
                            output=u.output_tokens,
                        )
                    elif event.type == "message_stop":
                        msg = event.message
                if msg is None or msg.stop_reason not in (
                    "end_turn",
                    "stop_sequence",
                    "tool_use",
                    "max_tokens",
                    "refusal",
                ):
                    return progress.partial()
                if msg.stop_reason == "tool_use":
                    for index, fragments in arguments.items():
                        if json.loads("".join(fragments)) != getattr(
                            msg.content[index], "input", None
                        ):
                            return progress.partial()
                return Reply(
                    content=[b.model_dump(mode="json", exclude_none=True) for b in msg.content],
                    stop_reason="end_turn"
                    if msg.stop_reason == "stop_sequence"
                    else msg.stop_reason,
                    usage=progress.usage,
                    dropped_thinking=len(getattr(msg, "input_transformations", None) or []),
                )
        except anthropic.RateLimitError as e:
            raise RateLimited(str(e)[:200], _retry_after(e.response.headers)) from None
        except anthropic.APIConnectionError as e:
            raise httpx.ConnectError(str(e)) from e

    def count_tokens(self, text: str) -> int:
        try:
            r = self.client.messages.count_tokens(
                model=self.model, messages=[{"role": "user", "content": text}]
            )
            return int(r.input_tokens)
        except anthropic.APIError:
            return estimate_tokens(text)
