# Providers

kaipi separates the **wire protocol** (how a request is shaped) from the **vendor** (which
endpoint and which key). This is the split that pi's `pi-ai` (`api` field per model), Codex
(`wire_api = "chat" | "responses"` per provider) and opencode's models.dev registry all
arrived at; kaipi keeps it to a single TOML table and one factory function.

## Wire protocols (`api`)

| `api` | Implementation | Notes |
|---|---|---|
| `anthropic` | `providers/anthropic.py` | Messages API via the official SDK. Explicit `cache_control` breakpoints (system end, fork point, lineage end, request end), `cache_creation_input_tokens` / `cache_read_input_tokens` mapped to the ledger, preserved-thinking `drop_block` guard. |
| `openai-responses` | `providers/openai_responses.py` | Responses API, stateless (`store: false`, `include: ["reasoning.encrypted_content"]`). Reasoning items are stored in the node payload and replayed verbatim so chains of tool calls keep their reasoning. `input_tokens_details.cached_tokens` → cache read; there is no write premium. |
| `openai-chat` | `providers/openai_compat.py` | Chat Completions. Used by every OpenAI-compatible vendor. `prompt_tokens_details.cached_tokens` or DeepSeek's `prompt_cache_hit_tokens` → cache read. |
| `gemini` | `providers/gemini.py` | `generateContent` over REST with an API key. Thought signatures on function-call parts are stored on the block and sent back verbatim; `cachedContentTokenCount` → cache read; `thoughtsTokenCount` is billed as output. `countTokens` backs graft previews. |

All four expose the same two calls, `complete()` and `count_tokens()`, and return the
same `Reply` (raw assistant blocks, stop reason, `Usage`). Node payloads are stored in
the Anthropic block shape; each protocol converts at its boundary.

## Vendors (`provider`)

Built in, no configuration needed beyond the key. Vendors that speak two protocols get
two presets; the `-anthropic` one is the endpoint each vendor documents for Claude Code.

| provider | api | base_url | key |
|---|---|---|---|
| `anthropic` | anthropic | SDK default | `ANTHROPIC_API_KEY` |
| `openai` | openai-responses | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `gemini` | gemini | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_API_KEY` |
| `deepseek` | openai-chat | `https://api.deepseek.com/v1` | `DEEPSEEK_API_KEY` |
| `deepseek-anthropic` | anthropic | `https://api.deepseek.com/anthropic` | `DEEPSEEK_API_KEY` |
| `kimi` | openai-chat | `https://api.moonshot.ai/v1` | `MOONSHOT_API_KEY` |
| `kimi-anthropic` | anthropic | `https://api.moonshot.ai/anthropic` | `MOONSHOT_API_KEY` |
| `kimi-cn` | openai-chat | `https://api.moonshot.cn/v1` | `MOONSHOT_CN_API_KEY` |
| `kimi-anthropic-cn` | anthropic | `https://api.moonshot.cn/anthropic` | `MOONSHOT_CN_API_KEY` |
| `glm` | openai-chat | `https://api.z.ai/api/paas/v4` | `ZAI_API_KEY` |
| `glm-anthropic` | anthropic | `https://api.z.ai/api/anthropic` | `ZAI_API_KEY` |
| `glm-cn` | openai-chat | `https://open.bigmodel.cn/api/paas/v4` | `ZHIPU_API_KEY` |
| `glm-anthropic-cn` | anthropic | `https://open.bigmodel.cn/api/anthropic` | `ZHIPU_API_KEY` |
| `opencode` (Zen) | openai-chat | `https://opencode.ai/zen/v1` | `OPENCODE_API_KEY` |
| `opencode-anthropic` | anthropic | `https://opencode.ai/zen` | `OPENCODE_API_KEY` |
| `opencode-go` | openai-chat | `https://opencode.ai/zen/go/v1` | `OPENCODE_API_KEY` |
| `opencode-go-anthropic` | anthropic | `https://opencode.ai/zen/go` | `OPENCODE_API_KEY` |
| `qwen` | openai-chat | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `DASHSCOPE_API_KEY` |
| `openrouter` | openai-chat | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| `groq` | openai-chat | `https://api.groq.com/openai/v1` | `GROQ_API_KEY` |
| `ollama` | openai-chat | `http://localhost:11434/v1` | `OLLAMA_API_KEY` (unused) |

## Configuring one without exporting anything

`kaipi provider` (or `/provider` in a session) asks for the vendor, its endpoint - editable,
because several vendors run a separate Chinese endpoint with separate keys - the key, and
the model ids you intend to use from it. `kaipi model` then switches between every model
you listed, across all configured vendors, and activates one.
In the terminal use Up/Down and Enter to choose a model. Esc cancels either command
without changing configuration, including while editing an endpoint or entering a key.

