"""Exercise the Replay handler and dispatcher gates without starting synthesis."""

import asyncio
from unittest.mock import Mock

import pytest

from app import ws
from app.config import AppConfig
from app.state import Segment, SessionManager
from tests.unit.test_tts import _dispatcher, _segment


@pytest.fixture
def replay(monkeypatch):
    segment = Segment(
        seq=1, source_text="Source", segment_kind="complete", target_language="fr",
        translation_status="done", translated_text="Bonjour",
    )
    manager = SessionManager(AppConfig(_env_file=None, MISTRAL_API_KEY=""))
    manager.session.status = "listening"
    manager.session.segments = [segment]
    dispatcher = Mock(_muted=False, _tts_epoch=5)
    manager.set_tts_dispatcher(dispatcher)
    monkeypatch.setattr(ws, "manager", manager)
    monkeypatch.setattr(ws, "native_capture_selected", lambda: False)

    def request(seq=1):
        queue = asyncio.Queue()
        asyncio.run(ws._handle_tts_replay({"seq": seq}, queue, ws._OutboundObsState()))
        return [queue.get_nowait()[0] for _ in range(queue.qsize())]

    return manager, dispatcher, request


@pytest.mark.parametrize("status", ["listening", "reconnecting", "session_ended"])
def test_eligible_caption_dispatches_once(replay, status):
    manager, dispatcher, request = replay
    manager.session.status = status
    assert request() == []
    dispatcher.enqueue_replay.assert_called_once_with(1, "Bonjour", "fr")


@pytest.mark.parametrize("status,text", [
    ("failed", "Stale"), ("pending", "Stale"), ("timed_out", "Stale"),
    ("done", None), ("done", ""), ("done", " \t "),
])
def test_replay_requires_a_nonempty_completed_translation(replay, status, text):
    manager, dispatcher, request = replay
    segment = manager.session.segments[0]
    segment.translation_status = status
    segment.translated_text = text
    assert request() == [{"type": "error", "message": "tts_replay: segment 1 has no translation"}]
    dispatcher.enqueue_replay.assert_not_called()


def test_boolean_is_not_a_caption_sequence_number(replay):
    _, dispatcher, request = replay
    assert request(True) == [{"type": "error", "message": "tts_replay: 'seq' must be an integer"}]
    dispatcher.enqueue_replay.assert_not_called()


@pytest.mark.parametrize("reason", ["muted", "no_dispatcher", "idle", "disabled"])
def test_unavailable_replay_returns_content_free_feedback(replay, reason):
    manager, dispatcher, request = replay
    if reason == "muted":
        dispatcher._muted = True
    elif reason == "disabled":
        manager.config.tts_enabled = False
    elif reason == "no_dispatcher":
        manager._tts_dispatcher = None
    else:
        manager.session.status = "idle_ready"
    assert request() == [{"type": "error", "message": "tts_replay: spoken readback unavailable"}]
    dispatcher.enqueue_replay.assert_not_called()


@pytest.mark.parametrize("override,enabled,expected", [
    (None, True, ["en", "fr"]),
    ("PRIVATE_VOICE", True, ["en", "fr", "de", "es", "nl", "pt", "it", "hi", "ar"]),
    ("PRIVATE_VOICE", False, []),
])
def test_snapshot_discloses_only_supported_languages(replay, override, enabled, expected):
    manager, _, _ = replay
    manager.config.tts_enabled = enabled
    dispatcher, _, _ = _dispatcher([], tts_enabled=enabled, tts_voice_id=override)
    manager.set_tts_dispatcher(dispatcher)
    snapshot = manager.get_snapshot()
    assert snapshot["tts_supported_languages"] == expected
    assert "PRIVATE_VOICE" not in repr(snapshot)
    assert "en_paul_neutral" not in repr(snapshot)
    manager.session.source_only = True
    assert manager.get_snapshot()["tts_supported_languages"] == []


def test_unsupported_replay_cannot_cancel_existing_speech(replay):
    manager, dispatcher, request = replay
    manager.session.segments[0].target_language = "ko"
    assert request() == [{
        "type": "tts_skipped", "kind": "replay", "seq": 1, "tts_epoch": 5,
        "reason": "unsupported_language", "audio_emitted": False,
    }]
    dispatcher.enqueue_replay.assert_not_called()


def test_full_backlog_identifies_rejected_replay_without_evicting_live_speech():
    dispatcher, manager, speech = _dispatcher([], tts_queue_max=100)
    for seq in range(1, 65):
        dispatcher.enqueue_live(_segment(seq))
    dispatcher.enqueue_replay(1, "Bonjour", "fr")
    assert manager.events[-1] == {
        "type": "tts_skipped", "kind": "replay", "seq": 1, "tts_epoch": 0,
        "reason": "browser_backlog_full", "audio_emitted": False,
    }
    assert dispatcher.get_speech_state()["pending_count"] == 64
    assert speech.calls == 0
