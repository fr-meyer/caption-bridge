"""Assess redacted model metadata offline. Never fetch cards or open a client.

From the repository root:
    python scripts/assess_account_catalogue.py --cards PATH_TO_OFFICIAL_HTML < redacted.json

Input is a single object with observed_at (UTC ISO), workspace_confirmed (bool)
and data (list of public model rows). Rows allow id, aliases, capabilities
(chat, reasoning, realtime transcription and speech booleans) and deprecation.
Run project_rows on the complete inventory before discarding any fields.
It preserves unknown parents of public aliases as null and replaces hidden
aliases of public parents with an inert "<redacted>" marker. It rejects
inconsistent hidden capability fields on records sharing a public spelling.
The offline report withholds eligibility when a fixed ID is also claimed
as an alias outside a corroborated group. Production can still offer the
directly listed fixed build while leaving unverified aliases disabled.
A direct listing or target declaration is metadata only, never inference proof.
"""
from __future__ import annotations

import json
import stat
import sys
from datetime import datetime, timedelta
from pathlib import Path
from time import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.model_lifecycle import verify_current_card
from app.translation_catalogue import _same_capabilities, reciprocal_alias_targets, reconcile
from app.translation_models import EXECUTION_POLICIES, LIFECYCLE, TranslationModelCatalogue

GLM54 = "zai-glm-5-4"
TTS = "voxtral-mini-tts-2603"
ASR = "voxtral-mini-transcribe-realtime-"
ASR_ALIASES = {ASR + "latest", ASR + "3"}
ASR_PREVIEWS = {ASR + "3-0", ASR + "3-1"}
LABELS = {
    "mistral-medium-latest": "Medium latest", "mistral-medium-3": "Medium 3",
    "mistral-medium-3-5": "Medium 3.5", "mistral-large-latest": "Large latest",
    "mistral-large-4": "Large 4", "mistral-large-4-0": "Large 4.0",
    "mistral-large-2512": "Large December 2025", "mistral-small-latest": "Small latest",
    "mistral-small-2603": "Small March 2026", "zai-glm-5-3": "GLM 5.3",
    "zai-glm-5": "GLM 5", "zai-glm-latest": "GLM latest", GLM54: "GLM 5.4",
    "zai-glm-5-3-flash": "GLM 5.3 Flash", "zai-glm-5-2": "Z.ai GLM 5.2",
    "glm-5-2": "GLM 5.2", "deepseek-v4-1-flash-1017": "DeepSeek 4.1 Flash",
    "codestral-latest": "Codestral latest", "codestral-2508": "Codestral August 2025",
    "voxtral-small-2507": "Voxtral Small July 2025", "voxtral-small-latest": "Voxtral Small latest",
    ASR + "2602": "February baseline", ASR + "latest": "Realtime latest",
    ASR + "3": "Realtime 3", ASR + "3-0": "Realtime 3.0", ASR + "3-1": "Realtime 3.1",
    TTS: "Voxtral Mini TTS March 2026",
}
for _size in (3, 8, 14):
    LABELS[f"ministral-{_size}b-2512"] = f"Ministral {_size}B December 2025"
    LABELS[f"ministral-{_size}b-latest"] = f"Ministral {_size}B latest"
PUBLIC_IDS = frozenset(LABELS)
ALIASES = ASR_ALIASES | {key for key, row in LIFECYCLE.items() if row.get("alias")}
ALIASES.update({"mistral-medium-3", "mistral-medium-latest"})
MAX_BYTES = 2_000_000
CAPABILITIES = ("completion_chat", "reasoning", "audio_transcription_realtime", "audio_speech")
REDACTED_ALIAS = "<redacted>"


def _require(condition):
    if not condition:
        raise ValueError("Invalid redacted catalogue or public evidence")


def _unique(pairs):
    fields = dict(pairs)
    _require(len(fields) == len(pairs))
    return fields


