"""Explicit synthetic app for the separate native Windows lifecycle check."""

import tempfile
from pathlib import Path

from app.windows_lifecycle import run_service
from scripts.software_network_guard import SoftwareNetworkGuard
from scripts.windows_v050_fixture_app import build_app


def deny(*_args, **_kwargs):
    raise RuntimeError("software_fixture_outbound_denied")


if __name__ == "__main__":
    import sys

    guard = SoftwareNetworkGuard(deny).install()
    try:
        with tempfile.TemporaryDirectory() as directory:
            app, calls = build_app(Path(directory), int(sys.argv[1]))
            run_service(__spec__.name, app, guard.create_listener)
            if any(calls.values()):
                raise RuntimeError("unexpected_fixture_io")
    finally:
        guard.close()