The provider number field starts empty. Type a number, or use Up/Down to fill it and
highlight the provider; Enter confirms. An existing provider opens an arrow-key menu
for refreshing, editing or clearing its configuration. Clearing only removes that
provider's saved URL, key and model list (and active selection if it was in use).
Other providers, history, prices and exported environment variables are retained.
Refresh previews kaipi's maintained online pricing catalog, then Enter saves and Esc cancels.
It retains custom model ids, credentials and the active model; `/model` immediately lists
new ids. A model must first be added to kaipi's online catalog to appear through refresh.

That is stored in `~/.config/kaipi/auth.toml`, mode 600, never in the project. The
environment still wins over it, so a one-off `MOONSHOT_API_KEY=... kaipi` overrides a saved
key without unsaving it. Neither place reaches the agent: its commands run without the key
variables, and any key in their output is redacted (see CONCEPTS.md).

`<PROVIDER>_BASE_URL` (dashes as underscores) overrides any base URL:
`ANTHROPIC_BASE_URL` puts a gateway in front of Anthropic, `KIMI_CN_BASE_URL` moves the
`kimi-cn` preset. The Chinese platforms of Kimi and GLM are separate accounts with separate
keys, so they are separate presets (`kimi-cn`, `kimi-anthropic-cn`, `glm-cn`,
`glm-anthropic-cn`) rather than a URL override on the international ones. DeepSeek has one
global endpoint.

### Declaring the bash tool

| Where | What is sent |
|---|---|
| first-party Anthropic | `{"type": "bash_20250124", "name": "bash"}` - the server-side tool, schema-less |
| an Anthropic-compatible gateway | `{name, description, input_schema}` - an ordinary custom tool |
| the other three protocols | an ordinary custom tool, always |

This distinction is not cosmetic. `bash_20250124` is implemented by Anthropic; a gateway
has never heard of that type, offers the model no tool at all, and the model can then only
describe what it would do - "I will look at the structure, please wait" - and stop. That
was a real bug, reported from a Moonshot session, and it is why `native_anthropic` is a
column in the preset table rather than a comparison against the string "anthropic".

## Streaming and retries

Core uses the built-in adapters' async streams and still accepts synchronous
`complete()` providers. The main model reuses one async client across tool steps
within a turn. Chat Completions merges tool calls by index and reads the
final usage packet. Responses uses the completed response for encrypted reasoning
and tool calls. Gemini uses `streamGenerateContent?alt=sse` and keeps signatures.
Anthropic's SDK assembles the final message with internal retries disabled.
The adapter also parses the raw tool arguments because the SDK can recover an
object from truncated JSON.
Compatible REST gateways may return a single JSON reply. If a gateway explicitly
rejects the stream options, the adapter can request the ordinary JSON form.

The turn loop allows two retries for transient network and server errors before
the first event. Once streaming begins, an incomplete response ends the turn.

Every provider translates the vendor's 429 into one `RateLimited`, carrying `retry-after`
when the vendor sends one, and `agent.run_turn` owns the waiting policy. This matters more
on Chinese entry-tier plans than the numbers suggest: an organisation limited to 3 requests
a minute cannot finish a six-command turn without waiting.

## Vendor notes

