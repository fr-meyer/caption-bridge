"""Synthetic journals and simultaneous exports must keep separate transcripts."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import exporter
from app.config import AppConfig
from app.journal import SessionJournal, run_recovery
from app.retention import run_retention
from app.state import Segment, Session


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
