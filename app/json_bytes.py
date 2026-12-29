"""Strict UTF-8 JSON for WebSocket frames, local records and provider metadata."""

from __future__ import annotations

import json
import math
from typing import Any, NoReturn


def _invalid_number(value: str) -> NoReturn:
    raise ValueError("Non-finite number in JSON")


def _finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        _invalid_number(value)
    return parsed


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON member")
    return obj


def loads(raw: str | bytes | bytearray) -> Any:
    # Explicit UTF-8 keeps the wire and journal formats identical. Reject
    # escaped lone surrogates before they can break a later UTF-8 write.
    text = raw if isinstance(raw, str) else raw.decode("utf-8")
    result = json.loads(
        text, parse_constant=_invalid_number, parse_float=_finite_float,
        object_pairs_hook=_unique_object,
    )
    if "\\u" in text or (isinstance(raw, str) and not text.isascii()):
        json.dumps(result, ensure_ascii=False).encode("utf-8")
    return result


def dumps(value: Any, *, indent: int | None = None) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, indent=indent,
        separators=(",", ": " if indent else ":"),
    ).encode("utf-8")
