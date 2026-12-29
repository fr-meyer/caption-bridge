"""Windows software ownership and cooperative shutdown, with no real capture."""

import io
import json
import os
import socket
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import windows_lifecycle as windows
from app.lifecycle import (
    LOOPBACK_HOST,
    ExitCode,
    LifecycleController,
    Preflight,
    RuntimePaths,
    RuntimeState,
)


def test_owner_event_and_executable_are_bound_to_the_process(monkeypatch, tmp_path):
    controller = LifecycleController(
        tmp_path, paths=RuntimePaths(tmp_path / "runtime.json", tmp_path / "test.log")
    )
    state = RuntimeState(
        23,
        "123:image",
        str(controller.repo_root),
        str(controller.python_path),
        LOOPBACK_HOST,
        4567,
        windows._argv(controller.python_path, controller.windows_module, 4567),
        "now",
    )
    events = []
    kernel = SimpleNamespace(
        OpenProcess=lambda rights, inherit, pid: 42,
        OpenEventW=lambda rights, inherit, name: 43,
        WaitForSingleObject=lambda handle, timeout: windows._WAIT_TIMEOUT,
        SetEvent=lambda handle: events.append(handle) or True,
        CloseHandle=lambda handle: events.append(("closed", handle)),
    )
    monkeypatch.setattr(windows, "_api", lambda: kernel)
    monkeypatch.setattr(windows, "_token", lambda api, handle: state.start_token)
    for other in (
        replace(state, start_token="456:image"),
        replace(state, pid=2**32 + 23),
        replace(state, argv=("unrelated",)),
        replace(state, python_path="other"),
        replace(state, host="0.0.0.0"),
    ):
        assert windows._event(state) != windows._event(other)
        assert windows.stop(controller, other).exit_code == ExitCode.STALE_STATE
    assert events == [("closed", 42)]
    controller._write_state(state)
    assert windows.stop(controller, state).exit_code == ExitCode.STOP
    assert events[-3:] == [43, ("closed", 43), ("closed", 42)]
    assert controller.paths.state.exists()
    kernel.WaitForSingleObject = lambda handle, timeout: windows._WAIT_TIMEOUT if not timeout else 0
    kernel.GetExitCodeProcess = lambda handle, code: False
    assert windows.stop(controller, state).exit_code == ExitCode.STOP
    assert controller.paths.state.exists()
    kernel.GetExitCodeProcess = lambda handle, code: True
    assert windows.stop(controller, state).exit_code == ExitCode.OK
    assert not controller.paths.state.exists()


@pytest.mark.parametrize("late", ["receipt", "write"])
def test_launch_deadline_aborts_without_ack(monkeypatch, tmp_path, late):
    paths = RuntimePaths(tmp_path / "state.json", tmp_path / "log")
    controller = LifecycleController(tmp_path, paths=paths)
    state = RuntimeState(
        23,
        "123:image",
        str(controller.repo_root),
        str(controller.python_path),
        LOOPBACK_HOST,
        4567,
        windows._argv(controller.python_path, controller.windows_module, 4567),
        "now",
    )
    elapsed = [0]
    sent = []

    class Input(io.BytesIO):
        def write(self, value):
            sent.append(value)
            return super().write(value)

    stream = Input()

    def spawn(*args, env, **kwargs):
        Path(env[windows._HANDOFF]).write_text(state.to_json(), encoding="utf-8")
        if late == "receipt":
            elapsed[0] = 30
        return SimpleNamespace(stdin=stream, wait=lambda **_: 0)

    def write(candidate):
        LifecycleController._write_state(controller, candidate)
        elapsed[0] = 30

    monkeypatch.setattr(windows, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(windows.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(windows.subprocess, "Popen", spawn)
    monkeypatch.setattr(windows, "owned", lambda *_: True)
    monkeypatch.setattr(
        windows, "stop", lambda *_: SimpleNamespace(exit_code=ExitCode.STOP, running=True)
    )
    monkeypatch.setattr(controller, "_write_state", write)
    assert windows.start(controller, 4567).exit_code == ExitCode.STARTUP
    assert stream.closed and sent == []
    assert paths.state.exists() == (late == "write")


def test_invalid_utf8_never_reaches_windows_process_control(tmp_path):
    paths = RuntimePaths(tmp_path / "state.json", tmp_path / "log")
    controller = LifecycleController(tmp_path, paths=paths)
    controller._native_windows = True
    paths.state.write_bytes(b"\xff")
    for command in ("start", "status", "stop"):
        assert controller.execute(command).exit_code == ExitCode.STALE_STATE
    assert paths.state.read_bytes() == b"\xff"


@pytest.mark.skipif(os.name != "nt", reason="requires native Win32 process handles and events")
def test_windows_start_status_reject_stale_identity_and_stop(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith(("MISTRAL_", "OPENAI_")) or key.upper().endswith("_PROXY"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("TMP", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    with socket.socket() as reservation:
        reservation.bind((LOOPBACK_HOST, 0))
        port = reservation.getsockname()[1]

    class FixtureController(LifecycleController):
        windows_module = "evaluations.reliability_v050.windows_lifecycle_fixture"

        @property
        def env_path(self):
            return tmp_path / "fixture.env"

        def _preflight(self):
            return Preflight(True, "ready", LOOPBACK_HOST, port)

    paths = RuntimePaths(tmp_path / "runtime.json", tmp_path / "service.log")
    root = Path(__file__).resolve().parents[2]
    controller = FixtureController(root, paths=paths, start_timeout=45)
    controller.env_path.write_text("MISTRAL_API_KEY=offline-fixture-only\n")
    assert controller.execute("status").status == "stopped"
    state = None
    try:
        started = controller.execute("start")
        state, _ = controller._load_state()
        assert started.status == "started" and started.healthy
        assert state is not None and state.pid == started.pid
        # A fresh controller must recover identity without a Popen object.
        other = FixtureController(root, paths=paths)
        assert other.execute("status").healthy
        assert other.execute("start").status == "already_running"
        for stale in (
            replace(state, pid=os.getpid()),
            replace(state, start_token="stale"),
            replace(state, argv=state.argv + ("extra",)),
            replace(state, started_at="old"),
        ):
            controller._write_state(stale)
            assert other.execute("status").exit_code == ExitCode.STALE_STATE
            assert other.execute("stop").exit_code == ExitCode.STALE_STATE
            assert other.execute("start").exit_code == ExitCode.STALE_STATE
            assert controller._load_state()[0] == stale
        with closing(HTTPConnection(LOOPBACK_HOST, port, timeout=3)) as client:
            client.request("GET", "/software/fixture-proof")
            assert json.loads(client.getresponse().read()) == {
                "software_fixture": True,
                "native_input_enabled": False,
                "native_calls": 0,
                "provider_calls": 0,
                "capture_active": False,
            }
    finally:
        if state is not None:
            controller._write_state(state)
        assert controller.execute("stop").exit_code == ExitCode.OK
    assert not paths.state.exists()
    assert controller.execute("stop").status == "stopped"
    with pytest.raises(ConnectionRefusedError):
        with socket.create_connection((LOOPBACK_HOST, port), timeout=5):
            pytest.fail("owned listener survived stop")
