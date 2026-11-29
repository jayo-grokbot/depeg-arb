"""Automatic mapping maintenance against the local token table.

Auto-write CANONICAL only when identity is stable:
- chain + contract already in the table
- official CoinGecko / CoinMarketCap / CoinPaprika coin id
- same venue native instrument id already mapped (symbol rename)
- an explicit ticker allowlist entry (resolved onto an existing / CoinGecko-style id)
- otherwise, same normalized name/ticker AND a USD price within the depeg band
  (default 10%) of a reference mid/last already available for that canonical
  (`name_and_price_proximity`). If two canonicals share the name, auto-map only
  when exactly one also has a close price; otherwise review, never guess.
  No price on either side means this fallback is not used.

Everything else goes to the review queue and is never silently merged,
including unique-looking ticker collisions. Wrapped / bridged assets are
not auto-merged into the underlying. Tokenized equities need issuer + ISIN.
Dated futures never enter the table. This identity path does not admit volume.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from ..models import CanonicalInstrument, MappingConfidence, MappingRecord, MappingStatus, TokenStatus, VenueInstrument, is_table_market_type, jsonable
from .table import TokenTable, load_review_queue, save_review_queue
from .onchain_subset import ONCHAIN_VENUES


@dataclass
class UpdateProposal:
    new_canonicals: list[CanonicalInstrument] = field(default_factory=list)
    new_canonical_mappings: list[MappingRecord] = field(default_factory=list)
    delisted: list[MappingRecord] = field(default_factory=list)
    renames: list[dict[str, Any]] = field(default_factory=list)
    review_items: list[dict[str, Any]] = field(default_factory=list)
    unchanged: int = 0
    ignored_unmapped: int = 0  # listed but no identity hint — not queued
    name_and_price_proximity: int = 0  # auto-mapped by same name + close USD price

    def apply(self, table: TokenTable) -> TokenTable:
        for inst in self.new_canonicals:
            if inst.canonical_id not in table.canonical:
                table.canonical[inst.canonical_id] = inst
            else:
                # Fill missing identity fields, do not overwrite a richer row.
                existing = table.canonical[inst.canonical_id]
                if not existing.coingecko_id and inst.coingecko_id:
                    existing.coingecko_id = inst.coingecko_id
                if inst.contracts:
                    have = {(c.chain, c.address.lower()) for c in existing.contracts}
                    for c in inst.contracts:
                        if (c.chain, c.address.lower()) not in have:
                            existing.contracts.append(c)
        for rec in self.delisted:
            table.mappings[rec.key()] = rec
        for rec in self.new_canonical_mappings:
            table.mappings[rec.key()] = rec
        for item in self.renames:
            old_key = item.get("old_key")
            if old_key and old_key in table.mappings and old_key != item["new"].key():
                old = table.mappings[old_key]
                old.confidence = MappingConfidence.DELISTED
                old.status = MappingStatus.DELISTED
                old.evidence = list(old.evidence) + [f"renamed_to:{item['new'].venue_symbol}"]
                table.mappings[old_key] = old
            table.mappings[item["new"].key()] = item["new"]
        return table


def load_ticker_allowlist(path: str | Path | None, data: dict | None = None) -> dict[tuple[str, str, str], str]:
    raw = data
    if raw is None and path:
        p = Path(path)
        if p.exists():
            raw = json.loads(p.read_text(encoding="utf-8"))
    if not raw:
        return {}
    out: dict[tuple[str, str, str], str] = {}
    items = raw.get("items") if isinstance(raw, dict) else raw
    for item in items or []:
        out[(str(item["venue"]).lower(), str(item["venue_symbol"]), str(item["market_type"]))] = str(item["canonical_id"])
    return out


def propose_updates(
    table: TokenTable,
    listings: list[VenueInstrument],
    *,
    ticker_allowlist: Optional[dict[tuple[str, str, str], str]] = None,
    gecko_contract_index: Optional[dict[str, str]] = None,
    markets_meta: Optional[dict[str, dict[str, Any]]] = None,
    contracts_by_gecko: Optional[dict[str, list]] = None,
    price_threshold_bps: float = 1000.0,
) -> UpdateProposal:
    allow = ticker_allowlist or {}
    gecko_contract_index = gecko_contract_index or {}
    markets_meta = markets_meta or {}
    contracts_by_gecko = contracts_by_gecko or {}
    proposal = UpdateProposal()
    now = datetime.now(timezone.utc)
    pending_gecko: dict[str, CanonicalInstrument] = {}

    # Dated futures never enter (or stay active in) the table, even if listed.
    for rec in table.mappings.values():
        if is_table_market_type(rec.market_type):
            continue
        if rec.status in {MappingStatus.DELISTED, MappingStatus.INACTIVE}:
            continue
        gone = MappingRecord(
            venue=rec.venue,
            venue_symbol=rec.venue_symbol,
            market_type=rec.market_type,
            canonical_id=rec.canonical_id,
            confidence=rec.confidence,
            evidence=list(rec.evidence or []) + ["dated_future_excluded_from_table"],
            source="updater",
            updated_at=now,
            venue_instrument_id=rec.venue_instrument_id,
            quote=rec.quote,
            base_native=rec.base_native,
            status=MappingStatus.INACTIVE,
            chain=rec.chain,
            contract=rec.contract,
            pair_address=rec.pair_address,
            dex_id=rec.dex_id,
        )
        proposal.delisted.append(gone)

    listings = [i for i in listings if is_table_market_type(i.market_type)]

    listed_keys = {i.mapping_key() for i in listings}
    listed_by_native: dict[tuple[str, str], VenueInstrument] = {}
    for inst in listings:
        if inst.venue_instrument_id:
            listed_by_native[(inst.venue, inst.venue_instrument_id)] = inst

    listed_venues = {i.venue for i in listings}

    for key, rec in table.mappings.items():
        if rec.confidence != MappingConfidence.CANONICAL:
            continue
        if rec.status == MappingStatus.DELISTED:
            continue
        # Dated futures already handled above; do not also mark them delisted.
        if not is_table_market_type(rec.market_type):
            continue
        # Only mark delisted for venues we actually scanned.
        if rec.venue not in listed_venues:
            continue
        if key in listed_keys:
            continue
        if rec.venue_instrument_id and (rec.venue, rec.venue_instrument_id) in listed_by_native:
            continue
        gone = MappingRecord(
            venue=rec.venue,
            venue_symbol=rec.venue_symbol,
            market_type=rec.market_type,
            canonical_id=rec.canonical_id,
            confidence=MappingConfidence.DELISTED,
            evidence=list(rec.evidence) + ["not_in_latest_listings"],
            source="updater",
            updated_at=now,
            venue_instrument_id=rec.venue_instrument_id,
            quote=rec.quote,
            base_native=rec.base_native,
            status=MappingStatus.DELISTED,
            chain=rec.chain,
            contract=rec.contract,
            pair_address=rec.pair_address,
            dex_id=rec.dex_id,
        )
        proposal.delisted.append(gone)

    leftover: list[tuple[VenueInstrument, Optional[str], list[str], bool]] = []
    prices_by_canonical: dict[str, list[Decimal]] = {}
    for inst in listings:
        if inst.venue in ONCHAIN_VENUES:
            # Uniswap/Raydium never admit new canonicals; mappings are attached
            # later only for tokens already admitted on CEX/perp DEX.
            continue
        existing = table.mappings.get(inst.mapping_key())
        if existing and existing.confidence == MappingConfidence.CANONICAL and existing.status == MappingStatus.ACTIVE:
            proposal.unchanged += 1
            if inst.price_usd is not None:
                prices_by_canonical.setdefault(existing.canonical_id, []).append(inst.price_usd)
            continue

        if inst.venue_instrument_id:
            prev = table.by_venue_instrument_id(inst.venue, inst.venue_instrument_id)
            if prev and prev.venue_symbol != inst.venue_symbol:
                new = MappingRecord(
                    venue=inst.venue,
                    venue_symbol=inst.venue_symbol,
                    market_type=inst.market_type,
                    canonical_id=prev.canonical_id,
                    confidence=MappingConfidence.CANONICAL,
                    evidence=list(prev.evidence) + [f"renamed_from:{prev.venue_symbol}", "venue_instrument_id"],
                    source="updater",
                    updated_at=now,
                    venue_instrument_id=inst.venue_instrument_id,
                    quote=inst.quote_native,
                    base_native=inst.base_native,
                    status=MappingStatus.ACTIVE,
                    chain=inst.chain,
                    contract=inst.contract,
                    pair_address=inst.pair_address,
                    dex_id=inst.dex_id,
                )
                proposal.renames.append({"old_key": prev.key(), "new": new})
                if inst.price_usd is not None:
                    prices_by_canonical.setdefault(prev.canonical_id, []).append(inst.price_usd)
                continue

        resolved, evidence, auto = _resolve(table, inst, allow, gecko_contract_index, pending_gecko=pending_gecko, markets_meta=markets_meta)
        if auto and resolved:
            created = _maybe_create_canonical(
                table,
                inst,
                resolved,
                pending_gecko,
                markets_meta=markets_meta,
                contracts_by_gecko=contracts_by_gecko,
                now=now,
            )
            if created and all(c.canonical_id != created.canonical_id for c in proposal.new_canonicals):
                proposal.new_canonicals.append(created)
            proposal.new_canonical_mappings.append(
                _mapping_from_inst(inst, resolved, evidence, now)
            )
            if inst.price_usd is not None:
                prices_by_canonical.setdefault(resolved, []).append(inst.price_usd)
            continue
        leftover.append((inst, resolved, evidence, auto))

    catalog: list[CanonicalInstrument] = list(table.canonical.values())
    seen_cids = set(table.canonical)
    for c in list(proposal.new_canonicals) + list(pending_gecko.values()):
        if c.canonical_id not in seen_cids:
            catalog.append(c)
            seen_cids.add(c.canonical_id)

    still: list[tuple[VenueInstrument, Optional[str], list[str], bool]] = []
    for inst, resolved, evidence, auto in leftover:
        hit, ev, ok = resolve_name_and_price(
            inst,
            catalog,
            markets_meta=markets_meta,
            prices_by_canonical=prices_by_canonical,
            threshold_bps=price_threshold_bps,
        )
        if ok and hit:
            proposal.name_and_price_proximity += 1
            proposal.new_canonical_mappings.append(
                _mapping_from_inst(inst, hit, ev, now)
            )
            if inst.price_usd is not None:
                prices_by_canonical.setdefault(hit, []).append(inst.price_usd)
            continue
        if ev and ev != ["no_name_match"]:
            evidence = list(evidence or []) + ev
        still.append((inst, resolved, evidence, auto))

    for inst, resolved, evidence, auto in still:
        # Do not flood the review queue with the entire long-tail listing book.
        # Only enqueue items that already have an identity hint (including a
        # same-name candidate that failed the price check or was ambiguous).
        has_hint = bool(inst.chain and inst.contract) or bool(inst.coingecko_id) or bool(inst.isin or inst.equity_ticker)
        alias_hit = _alias_hint(table, inst)
        if alias_hit and not resolved:
            resolved = alias_hit
            evidence = list(evidence) + [f"alias_hint:{alias_hit}"]
            has_hint = True
        name_hint = any(
            str(x).startswith("name_hit:") or str(x).startswith("name_and_price_")
            for x in (evidence or [])
        )
        if name_hint:
            has_hint = True
        if not has_hint and not resolved:
            proposal.ignored_unmapped += 1
            continue
        proposal.review_items.append(
            {
                "venue": inst.venue,
                "venue_symbol": inst.venue_symbol,
                "market_type": inst.market_type.value,
                "base_native": inst.base_native,
                "quote_native": inst.quote_native,
                "venue_instrument_id": inst.venue_instrument_id,
                "chain": inst.chain,
                "contract": inst.contract,
                "suggested_canonical_id": resolved,
                "evidence": evidence,
                "confidence": "candidate",
                "reason": "uncertain_identity" if not auto else "needs_review",
            }
        )
    return proposal


def normalize_token_name(value: str | None) -> str:
    """Case-insensitive, trimmed name/ticker key. Internal whitespace collapsed."""
    return " ".join((value or "").strip().casefold().split())


def canonical_name_keys(tok: CanonicalInstrument) -> set[str]:
    keys = set()
    for raw in (
        tok.display_name,
        (tok.canonical_id or "").split(":")[-1],
        tok.coingecko_id,
        *(tok.aliases or []),
    ):
        n = normalize_token_name(str(raw) if raw is not None else "")
        if n:
            keys.add(n)
    return keys


def instrument_name_keys(inst: VenueInstrument) -> set[str]:
    keys = set()
    for raw in (inst.base_native, inst.equity_ticker):
        n = normalize_token_name(str(raw) if raw is not None else "")
        if n:
            keys.add(n)
    return keys


def names_match(inst: VenueInstrument, tok: CanonicalInstrument) -> bool:
    return bool(instrument_name_keys(inst) & canonical_name_keys(tok))


def prices_are_close(instrument_usd: Decimal, reference_usd: Decimal, threshold_bps: float = 1000.0) -> bool:
    """True when |inst - ref| / ref is strictly below the depeg threshold (default 10%)."""
    if instrument_usd is None or reference_usd is None:
        return False
    if instrument_usd <= 0 or reference_usd <= 0:
        return False
    dev = (instrument_usd - reference_usd).copy_abs() / reference_usd
    band = Decimal(str(threshold_bps)) / Decimal(10000)
    return dev < band


def _median_decimal(values: list[Decimal]) -> Optional[Decimal]:
    xs = [v for v in values if v is not None and v > 0]
    if not xs:
        return None
    xs.sort()
    n = len(xs)
    mid = n // 2
    if n % 2:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / Decimal(2)


def reference_price_usd(
    tok: CanonicalInstrument,
    *,
    markets_meta: Optional[dict[str, dict[str, Any]]] = None,
    venue_prices: Optional[list[Decimal]] = None,
) -> Optional[Decimal]:
    """Prefer the median of already-mapped venue USD prices; else official aggregate."""
    med = _median_decimal(list(venue_prices or []))
    if med is not None:
        return med
    gid = tok.coingecko_id or ""
    meta = (markets_meta or {}).get(gid) or {}
    raw = meta.get("current_price")
    if raw is None or raw == "":
        return None
    try:
        px = Decimal(str(raw))
    except Exception:
        return None
    return px if px > 0 else None


def resolve_name_and_price(
    inst: VenueInstrument,
    catalog: list[CanonicalInstrument],
    *,
    markets_meta: Optional[dict[str, dict[str, Any]]] = None,
    prices_by_canonical: Optional[dict[str, list[Decimal]]] = None,
    threshold_bps: float = 1000.0,
) -> tuple[Optional[str], list[str], bool]:
    """Auto-map when the normalized name matches and exactly one candidate is price-close.

    Does not create a new canonical. If no instrument or reference price is
    available, this fallback is not used.
    """
    name_hits = [c for c in catalog if names_match(inst, c)]
    if not name_hits:
        return None, ["no_name_match"], False
    inst_px = inst.price_usd
    close: list[tuple[CanonicalInstrument, Decimal]] = []
    evidence: list[str] = []
    prices_by_canonical = prices_by_canonical or {}
    for tok in name_hits:
        ref = reference_price_usd(
            tok,
            markets_meta=markets_meta,
            venue_prices=prices_by_canonical.get(tok.canonical_id) or [],
        )
        if inst_px is None or ref is None:
            evidence.append(f"name_hit:{tok.canonical_id}:no_price")
            continue
        if prices_are_close(inst_px, ref, threshold_bps):
            close.append((tok, ref))
            evidence.append(f"name_hit:{tok.canonical_id}:price_close:inst={inst_px}:ref={ref}")
        else:
            evidence.append(f"name_hit:{tok.canonical_id}:price_far:inst={inst_px}:ref={ref}")
    if len(close) == 1:
        tok, ref = close[0]
        ev = [
            "name_and_price_proximity",
            f"name={normalize_token_name(inst.base_native)}",
            f"canonical={tok.canonical_id}",
            f"instrument_usd={inst_px}",
            f"reference_usd={ref}",
            f"threshold_bps={threshold_bps}",
        ]
        return tok.canonical_id, ev, True
    if len(name_hits) > 1 or len(close) > 1:
        evidence.append("name_and_price_ambiguous")
    else:
        evidence.append("name_and_price_not_close")
    suggested = close[0][0].canonical_id if len(close) == 1 else (name_hits[0].canonical_id if len(name_hits) == 1 else None)
    return suggested, evidence, False


def _mapping_from_inst(inst: VenueInstrument, canonical_id: str, evidence: list[str], now: datetime) -> MappingRecord:
    return MappingRecord(
        venue=inst.venue,
        venue_symbol=inst.venue_symbol,
        market_type=inst.market_type,
        canonical_id=canonical_id,
        confidence=MappingConfidence.CANONICAL,
        evidence=evidence,
        source="updater",
        updated_at=now,
        venue_instrument_id=inst.venue_instrument_id,
        quote=inst.quote_native,
        base_native=inst.base_native,
        status=MappingStatus.ACTIVE,
        chain=inst.chain,
        contract=inst.contract,
        pair_address=inst.pair_address,
        dex_id=inst.dex_id,
    )




def _alias_hint(table: TokenTable, inst: VenueInstrument) -> Optional[str]:
    """Weak hint only: base ticker equals a single canonical's alias. Never auto-maps."""
    base = (inst.base_native or "").upper()
    if not base:
        return None
    hits = []
    for c in table.canonical.values():
        aliases = {c.canonical_id.split(":")[-1].upper(), *(a.upper() for a in c.aliases)}
        if base in aliases:
            hits.append(c.canonical_id)
    if len(hits) == 1:
        return hits[0]
    return None


