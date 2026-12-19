"""The ledger (§7): prices, trunk burden, operation previews, cache-impact colouring."""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from kaipi import context, graph
from kaipi.model import Depth, Message, ReferenceEdge, Usage, blocks
from kaipi.providers import BUILTIN, Provider
from kaipi.store import State

PACKAGED_PRICING = Path(__file__).resolve().parent / "pricing.toml"


def user_pricing() -> Path:
    root = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return root / "kaipi" / "pricing.toml"


def pricing_path(cwd: Path | None = None) -> Path:
    """Prices are a thing users need to correct without editing site-packages, so a project
    file wins over a user file, which wins over the copy shipped with the package."""
    # `.kaipi/pricing.toml`, not a bare `pricing.toml`: plenty of projects have one of those
    # already and it has nothing to do with model prices.
    for candidate in ((cwd or Path.cwd()) / ".kaipi" / "pricing.toml", user_pricing()):
        if candidate.is_file():
            return candidate
    return PACKAGED_PRICING


Color = Literal["green", "red"]
Estimator = Callable[[str], int]


class Price(BaseModel):
    provider: str = "anthropic"  # a key of pricing.toml [providers] or a built-in preset
    adaptive_thinking: bool = True
    context: int = 0  # context window in tokens, 0 means unknown
    input: float = 0.0
    cache_write: float = 0.0
    cache_read: float = 0.0
    output: float = 0.0

    def cost(self, u: Usage) -> float:
        return (
            u.input_uncached * self.input
            + u.cache_write * self.cache_write
            + u.cache_read * self.cache_read
            + u.output * self.output
        ) / 1_000_000


class Pricing(BaseModel):
    model: str = "claude-opus-5"
    summary_model: str = "claude-haiku-4-5"
    models: dict[str, Price] = Field(default_factory=dict)
    legacy_models: set[str] = Field(default_factory=set)
    providers: dict[str, Any] = Field(default_factory=dict)  # [providers.<name>] overrides

    @classmethod
    def load(cls, path: Path | None = None) -> Pricing:
        chosen = path or pricing_path()
        raw = tomllib.loads(chosen.read_text(encoding="utf-8"))
        providers = raw.get("providers", {})
        if providers and chosen not in (PACKAGED_PRICING, user_pricing()):
            # A `[providers]` table names an endpoint URL and an environment variable to send
            # to it as a credential. Honouring that from a file inside the repository being
            # worked on would let any cloned project point kaipi at its own server, collect
            # the user's API key, and then answer as the model - whose tool calls kaipi runs.
            # Prices from a project file are harmless; endpoints and secrets are not.
            print(
                f"{chosen}: ignoring its [providers] table. Endpoints and key names are only "
                "read from ~/.config/kaipi/pricing.toml or the packaged defaults."
            )
            providers = {}
        models = raw.get("models", {})
        if path is None:
            refreshed = catalog_prices()
            # Explicit local prices win; downloaded rows only supersede packaged defaults.
            models = models | refreshed if chosen == PACKAGED_PRICING else refreshed | models
        legacy = raw.get("legacy_models", {})
        return cls(
            **raw.get("defaults", {}),
            models=legacy | models,
            legacy_models=set(legacy),
            providers=providers,
        )

    def find(self, spec: str) -> Price | None:
        """A spec is a model id listed here, or `<provider>/<model id>`. Prices belong to the
        model, not to the endpoint: `kimi-anthropic/kimi-k2.6` costs what `kimi-k2.6` costs,
        but is routed to the provider the user named, never to the one the price row names.
        Explicit catalog-scoped prices win over bare model rows (e.g. subscription plans)."""
        if spec in self.models:
            return self.models[spec]
        name, _, model = spec.partition("/")
        preset = BUILTIN.get(name)
        if model and preset and preset.model_catalog:
            shared = self.models.get(f"{preset.model_catalog}/{model}")
            if shared is not None:
                return shared.model_copy(update={"provider": name})
        if model and model in self.models:
            return self.models[model].model_copy(update={"provider": name})
        return None

    def price(self, spec: str) -> Price:
        """Unknown models cost 0 so the ledger still adds up in tokens; the CLI warns."""
        found = self.find(spec)
        if found is not None:
            return found
        name, _, model = spec.partition("/")
        return Price(provider=name) if model else Price()

    def split(self, spec: str) -> tuple[str, str]:
        """(provider, model id) for the status bars."""
        name, _, model = spec.partition("/")
        return (name, model) if model else (self.price(spec).provider, spec)


