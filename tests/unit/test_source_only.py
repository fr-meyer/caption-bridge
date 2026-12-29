"""Synthetic session, journal and ownership tests. No microphone or provider access."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app import translation_models, ws
from app.config import AppConfig
from app.exporter import export_session
from app.journal import SessionJournal, run_recovery
from app.state import SessionManager
from app.translate import TranslationDispatcher
from tests.unit.test_connection_ownership import FakeSocket, wait_for

SOURCE = {
    "type": "start_source_only",
    "tts_muted": True,
    "target_language": "fr",
    "translation_model": "mistral-small-latest",
    "translation_reasoning_effort": "high",
}


@pytest.fixture
def owner(monkeypatch, tmp_path):
    config = AppConfig(
        _env_file=None,
        mistral_api_key="",
        JOURNAL_DIR=str(tmp_path / "journal"),
        EXPORT_DIR=str(tmp_path / "exports"),
        RECOVERY_EXPORT_DIR=str(tmp_path / "recovered"),
        RELIABILITY_DIR=str(tmp_path / "reliability"),
    )
    manager = SessionManager(config)
    manager.session.status = "idle_ready"
    manager.set_journal(SessionJournal(manager.session.id, config))
    speech = Mock(_muted=False, _tts_epoch=0, drain=AsyncMock())
    speech.get_speech_state.return_value = {"pending_count": 0}
    manager.set_tts_dispatcher(speech)
    provider = Mock(translate=AsyncMock())
    manager.set_dispatcher(TranslationDispatcher(manager, config, provider))
    for name, value in dict(
        manager=manager,
        settings=config,
        native_capture_selected=None,
        _active_connection=None,
        poller=None,
        catalogue_loader=None,
        start_pipeline=AsyncMock(side_effect=lambda: manager.set_status("listening")),
        stop_pipeline=AsyncMock(),
    ).items():
        monkeypatch.setattr(ws, name, value)
    return manager


def test_source_survives_without_catalogue_or_policy(owner, monkeypatch, synthetic_model_catalogue):
    async def run():
        synthetic_model_catalogue.entries.clear()
        # The displayed dormant model remains valid even when its policy disappears.
        owner.session.translation_model = SOURCE["translation_model"]
        monkeypatch.setattr(translation_models, "EXECUTION_POLICIES", {})
        monkeypatch.setattr(ws, "EXECUTION_POLICIES", {})
        queue, obs = asyncio.Queue(), ws._OutboundObsState()
        events = []
        owner.subscribe(events.append)
        await ws._handle_start(SOURCE, queue, obs)
        session = owner.session
        assert session.source_only and session.status == "listening"
        owner.finalize_segment("첫 문장")
        owner.set_status("reconnecting")
        owner.finalize_reconnect_fragment("두 번째")
        owner.set_status("listening")
        owner.finalize_segment("마지막")
        owner.mark_translated(1, "stale", "fr", session.id)
        owner.mark_translation_failed(2, session.id)
        owner.mark_translation_timed_out(3, session.id)
        await ws._handle_set_target_language({"language": "de"}, queue, obs)
        await ws._handle_set_translation_model({"model": "mistral-large-latest"}, queue, obs)
        ws._handle_terminology(
            {
                "type": "update_terminology",
                "expected_version": 0,
                "session_id": session.id,
                "target_language": "fr",
                "glossary": [{"source": "A", "preferred": "B"}],
            },
            queue,
            obs,
        )
        assert session.target_language == "fr" and session.glossary is None
        for seq in range(1, 4):
            await ws._handle_tts_replay({"seq": seq}, queue, obs)
        await ws._handle_tts_audio_enabled()
        await ws._handle_tts_mute({"muted": False}, queue, obs)
        ws._handle_tts_catch_up({"tts_epoch": 0})
        assert [e["seq"] for e in events if e["type"] == "caption"] == [1, 2, 3]
        owner._dispatcher._provider.translate.assert_not_called()
        assert not owner._dispatcher.has_pending
        speech = owner._tts_dispatcher
        speech.set_muted.assert_called_once_with(True)
        speech.set_audio_unlocked.assert_not_called()
        speech.enqueue_live.assert_not_called()
        speech.enqueue_replay.assert_not_called()
        speech.catch_up.assert_not_called()
        snapshot = owner.get_snapshot()
        assert snapshot["source_only"]
        assert all(
            s["translation_status"] == "source_only"
            and s["translated_text"] is None
            and s["translation_max_tokens"] is None
            for s in snapshot["segments"]
        )
        owner.set_status("session_ended")
        assert owner._reliability.build_session_record(session)["translation"]["total"] == 0
        saved = Path(export_session(session, owner.config))
        journal = next(Path(owner.config.journal_dir).glob("*.jsonl"))
        assert b"translation_requested" not in journal.read_bytes()
        # Even a stray late journal update must not resurrect a translation.
        owner._journal._write(
            {
                "type": "translation_updated",
                "seq": 1,
                "translation_status": "done",
                "translated_text": "stale",
            }
        )
        recovered = Path(run_recovery(owner.config).notice.export_path)
        for path in (saved, recovered):
            data = json.loads((path / "transcript.json").read_bytes())
            assert data["source_only"] and data["quality_summary"]["source_only"] == 3
            assert [seg["source_text"] for seg in data["segments"]] == ["첫 문장", "두 번째", "마지막"]
            assert all(seg["translation_status"] == "source_only" for seg in data["segments"])
            assert all(seg["translated_text"] is None for seg in data["segments"])
            text = (path / "transcript.txt").read_text()
            assert "translation unavailable" not in text and "[incomplete fragment] 두 번째" in text
        await owner.reset()
        owner.session.status = "idle_ready"
        assert not owner.session.source_only
        assert owner.session.translation_model == SOURCE["translation_model"]
        assert owner.session.translation_reasoning_effort == "high"
        assert (
            await ws._handle_start({"type": "start"}, queue, obs)
            == translation_models.ERROR_MESSAGE
        )
        ws.start_pipeline.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        {"tts_muted": False},
        {"tts_muted": 1},
        {"source_only": True, "type": "start"},
        {"glossary": [{"source": "X", "preferred": "Y"}]},
        {"target_language": "unknown"},
        {"translation_model": "not-a-model"},
        {"translation_reasoning_effort": "bad"},
    ],
)
def test_malformed_source_command_never_starts(owner, change):
    before = owner.session.model_dump()
    assert asyncio.run(
        ws._handle_start({**SOURCE, **change}, asyncio.Queue(), ws._OutboundObsState())
    )
    assert owner.session.model_dump() == before
    ws.start_pipeline.assert_not_called()


def test_prior_work_or_failed_readiness_blocks_source(owner):
    async def run():
        queue, obs = asyncio.Queue(), ws._OutboundObsState()
        previous = asyncio.create_task(asyncio.sleep(10))
        owner._dispatcher._in_flight.add(previous)
        assert "previous work" in await ws._handle_start(SOURCE, queue, obs)
        previous.cancel()
        await asyncio.gather(previous, return_exceptions=True)
        owner.session.status = "idle_blocked"
        assert "not ready" in await ws._handle_start(SOURCE, queue, obs)
        ws.start_pipeline.assert_not_called()

    asyncio.run(run())


def test_rejection_is_correlated_and_consumed_slots_cannot_restart_or_reset(owner):
    async def run():
        socket = FakeSocket()
        task = asyncio.create_task(ws.websocket_endpoint(socket))
        await wait_for(lambda: len(socket.sent) >= 2)
        snap = socket.sent[1]
        sid = snap["session_id"]
        slot = snap["session_action"]["next"]
        socket.command(type="start", translation_model="disabled", session_id=sid, action_id=slot)
        await wait_for(lambda: socket.sent[-1]["type"] == "session_action")
        declined = socket.sent[-1]["session_action"]
        assert declined["last"] == {
            "outcome": "rejected",
            "session_id": sid,
            "id": slot,
            "type": "start",
        }
        socket.command(**SOURCE, session_id=sid, action_id=slot)
        await wait_for(lambda: socket.sent[-1]["type"] == "session_snapshot")
        assert socket.sent[-1]["session_action"] == declined
        ws.start_pipeline.assert_not_called()
        for _ in range(2):
            socket.command(**SOURCE, session_id=sid, action_id=declined["next"])
        await wait_for(
            lambda: (
                socket.sent[-1].get("source_only") is True
                and socket.sent[-1]["type"] == "session_snapshot"
            )
        )
        accepted = socket.sent[-1]["session_action"]
        assert accepted["last"]["outcome"] == "accepted"
        ws.start_pipeline.assert_awaited_once()
        socket.command(type="start", session_id=sid, action_id=accepted["next"])
        await wait_for(lambda: socket.sent[-1]["type"] == "session_action")
        assert socket.sent[-1]["session_action"]["last"]["outcome"] == "rejected"
        socket.command(type="new_session")
        await wait_for(lambda: socket.sent[-1]["type"] == "error")
        assert owner.session.id == sid
        ws.stop_pipeline.assert_not_called()
        owner.set_status("session_ended")
        await wait_for(lambda: socket.sent[-1]["type"] == "status")
        reset = socket.sent[-1]["next_action"]
        socket.command(type="new_session", session_id=sid, action_id=reset)
        await wait_for(lambda: owner.session.id != sid)
        fresh = owner.session.id
        await wait_for(lambda: socket.sent[-1].get("session_id") == fresh)
        assert socket.sent[-1]["session_action"]["last"]["outcome"] == "accepted"
        assert owner.session.client_connected
        socket.command(**SOURCE, session_id=sid, action_id=reset)
        socket.command(type="check_session_action")
        socket.disconnect()
        await task
        assert fresh == owner.session.id and not owner.session.source_only
        ws.start_pipeline.assert_awaited_once()

    asyncio.run(run())


def test_cancelled_start_cannot_expose_provisional_mode_or_retry(owner, monkeypatch):
    async def run():
        entered, unwinding, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def start():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                unwinding.set()
                await release.wait()

        monkeypatch.setattr(ws, "start_pipeline", AsyncMock(side_effect=start))
        first, second = FakeSocket(), FakeSocket()
        task = asyncio.create_task(ws.websocket_endpoint(first))
        await wait_for(lambda: len(first.sent) >= 2)
        first.command(
            **SOURCE, session_id=owner.session.id, action_id=first.sent[1]["session_action"]["next"]
        )
        await entered.wait()
        task.cancel()
        await unwinding.wait()
        next_owner = asyncio.create_task(ws.websocket_endpoint(second))
        await second.accepted.wait()
        assert not second.sent
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await wait_for(lambda: len(second.sent) >= 2)
        snap = second.sent[1]
        assert not snap["source_only"] and snap["status"] == "idle_ready"
        assert snap["session_action"]["last"]["outcome"] == "unknown"
        second.command(
            **SOURCE, session_id=owner.session.id, action_id=snap["session_action"]["next"]
        )
        second.command(type="start")
        second.disconnect()
        await next_owner
        ws.start_pipeline.assert_awaited_once()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_unsent_action_is_retired_across_interrupted_reconnects(owner):
    async def run():
        first = FakeSocket()
        first_task = asyncio.create_task(ws.websocket_endpoint(first))
        await wait_for(lambda: len(first.sent) >= 2)
        slot = first.sent[1]["session_action"]["next"]
        sid = owner.session.id
        first.disconnect()
        await first_task
        await ws.websocket_endpoint(FakeSocket(fail_send=True))
        next_socket = FakeSocket()
        next_task = asyncio.create_task(ws.websocket_endpoint(next_socket))
        await wait_for(lambda: len(next_socket.sent) >= 2)
        state = next_socket.sent[1]["session_action"]
        assert {"id": slot, "session_id": sid} in state["unused"]
        assert state["next"] != slot
        next_socket.command(**SOURCE, action_id=slot, session_id=sid)
        next_socket.disconnect()
        await next_task
        ws.start_pipeline.assert_not_called()

    asyncio.run(asyncio.wait_for(run(), 3))
