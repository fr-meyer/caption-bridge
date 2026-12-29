"""Windows-only cooperative Uvicorn owner. No PID-based termination or HTTP stop route."""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import os
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path

from app.lifecycle import LOOPBACK_HOST, ExitCode, RuntimeState

_HANDOFF = "CAPTION_BRIDGE_STARTUP_FILE"
_QUERY_AND_WAIT = 0x1000 | 0x100000  # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
_CHANGE_EVENT = 0x0002
_WAIT_TIMEOUT = 258


def _api():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "OpenProcess": (w.HANDLE, w.DWORD, w.BOOL, w.DWORD),
        "GetExitCodeProcess": (w.BOOL, w.HANDLE, w.LPDWORD),
        "GetProcessTimes": (w.BOOL, w.HANDLE, *([w.LPFILETIME] * 4)),
        "QueryFullProcessImageNameW": (w.BOOL, w.HANDLE, w.DWORD, w.LPWSTR, w.LPDWORD),
        "CreateEventW": (w.HANDLE, w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR),
        "OpenEventW": (w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR),
        "SetEvent": (w.BOOL, w.HANDLE),
        "WaitForSingleObject": (w.DWORD, w.HANDLE, w.DWORD),
        "CloseHandle": (w.BOOL, w.HANDLE),
    }
    for name, (result, *args) in signatures.items():
        function = getattr(kernel, name)
        function.restype, function.argtypes = result, args
    return kernel


@contextmanager
def _handle(kernel, handle):
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        kernel.CloseHandle(handle)


def _token(kernel, handle):
    # Measure the actual interpreter, not a potentially short-lived venv redirector.
    times = [w.FILETIME() for _ in range(4)]
    image = ctypes.create_unicode_buffer(32768)
    length = w.DWORD(len(image))
    if not (kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
            and kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(length))):
        raise ctypes.WinError(ctypes.get_last_error())
    created = times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    return f"{created}:{os.path.normcase(image.value)}"


def _event(state):
    # The owner creates this event from its own parsed argv, image and creation time.
    # Any change in the recorded identity names a different object.
    return "Local\\CaptionBridge-" + hashlib.sha256(state.to_json().encode()).hexdigest()


def _argv(python, module, port):
    return (str(python), "-m", module, str(port))


@contextmanager
def _owner(controller, state):
    if (state.host != LOOPBACK_HOST or Path(state.repo_root) != controller.repo_root
            or Path(state.python_path) != controller.python_path
            or not 1 < state.pid <= 0xFFFFFFFF
            or state.argv != _argv(controller.python_path, controller.windows_module, state.port)):
        raise ValueError("unexpected_service_identity")
    kernel = _api()
    with _handle(kernel, kernel.OpenProcess(_QUERY_AND_WAIT, False, state.pid)) as process:
        if _token(kernel, process) != state.start_token:
            raise ValueError("service_identity_changed")
        with _handle(kernel, kernel.OpenEventW(_CHANGE_EVENT, False, _event(state))) as event:
            if kernel.WaitForSingleObject(process, 0) != _WAIT_TIMEOUT:
                raise ValueError("service_not_running")
            yield kernel, process, event


def owned(controller, state):
    try:
        with _owner(controller, state):
            return True
    except (OSError, ValueError):
        return False


def stop(controller, state):
    try:
        with _owner(controller, state) as (kernel, process, event):
            # Wait on the same read-only process handle across the cooperative request.
            timeout = int(min(controller.stop_timeout * 1000, 0xFFFFFFFE))
            if not kernel.SetEvent(event) or kernel.WaitForSingleObject(process, timeout) != 0:
                return controller._result("stop_timeout", "Exit unconfirmed. State retained.",
                                          ExitCode.STOP, True, state=state)
            code = w.DWORD()
            if not kernel.GetExitCodeProcess(process, ctypes.byref(code)) or code.value:
                return controller._result("stop_failed", "Unclean exit. State retained.",
                                          ExitCode.STOP, False, state=state)
    except (OSError, ValueError):
        return controller._result("stale_state_not_signalled", "Cannot verify the Windows owner.",
                                  ExitCode.STALE_STATE, False, state=state)
    controller._remove_state()
    return controller._result("stopped", "Caption Bridge stopped.", ExitCode.OK, False,
                              host=state.host, port=state.port)


