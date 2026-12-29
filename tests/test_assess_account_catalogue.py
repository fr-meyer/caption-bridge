"""Synthetic, offline admission and redaction contracts for the assessment tool."""
import json
import sys
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace

import pytest

from scripts import assess_account_catalogue as check

LARGE = "mistral-large-latest"
MAJOR = "mistral-large-4"
FIXED = "mistral-large-4-0"
GLM = "zai-glm-latest"
CHAT = {"completion_chat": True, "reasoning": True}


@pytest.fixture
def cards(monkeypatch):
    monkeypatch.setattr(check, "_public_cards", lambda *_: (check.LIFECYCLE, "active", True))


def bundle(rows, *, confirmed=True, age=0):
    observed = datetime.now(timezone.utc) - timedelta(seconds=age)
    return {"observed_at": observed.isoformat(), "workspace_confirmed": confirmed, "data": rows}


def listing(key=FIXED, aliases=(LARGE, MAJOR), **other):
    return {"id": key, "aliases": list(aliases), "capabilities": CHAT, **other}


def test_offline_projection_matches_preferred_translation_alias(cards):
    rows = [listing(), listing("zai-glm-5-3", [GLM]), listing("mistral-medium-3-5",
            ["mistral-medium-latest"]), listing("deepseek-v4-1-flash-1017", [])]
    report = check.assess(bundle(rows), None)
    models = report["translation"]
    assert models["Large latest"]["eligible"] and not models["Large latest"]["high_available"]
    assert models["Large latest"]["target"] == "Large 4.0"
    assert models["Large 4"]["reason"] == "family_alternative"
    assert models["Large 4.0"]["reason"] == "family_alternative"
    assert models["Medium latest"]["target"] == "Medium 3.5"
    assert models["Medium latest"]["reason"] == "lifecycle_deprecated"
    assert models["DeepSeek 4.1 Flash"]["reason"] == "privacy_preview_excluded"
    assert models["GLM latest"]["high_available"]
    assert "runtime_resolution" in report["unverified"]
    assert not any(key in json.dumps(report) for key in check.PUBLIC_IDS)
    assert set(check.LIFECYCLE) <= check.PUBLIC_IDS


@pytest.mark.parametrize("rows,disclosure", [
    ([listing(LARGE, [])], "not_disclosed"),
    ([listing(MAJOR, [LARGE])], "indirect_or_echoed"),
    ([listing(None, [LARGE])], "unknown"),
    ([listing(), listing(None, [LARGE])], "conflicting"),
    ([listing(None, [LARGE]), listing()], "conflicting"),
    ([listing(), listing("zai-glm-5-3", [LARGE])], "conflicting"),
    ([listing("zai-glm-5-3", [LARGE])], "GLM 5.3"),
    ([listing(), listing(aliases=[], capabilities={"completion_chat": False})], "Large 4.0"),
    ([listing(), listing(None, [FIXED])], "Large 4.0"),
    ([listing(deprecation="2024-03-01")], "Large 4.0"),
])
def test_alias_disclosure_is_not_eligibility(cards, rows, disclosure):
    model = check.assess(bundle(rows), None)["translation"]["Large latest"]
    assert model["target"] == disclosure and not model["eligible"]


def test_new_release_without_contract_is_never_enabled(cards):
    report = check.assess(bundle([listing(check.GLM54, [GLM])]), None)["translation"]
    assert report["GLM 5.4"]["public_status"] == "active"
    assert report["GLM 5.4"]["reason"] == "execution_policy_unverified"
    assert report["GLM latest"]["target"] == "GLM 5.4"
    assert not report["GLM latest"]["eligible"]


def test_scope_and_freshness_cannot_be_inferred_from_access(cards, monkeypatch):
    for evidence in (bundle([listing()], confirmed=False), bundle([listing()], age=310)):
        report = check.assess(evidence, None)
        model = report["translation"]["Large latest"]
        assert model["listing"] == "alias" and not model["eligible"]
    monkeypatch.setattr(check, "_public_cards", lambda *_: (check.LIFECYCLE, "active", False))
    assert not check.assess(bundle([listing()]), None)["translation"]["Large latest"]["eligible"]


def test_projection_strips_private_fields_but_keeps_unknown_alias_parents(cards):
    raw = [listing("PRIVATE", ["PRIVATE_ALIAS", LARGE], name="PRIVATE", owner="PRIVATE"),
           listing(), listing("PRIVATE_2", ["PRIVATE_ALIAS"])]
    projected = check.project_rows(raw)
    assert "PRIVATE" not in json.dumps(projected)
    assert projected[0] == listing(None, [LARGE])
    assert len(projected) == 2
    assert not check.assess(bundle(projected), None)["translation"]["Large latest"]["eligible"]


def test_realtime_and_speech_are_advertised_only(cards):
    rows = [listing(check.ASR + "3-1", [check.ASR + "latest"],
                    capabilities={"audio_transcription_realtime": True, "completion_chat": True}),
            listing(check.ASR + "3", [], capabilities={}),
            listing(check.ASR + "2602", [], capabilities={"audio_transcription_realtime": False}),
            listing(check.TTS, [], capabilities={"audio_speech": True, "completion_chat": True})]
    report = check.assess(bundle(rows), None)
    realtime = report["realtime"]
    assert realtime["Realtime latest"]["realtime_transcription"] == "yes"
    assert realtime["Realtime latest"]["target"] == "Realtime 3.1"
    assert realtime["Realtime 3"]["realtime_transcription"] == "not_disclosed"
    assert realtime["Realtime 3.0"]["listing"] == "not_listed"
    assert realtime["February baseline"]["realtime_transcription"] == "no"
    assert next(iter(report["speech"].values()))["speech_generation"] == "yes"
    assert not any(item["eligible"] for item in report["translation"].values())
    assert "live_operation" in report["unverified"]


