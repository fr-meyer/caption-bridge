"""Synthetic browser controls. No provider calls, audio or capture."""
import pytest
from playwright.sync_api import expect

import browser_tests.conftest as harness_module
from browser_tests.test_connection_status import SOCKET


@pytest.mark.browser
@pytest.mark.parametrize("reason", ["lifecycle_retired", "lifecycle_unknown", "execution_policy_unverified"])
def test_disabled_models_and_explicit_metadata_refresh(page, browser_harness, monkeypatch, reason):
    original = harness_module._snapshot
    def snapshot(scenario):
        data = original(scenario)
        data["available_translation_models"] = [
            {"id": "mistral-medium-latest", "label": "Medium", "enabled": True,
             "efforts": ["default", "high"]},
            {"id": "hosted-new", "label": "Hosted", "enabled": False,
             "reason": reason, "efforts": ["default"]},
        ]
        return data
    monkeypatch.setattr(harness_module, "_snapshot", snapshot)
    browser_harness.configure("idle_ready")
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    browser_harness.wait_for_connections(1)
    option = page.locator("#idle-model-select option[value='hosted-new']")
    expect(option).to_be_disabled()
    expect(option).to_contain_text(reason)
    page.get_by_role("button", name="Refresh model metadata (no inference)").click()
    assert browser_harness.wait_for_message("refresh_translation_models") == {
        "type": "refresh_translation_models"}
    assert not any(message.get("type") == "start" for message in browser_harness.messages)


@pytest.mark.browser
def test_restored_retired_identity_is_visible_without_switch(page, browser_harness, monkeypatch):
    original = harness_module._snapshot
    def snapshot(scenario):
        data = original(scenario)
        data["translation_model"] = "retired-session-model"
        data["available_translation_models"] = [
            {"id": "mistral-medium-latest", "label": "Medium", "enabled": True,
             "efforts": ["default"]}]
        return data
    monkeypatch.setattr(harness_module, "_snapshot", snapshot)
    browser_harness.configure("idle_ready")
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    browser_harness.wait_for_connections(1)
    expect(page.locator("#idle-model-select")).to_have_value("retired-session-model")
    expect(page.locator("#idle-model-select option[value='retired-session-model']")).to_be_disabled()
    assert not any(message.get("type") == "set_translation_model" for message in browser_harness.messages)


@pytest.mark.browser
@pytest.mark.parametrize("fresh,error,expected", [
    (False, None, "Account metadata not current; refresh required"),
    (False, "catalogue_refresh_failed", "Refresh failed; stale choices are disabled"),
])
def test_unverified_metadata_guidance_remains_visible_without_inference(
        page, browser_harness, monkeypatch, fresh, error, expected):
    original = harness_module._snapshot
    def snapshot(scenario):
        data = original(scenario)
        data["translation_catalogue"] = {"fresh": fresh, "error": error}
        data["available_translation_models"] = [dict(row, enabled=False,
            reason="account_catalogue_stale") for row in data["available_translation_models"]]
        return data
    monkeypatch.setattr(harness_module, "_snapshot", snapshot)
    browser_harness.configure("idle_ready")
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    browser_harness.wait_for_connections(1)
    expect(page.locator("#idle-model-help")).to_be_visible()
    expect(page.locator("#idle-model-help")).to_contain_text(expected)
    expect(page.locator("#idle-model-select option:checked")).to_be_disabled()
    assert not any(message.get("type") == "start" for message in browser_harness.messages)


@pytest.mark.browser
def test_verification_time_and_model_identity_survive_refresh_failure(page, browser_harness):
    page.add_init_script(SOCKET)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.evaluate("syntheticSockets[0].open()")
    snapshot = harness_module._snapshot("idle_ready")
    alias, fixed = "mistral-large-latest", "mistral-large-4-0"
    models = [
        dict(id=alias, label="Large", enabled=True, version_policy="official_alias", catalogue_target=fixed),
        dict(id="zai-glm-5-3-flash", label="Flash", enabled=True, version_policy="versioned"),
    ]
    metadata = dict(fresh=True, last_verified="2026-12-29T08:21:53.202100+00:00")
    snapshot.update(translation_model=alias, available_translation_models=models, translation_catalogue=metadata)
    page.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
    for help_id in ("#idle-model-help", "#drawer-model-help"):
        expect(page.locator(help_id)).to_contain_text(f"{alias} as an alias for {fixed}")
        expect(page.locator(help_id)).to_contain_text("Last verified 2026-12-29 08:21 UTC")
    page.locator("#idle-model-select").select_option("zai-glm-5-3-flash")
    expect(page.locator("#idle-model-help")).to_contain_text("Fixed release zai-glm-5-3-flash")
    page.locator("#idle-model-select").select_option(alias)
    page.evaluate("msg => syntheticSockets[0].emit(msg)", {
        "type": "translation_catalogue",
        "available_translation_models": [dict(row, enabled=False) for row in models],
        "translation_catalogue": dict(metadata, fresh=False, error="catalogue_refresh_failed"),
    })
    expect(page.locator("#idle-model-help")).to_contain_text("Refresh failed")
    expect(page.locator("#idle-model-help")).not_to_contain_text("as an alias")
    expect(page.locator("#idle-model-help")).to_contain_text("Last verified 2026-12-29 08:21 UTC")
    expect(page.locator("#idle-model-select")).to_have_value(alias)
    expect(page.locator("#idle-model-select option:checked")).to_be_disabled()


@pytest.mark.browser
def test_failed_captions_explain_fixed_reasons_live_and_on_restore(page, browser_harness):
    page.add_init_script(SOCKET)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.evaluate("syntheticSockets[0].open()")
    snapshot = harness_module._snapshot("restored")
    page.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
    cases = [
        ("provider_output_limit", "output limit"),
        ("provider_unsupported", "rejected this model"),
        ("provider_unavailable", "cannot access"),
        ("provider_refusal", "declined this translation"),
        ("provider_reasoning_only", "without a translation"),
        ("provider_no_text", "no translation"),
        ("private unknown provider details", "Translation unavailable."),
        (None, "Translation timed out."),
    ]
    for seq, (reason, _) in enumerate(cases, 2):
        segment = harness_module._segment(seq, source="Original.", translated=None,
                                          status="failed" if reason else "timed_out")
        segment["failure_reason"] = reason
        snapshot["segments"].append(segment)
        page.evaluate("msg => syntheticSockets[0].emit(msg)", dict(segment, type="caption"))
    for restore in (False, True):
        if restore:
            page.evaluate("msg => syntheticSockets[0].emit(msg)", snapshot)
        for seq, (_, expected) in enumerate(cases, 2):
            row = page.locator(f'.caption-entry[data-seq="{seq}"]')
            expect(row.locator(".translation-unavailable")).to_contain_text(expected)
            expect(row.locator(".caption-source")).to_have_text("Original.")
            expect(row.locator(".replay-btn")).to_be_disabled()
        expect(page.locator("#caption-log")).not_to_contain_text("private unknown")
