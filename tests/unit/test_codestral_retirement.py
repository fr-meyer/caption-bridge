"""Provider-free #96 policy transitions. No provider cutoff time is assumed."""
import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import translation_models as models
from app import ws
from app.config import AppConfig
from app.model_lifecycle import refresh_public_lifecycle
from app.state import SessionManager
from app.translate import TranslationDispatcher
from app.translation_catalogue import reconcile

CODESTRAL = ("codestral-2508", "codestral-latest")
LARGE = ("mistral-large-4-0", "mistral-large-latest")
CARD = Path(__file__).parents[1] / "fixtures/model-lifecycle/large-current-flight.html"


def account(pair):
    return dict(id=pair[0], aliases=[pair[1]], capabilities={"completion_chat": True})


def registry():
    return {key: models.LIFECYCLE[key] for key in CODESTRAL + LARGE}


def missing(url):
    httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()


@pytest.mark.parametrize("status", ["deprecated", "retired"])
def test_missing_historical_card_cannot_block_verified_family(status):
    evidence = registry()
    for model in CODESTRAL:
        assert evidence[model]["status"] == "deprecated"
        assert evidence[model]["retirement_date"] == "2026-12-31"
        assert not evidence[model]["refresh_public"]
        evidence[model] = dict(evidence[model], status=status)
    calls = []

    async def fetch(url):
        calls.append(url)
        if url == evidence[LARGE[0]]["source"]:
            return CARD.read_text()
        missing(url)

    verified = asyncio.run(refresh_public_lifecycle(evidence, fetch))
    assert calls == [evidence[LARGE[0]]["source"]]
    choices = reconcile([account(LARGE), account(CODESTRAL)], verified, models.EXECUTION_POLICIES)
    assert [row["id"] for row in choices if row["enabled"]] == [LARGE[1]]
    disabled = {row["id"]: row["reason"] for row in choices if not row["enabled"]}
    assert disabled == dict.fromkeys(CODESTRAL, "lifecycle_" + status)


def test_active_404_invalidates_previous_success():
    cache = models.TranslationModelCatalogue()
    cache.entries = reconcile([account(LARGE)], registry(), models.EXECUTION_POLICIES)
    cache.verified_at = time.monotonic()
    assert cache.snapshot()["models"][0]["enabled"]
    calls = []

    async def fetch(url):
        calls.append(url)
        missing(url)

    async def load():
        await refresh_public_lifecycle(registry(), fetch)
        return [account(LARGE)]

    asyncio.run(cache.refresh(load, registry(), models.EXECUTION_POLICIES))
    assert calls == [registry()[LARGE[0]]["source"]]
    assert cache.error == "catalogue_refresh_failed"
    assert not cache.snapshot()["models"][0]["enabled"]


@pytest.mark.parametrize("model", CODESTRAL)
def test_reviewed_policy_overrides_cached_success_then_missing_account_row(model, monkeypatch):
    config = AppConfig(_env_file=None, MISTRAL_TRANSLATE_MODEL=model)
    cache = models.TranslationModelCatalogue()
    monkeypatch.setattr(models, "catalogue", cache)
    cache.verified_at = time.monotonic()
    cache.public_verified_at = time.time()
    cache.entries = [dict(id=model, label=model, enabled=True, public_status="active",
                          efforts=["default"])]
    with monkeypatch.context() as historical:
        historical.setitem(models.LIFECYCLE, model, {"status": "active"})
        assert models.validate_translation_model(model, config) == model

    for status in ("deprecated", "retired"):
        if status == "retired":  # explicit later review event, independent of a clock
            monkeypatch.setitem(models.LIFECYCLE, model, dict(models.LIFECYCLE[model], status=status))
        choice = cache.snapshot()["models"][0]
        assert not choice["enabled"] and choice["public_status"] == status
        assert choice["reason"] == "lifecycle_" + status
        assert cache.entries[0]["enabled"]  # derived guard leaves the stored row untouched
        with pytest.raises(ValueError):
            models.validate_translation_model(model, config)
        cache.public_verified_at = None
        assert models.available_translation_models(config)[0]["reason"] == "lifecycle_" + status
        cache.public_verified_at = time.time()

    cache.entries = reconcile([account(LARGE)], registry(), models.EXECUTION_POLICIES)
    choices = models.available_translation_models(config, selected_model=model)
    (saved,) = [row for row in choices if row["id"] == model]
    assert not saved["enabled"] and saved["reason"] == "lifecycle_retired"
    assert [row["id"] for row in choices if row["enabled"]] == [LARGE[1]]
    assert config.translate_model == model


@pytest.mark.parametrize("model", CODESTRAL)
def test_saved_choice_does_not_start_pipeline_or_switch_model(model, monkeypatch):
    config = AppConfig(_env_file=None, MISTRAL_TRANSLATE_MODEL=model, MISTRAL_TTS_ENABLED=False)
    manager = SessionManager(config)
    manager.session.status = "idle_ready"
    pipeline = AsyncMock()
    monkeypatch.setattr(ws, "manager", manager)
    monkeypatch.setattr(ws, "start_pipeline", pipeline)
    assert models.validate_translation_model(LARGE[1], config) == LARGE[1]
    queue = asyncio.Queue()
    asyncio.run(ws._handle_start({"type": "start", "target_language": "fr", "glossary": []},
                                 queue, ws._OutboundObsState()))
    assert queue.get_nowait()[0]["message"] == models.ERROR_MESSAGE
    assert manager.session.translation_model == model
    assert manager.session.status == "idle_ready"
    pipeline.assert_not_called()


@pytest.mark.parametrize("model", CODESTRAL)
@pytest.mark.parametrize("cached_success", [False, True])
def test_source_captions_survive_unavailable_translation_without_fallback(
    model, cached_success, tmp_path, monkeypatch
):
    cache = models.TranslationModelCatalogue()
    cache.verified_at = time.monotonic()
    cache.public_verified_at = time.time()
    cache.entries = reconcile([account(LARGE), account(CODESTRAL)], registry(),
                              models.EXECUTION_POLICIES)
    saved = next(row for row in cache.entries if row["id"] == model)
    if cached_success:
        saved.update(enabled=True, public_status="active", reason=None)
    monkeypatch.setattr(models, "catalogue", cache)
    config = AppConfig(_env_file=None, MISTRAL_TRANSLATE_MODEL=model, MISTRAL_TTS_ENABLED=False,
                       JOURNAL_DIR=str(tmp_path / "journal"),
                       RELIABILITY_DIR=str(tmp_path / "reliability"))
    manager = SessionManager(config)
    provider = SimpleNamespace(name="unit-only", translate=AsyncMock())
    manager.set_dispatcher(TranslationDispatcher(manager, config, provider))
    events = []
    manager.subscribe(events.append)
    manager.session.status = "reconnecting"  # synthetic state, no capture pipeline
    initial = (manager.session.status, config.transcribe_model)
    manager.finalize_segment("Synthetic source.")
    manager.finalize_reconnect_fragment("Synthetic fragment.")
    captions = [event for event in events if event["type"] == "caption"]
    assert [(row["segment_kind"], row["source_text"]) for row in captions] == [
        ("complete", "Synthetic source."), ("reconnect_fragment", "Synthetic fragment.")]
    for row in captions:
        assert row["translation_model"] == model
        assert row["translated_text"] is None
        assert row["failure_reason"] == "model_catalogue_unavailable"
    assert manager.session.translation_model == model
    assert (manager.session.status, config.transcribe_model) == initial
    assert saved["enabled"] is cached_success
    provider.translate.assert_not_called()
