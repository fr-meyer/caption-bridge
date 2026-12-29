import asyncio
import copy
import json
from pathlib import Path

import pytest

from app.model_lifecycle import (
    _FlightScripts,
    _nodes,
    parse_lifecycle,
    refresh_public_lifecycle,
    verify_current_card,
)


@pytest.mark.parametrize("badge,status", [("GA", "active"), ("Public Preview", "preview"), ("Labs", "labs"),
                                          ("Deprecated", "deprecated"), ("Retired", "retired")])
def test_official_status_badges(badge, status):
    html = '<nav>Deprecated & retired models</nav><span data-slot="badge">' + badge + '</span>'
    assert parse_lifecycle(html) == status


@pytest.mark.parametrize("html", ["", '<span>GA</span>', '<span data-slot="badge">Unknown</span>',
    '<span data-slot="badge">GA</span><span data-slot="badge">Deprecated</span>'])
def test_missing_changed_or_conflicting_markup_fails_closed(html):
    with pytest.raises(ValueError):
        parse_lifecycle(html)


def test_public_refresh_is_deduplicated_and_historical_status_not_replaced():
    calls = []
    async def fetch(url):
        calls.append(url)
        return FIXTURE.read_text()
    evidence = {
        "mistral-large-latest": dict(source=URL, refresh_public=True, status="unknown"),
        "mistral-large-4": dict(source=URL, refresh_public=True, status="unknown"),
        "old": dict(source="https://docs.mistral.ai/models", refresh_public=False, status="deprecated"),
    }
    result = asyncio.run(refresh_public_lifecycle(evidence, fetch))
    assert len(calls) == 1
    assert result["mistral-large-latest"]["status"] == "active"
    assert result["old"]["status"] == "deprecated"
    assert evidence["mistral-large-latest"]["status"] == "unknown"


def test_public_failure_cancels_sibling_requests():
    async def scenario():
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def fetch(url):
            if url.endswith("slow"):
                entered.set()
                try:
                    await asyncio.sleep(60)
                finally:
                    cancelled.set()
            await entered.wait()
            raise ValueError("no lifecycle evidence")
        evidence = {key: dict(source="https://docs.mistral.ai/models/" + key,
                              refresh_public=True) for key in ["slow", "fail"]}
        with pytest.raises(ExceptionGroup):
            await refresh_public_lifecycle(evidence, fetch)
        assert cancelled.is_set()
    asyncio.run(scenario())


def test_changed_identity_cannot_renew_active_badge():
    async def fetch(url):
        return '<span data-slot="badge">GA</span><script>{"names":["replacement"]}</script>'
    with pytest.raises(ExceptionGroup):
        asyncio.run(refresh_public_lifecycle({"original": dict(
            source="https://docs.mistral.ai/models/current", refresh_public=True)}, fetch))


FIXTURE = Path(__file__).parents[1] / "fixtures/model-lifecycle/large-current-flight.html"
URL = "https://docs.mistral.ai/models/mistral-large-4-0"
EXPECTED = {"mistral-large-4", "mistral-large-latest"}


def flight_records():
    parser = _FlightScripts()
    parser.feed(FIXTURE.read_text())
    return {key: json.loads(body) for line in "".join(parser.chunks).splitlines()
            for key, _, body in [line.partition(":")]}


def encode(records):
    stream = "".join(key + ":" + json.dumps(value) + "\n" for key, value in records.items())
    return "<script>self.__next_f.push(" + json.dumps([1, stream]) + ")</script>"


def current_header(records):
    return next(node for node in _nodes(records["e"])
                if "gap-6" in node[3].get("className", ""))


@pytest.mark.parametrize("status,expected", [("GA", "active"), ("Deprecated", "deprecated"),
                                            ("Public Preview", "preview"), ("Labs", "labs"), ("Retired", "retired")])
def test_actual_current_card_lifecycle_scope(status, expected):
    records = flight_records()
    header = current_header(records)
    badge = next(node for node in _nodes(header) if node[3].get("data-slot") == "badge")
    badge[3]["children"] = status
    # An unrelated rendered badge and history record must not affect this card.
    records["fff"] = {"names": ["unrelated"], "status": "Retired"}
    html = '<span data-slot="badge">Retired</span>' + encode(records)
    assert verify_current_card(URL, html, EXPECTED) == expected


