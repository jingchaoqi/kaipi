"""Google Gemini generateContent (REST, API key). Thought signatures are kept on the blocks
that carried them and sent back verbatim, as thinking models require for tool use."""

from __future__ import annotations

from typing import Any

import httpx

from kaipi.ledger import estimate_tokens
from kaipi.model import Message, Usage, blocks, text_of
from kaipi.providers import BASH_PARAMETERS, BASH_TOOL_DESCRIPTION, Reply, http, post_json
from kaipi.providers.streaming import Request, events

MAX_TOKENS = 16_000
BASH_TOOL: dict[str, Any] = {
    "functionDeclarations": [
        {
            "name": "bash",
            "description": BASH_TOOL_DESCRIPTION,
            "parameters": BASH_PARAMETERS,
        }
    ]
}


def to_contents(messages: list[Message]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        parts: list[dict[str, Any]] = []
        for b in blocks(m["content"]):
            t = b.get("type")
            part: dict[str, Any]
            if t == "text":
                part = {"text": b["text"]}
            elif t in ("image", "document"):
                src = b["source"]
                part = {"inlineData": {"mimeType": src["media_type"], "data": src["data"]}}
            elif t == "tool_use":
                part = {"functionCall": {"name": b["name"], "args": b["input"]}}
            elif t == "tool_result":
                text = text_of(b.get("content", ""))
                part = {"functionResponse": {"name": "bash", "response": {"output": text}}}
            else:
                continue
            if b.get("signature"):
                part["thoughtSignature"] = b["signature"]
            parts.append(part)
        if parts:
            out.append({"role": "model" if m["role"] == "assistant" else "user", "parts": parts})
    return out


def from_candidate(data: dict[str, Any], seq: int) -> tuple[list[dict[str, Any]], str]:
    cand = (data.get("candidates") or [{}])[0]
    content: list[dict[str, Any]] = []
    calls = 0
    for part in (cand.get("content") or {}).get("parts", []):
        block: dict[str, Any]
        if "functionCall" in part:
            calls += 1
            fc = part["functionCall"]
            block = {
                "type": "tool_use",
                "id": f"call_{seq}_{calls}",
                "name": fc["name"],
                "input": fc.get("args", {}),
            }
        elif "text" in part and not part.get("thought"):
            block = {"type": "text", "text": part["text"]}
        else:
            continue
        if part.get("thoughtSignature"):
            block["signature"] = part["thoughtSignature"]
        content.append(block)
    if (data.get("promptFeedback") or {}).get("blockReason"):
        return content, "refusal"
    reason = cand.get("finishReason", "STOP")
    if reason == "MAX_TOKENS":
        return content, "max_tokens"
    if reason in ("SAFETY", "RECITATION", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII"):
        return content, "refusal"
    if reason != "STOP":
        return content, "incomplete_stream"
    return content, "tool_use" if calls else "end_turn"


def usage_from(u: dict[str, Any]) -> Usage:
    cached = int(u.get("cachedContentTokenCount", 0))
    return Usage(
        input_uncached=int(u.get("promptTokenCount", 0)) - cached,
        cache_read=cached,
        output=int(u.get("candidatesTokenCount", 0)) + int(u.get("thoughtsTokenCount", 0)),
    )


class GeminiProvider:
    max_output_tokens = MAX_TOKENS

    def __init__(self, model: str, *, base_url: str, api_key: str) -> None:
        self.model = model
        self.seq = 0
        self.client = http(base_url, {"x-goog-api-key": api_key})

    def _body(self, system: str, messages: list[Message]) -> dict[str, Any]:
        return {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": to_contents(messages),
            "tools": [BASH_TOOL],
            "generationConfig": {"maxOutputTokens": self.max_output_tokens},
        }

    def complete(self, system: str, messages: list[Message], cache_points: list[int]) -> Reply:
        return self._reply(
            post_json(
                self.client, f"/models/{self.model}:generateContent", self._body(system, messages)
            )
        )

    def _reply(self, data: dict[str, Any]) -> Reply:
        self.seq += 1
        content, stop = from_candidate(data, self.seq)
        return Reply(
            content=content, stop_reason=stop, usage=usage_from(data.get("usageMetadata", {}))
        )

    async def stream(
        self, system: str, messages: list[Message], cache_points: list[int], progress: Request
    ) -> Reply:
        body = self._body(system, messages)
        path = f"/models/{self.model}:streamGenerateContent?alt=sse"
        parts: list[dict[str, Any]] = []
        reason = None
        async for data in events(self.client, path, body, progress):
            if data.get("usageMetadata"):
                progress.usage = usage_from(data["usageMetadata"])
            if (data.get("promptFeedback") or {}).get("blockReason"):
                return self._reply(data)
            candidate = (data.get("candidates") or [{}])[0]
            reason = candidate.get("finishReason") or reason
            for part in (candidate.get("content") or {}).get("parts", []):
                if "text" in part and not part.get("thought"):
                    progress.delta(part["text"])
                    if parts and set(parts[-1]) == {"text"} and set(part) == {"text"}:
                        parts[-1]["text"] += part["text"]
                        continue
                parts.append(part)
        if not reason:
            return progress.partial()
        self.seq += 1
        candidate = {"finishReason": reason, "content": {"parts": parts}}
        content, stop = from_candidate({"candidates": [candidate]}, self.seq)
        return Reply(content=content, stop_reason=stop, usage=progress.usage)

    def count_tokens(self, text: str) -> int:
        try:
            r = self.client.post(
                f"/models/{self.model}:countTokens",
                json={"contents": [{"role": "user", "parts": [{"text": text}]}]},
            )
            r.raise_for_status()
            return int(r.json().get("totalTokens", 0)) or estimate_tokens(text)
        except httpx.HTTPError:
            return estimate_tokens(text)
