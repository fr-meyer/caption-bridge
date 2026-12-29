"""Strict JSON at the same application boundaries used by the browser and files."""

import pytest

from app import json_bytes
from app.config import AppConfig


def test_bytes_preserve_utf8_and_framing():
    message = {"source": "한국어 • Français", "seq": 1, "done": True, "target": None}
    encoded = json_bytes.dumps(message)
    assert encoded == '{"source":"한국어 • Français","seq":1,"done":true,"target":null}'.encode()
    assert json_bytes.loads(bytearray(encoded)) == message
    assert json_bytes.loads(json_bytes.dumps(message, indent=2)) == message
    assert json_bytes.loads(r'"\ud83d\ude00"') == "😀"


@pytest.mark.parametrize("data", [b"\xff", "NaN", "Infinity", "-Infinity", "1e500",
                                  r'{"key":"\udfff"}', r'{"\ud800":null}', b'{}{}',
                                  '{"type":"start_source_only","type":"start"}'])
def test_reject_non_json_or_unwritable_data(data):
    with pytest.raises(ValueError):
        json_bytes.loads(data)


def test_nonfinite_output_and_config_repr():
    with pytest.raises(ValueError):
        json_bytes.dumps({"delay": float("inf")})
    assert "synthetic-secret" not in repr(AppConfig(_env_file=None, mistral_api_key="synthetic-secret"))