def project_rows(rows):
    """In-memory public projection. Preserve duplicate records and unknown targets."""
    _require(isinstance(rows, list) and len(rows) <= 2000)
    result = []
    hidden_by_spelling = {}
    for row in rows:
        _require(isinstance(row, dict))
        selector = row.get("id")
        aliases = row.get("aliases") if row.get("aliases") is not None else []
        _require(isinstance(aliases, list) and len(aliases) <= 100)
        _require(all(isinstance(value, str) for value in aliases))
        known = [value for value in aliases if value in PUBLIC_IDS]
        if selector not in PUBLIC_IDS and not known:
            continue
        item = {"id": selector if selector in PUBLIC_IDS else None}
        if "aliases" in row:
            # Dropping an extra peer could manufacture an exact reciprocal group.
            # One sentinel suffices because the verifier compares sets of peers.
            if selector in PUBLIC_IDS and len(known) != len(aliases):
                known.append(REDACTED_ALIAS)
            item["aliases"] = known if row["aliases"] is not None else None
        hidden = {}
        if "capabilities" in row:
            flags = row["capabilities"]
            _require(isinstance(flags, dict))
            item["capabilities"] = {key: flags[key] for key in CAPABILITIES if key in flags}
            _require(all(value is None or isinstance(value, bool)
                         for value in item["capabilities"].values()))
            hidden = {key: value for key, value in flags.items() if key not in CAPABILITIES}
        # Compare before redaction, even if a duplicate card omits its aliases.
        # No hidden field, value or fingerprint leaves this function.
        for spelling in ({selector} | set(known)) & PUBLIC_IDS:
            previous = hidden_by_spelling.setdefault(spelling, hidden)
            _require(_same_capabilities(previous, hidden))
        if "deprecation" in row:
            value = row["deprecation"]
            if value is not None:
                _require(isinstance(value, str) and len(value) <= 64)
                datetime.fromisoformat(value)
            item["deprecation"] = value
        result.append(item)
    return result


def _public_cards(cards, now):
    # Same IDs, status parser and per-card byte bound as an actual refresh.
    sources = {row["source"] for row in LIFECYCLE.values() if row["refresh_public"]}
    extra = "https://docs.mistral.ai/models/" + GLM54
    evidence = {key: dict(row) for key, row in LIFECYCLE.items()}
    oldest = now
    for url in sorted(sources | {extra}):
        path = cards / (url.rsplit("/", 1)[1] + ".html")
        metadata = path.lstat()
        _require(stat.S_ISREG(metadata.st_mode) and metadata.st_size <= 3_000_000)
        oldest = min(oldest, metadata.st_mtime)
        _require(metadata.st_mtime <= now)
        expected = ({GLM54} if url == extra else {
            key for key, row in evidence.items() if row["refresh_public"] and row["source"] == url
        })
        with path.open("rb") as handle:
            content = handle.read(3_000_001)
        _require(len(content) <= 3_000_000)
        status = verify_current_card(url, content.decode("utf-8"), expected)
        if url == extra:
            # Separate observation only. Never extend the app's execution registry.
            glm_status = status
        else:
            for key in expected:
                evidence[key]["status"] = status
    return evidence, glm_status, now - oldest < 604800


def _disclosure(key, listed, parents):
    targets = parents.get(key, set())
    listing = ("both" if targets else "direct") if key in listed else (
        "alias" if targets else "not_listed")
    result = {"listing": listing}
    if key not in ALIASES and not targets:
        return result
    if not targets:
        result["target"] = "not_disclosed"
    elif len(targets) != 1:
        result["target"] = "conflicting"
    else:
        target, = targets
        if target is None:
            result["target"] = "unknown"
        elif target in ALIASES:
            result["target"] = "indirect_or_echoed"
        elif key in ASR_ALIASES and target not in ASR_PREVIEWS:
            result["target"] = "incompatible"
        else:
            result["target"] = LABELS[target]
    return result


def _advertised_capability(rows, key, flag):
    values = {row.get("capabilities", {}).get(flag) for row in rows
              if row["id"] == key or key in (row.get("aliases") or [])}
    if not values or values == {None}:
        return "not_disclosed"
    if len(values) != 1:
        return "conflicting"
    return "yes" if True in values else "no"