def _canonical_id_for_gecko(gecko_id: str) -> str:
    # Stable, unique, and not a raw ticker (avoids merging different assets that share a symbol).
    slug = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in (gecko_id or "").strip().lower())
    slug = slug.strip("-") or "unknown"
    return f"asset:{slug}"


def _maybe_create_canonical(
    table: TokenTable,
    inst: VenueInstrument,
    canonical_id: str,
    pending_gecko: dict[str, CanonicalInstrument],
    *,
    markets_meta: dict[str, dict[str, Any]],
    contracts_by_gecko: dict[str, list],
    now: datetime,
) -> Optional[CanonicalInstrument]:
    if canonical_id in table.canonical:
        return None
    gecko_id = inst.coingecko_id
    if gecko_id and gecko_id in pending_gecko:
        return None
    if any(c.canonical_id == canonical_id for c in pending_gecko.values()):
        return None
    meta = (markets_meta or {}).get(gecko_id or "") or {}
    symbol = str(meta.get("symbol") or inst.base_native or "").upper()
    name = str(meta.get("name") or symbol or canonical_id)
    aliases = [symbol] if symbol else []
    from ..models import ContractId

    contracts = list(contracts_by_gecko.get(gecko_id or "") or [])
    if inst.chain and inst.contract:
        contracts = list(contracts) + [ContractId(chain=inst.chain, address=inst.contract)]
    created = CanonicalInstrument(
        canonical_id=canonical_id,
        display_name=name,
        kind="crypto_asset",
        coingecko_id=gecko_id,
        aliases=aliases,
        contracts=contracts,
        status=TokenStatus.REVIEW,
        updated_at=now,
        volume_note="provisional_pending_30d_volume",
    )
    if gecko_id:
        pending_gecko[gecko_id] = created
    return created


