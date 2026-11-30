"""Automatic mapping maintenance against the local token table.

Auto-write CANONICAL only when identity is stable:
- chain + contract already in the table
- official CoinGecko / CoinMarketCap / CoinPaprika coin id
- an explicit ticker allowlist entry (resolved onto an existing / CoinGecko-style id)
- tokenized equities with issuer + ISIN
- otherwise, leftover listings are compared by product-line-restored
  underlying ticker and official venue USD price (`name_and_price_proximity`).
  Prefix/suffix restore is per product line (rStocks, xStocks, bStocks,
  Reality, trailing-X / Gate-G, *STOCK), not a global strip, so spots,
  tokenized stocks, perps, and on-chain listings of the same underlying can
  group when the restored names match and every official USD price is
  strictly within 5% (500 bps) of the group median. If exactly one existing
  canonical already matches that underlying and its mapped-venue official
  median is within 5%, leftovers attach to it (including `asset:` rows) and
  no new `listed:` id is created. If several existing wrappers match and
  their prices also sit in the same 5% band, they are merged onto one
  winner (volume-admitted first, then most mapped venues). A new
  `listed:{normalized_u}` is created only when no existing canonical
  matches and at least two leftover CEX/perp venues form one tight cluster.
  A single-venue leftover cannot create a `listed:` token by itself, but it
  may attach to an existing match or join a multi-venue cluster. Same
  restored U that splits into two or more 2-venue price clusters goes to
  review. On-chain venues never create a new canonical here; they may only
  attach to a CEX/perp-established one. Unpriced listings cannot join an
  auto group. USDT/USDC/USD are treated as USD. Prices must be official
  venue last/mark, never CoinGecko or CoinPaprika. Leverage / 1000x /
  TQQQ-style products are not stripped to an unlevered underlying.

Everything else is a review *candidate* and is never silently merged,
including unique-looking ticker collisions. A candidate enters
``data/review_queue.json`` only if that listing also clears the same
CEX/perp admission floor: official 30-day arithmetic mean daily USD
volume, missing days omitted not zeroed, strictly greater than $500,000
(``pair_average_usd`` / ``complete_window``). Below-floor, no-history,
or blocked uncertain-identity listings are dropped from review (counted
as ``review_dropped_volume``); they are not queued and are not mapped.
Listings with no identity hint stay ``ignored_unmapped`` and are never
queued, even if volume is high. Dated futures never enter the table.
Identity matching itself does not admit volume; mapped instruments still
go through the later per-pair 30-day filter, and review uses that same
metric before anything is written to the queue.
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
from .product_line import (
    normalize_token_name,
    restore_canonical_keys,
    restore_instrument,
    ticker_like_text,
)

# Name+price identity fallback. Distinct from depeg.default_threshold_bps (10% alerts).
DEFAULT_NAME_PRICE_THRESHOLD_BPS = 500.0  # 5%, strictly below the group median
LISTED_CANONICAL_PREFIX = "listed:"
VENUE_USD_QUOTES = frozenset({"USD", "USDT", "USDC"})


@dataclass
class UpdateProposal:
    new_canonicals: list[CanonicalInstrument] = field(default_factory=list)
    new_canonical_mappings: list[MappingRecord] = field(default_factory=list)
    delisted: list[MappingRecord] = field(default_factory=list)
    review_items: list[dict[str, Any]] = field(default_factory=list)
    unchanged: int = 0
    ignored_unmapped: int = 0  # listed but no identity hint — not queued
    review_dropped_volume: int = 0  # identity-uncertain but below floor / no history / blocked
    review_dropped_items: list[dict[str, Any]] = field(default_factory=list)
    name_and_price_proximity: int = 0  # auto-mapped by restored name + close USD price
    canonical_merges: list[dict[str, Any]] = field(default_factory=list)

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
        for merge in self.canonical_merges:
            winner = table.canonical.get(str(merge.get("winner") or ""))
            if not winner:
                continue
            for loser_id in merge.get("losers") or []:
                loser = table.canonical.get(str(loser_id))
                if not loser:
                    continue
                _absorb_canonical_aliases(winner, loser)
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
    price_threshold_bps: float = DEFAULT_NAME_PRICE_THRESHOLD_BPS,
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
    mapped_listings: dict[str, list[VenueInstrument]] = {}

    def _collect_mapped(cid: str, inst: VenueInstrument) -> None:
        mapped_listings.setdefault(cid, []).append(inst)
        px = official_venue_usd_price(inst)
        if px is not None:
            prices_by_canonical.setdefault(cid, []).append(px)

    for inst in listings:
        existing = table.mappings.get(inst.mapping_key())
        if inst.venue in ONCHAIN_VENUES:
            # On-chain venues never create / admit a new canonical on this path.
            # Already-mapped rows still contribute official prices; unmapped
            # rows may later attach to a CEX/perp-established canonical.
            if existing and existing.confidence == MappingConfidence.CANONICAL and existing.status == MappingStatus.ACTIVE:
                proposal.unchanged += 1
                _collect_mapped(existing.canonical_id, inst)
                continue
            leftover.append((inst, None, ["onchain_attach_only"], False))
            continue
        if existing and existing.confidence == MappingConfidence.CANONICAL and existing.status == MappingStatus.ACTIVE:
            proposal.unchanged += 1
            _collect_mapped(existing.canonical_id, inst)
            continue

        # A previously delisted row whose exact listing key is still on the
        # venue is re-processed as a current listing. Do not treat a
        # same-venue instrument id on another symbol/market as a rename.
        if existing and existing.status == MappingStatus.DELISTED:
            if existing.canonical_id and (
                existing.canonical_id in table.canonical or existing.canonical_id in pending_gecko
            ):
                evidence = list(existing.evidence or []) + ["relisted_in_latest_listings"]
                proposal.new_canonical_mappings.append(
                    _mapping_from_inst(inst, existing.canonical_id, evidence, now)
                )
                _collect_mapped(existing.canonical_id, inst)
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
            _collect_mapped(resolved, inst)
            continue
        leftover.append((inst, resolved, evidence, auto))

    still = apply_name_and_price_fallback(
        leftover,
        proposal,
        table=table,
        threshold_bps=price_threshold_bps,
        now=now,
        prices_by_canonical=prices_by_canonical,
        mapped_listings=mapped_listings,
    )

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


def prices_are_close(instrument_usd: Decimal, reference_usd: Decimal, threshold_bps: float = DEFAULT_NAME_PRICE_THRESHOLD_BPS) -> bool:
    """True when |inst - ref| / ref is strictly below the band (default 5% = 500 bps)."""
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


def official_venue_usd_price(inst: VenueInstrument) -> Optional[Decimal]:
    """Official venue USD last/mark already on the listing, if usable.

    Only USDT, USDC, and USD quotes are treated as USD. CoinGecko / CoinPaprika
    prices must not be written onto `price_usd` for this fallback.
    """
    px = getattr(inst, "price_usd", None)
    if px is None or px <= 0:
        return None
    quote = (inst.quote_native or "").upper()
    if quote not in VENUE_USD_QUOTES:
        return None
    return px


def listed_canonical_id(name_key: str) -> str:
    """Stable id for a venue-name cluster. Never `asset:{coingecko_id}` or a raw ticker."""
    slug = normalize_token_name(name_key)
    slug = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in slug)
    slug = "-".join(part for part in slug.replace("_", "-").split("-") if part) or "unknown"
    return f"{LISTED_CANONICAL_PREFIX}{slug}"


def cluster_priced_by_median_band(
    rows: list[tuple[VenueInstrument, Decimal]],
    threshold_bps: float = DEFAULT_NAME_PRICE_THRESHOLD_BPS,
) -> list[list[tuple[VenueInstrument, Decimal]]]:
    """Split sorted prices into contiguous groups tight around each group's median.

    A candidate set is tight when every price satisfies
    `|p - median| / median < threshold` (default 5%). Listings are sorted by
    price and the next point starts a new cluster when adding it would break
    tightness.
    """
    ordered = sorted(rows, key=lambda item: item[1])
    clusters: list[list[tuple[VenueInstrument, Decimal]]] = []
    current: list[tuple[VenueInstrument, Decimal]] = []
    for item in ordered:
        candidate = current + [item]
        prices = [px for _, px in candidate]
        med = _median_decimal(prices)
        if current and (med is None or any(not prices_are_close(px, med, threshold_bps) for px in prices)):
            clusters.append(current)
            current = [item]
        else:
            current = candidate
    if current:
        clusters.append(current)
    return clusters


def _venues_of(rows: list[tuple[VenueInstrument, Decimal]] | list[VenueInstrument]) -> set[str]:
    out: set[str] = set()
    for item in rows:
        inst = item[0] if isinstance(item, tuple) else item
        if inst.venue:
            out.add(inst.venue.lower())
    return out


def _preferred_display_name(members: list[VenueInstrument], name_key: str) -> str:
    # Prefer the restored underlying ticker (AAPL) over a product-line raw code.
    u = (name_key or "").strip()
    if u:
        return u.upper()
    counts: dict[str, int] = {}
    for inst in members:
        raw = (inst.base_native or "").strip() or (inst.equity_ticker or "").strip()
        if raw:
            counts[raw] = counts.get(raw, 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return "UNKNOWN"


def _listed_canonical(
    canonical_id: str,
    members: list[VenueInstrument],
    name_key: str,
    now: datetime,
) -> CanonicalInstrument:
    display = _preferred_display_name(members, name_key)
    aliases = []
    if display:
        aliases.append(display)
    for inst in members:
        for raw in (inst.base_native, inst.equity_ticker):
            if raw and raw not in aliases:
                aliases.append(raw)
    return CanonicalInstrument(
        canonical_id=canonical_id,
        display_name=display,
        kind="crypto_asset",
        coingecko_id=None,
        aliases=aliases,
        status=TokenStatus.REVIEW,
        updated_at=now,
        volume_note="provisional_pending_30d_volume",
    )


def _is_cex_perp_venue(venue: str | None) -> bool:
    return bool(venue) and venue.lower() not in ONCHAIN_VENUES


def _cex_venues_of(rows: list[tuple[VenueInstrument, Decimal]] | list[VenueInstrument]) -> set[str]:
    out: set[str] = set()
    for item in rows:
        inst = item[0] if isinstance(item, tuple) else item
        if _is_cex_perp_venue(inst.venue):
            out.add(inst.venue.lower())
    return out


def _is_volume_admitted(tok: CanonicalInstrument) -> bool:
    if tok.status in {TokenStatus.BELOW_VOLUME_FLOOR, TokenStatus.REVIEW, TokenStatus.INACTIVE}:
        return False
    if tok.status != TokenStatus.ACTIVE:
        return False
    vol = tok.volume_30d_avg_usd
    return vol is not None and vol > 0


def _mapped_venue_count(table: TokenTable, proposal: UpdateProposal, canonical_id: str) -> int:
    venues: set[str] = set()
    for rec in table.mappings.values():
        if rec.canonical_id == canonical_id and rec.status == MappingStatus.ACTIVE and rec.confidence == MappingConfidence.CANONICAL:
            if rec.venue:
                venues.add(rec.venue.lower())
    for rec in proposal.new_canonical_mappings:
        if rec.canonical_id == canonical_id and rec.status == MappingStatus.ACTIVE:
            if rec.venue:
                venues.add(rec.venue.lower())
    return len(venues)


def _pick_merge_winner(
    candidates: list[CanonicalInstrument],
    table: TokenTable,
    proposal: UpdateProposal,
) -> CanonicalInstrument:
    def key(tok: CanonicalInstrument):
        return (
            0 if _is_volume_admitted(tok) else 1,
            -_mapped_venue_count(table, proposal, tok.canonical_id),
            0 if tok.coingecko_id else 1,
            0 if (tok.canonical_id or "").startswith("asset:") else 1,
            tok.canonical_id,
        )
    return sorted(candidates, key=key)[0]


def _absorb_canonical_aliases(winner: CanonicalInstrument, loser: CanonicalInstrument) -> None:
    have = {a for a in (winner.aliases or [])}
    def add(raw: str | None) -> None:
        s = (raw or "").strip()
        if s and s not in have and s != winner.canonical_id:
            winner.aliases = list(winner.aliases or []) + [s]
            have.add(s)
    for a in loser.aliases or []:
        add(a)
    add(loser.equity_ticker)
    if ticker_like_text(loser.display_name):
        add(loser.display_name)
    suffix = (loser.canonical_id or "").split(":")[-1]
    if ticker_like_text(suffix):
        add(suffix.upper() if suffix.islower() and suffix.isalpha() else suffix)
    if not winner.equity_ticker and loser.equity_ticker:
        winner.equity_ticker = loser.equity_ticker


def _existing_canonicals(table: TokenTable, proposal: UpdateProposal) -> list[CanonicalInstrument]:
    seen: set[str] = set()
    out: list[CanonicalInstrument] = []
    for tok in list(table.canonical.values()) + list(proposal.new_canonicals):
        if not tok.canonical_id or tok.canonical_id in seen:
            continue
        seen.add(tok.canonical_id)
        out.append(tok)
    return out


def _canonical_restored_keys(
    tok: CanonicalInstrument,
    mapped_listings: dict[str, list[VenueInstrument]],
) -> set[str]:
    bases: list[tuple[str | None, str | None]] = []
    for inst in mapped_listings.get(tok.canonical_id) or []:
        bases.append((inst.base_native, inst.venue, inst.market_type))
        if inst.equity_ticker:
            bases.append((inst.equity_ticker, inst.venue, inst.market_type))
    suffix = (tok.canonical_id or "").split(":")[-1]
    return restore_canonical_keys(
        list(tok.aliases or []),
        equity_ticker=tok.equity_ticker,
        display_name=tok.display_name,
        canonical_suffix=suffix,
        mapped_bases=bases,
    )


def _mapping_from_record(rec: MappingRecord, canonical_id: str, evidence: list[str], now: datetime) -> MappingRecord:
    return MappingRecord(
        venue=rec.venue,
        venue_symbol=rec.venue_symbol,
        market_type=rec.market_type,
        canonical_id=canonical_id,
        confidence=MappingConfidence.CANONICAL,
        evidence=list(evidence or []),
        source="updater",
        updated_at=now,
        venue_instrument_id=rec.venue_instrument_id,
        quote=rec.quote,
        base_native=rec.base_native,
        status=MappingStatus.ACTIVE,
        chain=rec.chain,
        contract=rec.contract,
        pair_address=rec.pair_address,
        dex_id=rec.dex_id,
    )


def apply_name_and_price_fallback(
    leftover: list[tuple[VenueInstrument, Optional[str], list[str], bool]],
    proposal: UpdateProposal,
    *,
    table: TokenTable,
    threshold_bps: float = DEFAULT_NAME_PRICE_THRESHOLD_BPS,
    now: Optional[datetime] = None,
    prices_by_canonical: Optional[dict[str, list[Decimal]]] = None,
    mapped_listings: Optional[dict[str, list[VenueInstrument]]] = None,
) -> list[tuple[VenueInstrument, Optional[str], list[str], bool]]:
    """Group leftovers by product-line-restored U and official venue USD prices.

    May attach to an existing canonical (including `asset:` rows) when the
    restored name and 5% official-price test pass, merge several matching
    wrappers onto one winner, or create `listed:{u}` when no existing row
    matches and at least two CEX/perp venues form one tight cluster.
    """
    now = now or datetime.now(timezone.utc)
    prices_by_canonical = prices_by_canonical or {}
    mapped_listings = mapped_listings or {}
    if not leftover:
        return []

    leftover_meta = {id(inst): (resolved, list(evidence or []), auto) for inst, resolved, evidence, auto in leftover}
    leftovers = [item[0] for item in leftover]
    restored_of: dict[int, object] = {}
    by_u: dict[str, list[VenueInstrument]] = {}
    for inst in leftovers:
        restored = restore_instrument(inst)
        restored_of[id(inst)] = restored
        if not restored.primary and not restored.candidates:
            continue
        for key in restored.candidates:
            by_u.setdefault(key, []).append(inst)

    existing_rows = _existing_canonicals(table, proposal)
    keys_of: dict[str, set[str]] = {tok.canonical_id: _canonical_restored_keys(tok, mapped_listings) for tok in existing_rows}

    auto_by_inst: dict[int, list[str]] = {}
    review_by_inst: dict[int, list[str]] = {}
    auto_members: dict[str, list[VenueInstrument]] = {}
    auto_meta: dict[str, tuple[str, Decimal, float, str]] = {}  # cid -> (u, median, threshold, how)
    planned_merges: list[dict[str, Any]] = []
    remap_records: list[MappingRecord] = []

    def mark_review(inst: VenueInstrument, *tags: str) -> None:
        review_by_inst.setdefault(id(inst), []).extend(tags)

    def mark_auto(inst: VenueInstrument, cid: str) -> None:
        auto_by_inst.setdefault(id(inst), []).append(cid)

    def inst_allows_u(inst: VenueInstrument, u: str) -> bool:
        restored = restored_of.get(id(inst))
        if restored is None or u not in restored.candidates:
            return False
        # Very short leftover of a leading-X strip (XV→V): only use this U when
        # it is the listing's primary, or a unique price confirm happens later
        # against others that have U as primary / an existing canonical.
        if restored.short_risky and u != restored.primary and len(u) <= 1:
            return restored.confident_for(u)
        return True

    def unique_group(insts: list[VenueInstrument]) -> list[VenueInstrument]:
        out: list[VenueInstrument] = []
        seen: set[int] = set()
        for inst in insts:
            if id(inst) in seen:
                continue
            seen.add(id(inst))
            out.append(inst)
        return out

    def existing_for_u(u: str) -> list[CanonicalInstrument]:
        return [tok for tok in existing_rows if u in (keys_of.get(tok.canonical_id) or ())]

    def official_med(cid: str) -> Optional[Decimal]:
        return _median_decimal(list(prices_by_canonical.get(cid) or []))

    for u in sorted(by_u, key=lambda x: (len(x), x)):
        group = unique_group([inst for inst in by_u[u] if inst_allows_u(inst, u)])
        # Include short_risky listings only if some other member has U as primary
        # or an existing canonical already uses U — that is the unique confirm path.
        has_primary = any((restored_of[id(i)].primary == u) for i in group if restored_of.get(id(i)))
        existing = existing_for_u(u)
        if not has_primary and not existing:
            # Drop short-risky-only members that reached this U only via optional strip
            # when nobody's primary is U and no canonical owns U.
            trimmed = []
            for inst in group:
                restored = restored_of[id(inst)]
                if restored.short_risky and u != restored.primary and len(u) <= 1:
                    continue
                trimmed.append(inst)
            group = trimmed
        if not group:
            continue
        group = [
            inst
            for inst in group
            if id(inst) not in auto_by_inst
            and "name_and_price_ambiguous" not in (review_by_inst.get(id(inst)) or [])
        ]
        if not group:
            continue

        priced: list[tuple[VenueInstrument, Decimal]] = []
        unpriced: list[VenueInstrument] = []
        for inst in group:
            px = official_venue_usd_price(inst)
            if px is None:
                unpriced.append(inst)
            else:
                priced.append((inst, px))
        clusters = cluster_priced_by_median_band(priced, threshold_bps) if priced else []
        eligible = [c for c in clusters if len(_cex_venues_of(c)) >= 2]
        cross_cex = len(_cex_venues_of(group)) >= 2

        if len(eligible) >= 2:
            for inst in group:
                mark_review(inst, "name_and_price_ambiguous", f"name_cluster:{u}")
            continue

        # Existing wrappers matching U, with official mapped-venue medians.
        existing_priced: list[tuple[CanonicalInstrument, Decimal]] = []
        existing_unpriced: list[CanonicalInstrument] = []
        for tok in existing:
            med = official_med(tok.canonical_id)
            if med is None:
                existing_unpriced.append(tok)
            else:
                existing_priced.append((tok, med))

        merge_winner: Optional[CanonicalInstrument] = None
        merge_losers: list[CanonicalInstrument] = []
        if len(existing_priced) >= 2:
            meds = [m for _, m in existing_priced]
            wrappers_tight = True
            wrap_med = _median_decimal(meds)
            if wrap_med is None:
                wrappers_tight = False
            else:
                wrappers_tight = all(prices_are_close(m, wrap_med, threshold_bps) for m in meds)
            if wrappers_tight:
                merge_winner = _pick_merge_winner([t for t, _ in existing_priced], table, proposal)
                merge_losers = [t for t, _ in existing_priced if t.canonical_id != merge_winner.canonical_id]
            else:
                # Several existing wrappers match U but disagree on price.
                for inst in group:
                    mark_review(inst, "name_and_price_ambiguous", f"name_cluster:{u}", "existing_wrappers_price_split")
                continue

        close_existing: list[tuple[CanonicalInstrument, Decimal]] = []
        leftover_ref: Optional[Decimal] = None
        chosen: Optional[list[tuple[VenueInstrument, Decimal]]] = eligible[0] if len(eligible) == 1 else None
        if chosen is None and len(clusters) == 1:
            chosen = clusters[0]  # may be a single-venue leftover cluster
        elif chosen is None and len(clusters) > 1:
            # Multiple leftover price clusters, at most one is 2-venue eligible
            # (eligible>=2 already reviewed). Attach only the cluster that sits
            # in the existing median band; the others go to review.
            chosen = None

        if chosen:
            leftover_ref = _median_decimal([px for _, px in chosen])

        # Compare leftover cluster (or each leftover cluster) to existing medians.
        target_med_source: Optional[Decimal] = None
        if merge_winner is not None:
            target_med_source = official_med(merge_winner.canonical_id) or leftover_ref
        elif len(existing_priced) == 1:
            target_med_source = existing_priced[0][1]

        def cluster_close_to(existing_med: Decimal, cluster: list[tuple[VenueInstrument, Decimal]]) -> bool:
            cmed = _median_decimal([px for _, px in cluster])
            return cmed is not None and prices_are_close(cmed, existing_med, threshold_bps)

        attach_to: Optional[CanonicalInstrument] = None
        attach_cluster: Optional[list[tuple[VenueInstrument, Decimal]]] = None

        if target_med_source is not None:
            if chosen is not None and cluster_close_to(target_med_source, chosen):
                attach_cluster = chosen
                attach_to = merge_winner or (existing_priced[0][0] if existing_priced else None)
            elif chosen is None and clusters:
                close_clusters = [c for c in clusters if cluster_close_to(target_med_source, c)]
                if len(close_clusters) == 1:
                    attach_cluster = close_clusters[0]
                    attach_to = merge_winner or (existing_priced[0][0] if existing_priced else None)
                    for c in clusters:
                        if c is not attach_cluster:
                            cmed = _median_decimal([px for _, px in c])
                            for inst, px in c:
                                mark_review(inst, "name_and_price_outside_band", f"name_cluster:{u}", f"instrument_usd={px}", f"reference_usd={target_med_source}")
                elif len(close_clusters) > 1:
                    for inst in group:
                        mark_review(inst, "name_and_price_ambiguous", f"name_cluster:{u}")
                    continue
                else:
                    for inst, px in priced:
                        mark_review(inst, "name_and_price_not_close", f"name_cluster:{u}", f"instrument_usd={px}", f"reference_usd={target_med_source}")
                    for inst in unpriced:
                        mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}")
                    continue
            elif chosen is not None and not cluster_close_to(target_med_source, chosen):
                # Leftover tight cluster (or single-venue cluster) not within 5% of existing.
                # Do not create a competing listed:{u}.
                for inst, px in (chosen or []):
                    mark_review(inst, "name_and_price_not_close", f"name_cluster:{u}", f"instrument_usd={px}", f"reference_usd={target_med_source}")
                for inst in unpriced:
                    mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}")
                # leftover priced outside chosen already handled if we had eligible
                continue
            elif not priced and existing:
                # Name matches an existing canonical but leftovers have no official price.
                for inst in unpriced:
                    mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}", f"existing:{existing[0].canonical_id}")
                continue
        elif existing and not existing_priced:
            # Existing name match but the already-mapped rows have no official USD
            # price this run — do not auto-attach or create a competing listed: id.
            if priced and (chosen or cross_cex or existing):
                for inst in group:
                    if official_venue_usd_price(inst) is None:
                        mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}", f"existing:{existing[0].canonical_id}")
                    else:
                        mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}", f"existing:{existing[0].canonical_id}", "existing_mapped_unpriced")
            continue
        elif existing_priced and leftover_ref is not None and attach_to is None:
            # Multiple priced leftovers in one cluster already handled; unique existing
            # not close would have continued. If unique existing but chosen is None...
            close_hits = [(t, m) for t, m in existing_priced if leftover_ref is not None and prices_are_close(leftover_ref, m, threshold_bps)]
            if len(close_hits) == 1:
                attach_to = close_hits[0][0]
                attach_cluster = chosen
            elif len(close_hits) > 1 and merge_winner is None:
                for inst in group:
                    mark_review(inst, "name_and_price_ambiguous", f"name_cluster:{u}")
                continue

        # Single leftover venue close to an existing canonical: attach (no create).
        if attach_to is None and chosen is not None and existing_priced and leftover_ref is not None:
            close_hits = [(t, m) for t, m in existing_priced if prices_are_close(leftover_ref, m, threshold_bps)]
            if merge_winner is not None and official_med(merge_winner.canonical_id) is not None:
                if prices_are_close(leftover_ref, official_med(merge_winner.canonical_id), threshold_bps):
                    attach_to = merge_winner
                    attach_cluster = chosen
            elif len(close_hits) == 1:
                attach_to = close_hits[0][0]
                attach_cluster = chosen
            elif len(close_hits) > 1:
                for inst in group:
                    mark_review(inst, "name_and_price_ambiguous", f"name_cluster:{u}")
                continue

        if attach_to is not None and attach_cluster:
            cid = attach_to.canonical_id
            med = official_med(cid)
            cmed = _median_decimal([px for _, px in attach_cluster] + (list(prices_by_canonical.get(cid) or [])))
            med = cmed or med
            if med is None:
                for inst in group:
                    mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}")
                continue
            chosen_ids = {id(inst) for inst, _ in attach_cluster}
            auto_members.setdefault(cid, [])
            how = "attached_existing_canonical"
            if merge_winner is not None and merge_losers:
                how = "attached_after_canonical_merge"
                planned_merges.append({
                    "winner": cid,
                    "losers": [t.canonical_id for t in merge_losers],
                    "name": u,
                    "threshold_bps": threshold_bps,
                    "reason": "volume_admitted" if _is_volume_admitted(attach_to) else "most_mapped_venues",
                    "reference_usd": str(med),
                })
                # Remap already-written wrapper listings onto the winner.
                loser_ids = {t.canonical_id for t in merge_losers}
                ev_merge_base = [
                    "name_and_price_canonical_merge",
                    f"merged_into:{cid}",
                    f"name={u}",
                    f"threshold_bps={threshold_bps}",
                    f"reference_usd={med}",
                ]
                for rec in list(table.mappings.values()):
                    if rec.canonical_id in loser_ids and rec.status == MappingStatus.ACTIVE and rec.confidence == MappingConfidence.CANONICAL:
                        ev = ev_merge_base + [f"merged_from:{rec.canonical_id}"]
                        remap_records.append(_mapping_from_record(rec, cid, ev, now))
                for rec in list(proposal.new_canonical_mappings):
                    if rec.canonical_id in loser_ids:
                        old = rec.canonical_id
                        rec.canonical_id = cid
                        rec.evidence = list(rec.evidence or []) + ev_merge_base + [f"merged_from:{old}"]
                for tok in merge_losers:
                    keys_of.setdefault(cid, set()).update(keys_of.get(tok.canonical_id) or ())
                    for inst in list(mapped_listings.get(tok.canonical_id) or []):
                        mapped_listings.setdefault(cid, []).append(inst)
                        px = official_venue_usd_price(inst)
                        if px is not None:
                            prices_by_canonical.setdefault(cid, []).append(px)
            for inst, _px in attach_cluster:
                # On-chain members may attach to this already-established canonical.
                mark_auto(inst, cid)
                if inst not in auto_members[cid]:
                    auto_members[cid].append(inst)
            auto_meta[cid] = (u, med, threshold_bps, how)
            for inst, px in priced:
                if id(inst) not in chosen_ids:
                    mark_review(inst, "name_and_price_outside_band", f"name_cluster:{u}", f"instrument_usd={px}", f"reference_usd={med}")
            for inst in unpriced:
                mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}")
            continue

        # No existing canonical matches this U (or none could be priced-matched).
        if existing:
            # Name matched something but we did not attach — already reviewed above,
            # or leftover single-venue with no existing price.
            if not any(id(inst) in review_by_inst or id(inst) in auto_by_inst for inst in group):
                for inst in group:
                    mark_review(inst, "name_and_price_not_close" if official_venue_usd_price(inst) else "name_and_price_no_venue_price", f"name_cluster:{u}")
            continue

        if chosen is not None and len(_cex_venues_of(chosen)) >= 2:
            cid = listed_canonical_id(u)
            prices = [px for _, px in chosen]
            med = _median_decimal(prices)
            if med is None:
                for inst in group:
                    mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}")
                continue
            chosen_ids = {id(inst) for inst, _ in chosen}
            auto_members.setdefault(cid, [])
            for inst, _px in chosen:
                mark_auto(inst, cid)
                if inst not in auto_members[cid]:
                    auto_members[cid].append(inst)
            auto_meta[cid] = (u, med, threshold_bps, "new_canonical_from_listed_name")
            for inst, px in priced:
                if id(inst) not in chosen_ids:
                    mark_review(inst, "name_and_price_outside_band", f"name_cluster:{u}", f"instrument_usd={px}", f"reference_usd={med}")
            for inst in unpriced:
                if _is_cex_perp_venue(inst.venue) or inst.venue in ONCHAIN_VENUES:
                    mark_review(inst, "name_and_price_no_venue_price", f"name_cluster:{u}")
            continue

        # No create. Cross-CEX leftovers of this U go to review; single-venue
        # leftovers stay ignored unless some other hint already exists.
        # On-chain-only groups never create and stay unattached without a target.
        if cross_cex:
            tags = [f"name_cluster:{u}"]
            if len(clusters) >= 2:
                tags.append("name_and_price_ambiguous")
            elif priced and unpriced:
                tags.append("name_and_price_no_venue_price")
            elif priced:
                tags.append("name_and_price_not_close")
            else:
                tags.append("name_and_price_no_venue_price")
            for inst in group:
                mark_review(inst, *tags)
        # else: single CEX venue or on-chain-only — leave unmapped

    # Apply remaps from wrapper merges first (existing table rows).
    seen_remap: set[str] = set()
    for rec in remap_records:
        if rec.key() in seen_remap:
            continue
        seen_remap.add(rec.key())
        proposal.new_canonical_mappings.append(rec)
    for merge in planned_merges:
        if all(m.get("winner") != merge.get("winner") or m.get("losers") != merge.get("losers") for m in proposal.canonical_merges):
            proposal.canonical_merges.append(merge)

    still: list[tuple[VenueInstrument, Optional[str], list[str], bool]] = []
    for inst in leftovers:
        iid = id(inst)
        cids = list(dict.fromkeys(auto_by_inst.get(iid) or []))
        review_tags = list(dict.fromkeys(review_by_inst.get(iid) or []))
        resolved, evidence, auto = leftover_meta[iid]
        if "name_and_price_ambiguous" in review_tags:
            evidence = list(evidence or []) + review_tags
            still.append((inst, None, evidence, False))
            continue
        if len(cids) > 1:
            evidence = list(evidence or []) + ["name_and_price_ambiguous", "name_and_price_conflicting_names"] + [f"canonical={c}" for c in cids]
            still.append((inst, None, evidence, False))
            continue
        if len(cids) == 1:
            cid = cids[0]
            name_key, med, thr, how = auto_meta[cid]
            ev = [
                "name_and_price_proximity",
                how,
                f"name={name_key}",
                f"canonical={cid}",
                f"instrument_usd={official_venue_usd_price(inst)}",
                f"reference_usd={med}",
                f"threshold_bps={thr}",
            ]
            if cid.startswith(LISTED_CANONICAL_PREFIX) and cid not in table.canonical and all(c.canonical_id != cid for c in proposal.new_canonicals):
                proposal.new_canonicals.append(_listed_canonical(cid, auto_members.get(cid) or [inst], name_key, now))
            proposal.new_canonical_mappings.append(_mapping_from_inst(inst, cid, ev, now))
            proposal.name_and_price_proximity += 1
            px = official_venue_usd_price(inst)
            if px is not None:
                prices_by_canonical.setdefault(cid, []).append(px)
            continue
        if review_tags:
            evidence = list(evidence or []) + review_tags
            still.append((inst, resolved, evidence, auto))
        else:
            still.append((inst, resolved, evidence, auto))
    return still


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
        "renames": 0,
        "review": len(proposal.review_items),
        "unchanged": proposal.unchanged,
        "ignored_unmapped": proposal.ignored_unmapped,
        "review_dropped_volume": proposal.review_dropped_volume,
        "review_dropped_items": proposal.review_dropped_items,
        "name_and_price_proximity": proposal.name_and_price_proximity,
        "canonical_merges": proposal.canonical_merges,
        "new_canonicals": [jsonable(c) for c in proposal.new_canonicals],
        "new_canonical_mappings": [jsonable(m) for m in proposal.new_canonical_mappings],
        "delisted_mappings": [jsonable(m) for m in proposal.delisted],
        "review_items": proposal.review_items,
    }

def _review_market_type(item: dict[str, Any]) -> str:
    mt = item.get("market_type")
    return mt.value if hasattr(mt, "value") else str(mt or "")


def _series_for_review_item(item: dict[str, Any], series_by_key: dict[tuple[str, str, str], Any]):
    venue = str(item.get("venue") or "").lower()
    mt = _review_market_type(item)
    seen: set[str] = set()
    for raw in (item.get("venue_symbol"), item.get("venue_instrument_id")):
        sym = str(raw or "")
        if not sym or sym in seen:
            continue
        seen.add(sym)
        series = series_by_key.get((venue, sym, mt))
        if series is not None:
            return series
    return None


def filter_review_items_by_volume(
    items: list[dict[str, Any]],
    series_by_key: dict[tuple[str, str, str], Any],
    *,
    floor_usd: Decimal,
    window_days: int = 30,
    today=None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep review candidates only when official 30d pair average is strictly above floor.

    The metric is ``pair_average_usd`` / ``complete_window`` — the same
    per-pair admission rule as mapped instruments. Below-floor, no_history,
    and blocked series never enter the review queue.
    """
    from .history import pair_average_usd

    floor = Decimal(str(floor_usd))
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for item in items:
        series = _series_for_review_item(item, series_by_key)
        if series is None:
            avg, n, src = Decimal(0), 0, "no_history"
            reason = "no_history"
        else:
            avg, n, _missing, src = pair_average_usd(series, window_days, today=today)
            if src == "blocked":
                reason = "blocked"
            elif src == "no_history" or n <= 0:
                reason = "no_history"
            elif avg <= floor:
                reason = "below_pair_volume_floor"
            else:
                reason = "above_pair_volume_floor"
        row = dict(item)
        row["volume_30d_avg_usd"] = format(avg, "f")
        row["volume_30d_days"] = n
        row["volume_source"] = src
        if reason == "above_pair_volume_floor":
            kept.append(row)
        else:
            row["volume_drop_reason"] = reason
            dropped.append(row)
    return kept, dropped


def apply_review_volume_filter(
    proposal: UpdateProposal,
    series_by_key: dict[tuple[str, str, str], Any],
    *,
    floor_usd: Decimal,
    window_days: int = 30,
    today=None,
) -> UpdateProposal:
    """Replace proposal.review_items with the volume-qualified subset."""
    kept, dropped = filter_review_items_by_volume(
        proposal.review_items,
        series_by_key,
        floor_usd=floor_usd,
        window_days=window_days,
        today=today,
    )
    proposal.review_items = kept
    proposal.review_dropped_volume = len(dropped)
    proposal.review_dropped_items = dropped
    return proposal