@pytest.mark.parametrize("location", ["history", "navigation", "header-navigation", "other-card", "split"])
def test_incidental_or_disjoint_aliases_cannot_renew(location):
    records = flight_records()
    header = current_header(records)
    declaration = next(node for node in _nodes(header) if "names" in node[3])
    old = copy.deepcopy(declaration)
    declaration[3]["names"] = ["replacement"]
    if location == "split":
        declaration[3]["names"] = ["mistral-large-4"]
        old[3]["names"] = ["mistral-large-latest"]
        header[3]["children"].append(old)
    elif location == "header-navigation":
        row = header[3]["children"][-1]
        row[3]["children"][1] = ["$", "nav", None, {"children": old}]
    elif location == "other-card":
        other = copy.deepcopy(header)
        next(node for node in _nodes(other) if "names" in node[3])[3]["names"] = list(EXPECTED)
        records["e"][3]["children"].append(other)
    else:
        records["fff"] = {location: old}
    with pytest.raises(ValueError):
        verify_current_card(URL, encode(records), EXPECTED)


@pytest.mark.parametrize("mutation", ["wrong-source", "conflicting-status", "conflicting-card",
                                      "missing-header", "unscoped", "wrong-segment", "malformed"])
def test_missing_ambiguous_or_malformed_card_fails_closed(mutation):
    records = flight_records()
    header = current_header(records)
    if mutation == "wrong-source":
        records["0"]["c"][-1] = "replacement"
    elif mutation == "conflicting-status":
        header[3]["children"].append(["$", "span", None,
            {"data-slot": "badge", "children": "Deprecated"}])
    elif mutation == "conflicting-card":
        records["e"][3]["children"].append(copy.deepcopy(header))
    elif mutation == "missing-header":
        header[3]["className"] = "unrecognized"
    elif mutation == "wrong-segment":
        for value in records.values():
            if isinstance(value, list):
                for entry in value:
                    if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], dict):
                        segment = entry[1].get("s")
                        if isinstance(segment, dict) and segment.get("n") == "slug":
                            segment["k"] = "replacement"
    elif mutation == "unscoped":
        records["0"]["t"]["t"].pop("c")
    html = encode(records)
    if mutation == "malformed":
        html = html.replace('self.__next_f.push([1,', 'self.__next_f.push([1,invalid', 1)
    with pytest.raises((ValueError, KeyError)):
        verify_current_card(URL, html, EXPECTED)


@pytest.mark.parametrize("fixture,slug,names,status", [
    ("deprecated-current-flight", "magistral-small-1-2-25-09",
     {"magistral-small-2509", "magistral-small-latest"}, "deprecated"),
    ("lazy-current-flight", "deepseek-v4-flash-1017", {"deepseek-v4-1-flash-1017"}, "active"),
])
def test_actual_deprecated_and_lazy_name_cards(fixture, slug, names, status):
    html = FIXTURE.with_name(fixture + ".html").read_text()
    assert verify_current_card("https://docs.mistral.ai/models/" + slug, html, names) == status


def test_missing_lazy_name_record_is_not_replaced_by_incidental_names():
    parser = _FlightScripts()
    parser.feed(FIXTURE.with_name("lazy-current-flight.html").read_text())
    records = {key: json.loads(body) for line in "".join(parser.chunks).splitlines()
               for key, _, body in [line.partition(":")]}
    key = next(key for key, value in records.items()
               if any("names" in node[3] for node in _nodes(value)) and key != "e")
    del records[key]
    records["fff"] = {"names": ["deepseek-v4-1-flash-1017"]}
    with pytest.raises(ValueError):
        verify_current_card("https://docs.mistral.ai/models/deepseek-v4-flash-1017",
                            encode(records), {"deepseek-v4-1-flash-1017"})


def test_invalid_json_escape_in_real_flight_envelope_fails_closed():
    malformed = FIXTURE.read_text().replace("Mistral Large 4", r"\q", 1)
    with pytest.raises(ValueError):
        verify_current_card(URL, malformed, EXPECTED)


def test_new_card_pair_must_be_declared_together_not_historical():
    records = flight_records()
    declaration = next(node for node in _nodes(current_header(records)) if "names" in node[3])
    declaration[3]["names"] = ["new-snapshot", "new-latest"]
    records["fff"] = {"history": {"names": list(EXPECTED)}}
    assert verify_current_card(URL, encode(records), {"new-snapshot", "new-latest"}) == "active"
    with pytest.raises(ValueError):
        verify_current_card(URL, encode(records), EXPECTED)


