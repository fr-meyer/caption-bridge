"""Read-only official public lifecycle refresh; never account or inference traffic."""
from __future__ import annotations

import asyncio
import json
import re
from html.parser import HTMLParser

import httpx

_STATUS = {"GA": "active", "Public Preview": "preview", "Labs": "labs",
           "Deprecated": "deprecated", "Retired": "retired"}


def lifecycle_metadata(status):
    """Vendor badge and ordinary-policy scope, never account privacy approval.

    Preview/Labs are distinct from GA even while a provider offers inference.
    Their exclusion cannot be undone by an account capability or consent flag.
    """
    return {
        "vendor_status": next((badge for badge, value in _STATUS.items()
                               if value == status), "Unknown"),
        "privacy_status": ("ordinary_optout_zdr_excluded" if status in {"preview", "labs"}
                           else "account_terms_unverified" if status == "active"
                           else "unavailable"),
    }


class _Badges(HTMLParser):
    def __init__(self):
        super().__init__()
        self.capture = False
        self.text = ""
        self.statuses = set()

    def handle_starttag(self, tag, attrs):
        if tag == "span" and dict(attrs).get("data-slot") == "badge":
            self.capture, self.text = True, ""

    def handle_data(self, data):
        if self.capture:
            self.text += data

    def handle_endtag(self, tag):
        if tag == "span" and self.capture:
            status = _STATUS.get(self.text.strip())
            if status:
                self.statuses.add(status)
            self.capture = False


def parse_lifecycle(html):
    parser = _Badges()
    parser.feed(html)
    if len(parser.statuses) != 1:
        raise ValueError("Official lifecycle status is missing or conflicting.")
    return parser.statuses.pop()


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate JSON field in current-card evidence")
    return record


def _lazy_id(value):
    return isinstance(value, str) and re.fullmatch(r"\$L[0-9a-f]+", value) is not None


class _FlightScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.script = False
        self.buffer = []
        self.chunks = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.script = True
            self.buffer = []

    def handle_data(self, data):
        if self.script:
            self.buffer.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.script:
            self.script = False
            text = "".join(self.buffer)
            prefix = "self.__next_f.push("
            if text.startswith(prefix):
                payload = json.loads(text[len(prefix):-1], object_pairs_hook=_unique_fields)
                if isinstance(payload, list) and len(payload) == 2 and payload[0] == 1:
                    if not isinstance(payload[1], str):
                        raise ValueError("Malformed Flight stream")
                    self.chunks.append(payload[1])


