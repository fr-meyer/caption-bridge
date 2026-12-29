"""Offline #96 control. Run python -m pytest -s on this file from the repository root."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import state, ws
from app import translation_models as models
from app.config import AppConfig
from app.providers import TranslationResponse
from app.translate import TranslationDispatcher

CONTROL = "mistral-large-latest"
OLD = ("codestral-2508", "codestral-latest")
CARD = Path(models.__file__).parents[1] / "tests/fixtures/model-lifecycle/large-current-flight.html"


def card(url):
    # Reuse the repository's synthetic Flight envelope and actual identity parser.
    rows = {k: v for k, v in models.LIFECYCLE.items()
            if v["source"] == url and v["refresh_public"]}
    names = json.dumps(list(rows)).replace('"', r'\"')
    return (CARD.read_text()
            .replace(r'[\"mistral-large-4\",\"mistral-large-4-0\",\"mistral-large-latest\"]', names)
            .replace("mistral-large-4-0", url.rsplit("/", 1)[1])
            .replace("GA", next(iter(rows.values()))["vendor_status"]))


@pytest.fixture
def session(monkeypatch, tmp_path):
    clock = [0]
    cache = models.TranslationModelCatalogue(clock=lambda: clock[0])
    for module in (models, ws, state):
        monkeypatch.setattr(module, "catalogue", cache)
    cfg = AppConfig(_env_file=None, MISTRAL_TTS_ENABLED=True,
                    JOURNAL_DIR=str(tmp_path / "journal"), RELIABILITY_DIR=str(tmp_path / "reliability"))
    manager = state.SessionManager(cfg)
    manager.set_target_language("fr")
    provider = SimpleNamespace(name="mock", translate=AsyncMock(return_value=TranslationResponse(
        text="Le test est terminé.", finish_reason="stop")))
    manager.set_dispatcher(TranslationDispatcher(manager, cfg, provider))
    monkeypatch.setattr(ws, "manager", manager)
    monkeypatch.setattr(ws, "_active_connection", None)
    monkeypatch.setattr(ws, "native_capture_selected", None)
    return manager, provider, clock


@pytest.mark.parametrize("case", ["healthy", "cold", "warm", "public_404", "account_missing", "alias_missing"])
def test_full_refresh_control(case, session, monkeypatch):
    manager, provider, clock = session
    manager.session.translation_model = CONTROL
    requests, accounts = [], []
    phase = "healthy"
    original = httpx.AsyncClient

    def respond(request):
        url = str(request.url)
        assert request.method == "GET" and url.startswith("https://docs.mistral.ai/models/")
        slug = url.rsplit("/", 1)[1]
        requests.append(slug)
        if ((slug == "codestral-25-08" and phase in ("cold", "warm")) or
                (slug == "mistral-large-4-0" and phase == "public_404")):
            return httpx.Response(404)
        return httpx.Response(200, text=card(url))

    def client(**kwargs):
        return original(**kwargs, transport=httpx.MockTransport(respond))

    async def listing():
        pairs = [("mistral-small-2603", "mistral-small-latest"), OLD]
        if phase != "account_missing":
            pairs.append(("mistral-large-4-0", CONTROL))
        accounts.append([model for model, _ in pairs])
        return [{"id": model, "capabilities": {"completion_chat": True},
                 "aliases": [] if phase == "alias_missing" and alias == CONTROL else [alias]}
                for model, alias in pairs]

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(ws, "catalogue_loader", listing)
    app = FastAPI()
    app.add_api_websocket_route("/ws", ws.websocket_endpoint)
    with TestClient(app) as test, test.websocket_connect("/ws") as sock:
        assert sock.receive_json(mode="binary")["type"] == "connection_lifecycle"
        assert sock.receive_json(mode="binary")["type"] == "session_snapshot"

        def refresh():
            sock.send_json({"type": "refresh_translation_models"})
            event = sock.receive_json(mode="binary")
            assert event["type"] == "translation_catalogue"
            return {item["id"]: item for item in event["available_translation_models"]}

        if case not in ("cold", "healthy"):
            assert refresh()[CONTROL]["enabled"]
            phase = case
            before = (len(requests), len(accounts))
            assert refresh()[CONTROL]["enabled"]  # fresh hit
            assert (len(requests), len(accounts)) == before
            clock[0] += models.catalogue.ttl + 1
            requests.clear()
            accounts.clear()
        phase = case
        choices = refresh()

    async def dispatch():
        manager.finalize_segment("The test is complete.")
        await manager._dispatcher.drain()
        if case == "healthy":
            # A translated segment can reach this spy. No speech worker is started.
            manager.session.status = "reconnecting"
            speech = Mock(_muted=False)
            manager.set_tts_dispatcher(speech)
            await ws._handle_tts_replay({"seq": 1}, asyncio.Queue(), ws._OutboundObsState())
            speech.enqueue_replay.assert_called_once_with(1, "Le test est terminé.", "fr")

    asyncio.run(dispatch())
    calls = [c.kwargs["model"] for c in provider.translate.await_args_list]
    allowed = case in ("healthy", "cold", "warm")
    print(case, sorted(requests), accounts, calls, choices.get(CONTROL, {}).get("reason", "absent"),
          {m: choices.get(m, {}).get("reason", "absent") for m in OLD})
    assert len(accounts) == 1
    assert choices.get(CONTROL, {}).get("enabled", False) is allowed
    assert manager.session.translation_model == CONTROL
    assert calls == ([CONTROL] if allowed else [])
    if allowed:
        assert all(not models.LIFECYCLE[model]["refresh_public"] for model in OLD)
        assert "codestral-25-08" not in requests
        assert sorted(requests) == sorted({v["source"].rsplit("/", 1)[1]
                                          for v in models.LIFECYCLE.values() if v["refresh_public"]})
        assert choices[CONTROL]["catalogue_target"] == "mistral-large-4-0"
        assert manager.session.segments[0].translation_status == "done"
        for model in OLD:
            assert not choices[model]["enabled"]
            assert choices[model]["reason"] == "lifecycle_deprecated"
            with pytest.raises(ValueError):
                manager.set_translation_model(model)
    else:
        with pytest.raises(ValueError):
            models.validate_translation_model(CONTROL, manager.config)
        assert manager.session.segments[0].failure_reason == "model_catalogue_unavailable"
        if case == "public_404":
            assert "mistral-large-4-0" in requests
            assert models.catalogue.error == "catalogue_refresh_failed"
        else:
            assert choices["mistral-small-latest"]["enabled"]
            if case == "alias_missing":
                assert choices["mistral-large-4-0"]["enabled"]
    assert manager.session.translation_model == CONTROL


@pytest.mark.parametrize("target", ["", "fr"])
def test_no_catalogue_keeps_source_and_rejects_replay(session, target, monkeypatch):
    manager, provider, _ = session
    assert not models.catalogue.entries and models.catalogue.public_verified_at is None
    # No model/lifecycle evidence. The built-in token budget is still installed.
    monkeypatch.setattr(models, "LIFECYCLE", {})
    manager.session.translation_model = manager.session.translation_reasoning_effort = None
    manager.session.target_language = target
    manager.session.status = "reconnecting"
    speech = Mock(_muted=False)
    manager.set_tts_dispatcher(speech)
    events = []
    manager.subscribe(events.append)

    async def scenario():
        manager.finalize_segment("Synthetic source.")
        manager.finalize_reconnect_fragment("Synthetic fragment.")
        await manager._dispatcher.drain()
        queue = asyncio.Queue()
        for seq in (1, 2):
            await ws._handle_tts_replay({"seq": seq}, queue, ws._OutboundObsState())
            assert "has no translation" in queue.get_nowait()[0]["message"]

    asyncio.run(scenario())
    captions = [e for e in events if e["type"] == "caption"]
    assert [e["source_text"] for e in captions] == ["Synthetic source.", "Synthetic fragment."]
    assert all(e["translated_text"] is None and e["target_language"] == target for e in captions)
    provider.translate.assert_not_called()
    speech.enqueue_live.assert_not_called()
    speech.enqueue_replay.assert_not_called()
    assert all(e["translation_model"] is None for e in captions)
    print("source-only", repr(target), len(captions), "translation/live/replay", provider.translate.call_count,
          speech.enqueue_live.call_count, speech.enqueue_replay.call_count)
