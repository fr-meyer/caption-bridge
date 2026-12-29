"""Exercise the shipped browser against synthetic, admission-scoped session frames."""

import pytest
from playwright.sync_api import expect

from browser_tests.conftest import _segment, _snapshot
from browser_tests.test_connection_status import SOCKET

pytestmark = pytest.mark.browser

SESSION = "synthetic-session"
FIRST = "conn-000001"
SECOND = "conn-000002"
SMALL = "mistral-small-latest"


@pytest.fixture
def client(page, browser_harness):
    page.add_init_script(SOCKET)
    page.add_init_script("""
        window.mediaCalls = [];
        navigator.mediaDevices.enumerateDevices = async () => [];
        navigator.mediaDevices.getUserMedia = () => { mediaCalls.push("capture"); throw Error(); };
        window.AudioContext = function () { mediaCalls.push("playback"); throw Error(); };
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.evaluate("syntheticSockets[0].open()")
    yield page
    assert page.evaluate("mediaCalls") == []


def emit(page, message):
    page.evaluate("msg => syntheticSockets.at(-1).emit(msg)", message)


def snapshot(*, owner=FIRST, number=0, last=None, unused=None, **fields):
    msg = _snapshot("glossary_idle")
    msg["connection_lifecycle"]["connection_id"] = owner
    msg["session_action"] = {"next": f"{owner}/{number}", "last": last,
                             "unused": [unused] if unused else []}
    return {**msg, **fields}


def commands(page, *kinds):
    return page.evaluate("types => sentCommands.filter(m => types.includes(m.type))", kinds)


def actions(page):
    return commands(page, "start", "start_source_only", "new_session")


def outcome(command, result):
    return {"id": command["action_id"], "session_id": command["session_id"],
            "type": command["type"], "outcome": result}


def source_row(seq):
    return {**_segment(seq, source=f"원문 {seq}", translated=None, status="source_only"),
            "target_language": None, "translation_model": None}


def reconnect(page):
    page.evaluate("syntheticSockets[0].close()")
    page.wait_for_function("syntheticSockets.length === 2")
    page.evaluate("syntheticSockets[1].open()")


@pytest.mark.parametrize("button", ["start-btn", "start-source-only"])
def test_pending_start_locks_submitted_settings_until_server_decides(client, button):
    emit(client, snapshot(translation_model=SMALL, translation_reasoning_effort="high",
                          target_language="fr"))
    client.locator("#" + button).click()
    first, = actions(client)
    controls = ("idle-target-select", "idle-model-select", "idle-thinking-select",
                "drawer-target-select", "drawer-model-select", "drawer-thinking-select",
                "captions-only-idle", "captions-only-drawer", "idle-input-device",
                "caption-timing", "caption-profile-remember", "glossary-terms",
                "glossary-remember", "glossary-clear")
    emit(client, {"type": "input_devices", "available": []})
    emit(client, {"type": "readiness", "checks": []})
    for control in controls:
        expect(client.locator("#" + control)).to_be_disabled()
    emit(client, {"type": "session_action", "session_id": SESSION,
                  "message": "Cannot start: readiness checks not passing",
                  "session_action": {"next": FIRST + "/1", "last": outcome(first, "rejected")}})
    for control in controls:
        expect(client.locator("#" + control)).to_be_enabled()
    client.locator("#start-btn").click()
    emit(client, {"type": "status", "status": "listening", "source_only": False,
                  "next_action": FIRST + "/2"})
    expect(client.locator("#header-lang")).to_have_text("French")
    expect(client.locator("#drawer-model-select")).to_have_value(SMALL)
    expect(client.locator("#drawer-thinking-select")).to_have_value("high")
    expect(client.locator("#drawer-model-select")).to_be_enabled()
    expect(client.locator("#idle-input-device")).to_be_disabled()


def test_explicit_source_only_survives_reconnect_without_speech_or_translation(client):
    emit(client, snapshot(target_language="fr", translation_model="codestral-latest",
                          available_translation_models=[{
                              "id": "codestral-latest", "label": "Codestral", "enabled": False,
                              "reason": "lifecycle_deprecated", "efforts": ["default"],
                          }]))
    expect(client.locator("#source-only-note")).to_contain_text("incur charges")
    client.locator("#glossary-editor summary").click()
    client.locator("#glossary-terms").fill("Example => Exemple")
    client.locator("#start-source-only").press("Space")
    first, = actions(client)
    assert first == {"type": "start_source_only", "session_id": SESSION,
                     "action_id": FIRST + "/0", "translation_model": "codestral-latest",
                     "translation_reasoning_effort": "default", "target_language": "fr",
                     "tts_muted": True, "caption_profile": "current", "input_device": "default"}
    # Forced synthetic clicks and keyboard shortcuts must respect in-flight ownership.
    for button in ("#start-source-only", "#start-btn"):
        expect(client.locator(button)).to_be_disabled()
        client.locator(button).dispatch_event("click")
    client.locator("#status-label").press("Space")
    assert actions(client) == [first]

    emit(client, {"type": "status", "status": "listening", "source_only": True,
                  "next_action": FIRST + "/1"})
    emit(client, {"type": "caption", **source_row(1)})
    expect(client.locator("#translation-model-status")).to_contain_text("incur charges")
    expect(client.locator(".caption-source")).to_have_text("원문 1")
    emit(client, {"type": "status", "status": "reconnecting", "source_only": True,
                  "next_action": FIRST + "/1"})
    fragment = {**source_row(2), "segment_kind": "reconnect_fragment"}
    emit(client, {"type": "caption", **fragment})
    expect(client.locator(".fragment-label")).to_be_visible()

    reconnect(client)
    emit(client, snapshot(owner=SECOND, last=outcome(first, "accepted"), status="listening",
                          target_language="fr", translation_model="codestral-latest",
                          source_only=True, segments=[source_row(1), fragment]))
    emit(client, {"type": "caption", **source_row(3)})
    # Old translation events must neither replace source rows nor introduce new ones.
    for seq in (1, 4):
        emit(client, {"type": "caption", **_segment(
            seq, source="Stale", translated="Stale", status="done")})
    emit(client, {"type": "translation_model_changed", "model": SMALL})
    emit(client, {"type": "tts_speaking", "seq": 1, "tts_epoch": 0, "clip_id": 1})
    expect(client.locator(".caption-source")).to_have_text(["원문 3", "원문 2", "원문 1"])
    expect(client.locator(".caption-translated, .replay-btn, .term-correction-btn")).to_have_count(0)
    expect(client.locator("#audio-enable-banner")).to_be_hidden()
    expect(client.locator("#drawer-model-select")).to_have_value("codestral-latest")
    for control in ("tts-toggle-btn", "tts-drawer-toggle", "source-toggle", "captions-only-drawer",
                    "drawer-model-select", "drawer-thinking-select", "drawer-target-select",
                    "session-terms"):
        expect(client.locator("#" + control)).to_be_disabled()
    assert actions(client) == [first]
    assert [row["seq"] for row in commands(client, "render_ack")] == [1, 2, 3]
    assert not commands(client, "set_translation_model", "tts_audio_enabled", "tts_replay",
                        "refresh_translation_models", "update_terminology")
    assert commands(client, "tts_mute")[-1]["muted"] is True


@pytest.mark.parametrize("remember_muted", [False, True])
def test_source_only_ends_with_session_and_keeps_ordinary_preferences(client, remember_muted):
    emit(client, snapshot(translation_model=SMALL, translation_reasoning_effort="high"))
    if remember_muted:
        client.locator("#captions-only-idle").check()
    client.locator("#start-source-only").click()
    first, = actions(client)
    assert first["tts_muted"] is True
    emit(client, {"type": "status", "status": "listening", "source_only": True,
                  "next_action": FIRST + "/1"})
    client.locator("#status-label").press("Space")
    assert commands(client, "stop") == [{"type": "stop"}]
    emit(client, {"type": "status", "status": "session_ended", "source_only": True,
                  "next_action": FIRST + "/1"})
    client.locator("#new-session-btn").click()
    client.locator("#confirm-discard").click()
    reset = actions(client)[1]
    assert reset == {"type": "new_session", "session_id": SESSION,
                     "action_id": FIRST + "/1", "tts_muted": True}
    expect(client.locator("#new-session-btn")).to_be_disabled()
    emit(client, snapshot(session_id="next", number=2, last=outcome(reset, "unknown")))
    expect(client.locator("#start-btn")).to_be_disabled()
    emit(client, snapshot(session_id="next", number=2, last=outcome(reset, "accepted"),
                          translation_model=SMALL, translation_reasoning_effort="high"))
    assert actions(client) == [first, reset]
    assert client.locator("#captions-only-idle").is_checked() is remember_muted
    expect(client.locator("#idle-model-select")).to_have_value(SMALL)
    expect(client.locator("#idle-thinking-select")).to_have_value("high")
    client.locator("#status-label").press("Space")
    ordinary = actions(client)[2]
    assert ordinary["type"] == "start" and "source_only" not in ordinary
    assert ordinary["action_id"] == FIRST + "/2" and ordinary["session_id"] == "next"
    assert ordinary["translation_model"] == SMALL and ordinary["translation_reasoning_effort"] == "high"
    assert ordinary["tts_muted"] is remember_muted


def test_disclosures_keep_native_space_and_only_correlated_rejection_rearms_start(client):
    emit(client, snapshot())
    for key in ("caption-profile-editor", "glossary-editor"):
        details = client.locator("#" + key)
        summary = details.locator("summary")
        summary.press("Space")
        expect(details).to_have_js_property("open", True)
        summary.press("Space")
        expect(details).to_have_js_property("open", False)
    client.locator("#status-label").press("Shift+Space")
    assert actions(client) == []
    client.locator("#status-label").press("Space")
    first, = actions(client)
    assert first["type"] == "start" and first["session_id"] == SESSION
    assert first["action_id"] == FIRST + "/0"
    message = "Choose a listed translation model."
    rejection = {"type": "session_action", "session_id": SESSION, "message": message,
                 "session_action": {"next": FIRST + "/1", "last": outcome(first, "rejected")}}
    emit(client, {"type": "error", "message": message})
    emit(client, {**rejection, "session_id": "old-session"})
    for change in ({"id": FIRST + "/99"}, {"session_id": "old-session"}, {"type": "start_source_only"}):
        state = {"next": FIRST + "/1", "last": {**outcome(first, "rejected"), **change}}
        emit(client, {**rejection, "session_action": state})
    expect(client.locator("#start-btn")).to_be_disabled()
    expect(client.locator("#start-source-only")).to_be_disabled()
    assert actions(client) == [first]
    emit(client, rejection)
    expect(client.locator("#idle-hint")).to_contain_text(first["translation_model"])
    expect(client.locator("#start-btn")).to_be_enabled()
    expect(client.locator("#start-source-only")).to_be_enabled()
    client.locator("#idle-model-select").select_option(SMALL)
    expect(client.locator("#idle-hint")).to_be_empty()
    client.locator("#start-btn").click()
    emit(client, rejection)
    expect(client.locator("#start-source-only")).to_be_disabled()
    first_attempt, second = actions(client)
    assert first_attempt == first
    assert second["type"] == "start" and second["translation_model"] == SMALL
    assert second["action_id"] == FIRST + "/1"


@pytest.mark.parametrize("settlement", ["rejected", "unused", "unknown"])
def test_timeout_only_queries_state_and_reconnect_requires_proof_of_no_start(client, settlement):
    client.clock.install()
    emit(client, snapshot())
    client.locator("#idle-model-select").select_option(SMALL)
    client.locator("#start-btn").click()
    first, = actions(client)
    client.clock.fast_forward(15_000)
    assert commands(client, "check_session_action") == [{"type": "check_session_action"}]
    expect(client.locator("#idle-hint")).to_contain_text("unknown")
    client.locator("#status-label").press("Space")
    client.evaluate("syntheticSockets[0].close()")
    client.clock.fast_forward(2_000)
    client.evaluate("syntheticSockets[1].open()")
    client.clock.fast_forward(60_000)
    assert actions(client) == [first]
    unused = {"id": FIRST + "/0" if settlement == "unused" else FIRST + "/1",
              "session_id": SESSION}
    last = None if settlement == "unused" else outcome(first, settlement)
    emit(client, snapshot(owner=SECOND, last=last, unused=unused))
    if settlement == "unknown":
        expect(client.locator("#start-btn")).to_be_disabled()
        expect(client.locator("#start-source-only")).to_be_disabled()
        client.clock.fast_forward(60_000)
        client.locator("#status-label").press("Space")
        assert actions(client) == [first]
        return
    expect(client.locator("#idle-model-select")).to_have_value(SMALL)
    expect(client.locator("#start-btn")).to_be_enabled()
    assert actions(client) == [first]
    client.locator("#start-btn").click()
    assert actions(client)[1]["action_id"] == SECOND + "/0"


def test_accepted_start_without_status_requests_a_snapshot_not_a_retry(client):
    emit(client, snapshot())
    client.locator("#start-source-only").click()
    first, = actions(client)
    accepted = outcome(first, "accepted")
    emit(client, {"type": "session_action", "session_id": SESSION, "message": None,
                  "session_action": {"next": FIRST + "/1", "last": accepted, "unused": []}})
    assert commands(client, "check_session_action") == [{"type": "check_session_action"}]
    expect(client.locator("#start-btn")).to_be_disabled()
    expect(client.locator("#start-source-only")).to_be_disabled()
    emit(client, snapshot(number=1, last=accepted, status="listening", source_only=True,
                          segments=[source_row(1)]))
    expect(client.locator(".caption-source")).to_have_text("원문 1")
    expect(client.locator("#stop-btn")).to_be_enabled()
    assert actions(client) == [first]


def test_legacy_server_does_not_offer_source_only(client):
    legacy = _snapshot("idle_ready")
    legacy.pop("source_only")
    emit(client, legacy)
    expect(client.locator("#source-only-option")).to_be_hidden()
    client.locator("#start-btn").click()
    first, = actions(client)
    assert first["type"] == "start" and "action_id" not in first
    assert "source_only" not in first
