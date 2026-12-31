"""Router fallback chain tests using respx."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from k3code.errors import AllProvidersUnreachable
from k3code.providers.openai_compat import OpenAICompatProvider
from k3code.providers.types import Message, ToolSpec
from k3code.router import CooldownStore, Router, RouterEvent, build_chain
from k3code.router.classifier import FailoverReason, classify_api_error

# ── Fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def provider_factory():
    """Create a provider that uses a mock httpx client."""

    def _make(responses: list[httpx.Response | Exception]):
        mock_client = AsyncMock(spec=httpx.AsyncClient)
        mock_client.send = AsyncMock(side_effect=responses)
        mock_client.build_request = MagicMock(return_value=MagicMock())
        mock_client.aclose = AsyncMock()
        provider = OpenAICompatProvider(
            name="test",
            base_url="https://api.test.com",
            api_key="test-key",
            client=mock_client,
        )
        return provider, mock_client

    return _make


@pytest.fixture
def sample_messages():
    return [Message(role="user", content="Hello")]


@pytest.fixture
def sample_tools():
    return [ToolSpec(name="test_tool", description="A test", parameters={}, side_effect=False)]


# ── Router tests ───────────────────────────────────────────────────────


@respx.mock
async def test_router_retries_then_fails_over(sample_messages, sample_tools, provider_factory):
    """Primary 500 x3 → secondary succeeds; events recorded."""
    events: list[RouterEvent] = []

    def on_event(e: RouterEvent):
        events.append(e)

    # Primary: 500 three times
    primary_responses = [
        httpx.Response(500, json={"error": {"message": "Internal server error"}}),
        httpx.Response(500, json={"error": {"message": "Internal server error"}}),
        httpx.Response(500, json={"error": {"message": "Internal server error"}}),
    ]
    primary, _ = provider_factory(primary_responses)

    # Secondary: succeeds
    success_chunk = 'data: {"choices":[{"delta":{"content":"Hi"}}]}\ndata: {"choices":[{"delta":{}}]}\ndata: [DONE]\n'
    secondary_responses = [httpx.Response(200, text=success_chunk, headers={"content-type": "text/event-stream"})]
    secondary, _ = provider_factory(secondary_responses)

    chain = build_chain([primary, secondary], [["model-1"], ["model-2"]])
    router = Router(chain, max_retries=2, base_delay=0.01, max_delay=0.05, on_event=on_event)

    result = await router.complete(sample_messages, sample_tools)

    assert result.content == "Hi"
    assert result.role == "assistant"
    # Events: 3 attempts on primary, 1 failover, 1 attempt on secondary
    attempt_events = [e for e in events if e.kind == "router.attempt"]
    failover_events = [e for e in events if e.kind == "router.failover"]
    assert len(attempt_events) == 4  # 3 primary + 1 secondary
    assert len(failover_events) == 1
    assert failover_events[0].reason == "server"


@respx.mock
async def test_router_401_immediate_failover(sample_messages, sample_tools, provider_factory):
    """Primary 401 → immediate failover with no retries."""
    events: list[RouterEvent] = []

    def on_event(e: RouterEvent):
        events.append(e)

    primary_responses = [
        httpx.Response(401, json={"error": {"message": "Invalid API key"}}),
    ]
    primary, _ = provider_factory(primary_responses)

    success_chunk = 'data: {"choices":[{"delta":{"content":"OK"}}]}\ndata: {"choices":[{"delta":{}}]}\ndata: [DONE]\n'
    secondary_responses = [httpx.Response(200, text=success_chunk, headers={"content-type": "text/event-stream"})]
    secondary, _ = provider_factory(secondary_responses)

    chain = build_chain([primary, secondary], [["model-1"], ["model-2"]])
    router = Router(chain, max_retries=2, base_delay=0.01, max_delay=0.05, on_event=on_event)

    result = await router.complete(sample_messages, sample_tools)

    assert result.content == "OK"
    attempt_events = [e for e in events if e.kind == "router.attempt"]
    failover_events = [e for e in events if e.kind == "router.failover"]
    # Only 1 attempt on primary (no retries for auth), 1 on secondary
    assert len(attempt_events) == 2
    assert len(failover_events) == 1
    assert failover_events[0].reason == "auth"


@respx.mock
async def test_router_429_retry_after_cooldown(sample_messages, sample_tools, provider_factory):
    """429 with Retry-After header → cooldown respected."""
    events: list[RouterEvent] = []

    def on_event(e: RouterEvent):
        events.append(e)

    # Primary: 429 with Retry-After, then succeeds
    primary_responses = [
        httpx.Response(429, headers={"Retry-After": "1"}, json={"error": {"message": "Rate limited"}}),
        httpx.Response(
            200,
            text='data: {"choices":[{"delta":{"content":"After wait"}}]}\ndata: [DONE]\n',
            headers={"content-type": "text/event-stream"},
        ),
    ]
    primary, _ = provider_factory(primary_responses)

    chain = build_chain([primary], [["model-1"]])
    router = Router(chain, max_retries=2, base_delay=0.01, max_delay=0.05, on_event=on_event)

    result = await router.complete(sample_messages, sample_tools)

    assert result.content == "After wait"
    # Should have retried once (the 429 triggered retry)
    attempt_events = [e for e in events if e.kind == "router.attempt"]
    assert len(attempt_events) == 2


@respx.mock
async def test_router_all_network_all_providers_unreachable(sample_messages, sample_tools, provider_factory):
    """Every entry raises ConnectError → AllProvidersUnreachable."""
    events: list[RouterEvent] = []

    def on_event(e: RouterEvent):
        events.append(e)

    # Exception *instances* (not a called function) so AsyncMock raises them lazily,
    # one per entry (max_retries=0 means exactly one send() per entry).
    primary, _ = provider_factory([httpx.ConnectError("Connection refused")])
    secondary, _ = provider_factory([httpx.ConnectError("Connection refused")])

    chain = build_chain([primary, secondary], [["model-1"], ["model-2"]])
    router = Router(chain, max_retries=0, base_delay=0.01, max_delay=0.05, on_event=on_event)

    with pytest.raises(AllProvidersUnreachable) as exc_info:
        await router.complete(sample_messages, sample_tools)

    assert exc_info.value.attempts == 2
    exhausted = [e for e in events if e.kind == "router.exhausted"]
    assert len(exhausted) == 1


async def test_model_fallback_within_provider(sample_messages, sample_tools, provider_factory):
    """Model list fallback within one provider."""
    events: list[RouterEvent] = []

    def on_event(e: RouterEvent):
        events.append(e)

    # First model fails with bad_request (terminal), second succeeds
    fail_response = httpx.Response(400, json={"error": {"message": "Model not found", "code": "model_not_found"}})
    success_chunk = 'data: {"choices":[{"delta":{"content":"Model 2 works"}}]}\ndata: [DONE]\n'
    success_response = httpx.Response(200, text=success_chunk, headers={"content-type": "text/event-stream"})

    mock_client = AsyncMock(spec=httpx.AsyncClient)
    mock_client.send = AsyncMock(side_effect=[fail_response, success_response])
    mock_client.build_request = MagicMock(return_value=MagicMock())
    mock_client.aclose = AsyncMock()

    provider = OpenAICompatProvider(
        name="test",
        base_url="https://api.test.com",
        api_key="test-key",
        client=mock_client,
    )

    # One provider, two models
    chain = build_chain([provider], [["model-1", "model-2"]])
    router = Router(chain, max_retries=0, on_event=on_event)

    result = await router.complete(sample_messages, sample_tools)

    assert result.content == "Model 2 works"
    failover_events = [e for e in events if e.kind == "router.failover"]
    assert len(failover_events) == 1
    assert failover_events[0].extra.get("model") == "model-2"


# ── Classifier tests ───────────────────────────────────────────────────


def test_classifier_rate_limit():
    result = classify_api_error(Exception("Rate limit"), provider="test", model="m1")
    assert result.reason == FailoverReason.rate_limit


def test_classifier_quota():
    exc = Exception("Insufficient credits")
    result = classify_api_error(exc, provider="test", model="m1")
    assert result.reason == FailoverReason.quota


def test_classifier_auth():
    result = classify_api_error(Exception("auth"), provider="test", model="m1")
    # Note: classifier needs proper exception with status_code
    # This is a basic test; real classification happens through ProviderError
    assert result.reason in (FailoverReason.auth, FailoverReason.unknown)


def test_classifier_context_overflow():
    exc = Exception("Context length exceeded, max tokens 4096")
    result = classify_api_error(exc, provider="test", model="m1")
    assert result.reason == FailoverReason.context_overflow


def test_classifier_network():
    exc = httpx.ConnectError("Connection refused")
    result = classify_api_error(exc, provider="test", model="m1")
    assert result.reason == FailoverReason.network
    # nothing is listening: the router fails over instead of retrying the same entry
    assert result.connect_failed


def test_classifier_network_midstream_is_not_a_connect_failure():
    # a reset or a dropped stream is worth a retry: only a connect failure is not
    for exc in (httpx.ReadError("connection reset by peer"), httpx.RemoteProtocolError("server disconnected")):
        assert not classify_api_error(exc, provider="test", model="m1").connect_failed, exc
    assert classify_api_error(httpx.ReadError("reset"), provider="test", model="m1").reason == FailoverReason.network


def test_classifier_connect_timeout_is_a_connect_failure():
    # no connection was made, so waiting for the network helps and a retry of the same host does not
    for exc in (httpx.ConnectTimeout(""), httpx.ConnectTimeout("timed out")):
        result = classify_api_error(exc, provider="test", model="m1")
        assert result.reason == FailoverReason.network and result.connect_failed, exc
    assert classify_api_error(httpx.ReadTimeout("timed out"), provider="test", model="m1").reason == (
        FailoverReason.timeout
    )


async def test_router_connect_timeout_is_unreachable_after_one_attempt(sample_messages, sample_tools, provider_factory):
    """The turn must reach the layer that waits for the network, not end with "all provider entries failed"."""
    events: list[RouterEvent] = []
    provider, _ = provider_factory([httpx.ConnectTimeout("")] * 3)
    router = Router(build_chain([provider], [["model-1"]]), max_retries=2, base_delay=0.0, on_event=events.append)

    with pytest.raises(AllProvidersUnreachable):
        await router.complete(sample_messages, sample_tools)

    assert len([e for e in events if e.kind == "router.attempt"]) == 1


async def test_router_connect_failure_fails_over_without_retrying(sample_messages, sample_tools, provider_factory):
    """A refused connection is not a blip: one attempt on that entry, then the next one, no backoff."""
    events: list[RouterEvent] = []
    primary, _ = provider_factory([httpx.ConnectError("Connection refused")])
    success_chunk = 'data: {"choices":[{"delta":{"content":"Hi"}}]}\ndata: {"choices":[{"delta":{}}]}\ndata: [DONE]\n'
    secondary, _ = provider_factory(
        [httpx.Response(200, text=success_chunk, headers={"content-type": "text/event-stream"})]
    )
    chain = build_chain([primary, secondary], [["model-1"], ["model-2"]])
    # A long base delay proves no retry sleep happens: a retry would take 10 s.
    router = Router(chain, max_retries=2, base_delay=10.0, max_delay=10.0, on_event=events.append)

    result = await router.complete(sample_messages, sample_tools)

    assert result.content == "Hi"
    assert not [e for e in events if e.kind == "router.retry"]
    attempts = [(e.provider, e.attempt) for e in events if e.kind == "router.attempt"]
    assert attempts == [("test", 1), ("test", 1)]


# ── Cooldown tests ─────────────────────────────────────────────────────


def test_cooldown_arms_and_expires():
    store = CooldownStore()
    seconds = store.arm(
        FailoverReason.rate_limit,
        provider="test",
        model="model-1",
        base_url="https://api.test.com",
        retry_after=1.0,
        backoff_count=0,
    )
    assert seconds == 1
    assert store.in_cooldown(provider="test", model="model-1", base_url="https://api.test.com")

    # Advance time
    import time

    time.sleep(1.1)
    assert not store.in_cooldown(provider="test", model="model-1", base_url="https://api.test.com")


def test_cooldown_exponential_fallback():
    store = CooldownStore()
    seconds = store.arm(
        FailoverReason.quota,
        provider="test",
        model="model-1",
        base_url="https://api.test.com",
        retry_after=None,
        backoff_count=0,
    )
    assert seconds == 60  # base cooldown


# ── Chain building ────────────────────────────────────────────────────


def test_build_chain_expands_models():
    mock_providers = [MagicMock(), MagicMock()]
    chain = build_chain(mock_providers, [["a", "b"], ["c"]])
    assert len(chain) == 3
    assert chain[0].model == "a"
    assert chain[1].model == "b"
    assert chain[2].model == "c"
    assert chain[0].provider_index == 0
    assert chain[2].provider_index == 1


@pytest.mark.parametrize(
    "message",
    [
        "max_tokens: 8192 > 4096, which is the maximum allowed number of output tokens for claude-3-haiku",
        "max_tokens is too large: 8192. This model supports at most 4096 completion tokens",
        "Invalid value for max_completion_tokens: exceeds the output token limit of this model",
    ],
)
def test_rejected_output_token_cap_is_entry_specific_not_context_overflow(message):
    """A 400 about the output cap used to be context_overflow, which aborts the fallback walk (no failover, and
    nothing compaction could fix): the healthy next entry got zero calls on every unattended tick."""
    from k3code.providers.base import ProviderError

    err = ProviderError(message, status_code=400)
    assert classify_api_error(err, provider="p", model="m").reason == FailoverReason.bad_request


def test_a_genuine_context_overflow_is_still_context_overflow():
    from k3code.providers.base import ProviderError

    msg = "This model's maximum context length is 8192 tokens, however you requested 9000"
    err = ProviderError(msg, status_code=400)
    assert classify_api_error(err, provider="p", model="m").reason == FailoverReason.context_overflow


@pytest.mark.parametrize("status", [500, 502, 503, 529])
@pytest.mark.parametrize(
    "message",
    [
        "upstream error: failed to count input token usage",
        "internal error: token limit bookkeeping failed",
        "backend crashed: too many tokens in flight, exceeds the limit of workers",
        "upstream error: could not read prompt length from cache, context size unknown",
    ],
)
def test_server_error_with_generic_token_wording_is_server_not_context_overflow(status, message):
    """A 5xx body that merely mentions tokens used to be context_overflow, which stops the fallback walk and
    forces compaction instead of failing over to the next entry."""
    from k3code.providers.base import ProviderError

    err = ProviderError(message, status_code=status)
    assert classify_api_error(err, provider="p", model="m").reason == FailoverReason.server


@pytest.mark.parametrize("status", [500, 502, 503, 529])
@pytest.mark.parametrize(
    "message",
    [
        "the request exceeds the available context size, try increasing it",
        "slot context shift failed: n_ctx_slot = 4096",
        "truncating input prompt: limit exceeded",
        "This model's max_model_len is 8192; the prompt exceeds the max_model_len",
        "prompt is too long for the maximum model length",
    ],
)
def test_llamacpp_and_vllm_overflow_wording_on_5xx_is_still_context_overflow(status, message):
    from k3code.providers.base import ProviderError

    err = ProviderError(message, status_code=status)
    assert classify_api_error(err, provider="p", model="m").reason == FailoverReason.context_overflow


@pytest.mark.parametrize("status", [413, 422])
def test_payload_too_large_wording_on_413_422_keeps_the_broad_overflow_phrases(status):
    from k3code.providers.base import ProviderError

    err = ProviderError("request failed: too many tokens, token limit exceeded", status_code=status)
    assert classify_api_error(err, provider="p", model="m").reason == FailoverReason.context_overflow


# ── TLS certificate failures: permanent, hinted, never parked ─────────

CERT_ERROR = (
    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate (_ssl.c:1010)"
)


def test_certificate_verify_failure_is_permanent_and_hinted():
    from k3code.providers.base import to_provider_error
    from k3code.reliability.persistent_retry import PERMANENT_REASONS

    err = to_provider_error(httpx.ConnectError(CERT_ERROR), kind="openai")
    result = classify_api_error(err, provider="p", model="m")
    assert result.reason is FailoverReason.ssl_cert
    assert result.reason.value in PERMANENT_REASONS
    assert not result.retryable
    assert result.immediate_failover  # another entry may not sit behind this proxy
    assert "SSL_CERT_FILE" in result.hint and "proxy" in result.hint


def test_certificate_error_type_in_the_cause_chain_is_permanent():
    import ssl

    from k3code.providers.base import ProviderError

    err = ProviderError("request failed")
    err.__cause__ = ssl.SSLCertVerificationError(1, "unverifiable")
    assert classify_api_error(err).reason is FailoverReason.ssl_cert


def test_transient_tls_alert_is_still_network():
    from k3code.providers.base import to_provider_error

    transient = httpx.ConnectError("[SSL: TLSV1_ALERT_INTERNAL_ERROR] tlsv1 alert internal error")
    err = to_provider_error(transient, kind="openai")
    result = classify_api_error(err)
    assert result.reason is FailoverReason.network
    assert result.hint == ""


def test_unknown_provider_for_model_400_carries_the_model_id_hint():
    """A relay that routes by the id's vendor prefix rejects `claude/<model>` (catalog only carries `cc/<model>`)
    with "unknown provider for model <model>": failover happens as for any bad_request, plus a fix-it hint."""
    from k3code.providers.base import ProviderError
    from k3code.router.classifier import UNKNOWN_MODEL_ID_HINT

    err = ProviderError(
        "claude/claude-sonnet-5: model — [400]: unknown provider for model claude-sonnet-5", status_code=400
    )
    result = classify_api_error(err, provider="claude", model="claude/claude-sonnet-5")
    assert result.reason is FailoverReason.bad_request
    assert result.immediate_failover
    assert result.hint == UNKNOWN_MODEL_ID_HINT
    assert "/models" in result.hint and "vendor prefix" in result.hint


def test_model_not_found_404_carries_the_model_id_hint():
    """An endpoint that has no model under the id (model_not_found / "does not exist") is a bad_request whose
    fix is "use an id it lists": the hint fires for a missing model, not only for an unknown-provider wording."""
    from k3code.providers.base import ProviderError
    from k3code.router.classifier import UNKNOWN_MODEL_ID_HINT

    err = ProviderError("The model `gpt-9` does not exist — [404]: model_not_found", status_code=404)
    result = classify_api_error(err, provider="p", model="gpt-9")
    assert result.reason is FailoverReason.bad_request
    assert result.model_missing
    assert result.hint == UNKNOWN_MODEL_ID_HINT


def test_other_400s_get_no_hint():
    from k3code.providers.base import ProviderError

    err = ProviderError("request failed: max_tokens is too large", status_code=400)
    assert classify_api_error(err, provider="p", model="m").hint == ""


async def test_certificate_failure_fails_the_turn_instead_of_parking(provider_factory, sample_messages, sample_tools):
    """An unattended run parks on network failures and waits for connectivity; a certificate that does not verify
    must end the turn at once, with the hint, and without inline retries."""
    from k3code.errors import ChainExhausted
    from k3code.reliability.events import PARKED, EventEmitter
    from k3code.reliability.persistent_retry import PersistentRetry, RetryConfig

    provider, client = provider_factory([httpx.ConnectError(CERT_ERROR) for _ in range(5)])
    router = Router(build_chain([provider], [["model-1"]]), max_retries=2, base_delay=0.01, max_delay=0.05)
    events, seen, slept = EventEmitter(), [], []
    events.add(seen.append)

    async def _no_sleep(seconds: float) -> None:
        slept.append(seconds)

    retry = PersistentRetry(router, None, config=RetryConfig(poll_interval=0.01), events=events, sleep=_no_sleep)
    retry.unattended = True
    with pytest.raises(ChainExhausted) as raised:
        async for _ in retry.stream(sample_messages, sample_tools):
            pass
    assert raised.value.last_reason == "ssl_cert"
    assert "SSL_CERT_FILE" in str(raised.value)
    assert client.send.await_count == 1
    assert slept == []
    assert not [e for e in seen if e.kind == PARKED]


# ── summarize: long enough to keep the provider's explanation, never a credential (issue #163) ──


@pytest.mark.parametrize(
    "secret, message",
    [
        ("sk-proj-Ab3dEf6hIj9kLm2nOp5qRs8t", "Incorrect API key provided: {s}. You can find your key at platform"),
        ("Zq7Vb2Xn9Lm4Kp8Rt3Wy6Hs1Df5Gj0Ac", "upstream rejected key {s} for this model"),
        ("hunter2hunter2", "proxy said: Authorization: Bearer {s} is not valid"),
        ("Q9w8E7r6T5y4U3i2O1p0", "GET https://api.example.com/v1/models?key={s} returned 403"),
    ],
)
def test_summary_never_carries_a_key_like_token(secret, message):
    from k3code.providers.base import ProviderError
    from k3code.router.classifier import summarize

    summary = summarize(ProviderError(message.format(s=secret), status_code=401))
    assert secret not in summary
    assert secret[:12] not in summary  # not even the start of it
    assert "<redacted>" in summary


def test_summary_keeps_a_400_character_provider_error_whole():
    """160 characters cut a provider's explanation off after the preamble; a 400-character error is now kept."""
    from k3code.providers.base import ProviderError
    from k3code.router.classifier import summarize

    message = "400 Bad Request from https://api.example.com/v1/chat/completions (request id req_0f1e): " + (
        "the tool schema for 'search' is invalid because property 'query' has no type; " * 5
    )
    message = message[:400]
    summary = summarize(ProviderError(message, status_code=400))
    assert summary == f"ProviderError: {message.strip()}"
    assert len(summarize(ProviderError("x" * 2000))) == 500  # the default still caps a runaway body
