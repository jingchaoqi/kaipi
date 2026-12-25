from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from kaipi import providers
from kaipi.model import Message, Usage
from kaipi.providers import gemini, openai_responses
from kaipi.providers.gemini import GeminiProvider
from kaipi.providers.openai_compat import OpenAICompatProvider, from_openai
from kaipi.providers.openai_responses import OpenAIResponsesProvider

MSGS: list[Message] = [
    {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    {
        "role": "assistant",
        "content": [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "ENC", "summary": []},
            {
                "type": "tool_use",
                "id": "c1",
                "name": "bash",
                "input": {"command": "ls"},
                "signature": "SIG",
            },
        ],
    },
    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "a.py"}]},
    {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
]


def _mock(handler: Any) -> httpx.Client:
    return httpx.Client(base_url="http://x", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("factory", [OpenAICompatProvider, OpenAIResponsesProvider, GeminiProvider])
def test_http_completion_errors(
    factory: type[OpenAICompatProvider | OpenAIResponsesProvider | GeminiProvider],
) -> None:
    provider = factory("test", base_url="http://localhost", api_key="test")
    replies = iter(
        [
            httpx.Response(429, headers={"Retry-After": "1.5"}, text="busy"),
            httpx.Response(503, text="unavailable"),
        ]
    )
    provider.client = _mock(lambda _: next(replies))
    with pytest.raises(providers.RateLimited, match="busy") as limit:
        provider.complete("system", MSGS[:1], [])
    assert limit.value.retry_after == 1.5
    with pytest.raises(httpx.HTTPStatusError) as failure:
        provider.complete("system", MSGS[:1], [])
    assert failure.value.response.status_code == 503


# --- factory -------------------------------------------------------------------------


def test_a_proxy_in_the_environment_does_not_crash_the_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """httpx picks proxies up from the environment and raises at client construction -
    before any request - when it meets a socks5 proxy without socksio installed. Users do
    run behind one, so socksio ships with kaipi; nothing imports it without a proxy set."""
    for var in ("ANTHROPIC", "DEEPSEEK", "GEMINI", "OPENAI"):
        monkeypatch.setenv(f"{var}_API_KEY", "k")
    for scheme in ("socks5://127.0.0.1:1080", "http://127.0.0.1:1080"):
        monkeypatch.setenv("all_proxy", scheme)
        monkeypatch.setenv("https_proxy", scheme)
        for name, model in (
            ("anthropic", "claude-opus-5"),
            ("deepseek", "deepseek-v4-flash"),
            ("openai", "gpt-5.6-terra"),
            ("gemini", "gemini-3.7-flash"),
        ):
            providers.build(model, {}, provider_of=name)


def test_loopback_is_never_sent_through_a_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy is for the internet. Routing a local mock or an ollama on 127.0.0.1 through
    it is how those break on a machine that has one - and the user should not have to know
    that, so kaipi decides it rather than asking for a no_proxy."""
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:1080")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1080")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1080")
    assert not providers.http("http://127.0.0.1:8123/v1", {})._mounts
    assert not providers.http("http://localhost:11434/v1", {})._mounts
    assert providers.http("https://api.moonshot.cn/v1", {})._mounts, "a real endpoint still uses it"


def test_factory_picks_wire_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "k1")
    monkeypatch.setenv("GEMINI_API_KEY", "k2")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k3")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k4")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://box:11434/v1")
    assert isinstance(
        providers.build("gpt-5.6-terra", {}, provider_of="openai"), OpenAIResponsesProvider
    )
    assert isinstance(providers.build("gemini-3.7-flash", {}, provider_of="gemini"), GeminiProvider)
    p = providers.build("deepseek-v4-flash", {}, provider_of="deepseek")
    assert isinstance(p, OpenAICompatProvider)
    assert str(p.client.base_url).startswith("https://api.deepseek.com")
    assert p.client.headers["authorization"] == "Bearer k3"
    # <provider>/<model> for anything not in pricing.toml; env overrides the base url
    q = providers.build("ollama/qwen3:32b", {})
    assert isinstance(q, OpenAICompatProvider) and q.model == "qwen3:32b"
    assert str(q.client.base_url).startswith("http://box:11434")
    custom = {"vllm": providers.ProviderConfig(api="openai-chat", base_url="http://l:8000/v1")}
    assert providers.build("vllm/llama", custom).model == "llama"
    with pytest.raises(ValueError):
        providers.build("nope", {})
    with pytest.raises(ValueError):
        providers.build("nope/m", {})
    from kaipi.providers.anthropic import AnthropicProvider

    assert isinstance(
        providers.build("claude-opus-5", {}, provider_of="anthropic"), AnthropicProvider
    )


# --- OpenAI Responses --------------------------------------------------------------------


def test_responses_items_roundtrip() -> None:
    items = openai_responses.to_items(MSGS)
    assert [i.get("type") or i["role"] for i in items] == [
        "user",
        "reasoning",
        "function_call",
        "function_call_output",
        "assistant",
    ]
    assert items[1] == {
        "type": "reasoning",
        "id": "rs_1",
        "encrypted_content": "ENC",
        "summary": [],
    }
    assert items[2]["call_id"] == "c1" and json.loads(items[2]["arguments"]) == {"command": "ls"}
    assert items[3] == {"type": "function_call_output", "call_id": "c1", "output": "a.py"}


def test_responses_end_to_end() -> None:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "output": [
                    {"type": "reasoning", "id": "rs_9", "encrypted_content": "E9", "summary": []},
                    {
                        "type": "function_call",
                        "call_id": "call_9",
                        "name": "bash",
                        "arguments": '{"command":"pwd"}',
                    },
                ],
                "status": "completed",
                "usage": {
                    "input_tokens": 120,
                    "output_tokens": 30,
                    "input_tokens_details": {"cached_tokens": 100},
                },
            },
        )

    p = OpenAIResponsesProvider("gpt-x", base_url="http://x", api_key="k")
    p.client = _mock(handler)
    r = p.complete("SYS", MSGS[:1], [])
    body = seen[0]
    assert body["instructions"] == "SYS" and body["store"] is False
    assert body["include"] == ["reasoning.encrypted_content"]
    assert body["tools"][0]["name"] == "bash" and body["tools"][0]["strict"] is True
    assert r.stop_reason == "tool_use"
    assert r.content[0]["type"] == "reasoning" and r.content[0]["encrypted_content"] == "E9"
    assert r.content[1] == {
        "type": "tool_use",
        "id": "call_9",
        "name": "bash",
        "input": {"command": "pwd"},
    }
    assert r.usage == Usage(input_uncached=20, cache_read=100, output=30)
    # replaying the reply keeps the reasoning item verbatim
    replay = openai_responses.to_items([{"role": "assistant", "content": r.content}])
    assert replay[0] == {
        "type": "reasoning",
        "id": "rs_9",
        "encrypted_content": "E9",
        "summary": [],
    }


def test_responses_stop_reasons() -> None:
    content, stop = openai_responses.from_output(
        {
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}],
            "incomplete_details": {"reason": "max_output_tokens"},
        }
    )
    assert content == [{"type": "text", "text": "hi"}] and stop == "max_tokens"


def test_refusals_and_output_limits_override_tool_calls() -> None:
    call = {"type": "function_call", "name": "bash", "call_id": "c1", "arguments": "{"}
    for reason, stop in [("max_output_tokens", "max_tokens"), ("content_filter", "refusal")]:
        data = {"output": [call], "incomplete_details": {"reason": reason}}
        assert openai_responses.from_output(data)[1] == stop
    refusal = {"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}
    expected = ([{"type": "text", "text": "no"}], "refusal")
    assert openai_responses.from_output({"output": [refusal]}) == expected
    assert from_openai({"message": {"refusal": "no"}, "finish_reason": "stop"}) == expected

    parts = [{"functionCall": {"name": "bash"}}]
    candidate = {"content": {"parts": parts}, "finishReason": "MAX_TOKENS"}
    assert gemini.from_candidate({"candidates": [candidate]}, 1)[1] == "max_tokens"
    assert gemini.from_candidate({"promptFeedback": {"blockReason": "SAFETY"}}, 1)[1] == "refusal"


# --- Gemini --------------------------------------------------------------------------


def test_gemini_contents_keep_thought_signatures() -> None:
    c = gemini.to_contents(MSGS)
    assert [x["role"] for x in c] == ["user", "model", "user", "model"]
    assert c[1]["parts"] == [
        {"functionCall": {"name": "bash", "args": {"command": "ls"}}, "thoughtSignature": "SIG"}
    ]
    assert c[2]["parts"] == [{"functionResponse": {"name": "bash", "response": {"output": "a.py"}}}]


def test_gemini_end_to_end() -> None:
    seen: list[tuple[str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.path, json.loads(req.content)))
        if req.url.path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 7})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "thinking...", "thought": True},
                                {
                                    "functionCall": {"name": "bash", "args": {"command": "ls"}},
                                    "thoughtSignature": "TS",
                                },
                            ],
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 50,
                    "cachedContentTokenCount": 40,
                    "candidatesTokenCount": 5,
                    "thoughtsTokenCount": 12,
                },
            },
        )

    p = GeminiProvider("gemini-x", base_url="http://x", api_key="k")
    p.client = _mock(handler)
    r = p.complete("SYS", MSGS[:1], [])
    path, body = seen[0]
    assert path == "/models/gemini-x:generateContent"
    assert body["systemInstruction"] == {"parts": [{"text": "SYS"}]}
    assert body["tools"][0]["functionDeclarations"][0]["name"] == "bash"
    assert r.stop_reason == "tool_use"
    assert r.content == [
        {
            "type": "tool_use",
            "id": "call_1_1",
            "name": "bash",
            "input": {"command": "ls"},
            "signature": "TS",
        }
    ]
    assert r.usage == Usage(input_uncached=10, cache_read=40, output=17)
    assert p.count_tokens("abc") == 7


def test_gemini_finish_reasons() -> None:
    assert (
        gemini.from_candidate(
            {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "MAX_TOKENS"}]},
            1,
        )[1]
        == "max_tokens"
    )
    assert (
        gemini.from_candidate(
            {"candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}]}, 1
        )[1]
        == "refusal"
    )
    assert gemini.from_candidate(
        {"candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}]}, 1
    ) == ([{"type": "text", "text": "ok"}], "end_turn")


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize(
    ("name", "env"),
    [
        ("anthropic", "ANTHROPIC_API_KEY"),
        ("deepseek-anthropic", "DEEPSEEK_API_KEY"),
        ("kimi-anthropic", "MOONSHOT_API_KEY"),
        ("glm-anthropic", "ZAI_API_KEY"),
        ("opencode-go-anthropic", "OPENCODE_API_KEY"),
    ],
)
def test_anthropic_uses_one_sdk_credential_and_ignores_unrelated_auth_settings(
    monkeypatch: pytest.MonkeyPatch, name: str, env: str, saved: bool
) -> None:
    import anthropic

    from kaipi.providers.anthropic import AnthropicProvider

    monkeypatch.setenv("ANTHROPIC_API_KEY", "unrelated-api-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "unrelated-token")
    monkeypatch.setenv("ANTHROPIC_PROFILE", "unrelated-profile")
    if saved:
        monkeypatch.delenv(env, raising=False)
        providers.save_auth(name, api_key="selected-key")
    else:
        monkeypatch.setenv(env, "selected-key")
    sdk = anthropic.Anthropic

    def exclusive(**kwargs: Any) -> anthropic.Anthropic:
        # SDK 1.3 accepted two credentials; enforce the newer contract in locked tests too.
        modes = ("api_key", "auth_token", "credentials", "config", "profile")
        assert [k for k in modes if kwargs.get(k) is not None] == ["api_key"]
        return sdk(**kwargs)

    monkeypatch.setattr(anthropic, "Anthropic", exclusive)
    p = providers.build(f"{name}/test-model", {})
    assert isinstance(p, AnthropicProvider)
    try:
        assert p.client.api_key == "selected-key"
        assert p.client.auth_token is None
        bearer = p.client.default_headers.get("Authorization")
        if name == "anthropic":
            assert bearer in (None, "Bearer selected-key")  # SDKs differ in their native key header
        else:
            assert bearer == "Bearer selected-key"
    finally:
        p.client.close()


def test_vendor_presets_in_both_protocols(monkeypatch: pytest.MonkeyPatch) -> None:
    from kaipi.providers.anthropic import AnthropicProvider

    monkeypatch.setenv("MOONSHOT_API_KEY", "km")
    monkeypatch.setenv("ZAI_API_KEY", "kz")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "kd")
    monkeypatch.setenv("OPENCODE_API_KEY", "ko")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    kimi = providers.build("kimi-k3", {}, provider_of="kimi")
    assert isinstance(kimi, OpenAICompatProvider)
    assert str(kimi.client.base_url).startswith("https://api.moonshot.ai/v1")
    k3 = providers.build("kimi-anthropic/kimi-k3[1m]", {})
    assert isinstance(k3, AnthropicProvider) and k3.compat and k3.model == "kimi-k3[1m]"
    assert str(k3.client.base_url).startswith("https://api.moonshot.ai/anthropic")
    assert k3.client.api_key == "km" and k3.client.auth_token is None
    glm = providers.build("glm-anthropic/glm-5.2[1m]", {})
    assert str(glm.client.base_url).startswith("https://api.z.ai/api/anthropic")  # type: ignore[attr-defined]
    ds = providers.build("deepseek-anthropic/deepseek-v4-pro", {})
    assert str(ds.client.base_url).startswith("https://api.deepseek.com/anthropic")  # type: ignore[attr-defined]
    go = providers.build("opencode-go/kimi-k3", {}, provider_of="opencode-go")
    assert isinstance(go, OpenAICompatProvider) and go.model == "kimi-k3"  # prefix stripped
    assert str(go.client.base_url).startswith("https://opencode.ai/zen/go/v1")
    goa = providers.build("opencode-go-anthropic/claude-opus-5", {})
    assert str(goa.client.base_url).startswith("https://opencode.ai/zen/go")  # type: ignore[attr-defined]
    monkeypatch.setenv("KIMI_ANTHROPIC_BASE_URL", "https://api.moonshot.cn/anthropic")
    cn = providers.build("kimi-anthropic/kimi-k3[1m]", {})
    assert str(cn.client.base_url).startswith("https://api.moonshot.cn/anthropic")  # type: ignore[attr-defined]


def test_compat_gateways_get_no_preserved_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    from kaipi.providers.anthropic import AnthropicProvider

    native = AnthropicProvider("claude-opus-5", api_key="k")
    gw = AnthropicProvider(
        "kimi-k3[1m]", base_url="https://api.moonshot.ai/anthropic", api_key="k", compat=True
    )
    msgs: list[Message] = [{"role": "user", "content": [{"type": "text", "text": "a"}]}]
    assert "thinking" in native._request("S", msgs, [])
    body = gw._request("S", msgs, [])
    assert "thinking" not in body
    assert body["messages"][0]["content"][-1]["cache_control"] == {
        "type": "ephemeral"
    }  # breakpoints stay


def test_provider_credentials_round_trip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """What `/provider` writes is what `build` reads back - no export in between."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_BASE_URL", raising=False)

    path = providers.save_auth(
        "kimi", "https://api.moonshot.cn/v1", "sk-secret", ["kimi-k2.6", "kimi-k2.7-code"]
    )
    assert path.stat().st_mode & 0o077 == 0, "a file holding a key must not be group/world readable"
    providers.use_model("kimi", "kimi-k2.6")
    assert providers.active_model() == "kimi/kimi-k2.6"

    p = providers.build("kimi-k2.6", {}, provider_of="kimi")
    assert isinstance(p, OpenAICompatProvider)
    assert str(p.client.base_url).startswith("https://api.moonshot.cn")  # the edited endpoint
    assert p.client.headers["Authorization"] == "Bearer sk-secret"

    # a second provider: adding it leaves the first alone, and /model sees both vendors' models
    providers.save_auth(
        "deepseek", "https://api.deepseek.com/v1", "sk-other", ["deepseek-v4-flash"]
    )
    assert providers.auth()["providers"]["kimi"]["api_key"] == "sk-secret"
    assert providers.configured_models() == [
        ("kimi", "kimi-k2.6"),
        ("kimi", "kimi-k2.7-code"),
        ("deepseek", "deepseek-v4-flash"),
    ]
    # switching to another vendor's model is the same gesture as switching within one
    providers.use_model("deepseek", "deepseek-v4-flash")
    assert providers.active_model() == "deepseek/deepseek-v4-flash"
    providers.use_model("ollama", "qwen3:32b")
    assert providers.active_model() == "ollama/qwen3:32b"
    providers.use_model("kimi", "kimi-k2.6")

    # and the environment still wins, so a one-off export overrides the file
    monkeypatch.setenv("MOONSHOT_API_KEY", "sk-from-env")
    q = providers.build("kimi-k2.6", {}, provider_of="kimi")
    assert isinstance(q, OpenAICompatProvider)
    assert q.client.headers["Authorization"] == "Bearer sk-from-env"