- **DeepSeek**: `deepseek-flash` and `deepseek-v4-pro` on both the OpenAI Chat and
  Anthropic endpoints. The Anthropic preset shares the DeepSeek model catalog, while
  retaining its own protocol, endpoint and credentials. The legacy Flash names
  `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` are still accepted by DeepSeek
  and billed as `deepseek-flash`. Packaged prices follow the official USD peak rates
  verified on 2026-11-27; off-peak is half price, so the fixed-rate ledger can overestimate
  actual charges. See [official pricing](https://api-docs.deepseek.com/quick_start/pricing/).
  Cache hits are reported as `prompt_cache_hit_tokens` on Chat and Anthropic-shaped
  usage on `/anthropic`; both feed the ledger.
- **Kimi**: K3.1 Pro and K3 are available on the international and China platforms.
  China uses separate credentials and RMB rates. The legacy K3 Messages ID
  `kimi-k3[1m]` can also be entered manually.
- **GLM**: GLM-5.3 and GLM-5.3-Flash use separate China and international prices.
  Coding Plan has its own points quota. Some Coding Plan accounts can use only the
  Chat Completions protocol for GLM-5.3.
- **OpenCode Go / Zen**: Zen uses pay-as-you-go pricing. Go's per-token rates measure
  how much of a subscription allowance is used. The local dollar estimate excludes
  the subscription fee and optional Extra Usage.
- **OpenRouter**: packaged numbers are a public catalog snapshot. The platform charges
  the actual routed backend's rates.
- **Ollama**: enter the IDs of the models installed locally. Local usage has no API rate.
- **Anthropic-compatible gateways** (`*-anthropic`): the client passes only `api_key`
  as an SDK credential, with `Authorization: Bearer` in the ordinary request headers.
  Passing the same key as both `api_key` and `auth_token` is rejected by newer SDKs.
  kaipi still sends its four
  `cache_control` breakpoints and reads Anthropic-shaped usage, but omits the
  preserved-thinking beta header and `thinking.block_binding`, which only Anthropic
  understands; the gateway's own thinking default applies.

## Where pricing.toml comes from

The first of `.kaipi/pricing.toml` in the project, `~/.config/kaipi/pricing.toml`, then the
copy shipped inside the package. Copy the packaged one to either location to correct a price
or add a vendor without editing site-packages.
Refreshed prices are stored separately in `~/.config/kaipi/catalog.json`: they override
packaged rows, while rows in the chosen project/user pricing file take priority. Refresh
does not overwrite either custom file or import remote endpoint settings.

**A project file's `[providers]` table is ignored**, with a warning. That table names an
endpoint URL and an environment variable to send there as a credential; a repository you
cloned must not get to choose either, or it could collect your API key and then answer as
the model - whose tool calls kaipi runs. Prices and the model choice from a project file are
honoured; endpoints come only from your user config or the packaged defaults.

## Choosing a model

- A model listed in `pricing.toml` names its provider and its four prices:
  `KAIPI_MODEL=deepseek-v4-flash`, `KAIPI_MODEL=kimi-k3`, `KAIPI_MODEL=glm-5.2`.
- Anything else works as `<provider>/<model id>` and is priced at 0 (the CLI warns):
  `KAIPI_MODEL=ollama/qwen3:32b`, `KAIPI_MODEL=openrouter/anthropic/claude-sonnet-5`.
- `<provider>/<model id>` also works for a listed model, and wins over the price row's
  provider: `kimi-anthropic/kimi-k2.6` goes to the endpoint and key you gave
  `kimi-anthropic` in `/provider`, priced as `kimi-k2.6`. `/model` always stores this form,
  so the provider you listed a model under is the one it is sent to.
- `/model` takes effect on the next turn of the current session; every node records the
  model it ran on and is priced at it. Switching pays one cache write (caches are
  model-scoped) and, on Anthropic, drops the previous model's thinking blocks from the
  prefix (they are model-bound), so it is not free - but it is not a new session either.

## What differs per protocol, and what the ledger does about it

| | anthropic | openai-responses | openai-chat | gemini |
|---|---|---|---|---|
| Cache control | explicit breakpoints, 5-min TTL | automatic prefix | automatic prefix (vendor-dependent) | implicit (2.5+) |
| Cache write cost | 1.25× | none | none | none |
| Reasoning carried across tool calls | thinking blocks (signed) | reasoning items (encrypted) | none (vendor-specific) | thought signatures |
| Refusal signalled by | `stop_reason: refusal` | `refusal` content part | `finish_reason: content_filter` | `finishReason: SAFETY` etc. |
| Token counting for previews | `count_tokens` | estimate | estimate | `countTokens` |

Bedrock and Vertex for Claude are not wired: the Anthropic SDK offers dedicated clients
for them but they pull in extra dependencies. `ANTHROPIC_BASE_URL` covers gateways.

## Verifying a protocol without a key

`scripts/mockapi.py` implements all four protocols strictly enough to be worth testing
against: it rejects anything that deviates from the documented request shape, and its
prefix cache is keyed on the actual bytes, with the same 20-position lookback the real one
uses. `uv run python scripts/smoke.py --mock --model <id>` therefore answers "are kaipi's
requests well formed, and are its prefixes stable and shared" for any protocol. It cannot
answer "does the live endpoint accept this".

What that run showed for each protocol, on the same scenario:

| protocol | siblings share the fork prefix | reasoning state replayed |
|---|---|---|
| anthropic | yes, byte-identical reads (breakpoints land on the marked fork) | thinking blocks, signature verified on every replay |
| openai-responses | yes, and the second reads further - the first warmed the shared read-only guard block | reasoning items with encrypted_content |
| gemini | yes, byte-identical reads | thoughtSignature on the function-call part |
| openai-chat | yes, byte-identical reads | none: the protocol carries no reasoning state |

## Verifying a new vendor

1. `kaipi provider` for the vendor, or `KAIPI_MODEL=<provider>/<model> uv run kaipi` to
   bypass the config file entirely; then ask for a two-command task.
2. Check the ledger line after the turn: uncached / cache read / output should match the
   vendor's dashboard for that request.
3. Check that the second turn shows cache reads at all; if not, the vendor does not
   report caching through the fields kaipi reads, and the ledger will under-report.

Prices in `pricing.toml` for non-Anthropic vendors come from public price pages and
carry the date they were taken; verify before relying on the totals.

## Image and PDF inputs

Attachment images/documents use Anthropic-shaped base64 blocks in the frozen payload.
Adapters translate them into Chat Completions `image_url` / `file`, Responses
`input_image` / `input_file`, or Gemini `inlineData`; Anthropic keeps the native blocks.
Text and extracted Office documents use text blocks on every protocol. Unsupported
media is not silently discarded: the selected model/gateway must support that media.
See the [OpenAI file input guide](https://developers.openai.com/api/docs/guides/file-inputs),
[Anthropic PDF guide](https://platform.claude.com/docs/en/build-with-claude/pdf-support),
and [Gemini document guide](https://ai.google.dev/gemini-api/docs/document-processing).