def test_compact_dag_actual_verification_has_finite_shared_work(monkeypatch):
    from app import model_lifecycle as lifecycle
    records = flight_records()
    records["ab0"] = ["$", "div", None, {}]
    for level in range(1, 16):
        records["ab" + format(level, "x")] = ["$", "div", None,
            {"children": ["$Lab" + format(level - 1, "x")] * 2}]
    records["e"][3]["children"].append("$Labf")
    html = encode(records)
    assert len(html.encode()) < 20_000
    instances = []
    original = lifecycle._WorkBudget
    class Meter(original):
        def __init__(self):
            super().__init__()
            self.calls = 0
            instances.append(self)
        def spend(self, units=1):
            self.calls += 1
            super().spend(units)
    monkeypatch.setattr(lifecycle, "_WorkBudget", Meter)
    with pytest.raises(ValueError, match="work budget exceeded"):
        verify_current_card(URL, html, EXPECTED)
    assert len(instances) == 1
    assert instances[0].calls <= original.LIMIT + 1
    assert instances[0].remaining >= 0


@pytest.mark.parametrize("shape", ["cycle", "depth"])
def test_actual_verification_rejects_reference_cycle_and_depth(shape):
    records = flight_records()
    if shape == "cycle":
        records["ab0"] = ["$", "div", None, {"children": "$Lab0"}]
    else:
        for level in range(34):
            records["ab" + format(level, "x")] = ["$", "div", None,
                {"children": "$Lab" + format(level + 1, "x")}]
    records["e"][3]["children"].append("$Lab0")
    with pytest.raises(ValueError, match="render reference"):
        verify_current_card(URL, encode(records), EXPECTED)


def test_repeated_harmless_reference_is_accepted_but_duplicate_header_is_ambiguous():
    records = flight_records()
    records["ab0"] = ["$", "div", None, {}]
    records["e"][3]["children"].extend(["$Lab0", "$Lab0"])
    assert verify_current_card(URL, encode(records), EXPECTED) == "active"
    records["ab0"] = copy.deepcopy(current_header(records))
    with pytest.raises(ValueError, match="ambiguous current-card header"):
        verify_current_card(URL, encode(records), EXPECTED)


def test_page_header_route_and_identity_share_one_budget(monkeypatch):
    from app import model_lifecycle as lifecycle
    budgets = []
    traversals = []
    original_budget = lifecycle._WorkBudget
    original_nodes = lifecycle._nodes
    class Meter(original_budget):
        def __init__(self):
            super().__init__()
            budgets.append(self)
    def nodes(*args, **kwargs):
        if kwargs.get("depth", 0) == 0:
            traversals.append(kwargs["budget"])
        yield from original_nodes(*args, **kwargs)
    monkeypatch.setattr(lifecycle, "_WorkBudget", Meter)
    monkeypatch.setattr(lifecycle, "_nodes", nodes)
    html = FIXTURE.read_text()
    assert verify_current_card(URL, html, EXPECTED) == "active"
    assert len(budgets) == 1
    assert traversals == [budgets[0], budgets[0]]
    used = original_budget.LIMIT - budgets[0].remaining
    monkeypatch.setattr(Meter, "LIMIT", used - 1)
    with pytest.raises(ValueError, match="work budget exceeded"):
        verify_current_card(URL, html, EXPECTED)


def structured_records(status="ga"):
    """Synthetic current layout with content, unrelated navigation and related models."""
    records = flight_records()
    path = "/models/mistral-large-4-0"
    model = {
        "slug": "mistral-large-4-0", "href": path, "name": "Large",
        "modelIds": ["mistral-large-4", "mistral-large-4-0", "mistral-large-latest"],
        "aliases": ["mistral-large-4-0", "mistral-large"],
        "status": status, "_status": "published", "isUnsupported": False,
        "deprecatedAt": None, "retiredAt": None, "replacedBy": None,
    }
    header = ["$", "$L26", None, {
        "model": model, "title": "Large", "endpoint": "documentation",
        "breadcrumb": [{"href": "/models", "label": "Models"}, {"href": path, "label": "Large"}],
    }]
    records["e"] = ["$", "$L23", None, {
        "sidebar": {"path": path, "items": [copy.deepcopy(header)]},
        "children": ["$L24", "$L25"],
    }]
    records["24"] = ["$", "div", None, {
        "className": "flex flex-col gap-6 w-full",
        "children": [header, ["$", "$L44", None, {"model": "$24:props:children:0:props:model"}]],
    }]
    records["25"] = ["$", "div", None, {"relatedModels": [copy.deepcopy(model)]}]
    return records, header[3], model


