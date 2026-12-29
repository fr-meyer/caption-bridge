"""Synthetic browser decisions must apply to the displayed recovery only."""

import pytest
from playwright.sync_api import expect

from browser_tests.conftest import _snapshot
from browser_tests.test_connection_status import SOCKET

pytestmark = pytest.mark.browser


def test_recovery_actions_follow_the_current_notice(page, browser_harness):
    page.add_init_script(SOCKET)
    page.add_init_script("""
        navigator.mediaDevices.enumerateDevices = async () => [];
        window.decisions = [];
        window.confirm = question => { decisions.push(question); return decisions.length === 2; };
    """)
    page.goto(browser_harness.url, wait_until="domcontentloaded")
    page.evaluate("syntheticSockets[0].open()")

    def show(notice):
        snapshot = dict(_snapshot("idle_ready"), recovery_notice=notice)
        page.evaluate("data => syntheticSockets[0].emit(data)", snapshot)

    def commands():
        return page.evaluate("sentCommands.filter(c => c.type.endsWith('_recovery'))")

    warning = page.locator("#recovery-failure-warning")
    start = page.locator("#start-btn")
    show(dict(status="failed", recovered_session_id="recent", action_id="one", unresolved=2))
    expect(start).to_be_disabled()
    expect(warning).to_contain_text("2 sessions")
    expect(warning).to_contain_text("recent")
    page.locator("#retry-recovery-btn").click()
    assert commands() == [{"type": "retry_recovery", "action_id": "one"}]

    show(dict(status="failed", recovered_session_id="older", action_id="two", unresolved=1))
    expect(start).to_be_disabled()
    expect(warning).to_contain_text("older")
    discard = page.locator("#discard-recovery-btn")
    discard.click()
    assert len(commands()) == 1
    discard.click()
    assert commands()[-1] == {"type": "discard_recovery", "action_id": "two"}
    assert all("older" in question for question in page.evaluate("decisions"))

    show(None)
    expect(warning).to_be_hidden()
    expect(start).to_be_enabled()