class _WorkBudget:
    """Shared synchronous work ceiling, independent of asyncio deadlines."""
    LIMIT = 4096

    def __init__(self):
        self.remaining = self.LIMIT

    def spend(self, units=1):
        if units > self.remaining:
            raise ValueError("Current-card verification work budget exceeded")
        self.remaining -= units

    def class_tokens(self, text):
        if not isinstance(text, str):
            raise ValueError("Invalid current-card class metadata")
        # Charge before tokenizing: shared refs must not repeatedly amplify a
        # large class string while consuming only one node unit each time.
        self.spend(1 + len(text) // 128)
        return set(text.split())


def _nodes(value, records=None, ancestors=(), *, budget=None, depth=0):
    if budget is None:
        budget = _WorkBudget()
    budget.spend()  # Count every occurrence, including repeated DAG edges.
    if depth >= 128:
        raise ValueError("Current-card render nesting limit exceeded")
    if isinstance(value, str) and value.startswith("$L") and records is not None:
        budget.spend(1 + len(value) // 128)
        key = value[2:]
        if key in ancestors or len(ancestors) >= 32:
            raise ValueError("Cyclic current-card render reference")
        if key in records:
            yield from _nodes(records[key], records, (*ancestors, key),
                              budget=budget, depth=depth + 1)
    elif isinstance(value, list):
        if len(value) == 4 and value[0] == "$" and isinstance(value[3], dict):
            yield value
            yield from _nodes(value[3].get("children"), records, ancestors,
                              budget=budget, depth=depth + 1)
        else:
            for child in value:
                budget.spend()
                yield from _nodes(child, records, ancestors, budget=budget, depth=depth + 1)


def _verify_names(names, expected, budget):
    if isinstance(names, list):
        budget.spend(len(names))
    if (not isinstance(names, list) or not names or
            not all(isinstance(name, str) and name for name in names) or
            len(names) != len(set(names)) or not expected <= set(names)):
        raise ValueError("Current-card model identities or aliases changed")


def _structured_card(tree, records, slug, card, expected, budget):
    """December 2026 layout. Only the first content row owns the model.

    The page also contains related models and display aliases. Only modelIds
    in the direct documentation header attests the API IDs for this route.
    """
    path = "/models/" + slug
    props = tree[3]
    sidebar = props.get("sidebar")
    children = props.get("children")
    if not (_lazy_id(tree[1]) and isinstance(sidebar, dict) and sidebar.get("path") == path and
            isinstance(children, list) and children and
            _lazy_id(children[0])):
        raise ValueError("Unbound current-card content")
    content = records.get(children[0][2:])
    if not (isinstance(content, list) and len(content) == 4 and
            content[:2] == ["$", "div"] and isinstance(content[3], dict) and
            {"flex", "flex-col", "gap-6", "w-full"} <=
            budget.class_tokens(content[3].get("className", ""))):
        raise ValueError("Unrecognized current-card content")
    rows = content[3].get("children")
    if not (isinstance(rows, list) and rows and rows[0] is card and
            _lazy_id(card[1])):
        raise ValueError("Unbound current-card model")
    header = card[3]
    model = header["model"]
    title = header.get("title")
    breadcrumb = header.get("breadcrumb")
    if not (header.get("endpoint") == "documentation" and
            isinstance(title, str) and title and title == model.get("name") and
            isinstance(breadcrumb, list) and breadcrumb and
            breadcrumb[-1] == {"href": path, "label": title} and
            model.get("slug") == slug and model.get("href") == path and
            model.get("_status") == "published"):
        raise ValueError("Current-card model identity mismatch")
    _verify_names(model.get("modelIds"), expected, budget)
    raw_status = model.get("status")
    if not isinstance(raw_status, str):
        raise ValueError("Missing current-card lifecycle")
    status = {"ga": "active", "publicPreview": "preview", "labs": "labs",
              "deprecated": "deprecated", "retired": "retired"}.get(raw_status)
    if status is None or (status == "active" and (
            model.get("isUnsupported") is not False or
            any(model.get(key) is not None for key in ("deprecatedAt", "retiredAt", "replacedBy")))):
        raise ValueError("Missing or conflicting current-card lifecycle")
    return status


def verify_current_card(url, html, expected):
    """Decode JSON Flight framing, follow the canonical route's children outlet.

    Only the current page's inline header component owns names and lifecycle.
    Never search navigation/history records or union declarations across cards.
    Unknown transport/schema variants fail closed, rather than guessing.
    """
    if len(html) > 3_000_000:
        raise ValueError("Current-card input exceeds limit")
    budget = _WorkBudget()
    parser = _FlightScripts()
    parser.feed(html)
    records = {}
    for line in "".join(parser.chunks).splitlines():
        budget.spend()
        key, separator, body = line.partition(":")
        if separator and key and all(char in "0123456789abcdef" for char in key):
            if body.startswith(("[", "{")):
                if key in records:
                    raise ValueError("Ambiguous Flight record")
                records[key] = json.loads(body, object_pairs_hook=_unique_fields)
    root = records.get("0", {})
    slug = url.removeprefix("https://docs.mistral.ai/models/")
    if "/" in slug or root.get("c") != ["", "en", "models", slug]:
        raise ValueError("Canonical current-card source mismatch")
    route = root["t"]["t"]
    seen = set()
    while route.get("s") != "__PAGE__":
        budget.spend()
        segment = route.get("s")
        if isinstance(segment, dict) and segment.get("n") == "slug" and segment.get("k") != slug:
            raise ValueError("Canonical current-card route segment mismatch")
        reference = route.get("c", "")
        if not isinstance(reference, str) or not reference.startswith("$Q") or reference in seen:
            raise ValueError("Unbound current-card route")
        seen.add(reference)
        outlets = records.get(reference[2:], [])
        budget.spend(len(outlets))
        children = [entry[1] for entry in outlets
                    if isinstance(entry, list) and len(entry) == 2 and entry[0] == "children"]
        if len(children) != 1:
            raise ValueError("Ambiguous current-card route")
        route = children[0]
    page = route["d"]["r"][3]["children"][0]
    if not _lazy_id(page):
        raise ValueError("Unbound current-card page")
    tree = records.get(page[2:])
    page_nodes = list(_nodes(tree, records, budget=budget))
    headers = [node for node in page_nodes
               if {"rounded-md", "border", "relative", "flex-col", "gap-6", "p-5"}
               <= budget.class_tokens(node[3].get("className", ""))]
    cards = [node for node in page_nodes if isinstance(node[3].get("model"), dict)]
    if cards:
        if len(cards) != 1 or headers or page_nodes[0] is not tree:
            raise ValueError("Ambiguous current-card header")
        return _structured_card(tree, records, slug, cards[0], expected, budget)
    if len(headers) != 1:
        raise ValueError("Missing or ambiguous current-card header")
    # In this supported provider schema the final direct header row contains
    # the title/description column and a sibling names component. Do not accept
    # a history/nav declaration merely nested somewhere inside the header.
    identity_row = headers[0][3]["children"][-1]
    if not (isinstance(identity_row, list) and len(identity_row) == 4 and
            identity_row[1] == "div" and
            "md:flex-row" in budget.class_tokens(identity_row[3].get("className", ""))):
        raise ValueError("Unknown current-card identity row")
    slots = identity_row[3].get("children")
    if not isinstance(slots, list) or len(slots) != 2:
        raise ValueError("Ambiguous current-card identity slots")
    declaration = slots[1]
    seen_names = set()
    while isinstance(declaration, str) and declaration.startswith("$L"):
        budget.spend()
        if declaration in seen_names:
            raise ValueError("Cyclic current-card identity slot")
        budget.spend(len(declaration) // 128)
        seen_names.add(declaration)
        declaration = records.get(declaration[2:])
    if not (isinstance(declaration, list) and len(declaration) == 4 and
            isinstance(declaration[3], dict) and "names" in declaration[3]):
        raise ValueError("Missing current-card identity declaration")
    nodes = list(_nodes(headers[0], records, budget=budget))
    budget.spend(len(nodes) * 3)
    titles = [node for node in nodes if node[1] == "h1" or node[3].get("as") == "h1"]
    declarations = [node[3]["names"] for node in nodes if "names" in node[3]]
    statuses = [node[3].get("children") for node in nodes
                if node[1] == "span" and node[3].get("data-slot") == "badge"
                and isinstance(node[3].get("children"), str)
                and node[3].get("children") in _STATUS]
    if len(titles) != 1 or len(declarations) != 1 or len(statuses) != 1:
        raise ValueError("Ambiguous current-card identity or lifecycle")
    _verify_names(declarations[0], expected, budget)
    return _STATUS[statuses[0]]


async def refresh_public_lifecycle(evidence, fetch=None):
    """Fixed official origins only; preserve identities, never invent aliases.

    Each verified current model card must have an unambiguous lifecycle badge.
    Removed/changed markup fails closed. Historical deprecated entries keep
    their original independent evidence, not the replacement's active status.
    """
    pages = {row["source"] for row in evidence.values() if row.get("refresh_public")}
    semaphore = asyncio.Semaphore(3)

    def verify(url, html):
        expected = {model for model, row in evidence.items()
                    if row.get("refresh_public") and row["source"] == url}
        return url, verify_current_card(url, html, expected)

    async def read_page(url):
        async with semaphore:
            if fetch is not None:
                return verify(url, await fetch(url))
            if not url.startswith("https://docs.mistral.ai/models/"):
                raise ValueError("Unexpected lifecycle source")
            async with httpx.AsyncClient(timeout=4, follow_redirects=False, trust_env=False) as client:
                async with client.stream("GET", url) as response:
                    response.raise_for_status()
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if len(content) > 3_000_000:
                            raise ValueError("Public lifecycle response exceeds limit")
            return verify(url, content.decode("utf-8"))

    async with asyncio.timeout(8):
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(read_page(url)) for url in pages]
    statuses = dict(task.result() for task in tasks)
    return {model: dict(row, status=statuses[row["source"]],
                        **lifecycle_metadata(statuses[row["source"]]))
            if row.get("refresh_public") else dict(row)
            for model, row in evidence.items()}