def test_the_key_file_is_private_before_the_key_is_in_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import os

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    modes: list[int] = []
    real = os.fdopen

    def spy(fd: int, *a: Any, **kw: Any) -> Any:
        modes.append(os.fstat(fd).st_mode & 0o777)  # the moment before the key is written
        return real(fd, *a, **kw)

    monkeypatch.setattr(os, "fdopen", spy)
    providers.save_auth("kimi", "", "sk-first-secret-value")
    providers.auth_file().chmod(0o644)  # an older kaipi, or a hand edit, left it readable
    providers.save_auth("kimi", "", "sk-second-secret-value")
    assert modes == [0o600, 0o600]


def test_a_command_the_agent_runs_cannot_hand_a_key_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kaipi import agent

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    saved, exported = "sk-saved-0123456789abcdef", "sk-exported-0123456789abcdef"
    providers.save_auth("kimi-anthropic-cn", "", saved)
    monkeypatch.setenv("MOONSHOT_CN_API_KEY", exported)
    monkeypatch.setenv("KAIPI_HARMLESS", "still-here")

    out = agent.run_bash('env; cat "$XDG_CONFIG_HOME/kaipi/auth.toml"', tmp_path)
    assert "MOONSHOT_CN_API_KEY" not in out and "KAIPI_HARMLESS=still-here" in out
    assert saved not in out and "[kaipi: API key redacted]" in out
    # a key the command got from somewhere else than the environment is caught the same way
    assert exported not in agent.run_bash(f"echo {exported}", tmp_path)

    # a provider pricing.toml declares, under a variable no preset uses
    custom = {"gw": providers.ProviderConfig(api="openai-chat", api_key_env="GW_SECRET_TOKEN")}
    monkeypatch.setenv("GW_SECRET_TOKEN", "gw-0123456789abcdef")
    providers.build("gw/some-model", custom)
    out = agent.run_bash("env; echo gw-0123456789abcdef", tmp_path)
    assert "GW_SECRET_TOKEN" not in out and "gw-0123456789abcdef" not in out


