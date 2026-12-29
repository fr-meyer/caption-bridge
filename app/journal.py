"""Session journal & recovery loader."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app import json_bytes
from app.config import AppConfig
from app.exporter import export_session
from app.glossary import Glossary, TerminologyRevision, parse_glossary
from app.profiles import CaptionProfile
from app.state import (
    RecoveryNotice,
    RecoveryState,
    Segment,
    SegmentQuality,
    Session,
    TranslationModelChange,
)
from app.terminology import restore_revision

logger = logging.getLogger(__name__)


class SessionJournal:
    """Append-only JSONL journal that records every session lifecycle event."""

    def __init__(self, session_id: str, config: AppConfig) -> None:
        self._session_id = session_id
        self._config = config
        self._path = Path(config.journal_dir) / f"{session_id}.jsonl"
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def _write(self, record: dict) -> None:
        record["ts"] = datetime.now(timezone.utc).isoformat()
        record["session_id"] = self._session_id
        with self._path.open("ab") as f:
            f.write(json_bytes.dumps(record) + b"\n")

    def record_session_started(self, *, source_only: bool = False) -> None:
        self._write({"type": "session_started", **({"source_only": True} if source_only else {})})

    def record_caption_profile(self, profile: CaptionProfile) -> None:
        self._write({"type": "session_caption_profile", "caption_profile": profile.model_dump(mode="json")})
    def record_translation_model_start(
        self, model: str, reasoning_effort: str | None = None
    ) -> None:
        self._write({
            "type": "session_translation_model", "model": model,
            "reasoning_effort": reasoning_effort,
        })

    def record_translation_model_change(self, change: TranslationModelChange) -> None:
        self._write({
            "type": "translation_model_changed",
            "change": change.model_dump(mode="json"),
        })

    def record_glossary(self, glossary: Glossary) -> None:
        self._write({"type": "session_glossary", "glossary": glossary.model_dump(mode="json", exclude_defaults=True)})

    def record_segment_created(self, seg: Segment) -> None:
        self._write({
            "type": "segment_created",
            **({"source_only": True} if seg.translation_status == "source_only" else {}),
            "seq": seg.seq,
            "source_text": seg.source_text,
            "segment_kind": seg.segment_kind,
            "created_at": seg.created_at.isoformat(),
            "target_language": seg.target_language,
            "translation_model": seg.translation_model,
            "translation_model_revision": seg.translation_model_revision,
            "translation_reasoning_effort": seg.translation_reasoning_effort,
            "translation_max_tokens": seg.translation_max_tokens,
            "translation_prompt_version": seg.translation_prompt_version,
        })

    def record_terminology(self, revision: TerminologyRevision, undo_versions: list[int]) -> None:
        self._write({"type": "terminology_revision",
                     "revision": revision.model_dump(mode="json"), "undo_versions": undo_versions})

    def record_translation_requested(self, seg: Segment) -> None:
        self._write({"type": "translation_requested", "seq": seg.seq,
                     "effective_source_text": seg.effective_source_text,
                     "terminology_version": seg.terminology_version,
                     "terminology_status": seg.terminology_status,
                     "terminology": seg.terminology.model_dump(mode="json") if seg.terminology else None})

    def record_translation_updated(self, seg: Segment) -> None:
        self._write({
            "type": "translation_updated",
            "seq": seg.seq,
            "translated_text": seg.translated_text,
            "target_language": seg.target_language,
            "translation_status": seg.translation_status,
            "translated_at": seg.translated_at.isoformat() if seg.translated_at else None,
            "translation_model_resolved": seg.translation_model_resolved,
            "translation_prompt_tokens": seg.translation_prompt_tokens,
            "translation_completion_tokens": seg.translation_completion_tokens,
            "translation_finish_reason": seg.translation_finish_reason,
            "quality": seg.quality.model_dump(mode="json") if seg.quality is not None else None,
            "failure_reason": seg.failure_reason,
        })

    def record_session_stopped(self) -> None:
        self._write({"type": "session_stopped"})

    def record_session_exported(self, export_path: str) -> None:
        self._write({"type": "session_exported", "export_path": export_path})

    def record_session_discarded(self) -> None:
        self._write({"type": "session_discarded"})


@dataclass
class RecoveryResult:
    notice: RecoveryNotice | None
    recovery_state: RecoveryState | None
    remaining_failures: tuple[tuple[RecoveryNotice, RecoveryState], ...] = ()


def run_recovery(config: AppConfig) -> RecoveryResult:
    """Scan journal directory for incomplete sessions, export them, and return a result."""
    journal_dir = Path(config.journal_dir)
    if not journal_dir.exists():
        return RecoveryResult(notice=None, recovery_state=None)

    terminal_types = {"session_exported", "session_discarded"}
    failures: list[tuple[RecoveryNotice, RecoveryState]] = []
    successes: list[RecoveryNotice] = []

    for journal_file in journal_dir.glob("*.jsonl"):
        try:
            records = [
                json_bytes.loads(line)
                for line in journal_file.read_bytes().splitlines()
                if line.strip()
            ]
        except Exception:
            logger.warning("Failed to parse journal %s — skipping", journal_file)
            continue

        if not records:
            continue

        if any(r.get("type") in terminal_types for r in records):
            continue

        session_id = records[0].get("session_id", journal_file.stem)
        session = Session(id=session_id)
        segments_by_seq: dict[int, Segment] = {}

        for rec in records:
            rec_type = rec.get("type")

            if rec_type == "session_started":
                session.started_at = datetime.fromisoformat(rec["ts"])
                session.source_only = rec.get("source_only") is True

            elif rec_type == "session_caption_profile":
                try:
                    session.caption_profile = CaptionProfile.model_validate(rec.get("caption_profile"))
                except (ValueError, TypeError):
                    logger.warning("Invalid recovery caption profile metadata — ignored")
            elif rec_type == "session_translation_model":
                model = rec.get("model")
                if isinstance(model, str) and model:
                    session.translation_model = model
                effort = rec.get("reasoning_effort")
                if effort in {"default", "high"}:
                    session.translation_reasoning_effort = effort

            elif rec_type == "translation_model_changed":
                try:
                    change = TranslationModelChange.model_validate(rec.get("change"))
                    if change.revision > session.translation_model_revision:
                        session.translation_model = change.model
                        if change.reasoning_effort in {"default", "high"}:
                            session.translation_reasoning_effort = change.reasoning_effort
                        session.translation_model_revision = change.revision
                        session.translation_model_changes.append(change)
                except (ValueError, TypeError):
                    logger.warning("Invalid recovery translation model change — ignored")

            elif rec_type == "session_glossary":
                value = rec.get("glossary")
                try:
                    if not isinstance(value, dict) or set(value) != {"entries", "target_language"}:
                        raise ValueError("Invalid glossary record.")
                    session.glossary = parse_glossary(
                        value["entries"], value["target_language"], historical=True
                    )
                except (ValueError, TypeError):
                    logger.warning("Invalid recovery glossary metadata — ignored")

            elif rec_type == "terminology_revision":
                try:
                    restore_revision(session, rec.get("revision"), rec.get("undo_versions"))
                except (ValueError, TypeError):
                    logger.warning("Invalid recovery terminology metadata — ignored")

            elif rec_type == "translation_requested":
                seg = segments_by_seq.get(rec.get("seq"))
                if seg is not None and seg.translation_status != "source_only":
                    try:
                        metadata = Segment.model_validate({
                            **seg.model_dump(),
                            "effective_source_text": rec.get("effective_source_text"),
                            "terminology_version": rec.get("terminology_version", 0),
                            "terminology_status": rec.get("terminology_status", "empty"),
                            "terminology": rec.get("terminology"),
                        })
                        seg.effective_source_text = metadata.effective_source_text
                        seg.terminology_version = metadata.terminology_version
                        seg.terminology_status = metadata.terminology_status
                        seg.terminology = metadata.terminology
                    except (ValueError, TypeError):
                        logger.warning("Invalid recovery translation terminology — ignored")

            elif rec_type == "session_stopped":
                session.ended_at = datetime.fromisoformat(rec["ts"])
                session.status = "session_ended"

            elif rec_type == "segment_created":
                seg = Segment(
                    seq=rec["seq"],
                    source_text=rec["source_text"],
                    segment_kind=rec["segment_kind"],
                    created_at=datetime.fromisoformat(rec["created_at"]),
                    target_language=rec.get("target_language"),
                    translation_model=rec.get("translation_model"),
                    translation_model_revision=rec.get("translation_model_revision"),
                    translation_reasoning_effort=rec.get("translation_reasoning_effort"),
                    translation_max_tokens=rec.get("translation_max_tokens"),
                    translation_prompt_version=rec.get("translation_prompt_version"),
                    translation_status=(
                        "source_only" if session.source_only or rec.get("source_only") is True
                        else "pending"
                    ),
                )
                if seg.translation_status == "source_only":
                    session.source_only = True
                segments_by_seq[seg.seq] = seg

            elif rec_type == "translation_updated":
                seg = segments_by_seq.get(rec["seq"])
                if seg is not None and seg.translation_status != "source_only":
                    seg.translated_text = rec.get("translated_text")
                    seg.target_language = rec.get("target_language")
                    seg.translation_status = rec.get("translation_status", "pending")
                    translated_at = rec.get("translated_at")
                    try:
                        seg.translated_at = (
                            datetime.fromisoformat(translated_at) if translated_at is not None else None
                        )
                    except (ValueError, TypeError):
                        seg.translated_at = None
                        logger.warning("Invalid recovery translation timestamp — ignored")
                    seg.translation_model_resolved = rec.get("translation_model_resolved")
                    seg.translation_prompt_tokens = rec.get("translation_prompt_tokens")
                    seg.translation_completion_tokens = rec.get("translation_completion_tokens")
                    seg.translation_finish_reason = rec.get("translation_finish_reason")
                    quality_data = rec.get("quality")
                    if quality_data is not None and isinstance(quality_data, dict):
                        try:
                            seg.quality = SegmentQuality.model_validate(quality_data)
                        except Exception:
                            seg.quality = None
                    else:
                        seg.quality = None
                    seg.failure_reason = rec.get("failure_reason")

        session.segments = [segments_by_seq[k] for k in sorted(segments_by_seq)]
        if session.segments:
            session.next_seq = max(s.seq for s in session.segments) + 1
        else:
            session.next_seq = 1

        for seg in session.segments:
            if seg.translation_status == "pending":
                seg.translation_status = "failed"
                seg.failure_reason = "recovered_pending"

        latest_ts = max(
            (datetime.fromisoformat(r["ts"]) for r in records if "ts" in r),
            default=datetime.fromtimestamp(journal_file.stat().st_mtime, tz=timezone.utc),
        )

        state = RecoveryState(
            recovered_session_id=session_id,
            session_payload=session,
            journal_path=str(journal_file),
            last_error="",
            created_at=latest_ts,
        )
        export_path, error = retry_recovery(state, config)
        if error is not None:
            state.last_error = error
            notice = RecoveryNotice(
                recovered_session_id=session_id,
                status="failed",
                error=error,
                created_at=latest_ts,
            )
            failures.append((notice, state))
            continue

        notice = RecoveryNotice(
            recovered_session_id=session_id,
            status="success",
            export_path=export_path,
            created_at=latest_ts,
        )
        successes.append(notice)

    # Start remains blocked until every failed export has been resolved. Keep
    # the original payloads for explicit retries without rescanning journals.
    if failures:
        failures.sort(key=lambda pair: pair[0].created_at, reverse=True)
        notice, state = failures[0]
        return RecoveryResult(notice, state, remaining_failures=tuple(failures[1:]))
    latest = max(successes, key=lambda item: item.created_at, default=None)
    return RecoveryResult(notice=latest, recovery_state=None)


def _record_recovery(
    state: RecoveryState, config: AppConfig, export_path: str | None,
) -> str | None:
    """Archive only after the journal contains the requested terminal marker."""
    try:
        journal = SessionJournal(session_id=state.recovered_session_id, config=config)
        if export_path is None:
            journal.record_session_discarded()
        else:
            journal.record_session_exported(export_path)
    except Exception:
        if export_path is None:
            return "Could not record the discard in the recovery journal."
        return "Transcript saved. Retry to finish updating the recovery journal."

    journal_file = Path(state.journal_path)
    archive_dir = journal_file.parent / "_archived"
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        journal_file.rename(archive_dir / journal_file.name)
    except Exception:
        # The terminal marker already prevents another startup export.
        logger.warning("Failed to archive the completed recovery journal")
    return None


def _complete_export(path: str) -> bool:
    root = Path(path)
    return not root.is_symlink() and all(
        not file.is_symlink() and file.is_file()
        for file in (root / "transcript.txt", root / "transcript.json")
    )


def retry_recovery(
    recovery_state: RecoveryState, config: AppConfig
) -> tuple[str, None] | tuple[None, str]:
    """Export once, or retry only the journal write for a known complete pair."""
    try:
        path = recovery_state.completed_export_path
        if path is None or not _complete_export(path):
            recovery_state.completed_export_path = None
            path = export_session(recovery_state.session_payload, config, recovery=True)
            if not _complete_export(path):
                return None, "Recovered transcript files are incomplete."
            recovery_state.completed_export_path = path
    except Exception as exc:
        return None, str(exc)

    error = _record_recovery(recovery_state, config, path)
    return (None, error) if error is not None else (path, None)


def discard_recovery(recovery_state: RecoveryState, config: AppConfig) -> str | None:
    """Return a retryable error if the journal cannot record this discard."""
    return _record_recovery(recovery_state, config, None)