def assess(payload, cards):
    _require(isinstance(payload, dict) and set(payload) == {"observed_at", "workspace_confirmed", "data"})
    confirmed = payload["workspace_confirmed"]
    _require(isinstance(confirmed, bool))
    observed = datetime.fromisoformat(payload["observed_at"])
    now = time()
    _require(observed.utcoffset() == timedelta(0) and observed.timestamp() <= now)
    rows = project_rows(payload["data"])
    _require(rows == payload["data"])
    evidence, glm_status, public_fresh = _public_cards(cards, now)
    direct, parents = set(), {}
    inputs = []
    for index, row in enumerate(rows):
        key = row["id"]
        if key:
            direct.add(key)
        for alias in row.get("aliases") or []:
            parents.setdefault(alias, set()).add(key)
        # Never drop an unknown target, even if a second declaration looks eligible.
        inputs.append(dict(row, id=key or f"unknown-{index}"))

    corroborated = reciprocal_alias_targets(inputs, evidence, EXECUTION_POLICIES)
    for alias, fixed in corroborated.items():
        parents[alias] = {fixed}
        parents.pop(fixed, None)
    cache = TranslationModelCatalogue()
    cache.entries = reconcile(inputs, evidence, EXECUTION_POLICIES)
    cache.verified_at = cache.clock() - (now - observed.timestamp())
    snapshot = cache.snapshot()
    choices = {row["id"]: row for row in snapshot["models"]}
    translation = {}
    for key in sorted((set(evidence) | {GLM54}) & (direct | parents.keys() | {
        "mistral-medium-latest", "mistral-large-latest", "zai-glm-latest",
    })):
        item = _disclosure(key, direct, parents)
        item["public_status"] = glm_status if key == GLM54 else evidence[key]["status"]
        item["chat"] = _advertised_capability(rows, key, "completion_chat")
        choice = choices.get(key)
        if key == GLM54:
            reason = "execution_policy_unverified"
        elif key in parents and key not in ALIASES:
            reason = "unexpected_alias_for_fixed_id"
        elif item["public_status"] in {"deprecated", "retired"}:
            reason = "lifecycle_" + item["public_status"]
        elif not choice:
            reason = "not_listed" if item["listing"] == "not_listed" else "family_alternative"
        elif choice.get("catalogue_target") in parents and choice["enabled"]:
            reason = "ambiguous_target"
        else:
            reason = choice["reason"]
        if not reason:
            if not confirmed:
                reason = "workspace_unconfirmed"
            elif not public_fresh:
                reason = "public_evidence_stale"
        item["eligible"] = reason is None and bool(choice and choice["enabled"])
        if reason:
            item["reason"] = reason
        else:
            item["high_available"] = "high" in choice["efforts"]
        translation[LABELS[key]] = item

    realtime = {}
    for key in sorted(ASR_PREVIEWS | ASR_ALIASES | {ASR + "2602"}):
        item = _disclosure(key, direct, parents)
        item["public_status"] = "deprecated" if key == ASR + "2602" else "preview"
        item["realtime_transcription"] = _advertised_capability(rows, key, "audio_transcription_realtime")
        realtime[LABELS[key]] = item
    speech = _disclosure(TTS, direct, parents)
    speech["speech_generation"] = _advertised_capability(rows, TTS, "audio_speech")
    return {
        "observed_at": observed.isoformat(), "workspace_confirmed": confirmed,
        "account_within_cache_ttl": snapshot["fresh"], "public_cards_within_week": public_fresh,
        "translation": translation, "realtime": realtime,
        "speech": {LABELS[TTS]: speech},
        "realtime_public_evidence_date": "2026-12-29",
        "scope": "advertised_metadata_only",
        "unverified": ["runtime_resolution", "live_operation", "quality", "quota",
                       "tariffs", "region", "training", "retention"],
    }


def main():
    try:
        _require(len(sys.argv) == 3 and sys.argv[1] == "--cards")
        body = sys.stdin.buffer.read(MAX_BYTES + 1)
        _require(len(body) <= MAX_BYTES)
        result = assess(json.loads(body.decode("utf-8"), object_pairs_hook=_unique), Path(sys.argv[2]))
    except Exception:
        print('{"error":"invalid_redacted_input_or_public_evidence"}')
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
