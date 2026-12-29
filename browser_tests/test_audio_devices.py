"""DOM contracts use synthetic native inventory and fake browser audio APIs only."""

import pytest
from playwright.sync_api import Page, expect

from browser_tests.conftest import BrowserHarness

pytestmark = pytest.mark.browser


def test_native_selection_start_lock_refresh_and_new_session(page: Page, browser_harness: BrowserHarness):
    browser_harness.configure("audio_devices")
    page.add_init_script("""
        window.AudioContext = class {
            setSinkId(id) { return Promise.resolve(); }
            resume() { return Promise.resolve(); }
        };
        Object.defineProperty(navigator, 'mediaDevices', {value: {
            enumerateDevices: async () => [{kind: 'audiooutput', deviceId: 'sink', label: 'Synthetic output'}],
            addEventListener() {},
            getUserMedia() { throw new Error('Browser capture forbidden'); },
        }});
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    browser_harness.wait_for_connections(1)
    selector = page.locator("#idle-input-device")
    expect(selector).to_be_enabled()
    selector.select_option("native-b")
    page.locator("#idle-output-device").select_option("sink")
    expect(page.locator("[data-audio-device-status]").first).to_contain_text("Synthetic output")
    page.get_by_role("button", name="Start", exact=True).click()
    assert browser_harness.wait_for_message("start")["input_device"] == "native-b"
    start = browser_harness.wait_for_message("start")
    assert start["tts_muted"] is True
    assert start["translation_model"] == "mistral-medium-latest"
    assert start["translation_reasoning_effort"] == "default"
    assert start["caption_profile"] == "current"
    expect(selector).to_be_disabled()
    page.reload(wait_until="domcontentloaded")
    browser_harness.wait_for_connections(2)
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#drawer-input-device")).to_have_value("native-b")
    expect(page.locator("#drawer-input-device")).to_be_disabled()
    expect(page.locator("#drawer-output-device")).to_have_value("")
    expect(page.locator("[data-audio-device-status]").last).to_contain_text("Capture input: Synthetic input B")
    page.get_by_role("button", name="Close settings").click()
    page.get_by_role("button", name="Stop", exact=True).click()
    page.get_by_role("button", name="New Session", exact=True).click()
    page.get_by_role("button", name="Discard & start new").click()
    browser_harness.wait_for_message("new_session")
    expect(selector).to_be_enabled()
    expect(selector).to_have_value("default")


def test_unsupported_output_has_explicit_default_guidance(page: Page, browser_harness: BrowserHarness):
    browser_harness.configure("audio_devices")
    page.add_init_script("""
        window.AudioContext = class {};
        Object.defineProperty(navigator, 'mediaDevices', {value: {
            enumerateDevices: async () => [], addEventListener() {},
            getUserMedia() { throw new Error('Browser capture forbidden'); },
        }});
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    expect(page.locator("#idle-output-device")).to_be_disabled()
    expect(page.locator("[data-audio-device-status]").first).to_contain_text("cannot select an output here")
    expect(page.locator("[data-choose-audio-output]").first).to_be_hidden()


_SHARED_PCM_CONTEXT = """
window.__contexts = []; window.__nodes = [];
window.__outputs = [{kind:'audiooutput', deviceId:'sink', label:'Synthetic output'}];
const NativeWebSocket = window.WebSocket;
window.WebSocket = class extends NativeWebSocket {
    constructor(...args) { super(...args); window.__socket = this; }
};
window.__emit = msg => window.__socket.dispatchEvent(
    new MessageEvent('message', {data:JSON.stringify(msg)}));
window.AudioContext = class {
    constructor() {
        this.currentTime = 0; this.destination = {context:this}; this.sinkId = '';
        window.__contexts.push(this);
    }
    setSinkId(id) { this.sinkId = id; return Promise.resolve(); }
    resume() { return Promise.resolve(); }
    createBuffer(_channels, length) {
        const samples = new Float32Array(length);
        return {getChannelData:()=>samples, length};
    }
    createBufferSource() {
        const node = {context:this, connect(destination) {this.destination=destination;},
            start() {this.started=true;}, stop() {this.stopped=true;}};
        window.__nodes.push(node); return node;
    }
};
Object.defineProperty(navigator, 'mediaDevices', {value:{
    enumerateDevices:async ()=>window.__outputs,
    addEventListener(_type, callback) {window.__devicechange=callback;},
    getUserMedia() {throw new Error('Browser capture forbidden');},
}});
"""


def _emit(page, event):
    page.evaluate("msg => window.__emit(msg)", event)


def _pcm_clip(page, clip_id, epoch, *, last=True):
    _emit(page, {"type": "tts_speaking", "seq": 1, "clip_id": clip_id, "tts_epoch": epoch})
    _emit(page, {"type": "tts_audio", "seq": 1, "clip_id": clip_id, "tts_epoch": epoch,
                 "chunk_index": 0, "is_last": last, "data": "AAAA" * 4800})


def test_denied_switch_stops_active_playback_before_sink_call_and_keeps_captions(
    page: Page, browser_harness: BrowserHarness,
):
    browser_harness.configure("restored")
    page.add_init_script(_SHARED_PCM_CONTEXT + """
        window.__sinkCalls = [];
        AudioContext.prototype.setSinkId = function(id) {
            __sinkCalls.push({id, stopped: __nodes.every(node => node.stopped)});
            return new Promise((_, reject) => {
                window.__deny = () => reject(Error("PRIVATE_DETAIL"));
            });
        };
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.locator("#enable-audio-btn").click()
    browser_harness.wait_for_message("tts_audio_enabled")
    _pcm_clip(page, 1, 0)
    page.wait_for_function("__nodes.length === 1 && __nodes[0].started")
    _pcm_clip(page, 2, 0)
    before = len(browser_harness.messages)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.locator("#drawer-output-device").select_option("sink")
    assert browser_harness.wait_for_message("tts_mute", after=before)["muted"] is True
    assert page.evaluate("__sinkCalls") == [{"id": "sink", "stopped": True}]
    expect(page.locator("#tts-drawer-toggle")).to_be_disabled()
    page.locator("#captions-only-drawer").check()
    expect(page.locator("#captions-only-drawer")).to_be_disabled()
    page.evaluate("__deny()")
    expect(page.locator("#drawer-audio-device-status")).to_contain_text("Output change failed")
    expect(page.locator("#drawer-audio-device-status")).not_to_contain_text("PRIVATE")
    expect(page.locator("#drawer-output-device")).to_have_value("")
    expect(page.locator("#captions-only-drawer")).to_be_enabled()
    page.get_by_role("button", name="Close settings").click()
    _pcm_clip(page, 3, 0)
    assert page.evaluate("__nodes.length") == 1
    expect(page.locator(".caption-entry")).to_have_count(1)
    expect(page.locator(".replay-btn")).to_be_disabled()
    assert not any(m.get("type") == "tts_mute" and not m["muted"]
                   for m in browser_harness.messages[before:])
    page.locator("#tts-toggle-btn").click()
    expect(page.locator(".replay-btn")).to_be_enabled()
    assert page.evaluate("__sinkCalls.length") == 1


@pytest.mark.parametrize("viewport", [(320, 568), (900, 480)])
def test_idle_devices_and_start_remain_reachable_by_scroll_and_keyboard(
    page: Page, browser_harness: BrowserHarness, viewport,
):
    browser_harness.configure("audio_devices")
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    page.add_init_script(_SHARED_PCM_CONTEXT)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    expect(page.locator("#idle-input-device")).to_be_enabled()
    geometry = page.locator("#idle-panel").evaluate("""panel => ({
        bottom:panel.getBoundingClientRect().bottom,
        overflow:getComputedStyle(panel).overflowY,
        scrollHeight:panel.scrollHeight, height:panel.clientHeight,
    })""")
    assert geometry["bottom"] <= viewport[1] + 1
    assert geometry["overflow"] == "auto"
    assert geometry["scrollHeight"] > geometry["height"]
    page.mouse.move(viewport[0] // 2, viewport[1] // 2)
    page.mouse.wheel(0, 2000)
    page.wait_for_function("document.getElementById('idle-panel').scrollTop>0")
    for selector in ("#idle-input-device", "#idle-output-device", "#start-btn"):
        control = page.locator(selector)
        control.focus()  # Native keyboard focus must reveal the focused control.
        visible = control.evaluate("""el => {
            const r=el.getBoundingClientRect();
            return r.top>=0 && r.bottom<=innerHeight &&
                el.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
        }""")
        assert visible, selector
    page.keyboard.press("Enter")
    assert browser_harness.wait_for_message("start")["input_device"] == "default"


@pytest.mark.parametrize("streaming", [False, True])
def test_selected_sink_routes_pcm_replay_and_removal_cancels_every_source(
    page: Page, browser_harness: BrowserHarness, streaming: bool,
):
    browser_harness.configure("restored")
    browser_harness._settings["tts_streaming_playback"] = streaming
    page.add_init_script(_SHARED_PCM_CONTEXT)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    expect(page.locator(".caption-entry")).to_have_count(1)
    page.locator("#enable-audio-btn").click()
    browser_harness.wait_for_message("tts_audio_enabled")
    page.get_by_role("button", name="Settings", exact=True).click()
    page.locator("#drawer-output-device").select_option("sink")
    expect(page.locator("[data-audio-device-status]").last).to_contain_text("Synthetic output")
    page.get_by_role("button", name="Close settings").click()
    expect(page.locator("#tts-toggle-btn")).to_have_accessible_name("Unmute translated speech")
    page.locator("#tts-toggle-btn").click()
    # The real dispatcher advances its epoch on the first mute for each switch.
    _emit(page, {"type": "tts_queue", "tts_epoch": 1, "pending_count": 1})
    _pcm_clip(page, 101, 1, last=not streaming)
    page.wait_for_function("window.__nodes.length===1 && window.__nodes[0].started")
    if streaming:
        _emit(page, {"type": "tts_audio", "seq": 1, "clip_id": 101, "tts_epoch": 1,
                     "chunk_index": 1, "is_last": True, "data": "AAAA" * 4800})
        page.wait_for_function("window.__nodes.length===2")
    assert page.evaluate("__contexts.length") == 1
    assert page.evaluate("__nodes.every(n=>n.context===__contexts[0] && n.destination===__contexts[0].destination)")
    assert page.evaluate("__contexts[0].sinkId") == "sink"
    starts = [m for m in browser_harness.messages if m.get("type") == "tts_playback_start"]
    assert [(m["clip_id"], m["tts_epoch"]) for m in starts] == [(101, 1)]

    before_removal = len(browser_harness.messages)
    # Device change does not identify the removed sink. Cancel synchronously,
    # even while the browser is still preparing its replacement inventory.
    assert page.evaluate("""() => {
        navigator.mediaDevices.enumerateDevices = () => new Promise(resolve => {
            window.finishInventory = () => resolve([]);
        });
        __devicechange();
        return __nodes.every(n => n.stopped);
    }""")
    expect(page.locator("#tts-toggle-btn")).to_be_disabled()
    _emit(page, {"type": "tts_queue", "tts_epoch": 2, "pending_count": 0})
    page.evaluate("finishInventory()")
    expect(page.locator("#drawer-audio-device-status")).to_contain_text("unavailable")
    assert browser_harness.wait_for_message("tts_mute", after=before_removal)["muted"] is True
    expect(page.locator(".caption-entry")).to_have_count(1)
    assert browser_harness.message_count("tts_playback_complete") == 0
    expect(page.locator("#tts-toggle-btn")).to_be_disabled()

    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#tts-drawer-toggle")).to_be_disabled()
    page.evaluate("navigator.mediaDevices.enumerateDevices = async () => __outputs; __devicechange()")
    expect(page.locator("#drawer-output-device option:checked")).to_have_text("Choose an output again")
    expect(page.locator("#tts-drawer-toggle")).to_be_disabled()
    page.locator("#drawer-output-device").select_option("")
    expect(page.locator("[data-audio-device-status]").last).to_contain_text("System/browser default")
    page.get_by_role("button", name="Close settings").click()
    page.locator("#tts-toggle-btn").click()
    count = page.evaluate("__nodes.length")
    _pcm_clip(page, 99, 1)  # A late packet from before removal cannot reach the fallback.
    assert page.evaluate("__nodes.length") == count
    _emit(page, {"type": "tts_queue", "tts_epoch": 2, "pending_count": 1})
    page.get_by_role("button", name="Catch up", exact=True).click()
    browser_harness.wait_for_message("tts_catch_up")
    expect(page.locator("#catch-up-notice")).to_contain_text("All captions kept")
    count = page.evaluate("__nodes.length")
    _pcm_clip(page, 102, 2)  # Catch up retires the next epoch as well.
    assert page.evaluate("__nodes.length") == count
    page.locator(".replay-btn").click()
    assert browser_harness.wait_for_message("tts_replay")["seq"] == 1
    _pcm_clip(page, 103, 3)
    page.wait_for_function(f"__nodes.length==={count + 1}")
    assert page.evaluate("__contexts.length===1 && __contexts[0].sinkId===''")
    page.evaluate("__nodes.at(-1).onended()")
    complete = browser_harness.wait_for_message("tts_playback_complete")
    assert (complete["clip_id"], complete["tts_epoch"], complete["seq"]) == (103, 3, 1)


def test_output_discovery_uses_system_guidance_without_permission_stream(page: Page, browser_harness: BrowserHarness):
    browser_harness.configure("audio_devices")
    page.add_init_script("""
        window.__permissionRequests = 0; window.__permissionStops = 0;
        window.__permissionOrder = []; window.__permissionGranted = false;
        window.AudioContext = class {setSinkId() {return Promise.resolve();}};
        Object.defineProperty(navigator, 'permissions', {value:{
            query:async()=>({state:window.__permissionGranted?'granted':'prompt'})
        }});
        Object.defineProperty(navigator, 'mediaDevices', {value:{
            enumerateDevices:async()=>{window.__permissionOrder.push('enumerate');return window.__permissionGranted
                ?[{kind:'audiooutput',deviceId:'synthetic-extra',label:'Synthetic extra output'}]:[];},
            addEventListener(){},
            getUserMedia:async constraints=>{
                window.__permissionRequests++;window.__permissionOrder.push('permission');
                window.__permissionGranted=true;
                const track={readyState:'live',stop(){this.readyState='ended';window.__permissionStops++;
                    window.__permissionOrder.push('stop');}};
                return {getTracks:()=>[track]};
            }
        }});
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.locator("#idle-input-device").select_option("native-b")
    page.locator("[data-refresh-audio-devices]").first.click()
    assert page.evaluate("window.__permissionRequests") == 0
    expect(page.locator("[data-choose-audio-output]").first).to_be_hidden()
    button = page.locator("[data-reveal-audio-outputs]").first
    expect(button).to_be_hidden()
    expect(page.locator("#idle-output-help")).to_contain_text("system/browser audio settings")
    assert page.evaluate("window.__permissionRequests") == 0
    assert page.evaluate("window.__permissionStops") == 0
    expect(page.locator("#idle-input-device")).to_have_value("native-b")
    expect(page.locator("#idle-output-device")).to_have_value("")


def test_no_output_chooser_never_requests_permission_or_changes_route(page: Page, browser_harness: BrowserHarness):
    browser_harness.configure("audio_devices")
    page.add_init_script("""
        window.__permissionRequests=0;
        window.AudioContext=class {setSinkId(){return Promise.resolve();}};
        Object.defineProperty(navigator,'permissions',{value:{query:async()=>({state:'prompt'})}});
        Object.defineProperty(navigator,'mediaDevices',{value:{
            enumerateDevices:async()=>[],addEventListener(){},
            getUserMedia:async()=>{window.__permissionRequests++;throw Error('PRIVATE_PERMISSION_DETAIL');}
        }});
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    expect(page.locator("[data-reveal-audio-outputs]").first).to_be_hidden()
    expect(page.locator("#idle-output-help")).to_contain_text("system/browser audio settings")
    assert page.evaluate("window.__permissionRequests") == 0
    expect(page.locator("#idle-output-device")).to_have_value("")


def test_output_discovery_never_requests_browser_microphone(page: Page):
    """Even direct fallback invocation cannot open a browser microphone."""
    from pathlib import Path

    page.goto("about:blank")
    page.add_script_tag(path=str(Path(__file__).parents[1] / "app/static/audio-devices.js"))
    result = page.evaluate("""async () => {
        let captures = 0;
        const router = new CaptionAudioDevices({
            canRoute: () => true,
            context: () => ({setSinkId: async () => {}}),
            send() {}, unavailable() {},
            media: {getUserMedia: () => {captures++; throw new Error('forbidden');}},
        });
        await router.revealOutputs();
        return {captures, notice: router.notice};
    }""")
    assert result["captures"] == 0
    assert "no microphone was opened" in result["notice"]
