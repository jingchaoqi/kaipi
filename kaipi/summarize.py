"""Isolated summary requests and lazy path summaries for grafts."""

from __future__ import annotations

import threading

from kaipi import context, graph, ledger, model
from kaipi.i18n import tr
from kaipi.model import SummaryGenerated
from kaipi.providers import Provider, Reply, redact, streaming
from kaipi.store import Log

PROMPT = (
    "Summarise this exploration in under 150 words: what was tried, what was learned, "
    "what the final conclusion is. Keep concrete names (files, commands, errors). "
    "Output the summary only."
)


def request(
    provider: Provider, prompt: str, text: str, window: int, stop: threading.Event | None = None
) -> Reply:
    body = [context.input_message(redact(text))]
    if window and ledger.size(body, system=prompt) > ledger.input_limit(window, provider):
        raise ValueError(tr("历史过长，无法生成摘要。请切换到更大窗口的模型"))
    return streaming.request(provider, prompt, body, [], stop)


def ensure_summary(
    log: Log,
    provider: Provider,
    node_id: str,
    leaf_id: str | None,
    *,
    model_spec: str | None = None,
    window: int = 0,
    stop: threading.Event | None = None,
) -> str:
    path = graph.path_below_lca(log.state, node_id, leaf_id)
    if not path:
        raise ValueError(f"{node_id} is already in this lineage; nothing to graft")
    if cached := log.state.nodes[node_id].path_summaries.get(path[0].id):
        return cached
    body = "\n\n".join(context.leaf_text(n) for n in path)
    reply = request(provider, PROMPT, body, window, stop)
    valid = reply.stop_reason == "end_turn" and not (stop and stop.is_set())
    text = model.text_of(reply.content).strip() if valid else ""
    # Bill reported usage even when cancellation or invalid output prevents caching.
    log.append(
        SummaryGenerated(
            node_id=node_id,
            path_start=path[0].id,
            summary=text,
            model=model_spec or provider.model,
            usage=reply.usage,
        )
    )
    if not text:
        raise ValueError("the summary model answered with no text")
    return text