@pytest.mark.parametrize("bad", [
    bundle([listing("PRIVATE")]), bundle([listing(aliases=["PRIVATE"])]),
    bundle([listing(capabilities={"completion_chat": 1})]), bundle([listing(owner="PRIVATE")]),
    bundle([listing(aliases=[LARGE] * 101)]), bundle([listing()] * 2001),
    bundle([listing()], confirmed=1), bundle([listing()], age=-9999),
    bundle([listing(deprecation="PRIVATE")]),
])
def test_malformed_projections_are_not_assessed(cards, bad):
    with pytest.raises(ValueError):
        check.assess(bad, None)


@pytest.mark.parametrize("body", [b'{"data":[],"data":"PRIVATE"}', b"PRIVATE", b"x" * 2000001],
                         ids=["duplicate", "invalid", "oversize"])
def test_cli_errors_never_reflect_input(monkeypatch, capsys, body):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(body)))
    monkeypatch.setattr(sys, "argv", ["script", "--cards", "PRIVATE"])
    assert check.main() == 2
    capture = capsys.readouterr()
    assert not capture.err and "PRIVATE" not in capture.out


def test_reciprocal_metadata_agrees_with_selector_and_preserves_unknown_claims(cards):
    rows = [listing(), listing(MAJOR, [LARGE, FIXED]), listing(LARGE, [MAJOR, FIXED])]
    report = check.assess(bundle(rows), None)["translation"]
    assert report["Large latest"]["eligible"]
    assert report["Large latest"]["target"] == "Large 4.0"
    assert report["Large 4.0"]["reason"] == "family_alternative"
    rows.append(listing(None, [MAJOR]))
    assert not check.assess(bundle(rows), None)["translation"]["Large latest"]["eligible"]


@pytest.mark.parametrize("second_key,second_aliases", [
    (FIXED, []),                   # Duplicate parent omits the original aliases.
    (LARGE, []),                   # Direct row also advertised by a parent.
    (MAJOR, [LARGE, FIXED]),       # Reciprocal peer.
    ("PRIVATE_PARENT", [LARGE]),   # Unknown claimant of the same public spelling.
])
@pytest.mark.parametrize("other", [{"PRIVATE_FLAG": False}, {"PRIVATE_FLAG": 1}, {}])
def test_hidden_capability_conflict_rejects_projection(second_key, second_aliases, other):
    rows = [
        listing(capabilities={**CHAT, "PRIVATE_FLAG": True}),
        listing(second_key, second_aliases, capabilities={**CHAT, **other}),
    ]
    for order in (rows, rows[::-1]):
        with pytest.raises(ValueError) as exc:
            check.project_rows(order)
        assert "PRIVATE" not in str(exc.value)


def test_equal_hidden_capabilities_do_not_disclose_fields_or_block_valid_aliases(cards):
    rows = [listing(key, aliases, capabilities={**CHAT, "PRIVATE_FLAG": True})
            for key, aliases in [(FIXED, [MAJOR, LARGE]), (MAJOR, [FIXED, LARGE]),
                                 (LARGE, [FIXED, MAJOR])]]
    rows.append(listing("zai-glm-5-3", [GLM], capabilities={**CHAT, "PRIVATE_FLAG": False}))
    projected = check.project_rows(rows)
    assert "PRIVATE" not in json.dumps(projected)
    report = check.assess(bundle(projected), None)["translation"]
    assert report["Large latest"]["eligible"] and report["GLM latest"]["eligible"]


@pytest.mark.parametrize("extra_member", [0, 1, 2])
def test_hidden_peer_prevents_false_reciprocity_and_preserves_direct_fixed_choice(cards, extra_member):
    rows = [listing(), listing(MAJOR, [LARGE, FIXED]), listing(LARGE, [MAJOR, FIXED])]
    rows[extra_member]["aliases"].extend(["PRIVATE_A", "PRIVATE_B"])
    projected = check.project_rows(rows)
    assert "PRIVATE" not in json.dumps(projected)
    assert projected[extra_member]["aliases"].count(check.REDACTED_ALIAS) == 1
    assert check.project_rows(projected) == projected
    for inventory in (rows, projected):
        assert not check.reciprocal_alias_targets(inventory, check.LIFECYCLE, check.EXECUTION_POLICIES)
        selected = check.reconcile(inventory, check.LIFECYCLE, check.EXECUTION_POLICIES)
        # Production can select the directly listed version despite the unknown peer.
        assert [row["id"] for row in selected if row["enabled"]] == [FIXED]
    # This offline report deliberately withholds even that fixed choice in an
    # uncorroborated group. The extra member cannot turn into a valid alias.
    report = check.assess(bundle(projected), None)["translation"]
    assert not any(item["eligible"] for item in report.values())
    assert report["Large 4.0"]["reason"] == "unexpected_alias_for_fixed_id"
    assert check.REDACTED_ALIAS not in json.dumps(report)