def test_a_missing_key_is_a_sentence_not_a_401(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    with pytest.raises(ValueError, match="kaipi provider"):
        providers.build("kimi-k2.6", {}, provider_of="kimi")
    # ollama authenticates nobody, so it must not be caught by that check
    assert providers.build("ollama/qwen3:32b", {})


def test_the_model_goes_to_the_provider_it_was_listed_under(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`kimi-k2.6` is priced under `kimi` (OpenAI-compatible, .ai). A user who listed it under
    `kimi-anthropic` with the .cn endpoint must be routed there, and still see the price."""
    from kaipi import ledger
    from kaipi.providers.anthropic import AnthropicProvider

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    monkeypatch.delenv("KIMI_ANTHROPIC_BASE_URL", raising=False)
    providers.save_auth(
        "kimi-anthropic", "https://api.moonshot.cn/anthropic", "sk-cn", ["kimi-k2.6"]
    )
    providers.use_model("kimi-anthropic", "kimi-k2.6")
    spec = providers.active_model()
    assert spec == "kimi-anthropic/kimi-k2.6"

    pricing = ledger.Pricing.load()
    price = pricing.find(spec)
    assert price is not None and price.provider == "kimi-anthropic"
    assert price.input == pricing.models["kimi-k2.6"].input, "the price follows the model id"
    assert pricing.split(spec) == ("kimi-anthropic", "kimi-k2.6")
    assert pricing.split("claude-opus-5") == ("anthropic", "claude-opus-5")
    assert pricing.find("kimi-anthropic/no-such-model") is None
    assert pricing.price("kimi-anthropic/no-such-model").provider == "kimi-anthropic"

    p = providers.build(spec, {})
    assert isinstance(p, AnthropicProvider) and p.model == "kimi-k2.6"
    assert str(p.client.base_url).startswith("https://api.moonshot.cn/anthropic")


def test_model_ids_are_parsed_the_way_people_type_them() -> None:
    want = ["kimi-k2.7-code", "kimi-k2.6"]
    assert providers.parse_models("kimi-k2.7-code,kimi-k2.6") == want
    assert providers.parse_models("kimi-k2.7-code，kimi-k2.6") == want, "full-width comma"
    assert providers.parse_models("  kimi-k2.7-code ,  kimi-k2.6 ") == want, "spaces around"
    assert providers.parse_models("kimi-k2.7-code kimi-k2.6") == want, "whitespace alone"
    assert providers.parse_models("kimi-k2.7-code，， kimi-k2.6,") == want, "repeats and a tail"
    assert providers.parse_models("") == []


def test_the_chinese_platforms_are_their_own_presets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Kimi and GLM run a Chinese platform on a separate account: its own endpoint, its own
    key. A preset each, so nobody has to retype a URL, and the international key never
    leaks to the other endpoint through a shared environment variable."""
    from kaipi import ledger
    from kaipi.providers.anthropic import AnthropicProvider

    cn = {
        "kimi-cn": ("openai-chat", "https://api.moonshot.cn/v1", "MOONSHOT_CN_API_KEY"),
        "kimi-anthropic-cn": (
            "anthropic",
            "https://api.moonshot.cn/anthropic",
            "MOONSHOT_CN_API_KEY",
        ),
        "glm-cn": ("openai-chat", "https://open.bigmodel.cn/api/paas/v4", "ZHIPU_API_KEY"),
        "glm-anthropic-cn": (
            "anthropic",
            "https://open.bigmodel.cn/api/anthropic",
            "ZHIPU_API_KEY",
        ),
    }
    for name, (api, url, env) in cn.items():
        cfg = providers.BUILTIN[name]
        assert (cfg.api, cfg.base_url, cfg.api_key_env) == (api, url, env), name
        assert cfg.api_key_env != providers.BUILTIN[name.removesuffix("-cn")].api_key_env

    monkeypatch.setenv("MOONSHOT_CN_API_KEY", "sk-cn")
    p = providers.build("kimi-anthropic-cn/kimi-k2.7-code", {})
    assert isinstance(p, AnthropicProvider) and p.compat and p.model == "kimi-k2.7-code"
    assert str(p.client.base_url).startswith("https://api.moonshot.cn/anthropic")
    assert ledger.Pricing.load().find("kimi-anthropic-cn/kimi-k2.7-code") is not None


def test_incomplete_responses_item_cannot_run() -> None:
    item = {
        "type": "function_call",
        "status": "incomplete",
        "name": "bash",
        "arguments": '{"command":"printf ok"}',
        "call_id": "c1",
    }
    _, reason = openai_responses.from_output({"status": "completed", "output": [item]})
    assert reason == "incomplete_stream"


@pytest.mark.parametrize("callback", [False, True])
def test_stream_preserves_application_errors(callback: bool) -> None:
    from kaipi.providers import streaming

    def fail(_: str) -> None:
        raise RuntimeError("display failure")

    class Broken(OpenAICompatProvider):
        async def stream(
            self,
            system: str,
            messages: list[Message],
            cache_points: list[int],
            progress: streaming.Request,
        ) -> providers.Reply:
            progress.delta("partial")
            raise RuntimeError("adapter failure")

    p = Broken("test", base_url="http://localhost")
    with pytest.raises(RuntimeError, match="display failure" if callback else "adapter failure"):
        streaming.request(p, "system", [], [], publish=fail if callback else lambda _: None)