@pytest.mark.parametrize("status,result", [
    ("ga", "active"), ("publicPreview", "preview"), ("labs", "labs"),
    ("deprecated", "deprecated"), ("retired", "retired"),
])
def test_structured_card_uses_current_model_ids_and_lifecycle(status, result):
    records, _, model = structured_records(status)
    assert verify_current_card(URL, encode(records), EXPECTED) == result
    # Display aliases are not a substitute for the current modelIds declaration.
    with pytest.raises(ValueError):
        verify_current_card(URL, encode(records), {"mistral-large"})
    model["aliases"] = []
    assert verify_current_card(URL, encode(records), EXPECTED) == result


@pytest.mark.parametrize("change", [
    {"slug": "replacement"}, {"href": "/models/replacement"}, {"name": "replacement"},
    {"status": "unknown"}, {"status": None}, {"_status": "draft"}, {"isUnsupported": True},
    {"deprecatedAt": "2026-11-30"}, {"retiredAt": "2026-12-31"}, {"replacedBy": "next"},
    {"modelIds": ["mistral-large-4"], "aliases": ["mistral-large-latest"]},
    {"modelIds": ["mistral-large-4", "mistral-large-latest", "mistral-large-4"]},
])
def test_structured_card_cannot_renew_conflicting_metadata(change):
    records, _, model = structured_records()
    model.update(change)
    with pytest.raises(ValueError):
        verify_current_card(URL, encode(records), EXPECTED)


@pytest.mark.parametrize("mutation", [
    "sidebar", "layout", "endpoint", "breadcrumb", "hidden", "misplaced",
    "duplicate", "legacy", "history", "cycle", "work",
])
def test_structured_card_requires_one_route_bound_header(mutation):
    records, header, model = structured_records()
    root = records["e"][3]
    content = records["24"][3]
    if mutation == "sidebar":
        root["sidebar"]["path"] = "/models/replacement"
    elif mutation == "layout":
        content["className"] = "unknown"
    elif mutation == "endpoint":
        header["endpoint"] = "navigation"
    elif mutation == "breadcrumb":
        header["breadcrumb"][-1]["href"] = "/models/replacement"
    elif mutation == "hidden":
        content["children"].pop(0)
    elif mutation == "misplaced":
        content["children"].reverse()
    elif mutation == "duplicate":
        root["children"].append("$L24")
    elif mutation == "legacy":
        content["children"].append(current_header(flight_records()))
    elif mutation == "history":
        records["25"][3]["children"] = content["children"].pop(0)
    elif mutation == "cycle":
        content["children"].append("$L24")
    elif mutation == "work":
        model["modelIds"].extend(str(i) for i in range(4096))
    with pytest.raises(ValueError):
        verify_current_card(URL, encode(records), EXPECTED)


@pytest.mark.parametrize("key,conflict", [("status", "retired"), ("modelIds", ["replacement"])])
def test_structured_card_rejects_duplicate_fields(key, conflict):
    records, _, _ = structured_records()
    # Encode a duplicate before the otherwise valid current declaration.
    body = json.dumps(records["24"])
    field = json.dumps(key) + ": "
    assert body.count(field) == 1
    duplicate = body.replace(field, field + json.dumps(conflict) + ", " + field)
    html = encode(records).replace(json.dumps(body)[1:-1], json.dumps(duplicate)[1:-1])
    with pytest.raises(ValueError, match="Duplicate JSON field"):
        verify_current_card(URL, html, EXPECTED)


@pytest.mark.parametrize("slot", ["page", "header"])
@pytest.mark.parametrize("invalid", ["nav", "$L", "$Lxx", "$L24:props:model", None])
def test_structured_card_requires_bound_component_types(slot, invalid):
    records, _, _ = structured_records()
    node = records["e"] if slot == "page" else records["24"][3]["children"][0]
    node[1] = invalid
    with pytest.raises(ValueError):
        verify_current_card(URL, encode(records), EXPECTED)
