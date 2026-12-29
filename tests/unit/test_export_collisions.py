"""Synthetic journals and simultaneous exports must keep separate transcripts."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import exporter, ws
from app.config import AppConfig
from app.journal import SessionJournal, retry_recovery, run_recovery
from app.retention import run_retention
from app.state import Segment, Session, SessionManager


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    clock = Mock()
    clock.now.return_value = datetime(2026, 12, 29, 10, 11, 12)
    monkeypatch.setattr(exporter, "datetime", clock)
    return AppConfig(
        _env_file=None,
        mistral_api_key="",
        JOURNAL_DIR=str(tmp_path / "journal"),
        EXPORT_DIR=str(tmp_path / "exports"),
        RECOVERY_EXPORT_DIR=str(tmp_path / "recovered"),
    )


def test_concurrent_exports_never_replace_existing_files(frozen):
    root = Path(frozen.export_dir)
    original = root / "2026-12-29_101112"
    original.mkdir(parents=True)
    (original / "transcript.txt").write_text("keep")
    sessions = [
        Session(segments=[Segment(seq=1, segment_kind="complete", source_text=str(i))])
        for i in range(8)
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda s: Path(exporter.export_session(s, frozen)), sessions))
    assert len(set(paths)) == len(sessions)
    for path, session in zip(paths, sessions, strict=True):
        assert json.loads((path / "transcript.json").read_bytes())["session_id"] == session.id
    assert (original / "transcript.txt").read_text() == "keep"
    assert not (original / "transcript.json").exists()
    report = run_retention(
        export_roots=[root],
        journal_root=Path(frozen.journal_dir),
        retention_days=1,
        now_epoch=2_000_000_000,
    )
    assert report.eligible_export_directories == len(sessions)
    assert report.deleted_files == 0


def test_recovery_keeps_every_session_and_source_only_before_first_caption(frozen):
    for name in ("first", "second", "empty"):
        journal = SessionJournal(name, frozen)
        journal.record_session_started(source_only=True)
        if name != "empty":
            journal.record_segment_created(
                Segment(
                    seq=1,
                    segment_kind="complete",
                    source_text=name,
                    translation_status="source_only",
                )
            )
    assert run_recovery(frozen).notice.status == "success"
    paths = list(Path(frozen.recovery_export_dir).glob("*/transcript.json"))
    saved = {row["session_id"]: row for row in map(lambda p: json.loads(p.read_bytes()), paths)}
    assert saved.keys() == {"first", "second", "empty"}
    assert all(row["source_only"] for row in saved.values())
    assert saved["empty"]["quality_summary"]["source_only"] == 0
    for name in ("first", "second"):
        assert saved[name]["segments"][0]["source_text"] == name
        assert saved[name]["quality_summary"]["source_only"] == 1
    assert run_recovery(frozen).notice is None


def _unfinished(config, name, minute):
    stamp = datetime(2026, 12, 29, 10, minute, tzinfo=timezone.utc)
    with patch("app.journal.datetime") as clock:
        clock.now.return_value = stamp
        journal = SessionJournal(name, config)
        journal.record_session_started(source_only=True)
        journal.record_segment_created(Segment(
            seq=1, created_at=stamp, source_text=name, segment_kind="complete",
            translation_status="source_only",
        ))
    return Path(config.journal_dir) / f"{name}.jsonl"


def _fail_json_for(monkeypatch, broken):
    write = exporter._write_transcript_json

    def selective_write(directory, session, config, *, recovery):
        if session.id in broken:
            raise OSError("synthetic JSON write failure")
        write(directory, session, config, recovery=recovery)

    monkeypatch.setattr(exporter, "_write_transcript_json", selective_write)


def test_newer_success_cannot_hide_failed_recovery_or_redirect_retry(frozen, monkeypatch):
    older = _unfinished(frozen, "older", 1)
    newer = _unfinished(frozen, "newer", 2)
    original = older.read_bytes()
    broken = {"older"}
    _fail_json_for(monkeypatch, broken)

    result = run_recovery(frozen)
    assert result.notice.status == "failed"
    assert result.notice.recovered_session_id == "older"
    state = result.recovery_state
    assert state.recovered_session_id == state.session_payload.id == "older"
    assert Path(state.journal_path) == older
    assert result.notice.error == state.last_error
    assert not newer.exists() and (newer.parent / "_archived" / newer.name).exists()
    root = Path(frozen.recovery_export_dir)
    saved, = root.glob("*/transcript.json")
    assert json.loads(saved.read_bytes())["session_id"] == "newer"
    before = {p: p.read_bytes() for p in root.glob("*/transcript.*")}
    assert sum(p.suffix == ".txt" for p in before) == 2

    assert retry_recovery(state, frozen) == (None, state.last_error)
    assert older.read_bytes() == original
    broken.clear()
    path, error = retry_recovery(state, frozen)
    assert error is None
    recovered = json.loads((Path(path) / "transcript.json").read_bytes())
    assert recovered["session_id"] == "older"
    assert recovered["segments"][0]["source_text"] == "older"
    assert all(p.read_bytes() == content for p, content in before.items())
    assert not older.exists() and (older.parent / "_archived" / older.name).exists()
    assert run_recovery(frozen).notice is None


def _recovery_app(frozen, monkeypatch):
    owner = SessionManager(frozen)
    owner.set_recovery(run_recovery(frozen))
    owner.set_readiness([])

    class Ready:
        async def evaluate_now(self):
            owner.set_readiness([])

    monkeypatch.setattr(ws, "manager", owner)
    monkeypatch.setattr(ws, "settings", frozen)
    monkeypatch.setattr(ws, "poller", Ready())
    monkeypatch.setattr(ws, "catalogue_loader", None)
    monkeypatch.setattr(ws, "_active_connection", None)
    monkeypatch.setattr(ws, "_ws_metrics", ws._WsMetrics())
    monkeypatch.setattr(ws, "_connection_counter", 0)
    app = FastAPI()
    app.websocket("/ws")(ws.websocket_endpoint)
    return owner, app


def snapshot(socket):
    for _ in range(5):
        event = socket.receive_json(mode="binary")
        if event["type"] == "session_snapshot":
            return event
    pytest.fail("missing recovery snapshot")


@pytest.mark.parametrize("first_action", ["retry_recovery", "discard_recovery"])
def test_recovery_actions_resolve_only_the_visible_failure(frozen, monkeypatch, first_action):
    _unfinished(frozen, "latest", 3)
    recent = _unfinished(frozen, "recent-failure", 2)
    older = _unfinished(frozen, "older-failure", 1)
    broken = {"older-failure", "recent-failure"}
    _fail_json_for(monkeypatch, broken)
    owner, app = _recovery_app(frozen, monkeypatch)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as socket:
            initial = snapshot(socket)
            assert initial["status"] == "idle_blocked"
            notice = initial["recovery_notice"]
            assert notice["recovered_session_id"] == "recent-failure"
            assert notice["unresolved"] == 2 and "older-failure" not in json.dumps(initial)
            socket.send_json({"type": "retry_recovery", "action_id": notice["action_id"]})
            failed = snapshot(socket)["recovery_notice"]
            assert failed["recovered_session_id"] == "recent-failure"
            assert failed["action_id"] != notice["action_id"]
            assert failed["unresolved"] == 2
            assert older.exists() and recent.exists()
            broken.clear()
            untouched = older.read_bytes()
            socket.send_json({"type": "discard_recovery", "action_id": notice["action_id"]})
            socket.send_json({"type": "check_session_action"})
            assert snapshot(socket)["recovery_notice"] == failed
            socket.send_json({"type": first_action, "action_id": failed["action_id"]})
            next_item = snapshot(socket)
            assert next_item["status"] == "idle_blocked"
            current = next_item["recovery_notice"]
            assert current["recovered_session_id"] == "older-failure"
            assert current["unresolved"] == 1 and current["action_id"] != failed["action_id"]
            assert not recent.exists()
            archived = recent.parent / "_archived" / recent.name
            terminal = json.loads(archived.read_bytes().splitlines()[-1])
            expected = "session_discarded" if first_action == "discard_recovery" else "session_exported"
            assert terminal["type"] == expected

        # Reconnecting and replaying a previous command cannot resolve the next journal.
        with client.websocket_connect("/ws") as socket:
            assert snapshot(socket)["recovery_notice"] == current
            for action in ("retry_recovery", "discard_recovery"):
                socket.send_json({"type": action})
                socket.send_json({"type": action, "action_id": failed["action_id"]})
            socket.send_json({"type": "check_session_action"})
            assert snapshot(socket)["recovery_notice"] == current
            assert older.read_bytes() == untouched
            last_action = "discard_recovery" if first_action == "retry_recovery" else "retry_recovery"
            socket.send_json({"type": last_action, "action_id": current["action_id"]})
            final = snapshot(socket)
            assert final["status"] == "idle_ready"
            if last_action == "discard_recovery":
                assert final["recovery_notice"] is None
            else:
                assert final["recovery_notice"]["status"] == "success"
                assert final["recovery_notice"]["recovered_session_id"] == "older-failure"
    assert not older.exists() and owner.recovery_state is None
    assert run_recovery(frozen).notice is None


def test_all_successful_recoveries_still_show_latest_session(frozen):
    _unfinished(frozen, "latest", 2)
    _unfinished(frozen, "older", 1)
    result = run_recovery(frozen)
    assert result.notice.status == "success"
    assert result.notice.recovered_session_id == "latest"
    assert result.recovery_state is None


@pytest.mark.parametrize("removed", [None, "transcript.txt", "transcript.json"])
def test_failed_startup_marker_reuses_only_complete_exports(frozen, removed):
    source = _unfinished(frozen, "startup", 1)
    original = source.read_bytes()
    root = Path(frozen.recovery_export_dir)
    with patch.object(SessionJournal, "record_session_exported", side_effect=OSError("private")):
        result = run_recovery(frozen)
        assert result.notice.status == "failed" and "private" not in result.notice.error
        state = result.recovery_state
        saved = Path(state.completed_export_path)
        before = {p: p.read_bytes() for p in saved.glob("transcript.*")}
        assert len(before) == 2 and result.notice.export_path is None
        assert retry_recovery(state, frozen) == (None, result.notice.error)
        assert source.read_bytes() == original
        assert list(root.iterdir()) == [saved]
    if removed:
        (saved / removed).unlink()
        before.pop(saved / removed)
    path, error = retry_recovery(state, frozen)
    assert error is None and (Path(path) == saved) == (removed is None)
    assert all(p.read_bytes() == content for p, content in before.items())
    assert (Path(path) / "transcript.txt").is_file()
    assert json.loads((Path(path) / "transcript.json").read_bytes())["session_id"] == "startup"
    archived = source.parent / "_archived" / source.name
    assert json.loads(archived.read_bytes().splitlines()[-1])["export_path"] == path
    assert run_recovery(frozen).notice is None


@pytest.mark.parametrize("action,method", [
    ("retry_recovery", "record_session_exported"),
    ("discard_recovery", "record_session_discarded"),
])
def test_marker_failure_keeps_socket_and_pending_journal(frozen, monkeypatch, action, method):
    source = _unfinished(frozen, "pending", 1)
    original = source.read_bytes()
    broken = {"pending"}
    _fail_json_for(monkeypatch, broken)
    owner, app = _recovery_app(frozen, monkeypatch)
    broken.clear()
    root = Path(frozen.recovery_export_dir)
    with TestClient(app) as client, client.websocket_connect("/ws") as socket:
        initial = snapshot(socket)["recovery_notice"]
        with patch.object(SessionJournal, method, side_effect=OSError("private")):
            socket.send_json({"type": action, "action_id": initial["action_id"]})
            failed = snapshot(socket)
        assert failed["status"] == "idle_blocked"
        notice = failed["recovery_notice"]
        assert notice["status"] == "failed" and notice["action_id"] != initial["action_id"]
        assert "journal" in notice["error"] and "private" not in notice["error"]
        assert owner.recovery_state.last_error == notice["error"]
        assert source.read_bytes() == original
        files = {p: p.read_bytes() for p in root.glob("*/transcript.*")}
        assert len(files) == (3 if action == "retry_recovery" else 1)
        socket.send_json({"type": action, "action_id": notice["action_id"]})
        final = snapshot(socket)
        assert final["status"] == "idle_ready"
        if action == "retry_recovery":
            assert final["recovery_notice"]["status"] == "success"
        else:
            assert final["recovery_notice"] is None
    assert {p: p.read_bytes() for p in root.glob("*/transcript.*")} == files
    assert not source.exists() and owner.recovery_state is None