def resolve_allowlist_canonical(
    cid: str,
    table: TokenTable,
    *,
    markets_meta: Optional[dict[str, dict[str, Any]]] = None,
    pending_gecko: Optional[dict[str, CanonicalInstrument]] = None,
) -> Optional[str]:
    """Map a seed allowlist id (asset:btc) onto an existing or CoinGecko-style canonical.

    If the listed canonical already exists, keep it. Otherwise, when the suffix
    uniquely matches a table alias or a CoinGecko markets symbol, return
    asset:{coingecko_id} (or the existing row's id). Ambiguous symbols are not
    resolved — the caller leaves the row in review.
    """
    if not cid:
        return None
    if cid in table.canonical:
        return cid
    pending_gecko = pending_gecko or {}
    if any(c.canonical_id == cid for c in pending_gecko.values()):
        return cid
    suffix = cid.split(":")[-1].strip().lower()
    if not suffix:
        return None
    hits: list[str] = []
    for c in list(table.canonical.values()) + list(pending_gecko.values()):
        aliases = {c.canonical_id.split(":")[-1].lower(), *(a.lower() for a in (c.aliases or []))}
        if c.coingecko_id:
            aliases.add(c.coingecko_id.lower())
        if suffix in aliases:
            hits.append(c.canonical_id)
    uniq = list(dict.fromkeys(hits))
    if len(uniq) == 1:
        return uniq[0]
    gecko_hits: list[str] = []
    for gid, meta in (markets_meta or {}).items():
        if str(meta.get("symbol") or "").strip().lower() == suffix:
            gecko_hits.append(gid)
        if str(gid).strip().lower() == suffix:
            gecko_hits.append(gid)
    gecko_hits = list(dict.fromkeys(gecko_hits))
    if len(gecko_hits) == 1:
        gid = gecko_hits[0]
        for c in list(table.canonical.values()) + list(pending_gecko.values()):
            if c.coingecko_id == gid:
                return c.canonical_id
        return _canonical_id_for_gecko(gid)
    return None


