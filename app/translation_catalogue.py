"""Fail-closed account catalogue reconciliation, independent lifecycle evidence."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone


class ModelCatalogue:
    def __init__(self, ttl=300, timeout=5, clock=time.monotonic):
        self.ttl, self.timeout, self.clock = ttl, timeout, clock
        self.verified_at = self.attempted_at = None
        self.verified_at_utc = None
        self.public_verified_at = None
        self.error = None
        self.entries = []
        self._lock = asyncio.Lock()

    @property
    def fresh(self):
        return self.verified_at is not None and self.clock() - self.verified_at < self.ttl

    async def refresh(self, loader, lifecycle, policies, *, renew=False):
        async with self._lock:
            if self.attempted_at is not None and self.clock() - self.attempted_at < (min(30, self.ttl / 2) if renew else self.ttl):
                return
            previous_attempt = self.attempted_at
            self.attempted_at = self.clock()
            try:
                rows = await asyncio.wait_for(loader(), self.timeout)
                if not isinstance(rows, list) or len(rows) > 2000:
                    raise ValueError("invalid catalogue")
                entries = reconcile(rows, lifecycle, policies)
            except asyncio.CancelledError:
                self.attempted_at = previous_attempt
                raise
            except Exception:
                self.error = "catalogue_refresh_failed"
                return
            self.entries, self.verified_at, self.error = entries, self.clock(), None
            self.verified_at_utc = datetime.now(timezone.utc).isoformat()

    def snapshot(self):
        fresh = self.fresh and self.error is None
        models = []
        for row in self.entries:
            reason = row.get("reason")
            if not fresh:
                reason = reason or "account_catalogue_stale"
            deprecation = row.get("account_deprecation_at")
            if deprecation and deprecation <= time.time():
                reason = "account_deprecated"
            models.append(dict(row, enabled=row["enabled"] and fresh and reason is None,
                               reason=reason))
        return {"fresh": fresh, "last_verified": self.verified_at_utc,
                "error": self.error, "public_verified_at": self.public_verified_at, "models": models}


def alias_target_error(model, target, lifecycle, policies):
    """An official alias must point directly to an eligible, compatible fixed ID."""
    evidence = lifecycle.get(model, {})
    if evidence.get("alias") != model:
        return None
    fixed = lifecycle.get(target, {}) if isinstance(target, str) else {}
    if fixed.get("status") != "active" or fixed.get("alias"):
        return "alias_target_unverified"
    if (evidence.get("family") != fixed.get("family")
            or evidence.get("variant") != fixed.get("variant")
            or model not in policies or target not in policies
            or policies[model] != policies[target]):
        return "alias_execution_contract_unverified"
    return None


def _same_capabilities(left, right):
    # Python equates True with 1 and False with 0. JSON capability flags are
    # type-sensitive, including on duplicate records that omit their aliases.
    if type(left) is not type(right) or left != right:
        return False
    return not isinstance(left, dict) or all(
        type(value) is type(right[key]) for key, value in left.items()
    )


def reciprocal_alias_targets(rows, lifecycle, policies):
    """Accept peers only when every member directly corroborates the same group.

    Some catalogues return one record per spelling and list every *other*
    spelling as an alias. A major and a latest alias can then appear to
    target one another. Never follow a chain or discard external claimants.
    """
    inbound, originals = {}, {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = row.get("id")
        aliases = row.get("aliases")
        if isinstance(aliases, list) and len(aliases) > 100:
            raise ValueError("Account alias list exceeds limit")
        if isinstance(model, str) and model in lifecycle:
            originals.setdefault(model, []).append(row)
        if isinstance(aliases, list):
            for alias in aliases:
                if isinstance(alias, str) and alias in lifecycle:
                    inbound.setdefault(alias, set()).add(model if isinstance(model, str) else None)

    result = {}
    for fixed, cards in originals.items():
        evidence = lifecycle[fixed]
        if evidence.get("alias") or evidence.get("status") != "active":
            continue
        peers = inbound.get(fixed, set())
        if not peers or any(not peer or lifecycle.get(peer, {}).get("alias") != peer
                            or lifecycle[peer].get("status") != "active"
                            or alias_target_error(peer, fixed, lifecycle, policies) for peer in peers):
            continue
        group = peers | {fixed}
        if any(member not in originals or inbound.get(member) != group - {member} for member in group):
            continue
        first = cards[0]
        if all(isinstance(card.get("aliases"), list)
               and all(isinstance(value, str) for value in card["aliases"])
               and set(card["aliases"]) == group - {member}
               and _same_capabilities(card.get("capabilities"), first.get("capabilities"))
               and card.get("deprecation") == first.get("deprecation")
               for member in group for card in originals[member]):
            result.update(dict.fromkeys(peers, fixed))
    return result


def reconcile(rows, lifecycle, policies):
    """Never infer lifecycle, family, alias or execution contract from an ID."""
    reciprocal = reciprocal_alias_targets(rows, lifecycle, policies)
    expanded = []
    unverified_claims = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        aliases = row.get("aliases", [])
        if not isinstance(row.get("id"), str) or not row["id"]:
            if isinstance(aliases, list):
                unverified_claims.update(key for key in aliases if isinstance(key, str))
            continue
        # This annotation belongs to reconciliation, never to account input.
        # Derive it below only from an observed row's explicit alias declaration.
        row = dict(row)
        row.pop("catalogue_target", None)
        expanded.append(row)
        if isinstance(aliases, list):
            for alias in aliases:
                if not isinstance(alias, str) or alias not in lifecycle:
                    continue
                if lifecycle[alias].get("alias") != alias:
                    # A direct fixed selection still has its own account card.
                    # Do not resolve another name through this disputed build.
                    if reciprocal.get(row["id"]) != alias:
                        unverified_claims.add(alias)
                else:
                    if alias in reciprocal and reciprocal[alias] != row["id"]:
                        continue  # Only the common fixed record declares the target.
                    expanded.append(dict(row, id=alias, catalogue_target=row["id"]))
    by_id = {}
    for row in expanded:
        by_id.setdefault(row["id"], []).append(row)
    # One conflicting fixed card invalidates every alias it advertised, even
    # when the second card omits the aliases list.
    conflicts = {
        model for model, cards in by_id.items()
        if any(not _same_capabilities(card.get("capabilities"), cards[0].get("capabilities")) or
               card.get("deprecation") != cards[0].get("deprecation") for card in cards[1:])
    }
    selected, disabled = {}, []
    for model, duplicates in by_id.items():
        row, evidence = duplicates[0], lifecycle.get(model, {})
        targets = {item["catalogue_target"] for item in duplicates if item.get("catalogue_target")}
        target = next(iter(targets)) if len(targets) == 1 else None
        reason = None
        deprecation = None
        if row.get("deprecation"):
            try:
                parsed = datetime.fromisoformat(str(row["deprecation"]).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                deprecation = parsed.timestamp()
                if deprecation <= time.time():
                    reason = "account_deprecated"
            except (ValueError, TypeError, OverflowError):
                reason = "account_lifecycle_unverified"
        capabilities = row.get("capabilities") or {}
        if not isinstance(capabilities, dict):
            capabilities = {}
        if reason:
            pass
        elif len(targets) > 1 or model in conflicts or target in conflicts:
            reason = "conflicting_account_metadata"
        elif model in unverified_claims and evidence.get("alias") == model:
            reason = "conflicting_account_metadata"
        elif target in unverified_claims:
            reason = "ambiguous_target"
        elif capabilities.get("completion_chat") is not True:
            reason = "text_chat_not_supported"
        elif evidence.get("status") != "active":
            reason = "lifecycle_" + evidence.get("status", "unknown")
        else:
            # Reject chains before ranking so they cannot hide a verified version.
            reason = alias_target_error(model, target, lifecycle, policies)
            if reason is None and model not in policies:
                reason = "execution_policy_unverified"
        item = {"id": model, "label": row.get("name") or model,
                "enabled": reason is None, "reason": reason,
                "qualification": "source_only_not_live_qualified",
                "catalogue_target": target,
                "account_deprecation_at": deprecation,
                "public_status": evidence.get("status", "unknown"),
                "lifecycle_source": evidence.get("source"),
                "version_policy": "official_alias" if evidence.get("alias") == model else "versioned",
                "efforts": [effort for effort in policies.get(model, {}).get("efforts", ["default"])
                            if effort != "high" or capabilities.get("reasoning") is True]}
        if reason:
            disabled.append(item)
            continue
        family = evidence.get("family", model)
        rank = (item["version_policy"] == "official_alias",
                evidence.get("preferred_alias", False), evidence.get("release", 0))
        if family not in selected or rank > selected[family][0]:
            selected[family] = (rank, item)
    return [item for _, item in selected.values()] + disabled
