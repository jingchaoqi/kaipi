"""Path summaries for `leaf+summary` grafts, generated lazily by a cheap model."""

from __future__ import annotations

from kaipi import context, graph, model
from kaipi.model import SummaryGenerated
from kaipi.providers import Provider
from kaipi.store import Log

PROMPT = (
    "Summarise this exploration in under 150 words: what was tried, what was learned, "
    "what the final conclusion is. Keep concrete names (files, commands, errors). "
    "Output the summary only."
)


def ensure_summary(
    log: Log,
    provider: Provider,
    node_id: str,
    leaf_id: str | None,
    *,
    model_spec: str | None = None,
) -> str:
    path = graph.path_below_lca(log.state, node_id, leaf_id)
    if not path:
        raise ValueError(f"{node_id} is already in this lineage; nothing to graft")
    if cached := log.state.nodes[node_id].path_summaries.get(path[0].id):
        return cached
    body = "\n\n".join(context.leaf_text(n) for n in path)
    reply = provider.complete(
        PROMPT, [{"role": "user", "content": [{"type": "text", "text": body}]}], []
    )
    text = model.text_of(reply.content).strip()
    # The event is appended even when the text is empty: that request was really made and
    # really billed, and a ledger that hid it would be lying. It is the caller who then
    # hears that there is no summary - and the empty one is not cached, so a later graft of
    # this node tries again instead of carrying "(no summary available)" for good. A model
    # that answers a summary prompt with a tool call and no prose is how this happens.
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
