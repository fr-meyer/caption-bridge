"""A permanent refusal or unavailable model is terminal on every attempt."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mistralai.client.models import AssistantMessage, ChatCompletionChoice

from app.config import AppConfig
from app.providers import MistralTranslationProvider, TranslationResponse
from app.state import SessionManager
from app.translate import TranslationDispatcher


def failure(status, kind=None):
    error = RuntimeError("private provider body")
    error.status_code = status
    if kind:
        error.body = '{"type":"' + kind + '"}'
    return error


def dispatch(tmp_path, responses, *, repair=False, provider=None):
    config = AppConfig(
        _env_file=None, MISTRAL_API_KEY="", MISTRAL_TRANSLATE_MODEL="mistral-large-latest",
        JOURNAL_DIR=str(tmp_path / "journal"), RELIABILITY_DIR=str(tmp_path / "reliability"),
        TRANSLATION_429_BASE_DELAY_MS=0, TRANSLATION_REPAIR_MAX_ATTEMPTS=int(repair),
    )
    manager = SessionManager(config)
    if provider is None:
        provider = SimpleNamespace(name="synthetic", translate=AsyncMock(side_effect=responses))
    dispatcher = TranslationDispatcher(manager, config, provider)
    manager.set_dispatcher(dispatcher)
    manager.session.status = "listening"
    speech = Mock()
    manager.set_tts_dispatcher(speech)
    events = []
    manager.subscribe(events.append)

    async def scenario():
        manager.finalize_segment("추가 검증이 필요합니다.")
        await dispatcher.drain()
        assert not dispatcher._in_flight

    asyncio.run(scenario())
    segment, = manager.session.segments
    caption, = [msg for msg in events if msg["type"] == "caption"]
    assert caption["failure_reason"] == segment.failure_reason
    assert caption["translated_text"] == segment.translated_text
    for call in provider.translate.await_args_list:
        assert call.kwargs["model"] == "mistral-large-latest"
        assert call.kwargs["max_tokens"] == 4096
    return segment, provider.translate.await_count, speech, dispatcher.diagnostics_snapshot()


@pytest.mark.parametrize("first", [None, 429, 503])
@pytest.mark.parametrize("status,reason", [
    (400, "provider_unsupported"), (404, "provider_unsupported"), (422, "provider_unsupported"),
    (401, "provider_unavailable"), (402, "provider_unavailable"), (403, "provider_unavailable"),
])
def test_permanent_failure_stops_without_an_extra_retry(
    tmp_path, first, status, reason, monkeypatch, caplog,
):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    responses = []
    if first:
        responses.append(failure(first, "service_tier_capacity_exceeded" if first == 429 else None))
    responses.extend([failure(status), "Should never be requested."])
    segment, calls, speech, diagnostics = dispatch(tmp_path, responses)
    assert calls == (2 if first else 1)
    assert segment.translation_status == "failed" and segment.failure_reason == reason
    assert segment.translated_text is None
    speech.enqueue_live.assert_not_called()
    assert diagnostics["failure_events"] == calls
    assert diagnostics["first_failure"]["status_code"] == (first or status)
    assert "private provider body" not in caplog.text
    assert reason in caplog.text


@pytest.mark.parametrize("first", [429, 503])
def test_transient_retry_can_still_deliver_a_caption(tmp_path, first, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    error = failure(first, "service_tier_capacity_exceeded" if first == 429 else None)
    segment, calls, speech, diagnostics = dispatch(tmp_path, [error, "Further checks are needed."])
    assert calls == 2 and segment.translation_status == "done"
    assert segment.translated_text == "Further checks are needed."
    speech.enqueue_live.assert_called_once_with(segment)
    assert diagnostics["failure_events"] == 1


def test_guardrail_is_a_refusal_and_does_not_trigger_more_requests(tmp_path):
    responses = [failure(403, "guardrail_violation"), "Should never be requested."]
    segment, calls, speech, diagnostics = dispatch(tmp_path, responses)
    assert calls == 1 and segment.failure_reason == "provider_refusal"
    assert diagnostics["first_failure"]["reason"] == "provider_refusal"
    speech.enqueue_live.assert_not_called()


def test_exhausted_capacity_has_a_distinct_caption_reason(tmp_path):
    responses = [failure(429, "service_tier_capacity_exceeded") for _ in range(4)]
    segment, calls, speech, diagnostics = dispatch(tmp_path, responses)
    assert calls == 4 and segment.failure_reason == "capacity_exhausted"
    assert diagnostics["first_failure"]["status_code"] == 429
    speech.enqueue_live.assert_not_called()


@pytest.mark.parametrize("finish,text,reason", [
    ("refusal", "Unusable reply.", "provider_refusal"),
    ("content_filter", "Unusable reply.", "provider_refusal"),
    ("reasoning_only", "", "provider_reasoning_only"),
    ("stop", " ", "provider_no_text"),
])
def test_invalid_repair_never_replaces_or_reads_over_original(tmp_path, finish, text, reason):
    original = "Caption: Further checks are needed."
    responses = [TranslationResponse(text=original, finish_reason="stop"),
                 TranslationResponse(text=text, finish_reason=finish)]
    segment, calls, speech, diagnostics = dispatch(tmp_path, responses, repair=True)
    assert calls == 2
    assert segment.translation_status == "done" and segment.translated_text == original
    assert segment.quality.repair_succeeded is False
    speech.enqueue_live.assert_called_once_with(segment)
    assert diagnostics["first_failure"]["stage"] == "repair"
    assert diagnostics["first_failure"]["reason"] == reason


@pytest.mark.parametrize("finish,kinds,expected", [
    ("stop", ["text", "refusal"], "refusal"),
    ("content_filter", ["thinking"], "content_filter"),
    ("length", ["thinking"], "length"),
])
def test_explicit_refusal_cannot_become_an_answer_or_reasoning_only(
    monkeypatch, finish, kinds, expected,
):
    content = [{"type": kind, "text": "unusable"} for kind in kinds]
    choice = SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=content))
    complete = AsyncMock(return_value=SimpleNamespace(choices=[choice]))
    client = SimpleNamespace(chat=SimpleNamespace(complete_async=complete))
    monkeypatch.setattr("app.providers.Mistral", lambda **kwargs: client)
    response = asyncio.run(MistralTranslationProvider("").translate(
        model="mistral-large-latest", messages=[], temperature=0, max_tokens=4096,
    ))
    assert response.finish_reason == expected and not response.text


@pytest.mark.parametrize("repair", [False, True], ids=["initial", "repair"])
@pytest.mark.parametrize("finish,content,expected,reason", [
    ("model_length", "Incomplete answer.", "model_length", "provider_output_limit"),
    ("model_length", [{"type": "thinking", "thinking": []}], "model_length", "provider_output_limit"),
    ("error", "Unusable answer.", "error", "provider_error"),
    ("tool_calls", "Unusable answer.", "tool_calls", "provider_error"),
    ("unrecognized_end", "Unusable answer.", "error", "provider_error"),
    ("stop", None, "stop", "provider_no_text"),
    ("length", None, "length", "provider_output_limit"),
    ("refusal", None, "refusal", "provider_refusal"),
    ("stop", [{"type": "refusal", "text": "private refusal"}], "refusal", "provider_refusal"),
    ("stop", [{"type": "text", "text": "Unusable answer."},
              {"type": "refusal", "text": "private refusal"}], "refusal", "provider_refusal"),
])
def test_sdk_unusable_answer_never_retries_or_replaces_caption(
    tmp_path, monkeypatch, caplog, repair, finish, content, expected, reason,
):
    def response(finish, content):
        message = None if content is None else AssistantMessage.model_validate(
            {"role": "assistant", "content": content}
        )
        return SimpleNamespace(choices=[ChatCompletionChoice(
            index=0, finish_reason=finish, message=message,
        )])

    original = "Caption: Further checks are needed."
    replies = [response("stop", original)] if repair else []
    replies.append(response(finish, content))
    complete = AsyncMock(side_effect=replies)
    client = SimpleNamespace(chat=SimpleNamespace(complete_async=complete))
    monkeypatch.setattr("app.providers.Mistral", lambda **kwargs: client)
    provider = MistralTranslationProvider("")
    provider.translate = AsyncMock(wraps=provider.translate)
    segment, calls, speech, diagnostics = dispatch(tmp_path, [], repair=repair, provider=provider)
    assert calls == complete.await_count == len(replies)
    assert segment.translation_finish_reason == expected
    assert diagnostics["first_failure"]["reason"] == reason
    assert "private refusal" not in caplog.text + repr(diagnostics) + repr(segment)
    if repair:
        assert segment.translated_text == original and segment.quality.repair_succeeded is False
        speech.enqueue_live.assert_called_once_with(segment)
    else:
        assert segment.translated_text is None and segment.failure_reason == reason
        speech.enqueue_live.assert_not_called()
