"""OpenAI Responses API (stateless: store=false, encrypted reasoning replayed verbatim)."""

from __future__ import annotations

import json
from typing import Any

from kaipi.ledger import estimate_tokens
from kaipi.model import Message, Usage, blocks, text_of
from kaipi.providers import (
    BASH_PARAMETERS,
    BASH_TOOL_DESCRIPTION,
    RateLimited,
    Reply,
    _retry_after,
    http,
)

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
                args = {"command": item.get("arguments", "")}
            content.append(
                {"type": "tool_use", "id": item["call_id"], "name": item["name"], "input": args}
            )
    reason = (data.get("incomplete_details") or {}).get("reason")
    if refused or reason == "content_filter":
        return content, "refusal"
    if reason == "max_output_tokens":
        return content, "max_tokens"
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

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        body = {
            "model": self.model,
            "instructions": system,
            "input": to_items(messages),
            "tools": [BASH_TOOL],
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "max_output_tokens": self.max_output_tokens,
        }
        r = self.client.post("/responses", json=body)
        if r.status_code == 429:
            raise RateLimited(r.text[:200], _retry_after(r.headers))
        r.raise_for_status()
        data = r.json()
        content, stop = from_output(data)
        return Reply(content=content, stop_reason=stop, usage=usage_from(data.get("usage", {})))

    def count_tokens(self, text: str) -> int:
        return estimate_tokens(text)
