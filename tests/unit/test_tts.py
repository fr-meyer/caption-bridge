from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from mistralai.client.errors import NoResponseError

import app.tts as tts_module
from app.tts import TTSDispatcher, TTSJob


class _ProviderError(Exception):
    def __init__(
        self,
        status_code: int,
        *,
        error_type: str | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__("sensitive provider detail")
        self.status_code = status_code
        fields = [f'"raw_status_code": {status_code}']
        if error_type is not None:
            fields.append(f'"type": "{error_type}"')
        if code is not None:
            fields.append(f'"code": "{code}"')
        self.body = "{" + ", ".join(fields) + "}"


class _Stream:
    def __init__(self, items: list[object]) -> None:
        self.items = list(items)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.items:
            raise StopAsyncIteration
        item = self.items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _Speech:
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    async def complete_async(self, **_kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _SessionManager:
    def __init__(self) -> None:
        self.session = SimpleNamespace(id="session-1", status="listening")
        self.events: list[dict] = []

    def _emit(self, event_type: str, data: dict | None = None) -> None:
        self.events.append({"type": event_type, **(data or {})})


def _config(**overrides):
    values = {
        "tts_enabled": True,
        "tts_queue_max": 50,
        "tts_voice_id": "voice-1",
        "tts_model": "tts-model",
        "tts_transient_max_retries": 2,
        "tts_retry_base_delay_ms": 0,
        "tts_retry_max_delay_ms": 1,
        "tts_retry_jitter_factor": 0.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _job() -> TTSJob:
    return TTSJob(
        seq=7,
        text="translated caption",
        language="en",
        kind="live",
        priority=0,
        session_id="session-1",
        tts_epoch=0,
    )


def _dispatcher(outcomes: list[object], **config_overrides):
    speech = _Speech(outcomes)
    client = SimpleNamespace(audio=SimpleNamespace(speech=speech))
    manager = _SessionManager()
    dispatcher = TTSDispatcher(client, manager, _config(**config_overrides))
    return dispatcher, manager, speech


def _segment(seq: int):
    return SimpleNamespace(
        seq=seq,
        target_language="en",
        translated_text=f"caption {seq}",
    )


def test_transient_failure_retries_then_recovers(monkeypatch) -> None:
    monkeypatch.setattr(tts_module.random, "uniform", lambda *_args: 0.0)
    dispatcher, manager, speech = _dispatcher(
        [
            _ProviderError(503),
            _Stream([SimpleNamespace(audio_data="audio")]),
        ]
    )

    asyncio.run(dispatcher._synthesise(_job()))

    assert speech.calls == 2
    assert [event["type"] for event in manager.events].count("tts_retrying") == 1
    assert [event["type"] for event in manager.events].count("tts_recovered") == 1
    assert manager.events[-1]["type"] == "tts_recovered"
    assert "sensitive provider detail" not in str(manager.events)


def test_guardrail_is_not_retried() -> None:
    dispatcher, manager, speech = _dispatcher(
        [
            _ProviderError(
                403,
                error_type="guardrail_violation",
                code="1920",
            )
        ]
    )

    asyncio.run(dispatcher._synthesise(_job()))

    assert speech.calls == 1
    skipped = [event for event in manager.events if event["type"] == "tts_skipped"]
    assert skipped[-1]["reason"] == "guardrail_violation"
    assert not any(event["type"] == "tts_retrying" for event in manager.events)


def test_partial_audio_failure_is_not_retried() -> None:
    dispatcher, manager, speech = _dispatcher(
        [
            _Stream(
                [
                    SimpleNamespace(audio_data="audio"),
                    _ProviderError(503),
                ]
            )
        ]
    )

    asyncio.run(dispatcher._synthesise(_job()))

    assert speech.calls == 1
    error = [event for event in manager.events if event["type"] == "tts_error"][-1]
    assert error["reason"] == "partial_audio_interrupted"
    assert error["chunks_emitted"] == 1


def test_transient_retry_budget_is_bounded(monkeypatch) -> None:
    monkeypatch.setattr(tts_module.random, "uniform", lambda *_args: 0.0)
    dispatcher, manager, speech = _dispatcher(
        [_ProviderError(503), _ProviderError(503), _ProviderError(503)]
    )

    asyncio.run(dispatcher._synthesise(_job()))

    assert speech.calls == 3
    assert [event["type"] for event in manager.events].count("tts_retrying") == 2
    error = [event for event in manager.events if event["type"] == "tts_error"][-1]
    assert error["reason"] == "provider_transient_exhausted"
    assert error["attempts"] == 3


def test_transport_failure_retries_then_recovers(monkeypatch) -> None:
    monkeypatch.setattr(tts_module.random, "uniform", lambda *_args: 0.0)
    dispatcher, manager, speech = _dispatcher(
        [
            NoResponseError("sensitive transport detail"),
            _Stream([SimpleNamespace(audio_data="audio")]),
        ]
    )

    asyncio.run(dispatcher._synthesise(_job()))

    assert speech.calls == 2
    assert any(event["type"] == "tts_recovered" for event in manager.events)
    assert "sensitive transport detail" not in str(manager.events)


@pytest.mark.parametrize("status", [400, 402])
def test_permanent_client_failure_is_not_retried(status) -> None:
    dispatcher, manager, speech = _dispatcher([_ProviderError(status)])

    asyncio.run(dispatcher._synthesise(_job()))

    assert speech.calls == 1
    error = [event for event in manager.events if event["type"] == "tts_error"][-1]
    assert error["reason"] == "provider_failure"
    assert error["status_code"] == status and error["attempts"] == 1
    assert "sensitive provider detail" not in str(manager.events)


def test_cancellation_interrupts_transient_retry_backoff(monkeypatch) -> None:
    monkeypatch.setattr(tts_module.random, "uniform", lambda *_args: 0.0)

    async def scenario() -> tuple[_SessionManager, int]:
        dispatcher, manager, speech = _dispatcher(
            [ConnectionError("sensitive transport detail")],
            tts_retry_base_delay_ms=10_000,
            tts_retry_max_delay_ms=10_000,
        )
        task = asyncio.create_task(dispatcher._synthesise(_job()))
        for _ in range(100):
            if any(event["type"] == "tts_retrying" for event in manager.events):
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("TTS retry did not enter backoff")
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return manager, speech.calls

    manager, calls = asyncio.run(scenario())

    assert calls == 1
    assert not any(event["type"] == "tts_error" for event in manager.events)


def test_live_queue_pressure_evicts_replay_before_live() -> None:
    dispatcher, manager, _speech = _dispatcher([], tts_queue_max=2)
    dispatcher.enqueue_replay(1, "replay", "en")
    dispatcher.enqueue_live(_segment(2))

    dispatcher.enqueue_live(_segment(3))

    queued = list(dispatcher._queue._queue)
    assert [(job.seq, job.kind) for job in queued] == [(2, "live"), (3, "live")]
    skipped = [event for event in manager.events if event["type"] == "tts_skipped"]
    assert skipped[-1]["seq"] == 1
    assert skipped[-1]["reason"] == "queue_pressure"


def test_replay_does_not_displace_live_jobs_when_queue_is_full() -> None:
    dispatcher, manager, _speech = _dispatcher([], tts_queue_max=2)
    dispatcher.enqueue_live(_segment(1))
    dispatcher.enqueue_live(_segment(2))

    dispatcher.enqueue_replay(9, "replay", "en")

    queued = list(dispatcher._queue._queue)
    assert [(job.seq, job.kind) for job in queued] == [(1, "live"), (2, "live")]
    skipped = [event for event in manager.events if event["type"] == "tts_skipped"]
    assert skipped[-1]["seq"] == 9
    assert skipped[-1]["reason"] == "queue_full"



def test_muting_discards_pending_and_new_tts_jobs() -> None:
    dispatcher, manager, speech = _dispatcher([])
    dispatcher.enqueue_live(_segment(1))
    dispatcher.enqueue_replay(2, "replay", "en")
    assert dispatcher._queue.qsize() == 2

    dispatcher.set_muted(True)
    dispatcher.enqueue_live(_segment(3))
    dispatcher.enqueue_replay(4, "replay", "en")

    assert dispatcher._queue.empty()
    assert speech.calls == 0
    assert [event["seq"] for event in manager.events if event["type"] == "tts_skipped"] == [2, 1, 3, 4]
    assert all(
        event["reason"] == "muted"
        for event in manager.events
        if event["type"] == "tts_skipped"
    )

def test_stale_job_does_not_record_synth_start() -> None:
    dispatcher, manager, speech = _dispatcher(
        [_Stream([SimpleNamespace(audio_data="audio")])]
    )
    starts: list[int] = []
    manager.observe_tts_synth_start = starts.append
    dispatcher.set_audio_unlocked(True)
    waits: list[tuple[int, float]] = []
    manager.observe_tts_queue_wait = lambda seq, duration: waits.append((seq, duration))
    job = _job()
    job.enqueued_mono = time.monotonic() - 0.05
    dispatcher._queue.put_nowait(job)
    dispatcher._tts_epoch += 1

    async def run() -> None:
        task = asyncio.create_task(dispatcher._consumer())
        await dispatcher._queue.join()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert starts == []
    assert waits == []
    assert speech.calls == 0


def test_synth_start_is_recorded_only_when_provider_is_called() -> None:
    dispatcher, manager, speech = _dispatcher(
        [_Stream([SimpleNamespace(audio_data="audio")])]
    )
    starts: list[int] = []
    manager.observe_tts_synth_start = starts.append
    asyncio.run(dispatcher._synthesise(_job()))
    assert starts == [7]
    assert speech.calls == 1


def test_documented_presets_and_explicit_override_are_sent_unchanged():
    for language, override, expected in (
        ("en", None, "en_paul_neutral"), ("fr", "", "fr_marie_neutral"),
        ("en", "selected", "selected"), ("de", "selected", "selected"),
    ):
        dispatcher, _, speech = _dispatcher([], tts_voice_id=override)
        requests = []

        async def complete(**kwargs):
            requests.append(kwargs["voice_id"])
            return _Stream([SimpleNamespace(audio_data="audio")])

        speech.complete_async = complete
        job = _job()
        job.language = language
        asyncio.run(dispatcher._synthesise(job))
        assert requests == [expected]


def test_unmapped_language_does_not_replace_backlogged_speech_or_request_a_guess():
    dispatcher, manager, speech = _dispatcher([], tts_voice_id=None)
    dispatcher.enqueue_live(_segment(1))
    segment = _segment(2)
    segment.target_language = "de"
    dispatcher.enqueue_live(segment)
    dispatcher.enqueue_replay(3, "caption", "de")
    assert speech.calls == 0
    assert dispatcher._queue.qsize() == 1
    assert dispatcher._queue.get_nowait().seq == 1
    assert [event["seq"] for event in manager.events if event["type"] == "tts_skipped"] == [2, 3]


def test_rejected_voice_is_isolated_from_other_presets():
    dispatcher, manager, speech = _dispatcher(
        [RuntimeError("invalid_voice"), _Stream([SimpleNamespace(audio_data="audio")])],
        tts_voice_id=None,
    )
    job = _job()
    asyncio.run(dispatcher._synthesise(job))
    asyncio.run(dispatcher._synthesise(job))
    assert speech.calls == 1
    assert any(event["type"] == "tts_skipped" and event["reason"] == "invalid_voice_config"
               for event in manager.events)
    job.language = "fr"
    asyncio.run(dispatcher._synthesise(job))
    assert speech.calls == 2


def test_known_bad_voice_cannot_displace_valid_replay_or_live_speech():
    dispatcher, manager, speech = _dispatcher(
        [RuntimeError("invalid_voice")], tts_voice_id=None, tts_queue_max=1,
    )
    asyncio.run(dispatcher._synthesise(_job()))
    assert dispatcher.supported_languages == ["fr"]
    assert manager.events[-1]["tts_supported_languages"] == ["fr"]
    dispatcher.enqueue_replay(1, "caption", "fr")
    dispatcher.enqueue_replay(2, "caption", "en")
    dispatcher.enqueue_live(_segment(3))
    assert dispatcher._queue.get_nowait().seq == 1
    assert dispatcher._queue.empty() and speech.calls == 1
    assert [(event["seq"], event["reason"]) for event in manager.events
            if event["type"] == "tts_skipped"] == [
        (2, "invalid_voice_config"), (3, "invalid_voice_config"),
    ]


def test_replay_uses_caption_language_and_saved_voice_without_expanding_language_set():
    for language, override, expected in (
        ("en", None, "en_paul_neutral"), ("fr", "", "fr_marie_neutral"),
        ("de", "PRIVATE_VOICE", "PRIVATE_VOICE"), ("en", "PRIVATE_VOICE", "PRIVATE_VOICE"),
    ):
        dispatcher, manager, speech = _dispatcher([], tts_voice_id=override)
        requests = []

        async def complete(**kwargs):
            requests.append(kwargs["voice_id"])
            return _Stream([SimpleNamespace(audio_data="audio")])

        speech.complete_async = complete
        dispatcher.enqueue_replay(1, "caption", language)
        dispatcher.enqueue_replay(2, "unsupported", "ko")
        job = dispatcher._queue.get_nowait()
        assert job.seq == 1 and job.kind == "replay"
        asyncio.run(dispatcher._synthesise(job))
        assert requests == [expected]
        assert expected not in repr(manager.events)


def test_disabled_speech_cannot_reach_provider_through_dispatcher():
    dispatcher, _, speech = _dispatcher([], tts_enabled=False)
    assert not dispatcher.supported_languages
    dispatcher.enqueue_live(_segment(1))
    dispatcher.enqueue_replay(2, "caption", "en")
    assert dispatcher._queue.empty()
    asyncio.run(dispatcher._synthesise(_job()))
    assert speech.calls == 0
