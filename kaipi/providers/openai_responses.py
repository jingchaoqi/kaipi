"""OpenAI Responses API (stateless: store=false, encrypted reasoning replayed verbatim)."""

from __future__ import annotations

import json
from typing import Any

from kaipi.ledger import estimate_tokens
from kaipi.model import Message, Usage, blocks, text_of
from kaipi.providers import BASH_PARAMETERS, BASH_TOOL_DESCRIPTION, Reply, http, post_json
from kaipi.providers.streaming import Request, events

MAX_TOKENS = 16_000
BASH_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "bash",
    "description": BASH_TOOL_DESCRIPTION,
    "strict": True,
    "parameters": BASH_PARAMETERS,
}


def to_items(messages: list[Message]) -> list[dict[str, Any]]:
    """kaipi payload -> Responses `input` items. Reasoning items are replayed unchanged so the
    model keeps its chain of thought across tool calls without server-side state."""
    items: list[dict[str, Any]] = []
    for m in messages:
        for b in blocks(m["content"]):
            t = b.get("type")
            if t == "text":
                if m["role"] == "user":
                    items.append(
                        {"role": "user", "content": [{"type": "input_text", "text": b["text"]}]}
                    )
                else:
                    items.append(
                        {
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": b["text"]}],
                        }
                    )
            elif t in ("image", "document"):
                src = b["source"]
                url = f"data:{src['media_type']};base64,{src['data']}"
                part = (
                    {"type": "input_image", "image_url": url}
                    if t == "image"
                    else {
                        "type": "input_file",
                        "filename": b.get("title", "attachment.pdf"),
                        "file_data": url,
                    }
                )
                items.append({"role": "user", "content": [part]})
            elif t == "tool_use":
                items.append(
                    {
                        "type": "function_call",
                        "call_id": b["id"],
                        "name": b["name"],
                        "arguments": json.dumps(b["input"]),
                    }
                )
            elif t == "tool_result":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": b["tool_use_id"],
                        "output": text_of(b.get("content", "")),
                    }
                )
            elif t == "reasoning":
                items.append({k: v for k, v in b.items() if k != "type"} | {"type": "reasoning"})
    return items


def from_output(data: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    content: list[dict[str, Any]] = []
    calls = refused = False
    for item in data.get("output", []):
        t = item.get("type")
        if t == "reasoning":
            content.append(dict(item))  # id + encrypted_content (+ summary), replayed as-is
        elif t == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    content.append({"type": "text", "text": part["text"]})
                elif part.get("type") == "refusal":
                    refused = True
                    content.append({"type": "text", "text": part.get("refusal", "")})
        elif t == "function_call":
            calls = True
            try:
                args = json.loads(item.get("arguments") or "{}")
            except json.JSONDecodeError:
                if not data.get("incomplete_details"):
                    raise
                args = {}
            content.append(
                {"type": "tool_use", "id": item["call_id"], "name": item["name"], "input": args}
            )
    reason = (data.get("incomplete_details") or {}).get("reason")
    if refused or reason == "content_filter":
        return content, "refusal"
    if reason == "max_output_tokens":
        return content, "max_tokens"
    if (
        reason
        or data.get("status", "completed") != "completed"
        or any(item.get("status", "completed") != "completed" for item in data.get("output", []))
    ):
        return content, "incomplete_stream"
    return content, "tool_use" if calls else "end_turn"


def usage_from(u: dict[str, Any]) -> Usage:
    cached = int((u.get("input_tokens_details") or {}).get("cached_tokens", 0))
    return Usage(
        input_uncached=int(u.get("input_tokens", 0)) - cached,
        cache_read=cached,
        output=int(u.get("output_tokens", 0)),  # includes reasoning tokens (billed as output)
    )


class OpenAIResponsesProvider:
    max_output_tokens = MAX_TOKENS

    def __init__(self, model: str, *, base_url: str, api_key: str) -> None:
        self.model = model
        self.client = http(base_url, {"Authorization": f"Bearer {api_key}"})

    def _body(self, system: str, messages: list[Message]) -> dict[str, Any]:
        return {
            "model": self.model,
            "instructions": system,
            "input": to_items(messages),
            "tools": [BASH_TOOL],
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "max_output_tokens": self.max_output_tokens,
        }

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        return self._reply(post_json(self.client, "/responses", self._body(system, messages)))

    def _reply(self, data: dict[str, Any]) -> Reply:
        content, stop = from_output(data)
        return Reply(content=content, stop_reason=stop, usage=usage_from(data.get("usage") or {}))

    async def stream(
        self, system: str, messages: list[Message], cache_points: list[int], progress: Request
    ) -> Reply:
        body = self._body(system, messages)
        body["stream"] = True
        async for data in events(self.client, "/responses", body, progress):
            kind = data.get("type")
            if kind in ("response.output_text.delta", "response.refusal.delta"):
                progress.delta(data["delta"])
            elif kind in ("response.completed", "response.incomplete", "response.failed"):
                response = data["response"]
                if kind != "response.completed":
                    response["status"] = kind.removeprefix("response.")
                progress.usage = usage_from(response.get("usage") or {})
                if not response.get("output"):
                    return progress.partial()
                return self._reply(response)
            elif "output" in data:
                return self._reply(data)
        return progress.partial()

    def count_tokens(self, text: str) -> int:
        return estimate_tokens(text)