def _resolve(
    table: TokenTable,
    inst: VenueInstrument,
    allow: dict[tuple[str, str, str], str],
    gecko_contract_index: dict[str, str],
    *,
    pending_gecko: Optional[dict[str, CanonicalInstrument]] = None,
    markets_meta: Optional[dict[str, dict[str, Any]]] = None,
) -> tuple[Optional[str], list[str], bool]:
    from ..models import normalize_address, normalize_chain

    evidence: list[str] = []
    pending_gecko = pending_gecko or {}

    if inst.chain and inst.contract:
        hit = table.by_contract(inst.chain, inst.contract)
        if hit:
            evidence.append(f"contract:{inst.chain}:{inst.contract}")
            return hit.canonical_id, evidence, True

    if inst.coingecko_id:
        hit = table.by_coingecko_id(inst.coingecko_id) or pending_gecko.get(inst.coingecko_id)
        if hit:
            evidence.append(f"coingecko_id:{inst.coingecko_id}")
            if getattr(inst, "identity_source", None):
                evidence.append(f"identity_source:{inst.identity_source}")
            return hit.canonical_id, evidence, True
        # High-confidence identity (official CoinGecko id) that is not yet in the table:
        # create a new canonical rather than leaving the listing as a silent hole.
        cid = _canonical_id_for_gecko(inst.coingecko_id)
        evidence.append(f"coingecko_id:{inst.coingecko_id}")
        evidence.append("new_canonical_from_coingecko_id")
        if getattr(inst, "identity_source", None):
            evidence.append(f"identity_source:{inst.identity_source}")
        return cid, evidence, True

    if inst.chain and inst.contract:
        gkey = f"{normalize_chain(inst.chain)}:{normalize_address(inst.chain, inst.contract)}"
        gecko_id = gecko_contract_index.get(gkey)
        if gecko_id:
            inst.coingecko_id = inst.coingecko_id or gecko_id
            hit = table.by_coingecko_id(gecko_id) or pending_gecko.get(gecko_id)
            if hit:
                evidence.append(f"coingecko_contract:{gkey}->{gecko_id}")
                return hit.canonical_id, evidence, True
            cid = _canonical_id_for_gecko(gecko_id)
            evidence.append(f"coingecko_contract:{gkey}->{gecko_id}")
            evidence.append("new_canonical_from_coingecko_contract")
            return cid, evidence, True

    allow_key = (inst.venue.lower(), inst.venue_symbol, inst.market_type.value)
    if allow_key in allow:
        cid = allow[allow_key]
        mapped = resolve_allowlist_canonical(cid, table, markets_meta=markets_meta, pending_gecko=pending_gecko)
        if mapped:
            if inst.coingecko_id is None:
                tok = table.canonical.get(mapped) or next((c for c in pending_gecko.values() if c.canonical_id == mapped), None)
                if tok and tok.coingecko_id:
                    inst.coingecko_id = tok.coingecko_id
                elif mapped.startswith("asset:") and markets_meta:
                    slug = mapped.split(":", 1)[-1]
                    if slug in markets_meta:
                        inst.coingecko_id = slug
            evidence.append("ticker_allowlist")
            if mapped != cid:
                evidence.append(f"ticker_allowlist_resolved:{cid}->{mapped}")
            return mapped, evidence, True
        evidence.append("ticker_allowlist_unknown_canonical")
        return cid, evidence, False

    # Also accept allowlist hits on venue_instrument_id as the "symbol".
    if inst.venue_instrument_id:
        alt = (inst.venue.lower(), inst.venue_instrument_id, inst.market_type.value)
        if alt in allow:
            mapped = resolve_allowlist_canonical(allow[alt], table, markets_meta=markets_meta, pending_gecko=pending_gecko)
            if mapped:
                evidence.append("ticker_allowlist_native_id")
                if mapped != allow[alt]:
                    evidence.append(f"ticker_allowlist_resolved:{allow[alt]}->{mapped}")
                return mapped, evidence, True

    if inst.isin or inst.equity_ticker:
        for c in table.canonical.values():
            if c.kind != "tokenized_equity":
                continue
            if inst.issuer and c.issuer and inst.issuer != c.issuer:
                continue
            if inst.isin and c.isin and inst.isin == c.isin and inst.issuer and c.issuer == inst.issuer:
                evidence.append(f"isin+issuer:{inst.isin}:{inst.issuer}")
                return c.canonical_id, evidence, True
        evidence.append("equity_needs_issuer_and_isin_review")
        return None, evidence, False

    evidence.append("no_stable_id")
    return None, evidence, False


