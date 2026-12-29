"""Exercise real caption controls with synthetic WebSocket frames and no playback."""

import pytest
from playwright.sync_api import expect

from browser_tests.conftest import _segment, _snapshot
from browser_tests.test_connection_status import SOCKET
from browser_tests.test_speech_catch_up import _FAKE_AUDIO

pytestmark = pytest.mark.browser


@pytest.fixture
def client(page, browser_harness):
    page.add_init_script(SOCKET)
    page.add_init_script("""
        navigator.mediaDevices.enumerateDevices = async () => [];
        navigator.mediaDevices.getUserMedia = () => { throw Error("No capture"); };
        window.AudioContext = function () { throw Error("No playback"); };
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.evaluate("syntheticSockets[0].open()")
    return page


def _caption(seq, status="done", translation="Translated"):
    return {
        "type": "caption",
        **_segment(seq, source=f"Source {seq}", translated=translation, status=status),
    }


def test_action_snapshot_preserves_replay_and_completion_until_epoch_changes(client):
    client.evaluate("() => {" + _FAKE_AUDIO + "}")
    snapshot = _snapshot("restored")
    snapshot["session_action"] = {"next": "conn-000001/1", "last": None, "unused": []}
    client.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
    client.locator("#enable-audio-btn").click()
    client.locator(".replay-btn").click()
    clip = {"seq": 1, "clip_id": 19, "tts_epoch": 0}
    frame = {"type": "tts_audio", **clip, "data": "AAAAAA==", "is_last": True}
    client.evaluate("msg => syntheticSockets[0].emit(msg)", frame)
    expect(client.locator(".caption-entry.speaking")).to_have_count(1)
    # A state query (or a duplicate command) yields a fresh snapshot on the same socket.
    client.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
    expect(client.locator(".caption-entry.speaking")).to_have_count(1)
    assert client.evaluate("__nodes.length === 1 && !__nodes[0].stopped")
    assert client.evaluate("sentCommands.filter(m => m.type === 'tts_audio_enabled').length") == 1
    client.evaluate("__nodes[0].onended()")
    assert client.evaluate("sentCommands.filter(m => m.type === 'tts_playback_complete')") == [
        {"type": "tts_playback_complete", **clip},
    ]
    client.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
    client.evaluate("msg => syntheticSockets[0].emit(msg)", frame)
    assert client.evaluate("__nodes.length") == 1  # Retired clip is still retired.
    client.evaluate("msg => syntheticSockets[0].emit(msg)", {**frame, "clip_id": 20})
    expect(client.locator(".caption-entry.speaking")).to_have_count(1)
    client.evaluate("msg => syntheticSockets[0].emit(msg)", {**snapshot, "tts_epoch": 1})
    assert client.evaluate("__nodes[1].stopped") is True
    expect(client.locator(".caption-entry.speaking")).to_have_count(0)


def test_restored_caption_survives_ordered_delivery_with_one_replay(client):
    snapshot = _snapshot("restored")
    snapshot["segments"].extend([
        _caption(2, "pending", None),
        _caption(3, translation="Original"),
    ])
    client.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
    third = client.locator('.replay-btn[data-seq="3"]')
    expect(third).to_be_enabled()
    client.evaluate("syntheticSockets[0].close()")
    expect(third).to_be_disabled()
    client.wait_for_function("syntheticSockets.length === 2")
    client.evaluate("syntheticSockets[1].open()")
    client.evaluate("msg => syntheticSockets[1].emit(msg)", _caption(9))
    expect(third).to_be_disabled()
    client.evaluate("msg => syntheticSockets[1].emit(msg)", snapshot)
    expect(third).to_be_enabled()
    third.focus()
    client.evaluate("msg => syntheticSockets[0].emit(msg)", _caption(10))
    for msg in (_caption(2), _caption(3, translation="Stale"), _caption(4)):
        client.evaluate("msg => syntheticSockets[1].emit(msg)", msg)
    expect(client.locator(".caption-source")).to_have_text([
        "Source 4", "Source 3", "Source 2", "Synthetic restored source.",
    ])
    expect(client.locator('[data-seq="3"] .caption-translated')).to_have_text("Original")
    expect(third).to_be_focused()
    third.click()
    assert client.evaluate("sentCommands.filter(m=>m.type==='tts_replay')") == [
        {"type": "tts_replay", "seq": 3},
    ]
    assert client.evaluate("sentCommands.filter(m=>m.type==='render_ack').map(m=>m.seq)") == [
        2, 3, 4,
    ]


def test_replay_requires_a_completed_translation_and_announces_rejection(client):
    client.evaluate("msg => syntheticSockets[0].emit(msg)", _snapshot("restored"))
    for seq, (status, text) in enumerate([
        ("pending", None), ("failed", "Stale"), ("timed_out", None),
        ("done", "  "), ("done", None),
    ], 2):
        client.evaluate("msg => syntheticSockets[0].emit(msg)", _caption(seq, status, text))
        button = client.locator(f'.replay-btn[data-seq="{seq}"]')
        expect(button).to_be_disabled()
        reason = "Translation pending" if status == "pending" else "Translation unavailable"
        expect(button).to_have_accessible_name(f"Replay unavailable. {reason}")
        expect(client.locator(f'[data-seq="{seq}"] .caption-translated')).to_contain_text(
            "Replay unavailable."
        )
        button.dispatch_event("click")
    assert client.evaluate("sentCommands.filter(m=>m.type==='tts_replay')") == []
    eligible = client.locator('.replay-btn[data-seq="1"]')
    eligible.click()
    client.evaluate("""syntheticSockets[0].emit({
        type: "error", message: "tts_replay: segment 1 has no translation"
    })""")
    notice = client.locator('[role="status"][aria-live="polite"] #replay-notice')
    expect(notice).to_be_visible()
    expect(notice).to_have_text("Replay unavailable. This caption has no translation.")
    eligible.click()
    expect(notice).to_be_empty()
    client.evaluate("""syntheticSockets[0].emit({
        type: "error", message: "tts_replay: segment 1 has no target language"
    })""")
    expect(notice).to_have_text("Replay unavailable. The server rejected the request.")
    client.evaluate("msg => syntheticSockets[0].emit(msg)", _snapshot("idle_ready"))
    expect(notice).to_be_empty()


def test_delayed_blob_callbacks_respect_snapshot_order_and_reset(client):
    snapshot = _snapshot("restored")
    client.evaluate("""([snapshot, caption]) => {
        const socket = syntheticSockets[0];
        const deferred = new Blob();
        deferred.text = () => new Promise(resolve => {
            window.finishSnapshot = () => resolve(JSON.stringify(snapshot));
        });
        socket.onmessage({data: deferred});
        socket.onmessage({data: new Blob([JSON.stringify(caption)])});
    }""", [snapshot, _caption(2)])
    client.evaluate("finishSnapshot()")
    expect(client.locator(".caption-source")).to_have_text([
        "Source 2", "Synthetic restored source.",
    ])
    client.evaluate("""async ([snapshot, caption]) => {
        const socket = syntheticSockets[0];
        const deferred = new Blob();
        let finish;
        deferred.text = () => new Promise(resolve => { finish = resolve; });
        socket.onmessage({data: deferred});
        const replay = new Blob();
        replay.text = async () => JSON.stringify({
            type: "error", message: "tts_replay: segment 2 not found"
        });
        socket.onmessage({data: replay});
        const stale = new Blob();
        stale.text = async () => JSON.stringify({
            type: "status", status: "session_ended", source_only: true
        });
        socket.onmessage({data: stale});
        socket.onmessage({data: new TextEncoder().encode(JSON.stringify(snapshot)).buffer});
        finish(JSON.stringify(caption));
        // Flush the resolved stale chain through the next browser task.
        await new Promise(resolve => setTimeout(resolve, 0));
    }""", [snapshot, _caption(3)])
    expect(client.locator(".caption-source")).to_have_text(["Synthetic restored source."])
    expect(client.locator("#replay-notice")).to_be_empty()
    expect(client.locator("#status-label")).to_have_text("Listening")


def test_replay_feedback_distinguishes_full_queue_and_skips_stale_or_live_events(client):
    client.evaluate("msg => syntheticSockets[0].emit(msg)", _snapshot("restored"))
    notice = client.locator("#replay-notice")
    skipped = {
        "type": "tts_skipped", "kind": "replay", "tts_epoch": 0,
        "seq": 1, "reason": "browser_backlog_full", "audio_emitted": False,
    }
    for override in ({"kind": "live"}, {"tts_epoch": 99}, {"reason": "replay_superseded"}):
        client.evaluate("msg => syntheticSockets[0].emit(msg)", {**skipped, **override})
        expect(notice).to_be_empty()
    client.evaluate("msg => syntheticSockets[0].emit(msg)", skipped)
    expect(notice).to_have_text("Replay unavailable. The speech queue is full.")
    client.evaluate("msg => syntheticSockets[0].emit(msg)", {
        **skipped, "type": "tts_error", "reason": "provider_failure",
    })
    expect(notice).to_have_text("Replay unavailable. The caption could not be read aloud.")


@pytest.mark.parametrize("kind,feature", [("live", "Live speech"), ("replay", "Replay")])
def test_speech_billing_notice_survives_queue_update_and_retires_failed_clip(client, kind, feature):
    emit = "msg => syntheticSockets[0].emit(msg)"
    client.evaluate(emit, _snapshot("restored"))
    clip = {"kind": kind, "seq": 1, "clip_id": 23, "tts_epoch": 0}
    failure = {
        **clip, "type": "tts_error", "reason": "provider_failure",
        "status_code": 402, "audio_emitted": False,
    }
    notice = client.locator('[role="status"][aria-live="polite"] #replay-notice')
    client.evaluate(emit, {**failure, "tts_epoch": 99})
    expect(notice).to_be_empty()
    client.evaluate(emit, {**clip, "type": "tts_speaking"})
    client.evaluate(emit, failure)
    client.evaluate(emit, {"type": "tts_queue", "tts_epoch": 0, "pending_count": 0})
    expect(notice).to_be_visible()
    expect(notice).to_have_text(
        f"{feature} unavailable (HTTP 402). Check your Mistral API billing before retrying."
    )
    expect(client.locator(".replay-btn")).to_be_enabled()
    client.evaluate(emit, {**clip, "type": "tts_audio", "data": "AAAAAA==", "is_last": True})
    assert not client.evaluate("sentCommands.some(m => m.type === 'tts_chunk_received')")
    client.evaluate(emit, _snapshot("idle_ready"))
    expect(notice).to_be_empty()


def test_replay_and_live_controls_follow_language_availability(client):
    snapshot = _snapshot("restored")
    snapshot["target_language"] = "de"
    snapshot["available_target_languages"].append({"code": "de", "label": "German"})
    snapshot["segments"][0]["target_language"] = "de"
    snapshot["tts_supported_languages"] = ["en", "fr"]
    emit = "msg => syntheticSockets[0].emit(msg)"
    client.evaluate(emit, snapshot)
    button = client.locator('.replay-btn[data-seq="1"]')
    expect(button).to_be_disabled()
    expect(button).to_have_accessible_name("Replay unavailable. TTS not available for German")
    expect(client.locator("#tts-toggle-btn")).to_be_disabled()
    expect(client.locator("#enable-audio-btn")).to_be_hidden()
    expect(client.locator("#speech-backlog-status")).to_contain_text("Live speech unavailable for German")
    button.dispatch_event("click")
    assert not client.evaluate("sentCommands.some(m=>m.type==='tts_replay')")

    # An earlier supported caption remains replayable after a language change.
    snapshot["segments"].append(_caption(2))
    client.evaluate(emit, snapshot)
    earlier = client.locator('.replay-btn[data-seq="2"]')
    expect(button).to_be_disabled()
    expect(earlier).to_be_enabled()
    expect(client.locator("#tts-toggle-btn")).to_be_enabled()
    expect(client.locator("#enable-audio-btn")).to_be_visible()
    earlier.click()

    # A configured voice can make German available without revealing the identifier.
    client.evaluate(emit, {**snapshot, "tts_supported_languages": ["en", "fr", "de"]})
    expect(button).to_be_enabled()
    button.click()
    assert client.evaluate("sentCommands.filter(m=>m.type==='tts_replay').map(m=>m.seq)") == [2, 1]

    client.evaluate(emit, {**snapshot, "tts_supported_languages": []})
    expect(button).to_be_disabled()
    expect(earlier).to_be_disabled()
    expect(client.locator("#tts-toggle-btn")).to_be_disabled()
    expect(client.locator("#enable-audio-btn")).to_be_hidden()


def test_rejected_voice_updates_available_languages_only_in_current_epoch(client):
    snapshot = _snapshot("restored")
    snapshot["tts_supported_languages"] = ["en", "fr"]
    emit = "msg => syntheticSockets[0].emit(msg)"
    client.evaluate(emit, snapshot)
    rejection = {
        "type": "tts_error", "reason": "invalid_voice_config", "kind": "replay",
        "audio_emitted": False, "tts_supported_languages": ["fr"], "seq": 1,
    }
    client.evaluate(emit, {**rejection, "tts_epoch": 99})
    expect(client.locator(".replay-btn")).to_be_enabled()
    client.evaluate(emit, {**rejection, "tts_epoch": 0})
    expect(client.locator(".replay-btn")).to_be_disabled()
    expect(client.locator("#enable-audio-btn")).to_be_hidden()
    expect(client.locator("#speech-backlog-status")).to_contain_text("Live speech unavailable for English")