def start(controller, port):
    deadline = time.monotonic() + controller.start_timeout
    state = process = None
    try:
        with tempfile.TemporaryDirectory(dir=controller.paths.state.parent) as staging:
            receipt = Path(staging) / "owner.json"
            with controller._open_log() as log:
                process = subprocess.Popen(
                    _argv(controller.python_path, controller.windows_module, port),
                    cwd=controller.repo_root, stdout=log, stderr=subprocess.STDOUT,
                    env={**os.environ, _HANDOFF: str(receipt)}, stdin=subprocess.PIPE,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            # Without this acknowledgement, even a disconnected parent cannot
            # leave an unregistered service running. EOF aborts the child.
            with process.stdin:
                while not receipt.exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise OSError("startup_handshake_failed")
                    time.sleep(controller.poll_interval)
                candidate = RuntimeState.from_json(receipt.read_text(encoding="utf-8"))
                if candidate.port != port or not owned(controller, candidate):
                    raise ValueError("invalid_startup_identity")
                if time.monotonic() >= deadline:
                    raise OSError("startup_deadline")
                controller._write_state(candidate)
                state = candidate
                if time.monotonic() >= deadline:
                    raise OSError("startup_deadline")
                process.stdin.write(b"run\n")
        while time.monotonic() < deadline and process.poll() is None:
            if controller._health(LOOPBACK_HOST, port) and owned(controller, state):
                return controller._result("started", "Caption Bridge started.", ExitCode.OK,
                                          True, state=state, healthy=True)
            time.sleep(controller.poll_interval)
    except (OSError, ValueError, KeyError, TypeError):
        pass

    if state is not None:
        stopped = stop(controller, state)
        if stopped.exit_code != ExitCode.OK:
            return controller._result("startup_timeout", "Verify service exit. State retained.",
                                      ExitCode.STARTUP, stopped.running, state=state)
    if process is not None:
        try:
            process.wait(timeout=controller.stop_timeout)
        except subprocess.TimeoutExpired:
            return controller._result("startup_timeout", "Startup failed. Exit unconfirmed.",
                                      ExitCode.STARTUP, True, state=state)
    return controller._result("startup_failed", "Startup failed. Inspect the local log.",
                              ExitCode.STARTUP, False, host=LOOPBACK_HOST, port=port)


def _listener(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((LOOPBACK_HOST, port))
        sock.listen(128)
        return sock
    except OSError:
        sock.close()
        raise


async def _serve(app, listener, kernel, event):
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(app, host=LOOPBACK_HOST, port=listener.getsockname()[1]))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    while not task.done():
        if kernel.WaitForSingleObject(event, 0) != _WAIT_TIMEOUT and server.started:
            server.should_exit = True
            break
        await asyncio.sleep(0.1)
    await task


def run_service(module, app="app.main:app", create_listener=_listener):
    """Publish the actual child's identity only after acquiring its exclusive socket."""
    receipt = Path(os.environ.pop(_HANDOFF))
    root = Path(__file__).resolve().parents[1]
    python = root / ".venv" / "Scripts" / "python.exe"
    port = int(sys.argv[1])
    argv = _argv(python, module, port)
    if (not 1 <= port <= 65535 or Path.cwd() != root or Path(sys.executable) != python
            or tuple(sys.orig_argv[1:]) != argv[1:]):
        raise ValueError("unexpected_windows_launch")
    kernel = _api()
    with _handle(kernel, kernel.OpenProcess(_QUERY_AND_WAIT, False, os.getpid())) as process:
        token = _token(kernel, process)
    image = Path(token.split(":", 1)[1])
    if not (image.samefile(python) or image.samefile(sys._base_executable)):
        raise ValueError("unexpected_windows_interpreter")
    state = RuntimeState(os.getpid(), token, str(root), str(python), LOOPBACK_HOST, port, argv,
                         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    with create_listener(port) as listener:
        ctypes.set_last_error(0)
        with _handle(kernel, kernel.CreateEventW(None, True, False, _event(state))) as event:
            if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
                raise OSError("duplicate_owner_event")
            temporary = receipt.with_suffix(".tmp")
            temporary.write_text(state.to_json(), encoding="utf-8")
            temporary.replace(receipt)
            if sys.stdin.buffer.readline() == b"run\n":
                asyncio.run(_serve(app, listener, kernel, event))


if __name__ == "__main__":
    run_service(__spec__.name)
