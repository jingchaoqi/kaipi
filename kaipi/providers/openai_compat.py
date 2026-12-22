"""Any OpenAI-compatible /chat/completions endpoint. Converts kaipi's Anthropic-shaped
payloads at the boundary; thinking blocks are dropped; cached tokens read from usage."""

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
    "function": {
        "name": "bash",
        "description": BASH_TOOL_DESCRIPTION,
        "parameters": BASH_PARAMETERS,
    },
}


def to_openai(system: str, messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        bs = blocks(m["content"])
        if m["role"] == "assistant":
            text = text_of(bs)
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b["input"])},
                }
                for b in bs
                if b.get("type") == "tool_use"
            ]
            entry: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                entry["tool_calls"] = calls
            out.append(entry)
            continue
        texts: list[str] = []
        parts: list[dict[str, Any]] = []
        for b in bs:
            if b.get("type") == "tool_result":
                body = text_of(b.get("content", ""))
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": body})
            elif b.get("type") == "text":
                texts.append(b["text"])
                parts.append({"type": "text", "text": b["text"]})
            elif b.get("type") in ("image", "document"):
                src = b["source"]
                url = f"data:{src['media_type']};base64,{src['data']}"
                if b["type"] == "image":
                    parts.append({"type": "image_url", "image_url": {"url": url}})
                else:
                    parts.append(
                        {
                            "type": "file",
                            "file": {
                                "filename": b.get("title", "attachment.pdf"),
                                "file_data": url,
                            },
                        }
                    )
        if parts:
            content = parts if any(p["type"] != "text" for p in parts) else "\n".join(texts)
            out.append({"role": "user", "content": content})
    return out


def from_openai(choice: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    msg = choice["message"]
    content: list[dict[str, Any]] = []
    if msg.get("refusal"):
        return [{"type": "text", "text": msg["refusal"]}], "refusal"
    if msg.get("content"):
        content.append({"type": "text", "text": msg["content"]})
    for call in msg.get("tool_calls") or []:
        try:
            args = json.loads(call["function"]["arguments"] or "{}")
        except json.JSONDecodeError:
            args = {"command": call["function"]["arguments"]}
        content.append(
            {"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": args}
        )
    stop = {"tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}.get(
        choice.get("finish_reason") or "stop", "end_turn"
    )
    return content, stop


def usage_from(u: dict[str, Any]) -> Usage:
    prompt = int(u.get("prompt_tokens", 0))
    cached = int((u.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
    cached = cached or int(u.get("prompt_cache_hit_tokens", 0))  # DeepSeek naming
    return Usage(
        input_uncached=prompt - cached,
        cache_write=0,
        cache_read=cached,
        output=int(u.get("completion_tokens", 0)),
    )


class OpenAICompatProvider:
    max_output_tokens = MAX_TOKENS

    def __init__(self, model: str, *, base_url: str, api_key: str = "") -> None:
        self.model = model
        self.client = http(base_url, {"Authorization": f"Bearer {api_key}"})

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        body = {
            "model": self.model,
            "messages": to_openai(system, messages),
            "tools": [BASH_TOOL],
            "max_completion_tokens": self.max_output_tokens,
        }
        r = self.client.post("/chat/completions", json=body)
        if r.status_code == 429:
            raise RateLimited(r.text[:200], _retry_after(r.headers))
        r.raise_for_status()
        data = r.json()
        content, stop = from_openai(data["choices"][0])
        return Reply(content=content, stop_reason=stop, usage=usage_from(data.get("usage", {})))

    def count_tokens(self, text: str) -> int:
        return estimate_tokens(text)