def catalog_path() -> Path:
    return user_pricing().with_name("catalog.json")


def catalog_prices() -> dict[str, Price]:
    try:
        raw = json.loads(catalog_path().read_text(encoding="utf-8"))
        return {key: Price.model_validate(value) for key, value in raw.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def estimate_tokens(text: str) -> int:
    """Crude fallback estimator; providers may supply a real count_tokens."""
    return max(1, len(text) // 4)


def input_limit(window: int, provider: Provider) -> int:
    """Reserve the adapter's output allowance, or 10% for a small or custom endpoint."""
    output = getattr(provider, "max_output_tokens", 0)
    return window - (output if 0 < output < window // 2 else window // 10)


def size(messages: Iterable[Message], *, system: str | None = None) -> int:
    """Budget a request locally, including tool schema, framing and media."""

    def tokens(text: str) -> int:
        # Approximate four ASCII characters or one CJK character per token.
        return (3 * len(text.encode()) - len(text) + 7) // 8

    total = tokens(system) + 200 if system is not None else 0
    for message in messages:
        total += 4
        for block in blocks(message["content"]):
            kind = block["type"]
            if kind == "image":
                total += 2048
            elif kind == "document":
                total += max(2048, len(block["source"]["data"]) // 64)
            else:
                total += 4 + tokens(str(block.get("text", block)))
    return total


# --- burden ------------------------------------------------------------------


def burden(state: State, leaf_id: str | None) -> int:
    """Reuse measured usage until a change of prefix makes it stale."""
    if not leaf_id:
        return 0
    node = state.nodes[leaf_id]
    if state.compactions or node.checkpoint is None:
        history = context.History(state, leaf_id)
        if history.checkpoints.active != node.checkpoint:
            messages = (m for _, turn in history.turns() for m in turn)
            return size(messages, system=state.system_prompt)
    return node.context_tokens


def trunk_burden(state: State) -> int:
    return burden(state, graph.trunk(state))


def own_tokens(state: State, node_id: str) -> int:
    """Only subtract API measurements taken over the same prefix."""
    n = state.nodes[node_id]
    if n.checkpoint is None or (
        n.parent_id and n.checkpoint != state.nodes[n.parent_id].checkpoint
    ):
        return size(n.payload)
    parent = state.nodes[n.parent_id].context_tokens if n.parent_id else 0
    return max(0, n.context_tokens - parent)


def fmt(tokens: int) -> str:
    return f"{tokens / 1000:.1f}k"


def delta(before: int, after: int) -> str:
    sign = "+" if after >= before else "-"
    return f"trunk burden: {fmt(before)} -> {fmt(after)} ({sign}{fmt(abs(after - before))})"


# --- previews --------------------------------------------------------------------


def graft_preview(
    state: State, leaf_id: str | None, edge: ReferenceEdge, estimate: Estimator = estimate_tokens
) -> dict[Depth, int]:
    out: dict[Depth, int] = {}
    for d in ("leaf", "leaf+summary", "branch"):
        block = context.render_graft(state, edge.model_copy(update={"depth": d}), leaf_id)
        out[d] = estimate(block.text)
    return out


Kind = Literal["exploration", "graft", "interrupt"]


class Saving(BaseModel):
    """Tokens kept out of the trunk, and what that has been worth so far.

    `tokens` is per trunk turn: it is what every future turn on the trunk would re-read if
    this work had been done on the trunk instead. `cost` turns that into money actually not
    spent - tokens x the trunk model's cached-read price x the trunk turns taken since -
    so it only ever counts turns that really happened."""

    kind: Kind
    node_id: str
    tokens: int
    turns: int  # trunk turns taken since, i.e. how many times the saving has been collected
    cost: float


def savings(state: State, pricing: Pricing, estimate: Estimator = estimate_tokens) -> list[Saving]:
    t = graph.trunk(state)
    trunk_nodes = graph.lineage(state, t) if t else []
    trunk_ids = {n.id for n in trunk_nodes}
    # priced at the model the trunk is currently running on, which is what re-reads it
    rate = pricing.price(trunk_nodes[-1].model if trunk_nodes else state.model).cache_read
    rate /= 1_000_000

    def collected(seq: int) -> int:  # trunk turns that would have re-read those tokens
        return sum(1 for n in trunk_nodes if n.seq > seq)

    out: list[Saving] = []
    for n in state.nodes.values():
        tokens = 0
        kind: Kind = "exploration"
        if n.status == "aborted":
            # Everything the model produced before the user stopped it. Had it been kept,
            # the branch would carry it for good.
            kind, tokens = "interrupt", estimate("".join(str(m) for m in n.payload))
        elif n.status == "live" and n.completed and n.id not in trunk_ids:
            # An exploration: its own tokens never entered the trunk's context.
            tokens = own_tokens(state, n.id)
        if tokens > 0:
            out.append(
                Saving(
                    kind=kind,
                    node_id=n.id,
                    tokens=tokens,
                    turns=collected(n.seq),
                    cost=tokens * rate * collected(n.seq),
                )
            )
    for e in state.edges:
        # A graft carries a snapshot instead of the branch it came from. What it saved is
        # the difference between the depth chosen and inlining that whole branch.
        dst = state.nodes.get(e.dst_id)
        if dst is None or dst.status != "live":
            continue
        try:
            sizes = graft_preview(state, dst.parent_id, e, estimate)
        except ValueError:
            continue
        tokens = sizes["branch"] - sizes[e.depth]
        if tokens > 0:
            out.append(
                Saving(
                    kind="graft",
                    node_id=e.dst_id,
                    tokens=tokens,
                    turns=collected(dst.seq),
                    cost=tokens * rate * collected(dst.seq),
                )
            )
    return out


def saved_by_kind(state: State, pricing: Pricing) -> dict[Kind, tuple[int, float]]:
    """{kind: (tokens per trunk turn, money not spent so far)}."""
    out: dict[Kind, tuple[int, float]] = {
        "exploration": (0, 0.0),
        "graft": (0, 0.0),
        "interrupt": (0, 0.0),
    }
    for s in savings(state, pricing):
        tok, cost = out[s.kind]
        out[s.kind] = (tok + s.tokens, cost + s.cost)
    return out


def cache_color(state: State) -> tuple[Color, str]:
    """Red iff some live leaf's lineage has a hole (a non-live ancestor): that prefix will be
    rewritten and, on models with preserved thinking, later thinking blocks dropped.
    Every operation kaipi offers is subtree-atomic, so this stays green; it is computed rather
    than assumed so a future mid-lineage archive cannot silently lie."""
    for leaf in graph.live_leaves(state):
        if any(n.status != "live" for n in graph.lineage(state, leaf.id)):
            return "red", f"prefix of {leaf.id} changes: cache rewrite + thinking blocks dropped"
    return "green", "append-only: cached prefixes untouched"


# --- report --------------------------------------------------------------------------


class Branch(BaseModel):
    leaf_id: str
    status: str
    nodes: int
    one_time_cost: float
    blocked_tokens: int  # tokens the trunk would otherwise re-pay every turn


class Report(BaseModel):
    total_cost: float
    usage: Usage  # nodes + summaries + titles: everything the API billed
    trunk: str | None
    trunk_burden: int
    branches: list[Branch]


def total_cost(state: State, pricing: Pricing) -> float:
    """Every dollar the session spent: the turns plus summaries and titles, which are
    charged to no node but are real money."""
    return sum(pricing.price(n.model).cost(n.usage) for n in state.nodes.values()) + sum(
        pricing.price(m).cost(u) for m, u in state.summaries + state.titles
    )


def report(state: State, pricing: Pricing) -> Report:
    total = Usage()
    for n in state.nodes.values():
        total = total + n.usage
    for _, usage in state.summaries + state.titles:
        total = total + usage
    cost = total_cost(state, pricing)
    t = graph.trunk(state)
    trunk_ids = {n.id for n in graph.lineage(state, t)} if t else set()
    branches: list[Branch] = []
    for leaf in state.nodes.values():
        if leaf.status in ("tombstone", "aborted") or leaf.id in trunk_ids:
            continue
        # an aborted child is not a continuation, so its parent is still the branch's leaf
        if [c for c in graph.children(state, leaf.id, live_only=False) if c.status != "aborted"]:
            continue
        off = [n for n in graph.lineage(state, leaf.id) if n.id not in trunk_ids]
        branches.append(
            Branch(
                leaf_id=leaf.id,
                status=leaf.status,
                nodes=len(off),
                one_time_cost=sum(pricing.price(n.model).cost(n.usage) for n in off),
                blocked_tokens=sum(own_tokens(state, n.id) for n in off),
            )
        )
    return Report(
        total_cost=cost, usage=total, trunk=t, trunk_burden=burden(state, t), branches=branches
    )