def apply_and_write(
    table: TokenTable,
    proposal: UpdateProposal,
    review_path,
    *,
    dry_run: bool = False,
) -> tuple[TokenTable, dict[str, Any]]:
    if dry_run:
        queue = load_review_queue(review_path)
        return table, queue
    table = proposal.apply(table)
    queue = load_review_queue(review_path)
    existing = {(i.get("venue"), i.get("venue_symbol"), i.get("market_type")) for i in queue.get("items") or []}
    items = list(queue.get("items") or [])
    for item in proposal.review_items:
        key = (item["venue"], item["venue_symbol"], item["market_type"])
        if key not in existing:
            items.append(item)
            existing.add(key)
    queue["items"] = items
    save_review_queue(review_path, queue)
    table.save()
    return table, queue


def proposal_summary(proposal: UpdateProposal) -> dict[str, Any]:
    return {
        "new_canonical": len(proposal.new_canonicals),
        "new_mappings": len(proposal.new_canonical_mappings),
        "delisted": len(proposal.delisted),
        "renames": len(proposal.renames),
        "review": len(proposal.review_items),
        "unchanged": proposal.unchanged,
        "ignored_unmapped": proposal.ignored_unmapped,
        "name_and_price_proximity": proposal.name_and_price_proximity,
        "new_canonicals": [jsonable(c) for c in proposal.new_canonicals],
        "new_canonical_mappings": [jsonable(m) for m in proposal.new_canonical_mappings],
        "delisted_mappings": [jsonable(m) for m in proposal.delisted],
        "renames": [{"old_key": r["old_key"], "new": jsonable(r["new"])} for r in proposal.renames],
        "review_items": proposal.review_items,
    }
