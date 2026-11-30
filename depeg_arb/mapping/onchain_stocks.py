"""Official on-chain stock product-line attach (Ondo, xStocks, bStocks, Robinhood).

Runtime code reads a frozen official catalog snapshot; it does not fetch issuer
lists. After CEX/DEX listings and official USD prices are on the token table,
this module:

1. Looks up current DexScreener pools/prices on the agreed venues.
2. Restores the underlying ticker from official catalog identity, fuzzy-matches
   existing token-table assets/lists, and keeps a candidate only when the pool
   USD price is strictly inside the 5% band of that candidate's already-admitted
   official venue USD prices.
3. Inserts only on a unique name+price match. Then — and only then — applies
   this module's 10-complete-UTC-day volume filter (arithmetic mean, missing
   days omitted, strictly greater than $10,000) to those matched pools.
4. Writes mapping rows (and missing contracts) so existing scan adapters can
   price them. Never opens a new list, never queues discards for review, and
   never overwrites an existing chain+contract+quote row.

This pass is independent of ``apply_onchain_subset`` and must run *before* it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from ..adapters.onchain import (
    PANCAKESWAP_DEX_IDS,
    RAYDIUM_DEX_IDS,
    UNISWAP_DEX_IDS,
    usd_price_for_requested,
)
from ..config import AppConfig
from ..logutil import echo, log_event
from ..mapping.history import average_available, complete_window
from ..mapping.onchain_subset import (
    DEX_IDS_BY_VENUE,
    ONCHAIN_VENUES,
    OnchainVolumeClient,
    pool_rank,
)
from ..mapping.product_line import name_forms, normalize_token_name, restore_canonical_keys
from ..mapping.table import TokenTable
from ..mapping.updater import (
    DEFAULT_NAME_PRICE_THRESHOLD_BPS,
    official_venue_usd_price,
    prices_are_close,
    _median_decimal,
)
from ..models import (
    CanonicalInstrument,
    ContractId,
    MappingConfidence,
    MappingRecord,
    MappingStatus,
    MarketType,
    normalize_address,
    normalize_chain,
    utcnow,
)

ONCHAIN_STOCK_SOURCE = "onchain_stocks"

DEFAULT_STOCK_VOLUME_FLOOR_USD = Decimal("10000")
DEFAULT_STOCK_VOLUME_WINDOW_DAYS = 10

DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "catalogs" / "onchain_stock_catalog.json"

# Protocol / yield tokens must never be treated as stock wrappers.
PROTOCOL_SYMBOLS = frozenset({"ONDO", "USDY", "USDON", "OUSG"})

STOCK_LINE_VENUES = {
    "ondo": "uniswap",
    "robinhood": "uniswap",
    "xstocks": "raydium",
    "bstocks": "pancakeswap",
}
STOCK_LINE_QUOTES = {
    "ondo": frozenset({"USDT", "USDC"}),
    "xstocks": frozenset({"USDT", "USDC"}),
    "bstocks": frozenset({"USDT", "USDC"}),
    "robinhood": frozenset({"USDG"}),
}
STOCK_DEX_IDS = {
    "uniswap": UNISWAP_DEX_IDS,
    "raydium": RAYDIUM_DEX_IDS,
    "pancakeswap": PANCAKESWAP_DEX_IDS,
}

_CORP_SUFFIX = re.compile(
    r",?\s*\b(?:"
    r"incorporated|inc\.?|corp\.?|corporation|ltd\.?|limited|llc|plc|pbc|"
    r"class\s+[a-z0-9]+|common stock|ordinary shares|"
    r"american depositary (?:shares|receipts)|ads|adr"
    r")\b\.?",
    re.I,
)
_PRODUCT_MARK = re.compile(
    r"\((?:ondo tokenized|bstocks|xstock|robinhood token)[^)]*\)|"
    r"\s*[•·]\s*robinhood token|"
    r"\s*xstock\s*$",
    re.I,
)


def is_onchain_stock_mapping(rec: MappingRecord | None) -> bool:
    return bool(rec) and (rec.source or "") == ONCHAIN_STOCK_SOURCE


def mapping_chain_contract_quote(rec: MappingRecord) -> tuple[str, str, str] | None:
    """Identity used for this module's dedup (and for subset to leave our rows alone)."""
    if not rec.chain or not rec.contract or not rec.quote:
        return None
    chain = normalize_chain(rec.chain)
    addr = rec.contract if chain == "solana" else normalize_address(chain, rec.contract)
    quote = normalize_stock_quote(rec.quote, allowed=None)
    if not addr or not quote:
        return None
    return (chain, addr, quote)


def load_catalog(path: str | Path | None = None) -> dict[str, Any]:
    catalog_path = Path(path) if path is not None else DEFAULT_CATALOG_PATH
    data = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), list):
        raise ValueError(f"on-chain stock catalog at {catalog_path} is missing a tokens list")
    return data


def catalog_entries(catalog: dict[str, Any] | list[dict[str, Any]] | None = None, *, path: str | Path | None = None) -> list[dict[str, Any]]:
    if isinstance(catalog, list):
        return [e for e in catalog if isinstance(e, dict)]
    if catalog is None:
        catalog = load_catalog(path)
    return [e for e in (catalog.get("tokens") or []) if isinstance(e, dict)]


def normalize_stock_quote(symbol: str | None, allowed: frozenset[str] | set[str] | None = None) -> str | None:
    """Uppercase alnum quote (USD₮ → USDT). If ``allowed`` is set, others are rejected."""
    if not symbol:
        return None
    s = str(symbol).strip().upper().replace("₮", "T")
    s = "".join(ch for ch in s if ch.isalnum())
    if not s:
        return None
    if allowed is not None and s not in allowed:
        return None
    return s


def allowed_quotes_for_line(line: str | None) -> frozenset[str]:
    return STOCK_LINE_QUOTES.get((line or "").strip().lower(), frozenset({"USDT", "USDC"}))


def venue_for_line(line: str | None, entry: dict[str, Any] | None = None) -> str:
    if entry and entry.get("venue"):
        return str(entry["venue"]).strip().lower()
    return STOCK_LINE_VENUES.get((line or "").strip().lower(), "uniswap")


def stock_venue_symbol(base: str, quote: str, chain: str) -> str:
    """Product ticker, not only the restored underlying: AAPLON/USDC@ethereum, NVDA/USDG@robinhood."""
    b = (base or "X").strip() or "X"
    q = normalize_stock_quote(quote) or str(quote or "USD").upper()
    return f"{b}/{q}@{normalize_chain(chain)}"


def restore_underlying(
    line: str | None,
    symbol: str | None,
    *,
    underlying_ticker: str | None = None,
    in_official_catalog: bool = True,
) -> str:
    """Restore the underlying equity ticker from official catalog identity.

    Official ``underlying_ticker`` wins when present. Suffix strips apply only
    to official catalog tokens of that line. ONDO and USDY are never stripped.
    """
    official = (underlying_ticker or "").strip().upper()
    raw = (symbol or "").strip()
    if not raw and not official:
        return ""
    upper = raw.upper().replace(" ", "")
    if upper in PROTOCOL_SYMBOLS or official in PROTOCOL_SYMBOLS:
        return upper or official
    if official:
        return official
    if not in_official_catalog:
        return upper
    line_n = (line or "").strip().lower()
    if line_n == "ondo" and len(raw) > 2 and raw.lower().endswith("on"):
        return raw[:-2].upper()
    if line_n == "xstocks" and len(raw) > 1 and raw[-1].lower() == "x":
        return raw[:-1].upper()
    if line_n == "bstocks" and len(raw) > 1 and raw[-1].lower() == "b":
        return raw[:-1].upper()
    # Robinhood (and already-bare symbols) keep the official symbol.
    return upper


def loose_name_keys(text: str | None) -> set[str]:
    """Normalized name forms plus a lightly cleaned company name (no substring merge)."""
    keys = set(name_forms(text))
    cleaned = _PRODUCT_MARK.sub(" ", text or "")
    cleaned = _CORP_SUFFIX.sub(" ", cleaned)
    cleaned = re.sub(r"[.,/_|]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,")
    keys |= name_forms(cleaned)
    return {k for k in keys if k}


def entry_name_keys(entry: dict[str, Any]) -> set[str]:
    ticker = restore_underlying(
        entry.get("line"),
        entry.get("symbol"),
        underlying_ticker=entry.get("underlying_ticker"),
        in_official_catalog=True,
    )
    keys = loose_name_keys(ticker)
    for raw in (
        entry.get("underlying_ticker"),
        entry.get("underlying_name"),
        entry.get("name"),
        entry.get("symbol"),
    ):
        keys |= loose_name_keys(raw)
    return keys


def token_name_keys(tok: CanonicalInstrument) -> set[str]:
    suffix = (tok.canonical_id or "").split(":")[-1]
    keys = restore_canonical_keys(
        list(tok.aliases or []),
        equity_ticker=tok.equity_ticker,
        display_name=tok.display_name,
        canonical_suffix=suffix,
        mapped_bases=(),
    )
    for raw in (tok.display_name, suffix, tok.equity_ticker, tok.canonical_id, *(tok.aliases or [])):
        keys |= loose_name_keys(str(raw) if raw is not None else "")
    return {k for k in keys if k}


def name_candidates(entry: dict[str, Any], table: TokenTable) -> list[CanonicalInstrument]:
    want = entry_name_keys(entry)
    if not want:
        return []
    out: list[CanonicalInstrument] = []
    for tok in table.canonical.values():
        if not tok or tok.is_meme:
            continue
        if token_name_keys(tok) & want:
            out.append(tok)
    return out


def official_prices_by_canonical(
    table: TokenTable,
    listings: Iterable | None = None,
    prices_by_canonical: dict[str, list[Decimal]] | None = None,
) -> dict[str, list[Decimal]]:
    """Admitted official venue USD prices (USDT/USDC/USD only; never USD1).

    Sources are active token-table mappings whose venue is *not* a general
    on-chain-subset venue, matched to just-fetched listing last/mark prices.
    """
    collected: dict[str, list[Decimal]] = {}
    if prices_by_canonical:
        for cid, vals in prices_by_canonical.items():
            collected[cid] = [v for v in vals if v is not None and v > 0]
    by_key: dict[str, Any] = {}
    for inst in listings or []:
        key = inst.mapping_key() if hasattr(inst, "mapping_key") else None
        if key:
            by_key[key] = inst
    for rec in table.mappings.values():
        if rec.status != MappingStatus.ACTIVE:
            continue
        if rec.venue in ONCHAIN_VENUES:
            continue
        if rec.confidence != MappingConfidence.CANONICAL:
            continue
        inst = by_key.get(rec.key())
        px = official_venue_usd_price(inst) if inst is not None else None
        if px is None:
            continue
        collected.setdefault(rec.canonical_id, []).append(px)
    return collected


def unique_price_match(
    entry: dict[str, Any],
    table: TokenTable,
    pool_usd: Decimal | None,
    prices: dict[str, list[Decimal]],
    *,
    threshold_bps: float = DEFAULT_NAME_PRICE_THRESHOLD_BPS,
) -> tuple[Optional[CanonicalInstrument], str]:
    """Return the unique name+5% candidate, or (None, reason) to discard."""
    named = name_candidates(entry, table)
    if not named:
        return None, "no_name_match"
    if pool_usd is None or pool_usd <= 0:
        return None, "no_pool_usd_price"
    close: list[CanonicalInstrument] = []
    priced = 0
    for tok in named:
        med = _median_decimal(list(prices.get(tok.canonical_id) or []))
        if med is None or med <= 0:
            continue
        priced += 1
        if prices_are_close(pool_usd, med, threshold_bps):
            close.append(tok)
    if not close:
        return None, "no_price_match" if priced else "no_admitted_official_price"
    # Unique by canonical_id
    uniq: dict[str, CanonicalInstrument] = {}
    for tok in close:
        uniq[tok.canonical_id] = tok
    if len(uniq) != 1:
        return None, "multiple_price_matches"
    return next(iter(uniq.values())), "unique_name_price_match"


def _token_addr(chain: str, address: str | None) -> str:
    if not address:
        return ""
    chain_n = normalize_chain(chain)
    if chain_n == "solana":
        return str(address)
    return normalize_address(chain_n, address)


def other_side_stock_quote(
    pair: dict[str, Any],
    token_address: str,
    chain: str,
    allowed: frozenset[str] | set[str],
) -> str | None:
    base = pair.get("baseToken") or {}
    quote = pair.get("quoteToken") or {}
    req = _token_addr(chain, token_address)
    base_a = _token_addr(chain, str(base.get("address") or "") or None)
    quote_a = _token_addr(chain, str(quote.get("address") or "") or None)
    if req and req == base_a and req != quote_a:
        return normalize_stock_quote(quote.get("symbol"), allowed)
    if req and req == quote_a and req != base_a:
        return normalize_stock_quote(base.get("symbol"), allowed)
    return None


def dex_ids_for_venue(venue: str) -> set[str]:
    return set(DEX_IDS_BY_VENUE.get(venue) or STOCK_DEX_IDS.get(venue) or UNISWAP_DEX_IDS)


def select_pools_by_quote(
    pairs: list[dict[str, Any]],
    *,
    line: str,
    token_address: str,
    chain: str,
    venue: str,
) -> list[dict[str, Any]]:
    """One best (deepest, then 24h USD volume) pool per allowed quote; skip if none."""
    allowed = allowed_quotes_for_line(line)
    dex_ids = dex_ids_for_venue(venue)
    by_quote: dict[str, dict[str, Any]] = {}
    for p in pairs or []:
        dex = str(p.get("dexId") or "").lower()
        if dex_ids and dex not in dex_ids and not any(dex.startswith(d) for d in dex_ids):
            continue
        q = other_side_stock_quote(p, token_address, chain, allowed)
        if not q:
            continue
        prev = by_quote.get(q)
        if prev is None or pool_rank(p) > pool_rank(prev):
            chosen = dict(p)
            chosen["_quote"] = q
            by_quote[q] = chosen
    return [by_quote[k] for k in sorted(by_quote)]


def pool_token_usd(pair: dict[str, Any], token_address: str, chain: str) -> Optional[Decimal]:
    px, _base, _quote, _inv = usd_price_for_requested(pair, token_address, chain)
    if px is None or px <= 0:
        return None
    return px


def volume_average(
    days: dict[date, Decimal],
    *,
    window_days: int,
    today: date | None = None,
) -> tuple[Decimal, int]:
    avg, n, _missing = average_available(days, complete_window(int(window_days), today=today))
    return avg, n


@dataclass
class StockDecision:
    line: str
    symbol: str
    chain: str
    contract: str
    quote: str = ""
    action: str = "skipped"  # inserted | skipped
    reason: str = ""
    canonical_id: str = ""
    avg_usd: Optional[Decimal] = None
    days_used: int = 0
    pool: str = ""
    note: str = ""


@dataclass
class StockAttachSummary:
    catalog_rows: int = 0
    inserted: int = 0
    skipped_no_pool: int = 0
    skipped_no_unique_match: int = 0
    skipped_no_history: int = 0
    skipped_below_floor: int = 0
    skipped_dedup: int = 0
    volume_checked: int = 0
    decisions: list[StockDecision] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "catalog_rows": self.catalog_rows,
            "inserted": self.inserted,
            "skipped_no_pool": self.skipped_no_pool,
            "skipped_no_unique_match": self.skipped_no_unique_match,
            "skipped_no_history": self.skipped_no_history,
            "skipped_below_floor": self.skipped_below_floor,
            "skipped_dedup": self.skipped_dedup,
            "volume_checked": self.volume_checked,
            "decisions": [
                {
                    "line": d.line,
                    "symbol": d.symbol,
                    "chain": d.chain,
                    "contract": d.contract,
                    "quote": d.quote,
                    "action": d.action,
                    "reason": d.reason,
                    "canonical_id": d.canonical_id,
                    "avg_usd": format(d.avg_usd, "f") if d.avg_usd is not None else None,
                    "days_used": d.days_used,
                    "pool": d.pool,
                    "note": d.note,
                }
                for d in self.decisions
            ],
        }


def existing_quote_keys(table: TokenTable) -> set[tuple[str, str, str]]:
    keys: set[tuple[str, str, str]] = set()
    for rec in table.mappings.values():
        ident = mapping_chain_contract_quote(rec)
        if ident:
            keys.add(ident)
    return keys


def _add_contract_if_missing(tok: CanonicalInstrument, chain: str, address: str) -> None:
    chain_n = normalize_chain(chain)
    addr = address if chain_n == "solana" else normalize_address(chain_n, address)
    want = ContractId(chain=chain_n, address=addr)
    have = {c.key() for c in (tok.contracts or [])}
    if want.key() not in have:
        tok.contracts = list(tok.contracts or []) + [want]


def _fill_empty_identity(tok: CanonicalInstrument, entry: dict[str, Any]) -> None:
    und = (entry.get("underlying_ticker") or "").strip()
    isin = (entry.get("isin") or "").strip()
    line = (entry.get("line") or "").strip().lower()
    issuer = {
        "ondo": "Ondo",
        "xstocks": "xStocks",
        "bstocks": "bStocks",
        "robinhood": "Robinhood",
    }.get(line)
    if und and not (tok.equity_ticker or "").strip():
        tok.equity_ticker = und.upper()
    if isin and not (tok.isin or "").strip():
        tok.isin = isin
    if issuer and not (tok.issuer or "").strip():
        tok.issuer = issuer


def _insert_mapping(
    table: TokenTable,
    *,
    tok: CanonicalInstrument,
    entry: dict[str, Any],
    chain: str,
    address: str,
    pool: dict[str, Any],
    evidence: list[str],
) -> MappingRecord:
    quote = str(pool.get("_quote") or "")
    symbol = stock_venue_symbol(str(entry.get("symbol") or tok.aliases[:1] or "X"), quote, chain)
    pair = str(pool.get("pairAddress") or "") or None
    rec = MappingRecord(
        venue=venue_for_line(entry.get("line"), entry),
        venue_symbol=symbol,
        market_type=MarketType.SPOT,
        canonical_id=tok.canonical_id,
        confidence=MappingConfidence.CANONICAL,
        evidence=evidence,
        source=ONCHAIN_STOCK_SOURCE,
        updated_at=utcnow(),
        venue_instrument_id=address,
        quote=quote,
        base_native=str(entry.get("symbol") or ""),
        status=MappingStatus.ACTIVE,
        chain=normalize_chain(chain),
        contract=address if normalize_chain(chain) == "solana" else normalize_address(chain, address),
        pair_address=pair,
        dex_id=str(pool.get("dexId") or venue_for_line(entry.get("line"), entry)),
    )
    table.mappings[rec.key()] = rec
    _add_contract_if_missing(tok, chain, address)
    _fill_empty_identity(tok, entry)
    return rec



def _write_stocks_index(fetch_cache, pool_cache, ohlcv_keys: list[dict[str, str]], *, catalog_rows: int) -> None:
    """Write the stock-module completeness marker for --from-cache."""
    pools: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for chain, address, venue in pool_cache:
        key = (chain, address, venue)
        if key in seen:
            continue
        seen.add(key)
        pools.append({"chain": chain, "address": address, "venue": venue})
    ohlcv: list[dict[str, str]] = []
    seen_o: set[tuple[str, str]] = set()
    for item in ohlcv_keys:
        key = (str(item.get("chain") or ""), str(item.get("pool_address") or ""))
        if key in seen_o:
            continue
        seen_o.add(key)
        ohlcv.append({"chain": key[0], "pool_address": key[1]})
    fetch_cache.save_onchain_stocks_index(pools=pools, ohlcv=ohlcv, catalog_rows=catalog_rows)


def _lookup_pools_for_catalog(
    entries: list[dict[str, Any]],
    *,
    find_pools: Callable | None,
    client: OnchainVolumeClient | None,
    fetch_cache,
    custom_find: bool,
) -> dict[tuple[str, str, str], list[dict[str, Any]]]:
    """DexScreener (or injected) pool lookup only — no OHLCV."""
    cache: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    record = fetch_cache is not None and getattr(fetch_cache, "is_record", False)
    replay = fetch_cache is not None and getattr(fetch_cache, "is_replay", False)
    if custom_find:
        for entry in entries:
            chain = normalize_chain(str(entry.get("chain") or ""))
            venue = venue_for_line(entry.get("line"), entry)
            addr = str(entry.get("contract") or "")
            if not chain or not addr:
                continue
            raw = find_pools(chain=chain, address=addr, venue=venue)
            pools = list(raw) if isinstance(raw, list) else ([raw] if raw else [])
            cache[(chain, addr, venue)] = pools
            if record and fetch_cache is not None:
                fetch_cache.save_onchain_pools(chain, addr, venue, pools)
                if chain != "solana":
                    alt = normalize_address(chain, addr)
                    if alt != addr:
                        cache[(chain, alt, venue)] = pools
                        fetch_cache.save_onchain_pools(chain, alt, venue, pools)
        return cache

    # Batch DexScreener lookups by chain+venue. Replay uses the snapshot only.
    groups: dict[tuple[str, str], list[str]] = {}
    for entry in entries:
        chain = normalize_chain(str(entry.get("chain") or ""))
        venue = venue_for_line(entry.get("line"), entry)
        addr = str(entry.get("contract") or "")
        if not chain or not addr:
            continue
        groups.setdefault((chain, venue), []).append(addr)
    replay = fetch_cache is not None and getattr(fetch_cache, "is_replay", False)
    record = fetch_cache is not None and getattr(fetch_cache, "is_record", False)
    if replay:
        from .build_cache import MappingCacheMiss
        for (chain, venue), addrs in groups.items():
            uniq = list(dict.fromkeys(addrs))
            echo(f"  stock product-line DexScreener {venue} {chain} n={len(uniq)} (from cache)", flush=True)
            for addr in uniq:
                try:
                    pools = fetch_cache.require_onchain_pools(chain, addr, venue)
                except MappingCacheMiss:
                    if chain == "solana":
                        raise
                    alt = normalize_address(chain, addr)
                    if alt == addr:
                        raise
                    pools = fetch_cache.require_onchain_pools(chain, alt, venue)
                cache[(chain, addr, venue)] = list(pools or [])
        return cache
    assert client is not None
    for (chain, venue), addrs in groups.items():
        uniq = list(dict.fromkeys(addrs))
        echo(f"  stock product-line DexScreener {venue} {chain} n={len(uniq)}", flush=True)
        try:
            pairs, endpoint = client.ds.tokens(chain, uniq)
        except Exception as exc:
            client.last_errors.append(
                {"market": "stock_pools", "venue": venue, "chain": chain, "error": type(exc).__name__, "status": getattr(exc, "status", None)}
            )
            for addr in uniq:
                cache[(chain, addr, venue)] = []
                if record:
                    fetch_cache.save_onchain_pools(chain, addr, venue, [])
            continue
        buckets: dict[str, list] = {}
        for p in pairs:
            for side in ("baseToken", "quoteToken"):
                tokaddr = (p.get(side) or {}).get("address")
                if not tokaddr:
                    continue
                key = tokaddr if chain == "solana" else normalize_address(chain, tokaddr)
                buckets.setdefault(key, []).append(p)
        for addr in uniq:
            key = addr if chain == "solana" else normalize_address(chain, addr)
            found = list(buckets.get(key, []) or buckets.get(addr, []))
            for p in found:
                p["_endpoint"] = endpoint
            cache[(chain, addr, venue)] = found
            cache[(chain, key, venue)] = found
            if record and fetch_cache is not None:
                fetch_cache.save_onchain_pools(chain, addr, venue, found)
                if key != addr:
                    fetch_cache.save_onchain_pools(chain, key, venue, found)
    return cache


def apply_onchain_stock_product_lines(
    table: TokenTable,
    *,
    listings=None,
    prices_by_canonical: dict[str, list[Decimal]] | None = None,
    floor_usd: Decimal | None = None,
    window_days: int | None = None,
    threshold_bps: float | None = None,
    cfg: AppConfig | None = None,
    client: OnchainVolumeClient | None = None,
    find_pools: Callable | None = None,
    daily_volumes: Callable | None = None,
    fetch_cache=None,
    today: date | None = None,
    catalog: dict[str, Any] | list[dict[str, Any]] | None = None,
    catalog_path: str | Path | None = None,
) -> StockAttachSummary:
    """Mutate ``table`` in place. Safe to run before ``apply_onchain_subset``."""
    summary = StockAttachSummary()
    if cfg is not None:
        if floor_usd is None:
            floor_usd = Decimal(str(getattr(cfg, "onchain_stocks_volume_floor_usd", None) or DEFAULT_STOCK_VOLUME_FLOOR_USD))
        if window_days is None:
            window_days = int(getattr(cfg, "onchain_stocks_window_days", None) or DEFAULT_STOCK_VOLUME_WINDOW_DAYS)
        if threshold_bps is None:
            threshold_bps = float(getattr(cfg, "name_price_threshold_bps", None) or DEFAULT_NAME_PRICE_THRESHOLD_BPS)
    if floor_usd is None:
        floor_usd = DEFAULT_STOCK_VOLUME_FLOOR_USD
    if window_days is None:
        window_days = DEFAULT_STOCK_VOLUME_WINDOW_DAYS
    if threshold_bps is None:
        threshold_bps = DEFAULT_NAME_PRICE_THRESHOLD_BPS
    floor = Decimal(floor_usd)
    window_days = int(window_days)
    replay = fetch_cache is not None and getattr(fetch_cache, "is_replay", False)
    record = fetch_cache is not None and getattr(fetch_cache, "is_record", False)

    entries = catalog_entries(catalog, path=catalog_path)
    summary.catalog_rows = len(entries)
    if not entries:
        echo("  onchain stocks: catalog is empty", flush=True)
        return summary

    custom_find = find_pools is not None
    if replay and not custom_find and fetch_cache is not None:
        # Old snapshots that never recorded the stock-line index fail here
        # with MappingCacheMiss (category onchain_stocks), not a silent skip.
        fetch_cache.require_onchain_stocks_index()
    if not custom_find and not replay:
        client = client or OnchainVolumeClient(cfg)
    if daily_volumes is None:
        if replay and fetch_cache is not None:
            def daily_volumes(*, chain, pool_address, window_days=window_days, _fc=fetch_cache):
                return _fc.require_onchain_ohlcv(chain, pool_address)
        else:
            assert client is not None or custom_find
            if client is None:
                client = OnchainVolumeClient(cfg)
            daily_volumes = lambda **kw: client.pool_daily_volumes(**kw)
    recorded_ohlcv: list[dict[str, str]] = []
    if record and fetch_cache is not None:
        _daily = daily_volumes

        def daily_volumes(*, chain, pool_address, window_days=window_days, _fn=_daily, _fc=fetch_cache, _keys=recorded_ohlcv):
            days = _fn(chain=chain, pool_address=pool_address, window_days=window_days)
            _fc.save_onchain_ohlcv(chain, pool_address, days, window_days=window_days)
            _keys.append({"chain": chain, "pool_address": pool_address})
            return days

    # --- Phase 1: fast DexScreener pool + price lookup for the whole catalog.
    pool_cache = _lookup_pools_for_catalog(
        entries,
        find_pools=find_pools,
        client=client,
        fetch_cache=fetch_cache,
        custom_find=custom_find or (find_pools is not None),
    )

    # --- Phase 2+3: select allowed stable pools, unique 5% name+price match.
    # Volume history is intentionally not fetched yet.
    prices = official_prices_by_canonical(table, listings, prices_by_canonical)
    matched: list[tuple[dict[str, Any], CanonicalInstrument, list[dict[str, Any]], Decimal, str]] = []
    for entry in entries:
        line = str(entry.get("line") or "").strip().lower()
        symbol = str(entry.get("symbol") or "")
        chain = normalize_chain(str(entry.get("chain") or ""))
        addr = str(entry.get("contract") or "")
        venue = venue_for_line(line, entry)
        if line in {"ondo", "xstocks", "bstocks", "robinhood"} and (symbol or "").upper() in PROTOCOL_SYMBOLS:
            summary.decisions.append(StockDecision(line, symbol, chain, addr, action="skipped", reason="protocol_token"))
            continue
        if not chain or not addr:
            summary.skipped_no_pool += 1
            summary.decisions.append(StockDecision(line, symbol, chain, addr, reason="missing_chain_or_contract"))
            continue
        raw_pairs = pool_cache.get((chain, addr, venue)) or pool_cache.get(
            (chain, addr if chain == "solana" else normalize_address(chain, addr), venue),
            [],
        )
        selected = select_pools_by_quote(raw_pairs, line=line, token_address=addr, chain=chain, venue=venue)
        if not selected:
            summary.skipped_no_pool += 1
            summary.decisions.append(StockDecision(line, symbol, chain, addr, reason="no_qualifying_stable_pool"))
            continue
        # Representative price: deepest selected pool (quotes of one token should agree).
        best = max(selected, key=pool_rank)
        pool_usd = pool_token_usd(best, addr, chain)
        tok, reason = unique_price_match(entry, table, pool_usd, prices, threshold_bps=threshold_bps)
        if tok is None:
            summary.skipped_no_unique_match += 1
            summary.decisions.append(
                StockDecision(
                    line, symbol, chain, addr,
                    quote=str(best.get("_quote") or ""),
                    reason=reason,
                    note=f"pool_usd={format(pool_usd, 'f') if pool_usd is not None else ''}",
                )
            )
            log_event(f"onchain_stocks_discard line={line} symbol={symbol} chain={chain} reason={reason}")
            continue
        matched.append((entry, tok, selected, pool_usd or Decimal(0), reason))

    # --- Phase 4: 10-day volume only for uniquely matched candidates.
    seen_quotes = existing_quote_keys(table)
    for entry, tok, selected, pool_usd, match_reason in matched:
        line = str(entry.get("line") or "").strip().lower()
        symbol = str(entry.get("symbol") or "")
        chain = normalize_chain(str(entry.get("chain") or ""))
        addr = str(entry.get("contract") or "")
        if chain != "solana":
            addr = normalize_address(chain, addr)
        for pool in selected:
            quote = str(pool.get("_quote") or "")
            ident = (chain, addr, quote)
            pair = str(pool.get("pairAddress") or "")
            if ident in seen_quotes:
                summary.skipped_dedup += 1
                summary.decisions.append(
                    StockDecision(line, symbol, chain, addr, quote, "skipped", "already_present_chain_contract_quote", tok.canonical_id, pool=pair)
                )
                continue
            summary.volume_checked += 1
            days = daily_volumes(chain=chain, pool_address=pair, window_days=window_days) if pair else {}
            avg, n = volume_average(days, window_days=window_days, today=today)
            note = (
                f"onchain_stocks_10d_avg_usd={format(avg, 'f')}; days_used={n}/{window_days}; "
                f"missing_omitted_not_zeroed; pool={pair}; chain={chain}; quote={quote}; "
                f"line={line}; source=geckoterminal_pool_ohlcv_day"
            )
            if n <= 0 or not days:
                summary.skipped_no_history += 1
                summary.decisions.append(
                    StockDecision(line, symbol, chain, addr, quote, "skipped", "no_10d_onchain_history", tok.canonical_id, pool=pair, note=note)
                )
                continue
            if not (avg > floor):
                summary.skipped_below_floor += 1
                summary.decisions.append(
                    StockDecision(line, symbol, chain, addr, quote, "skipped", "below_stock_volume_floor", tok.canonical_id, avg, n, pair, note)
                )
                continue
            rec = _insert_mapping(
                table,
                tok=tok,
                entry=entry,
                chain=chain,
                address=addr,
                pool=pool,
                evidence=[
                    "onchain_stock_product_line",
                    f"product_line={line}",
                    match_reason,
                    "onchain_10d_avg_above_stock_floor",
                    note,
                ],
            )
            seen_quotes.add(ident)
            summary.inserted += 1
            summary.decisions.append(
                StockDecision(
                    line, symbol, chain, addr, quote, "inserted", "onchain_10d_avg_above_stock_floor",
                    tok.canonical_id, avg, n, rec.pair_address or pair, note,
                )
            )
    if record and fetch_cache is not None:
        _write_stocks_index(fetch_cache, pool_cache, recorded_ohlcv, catalog_rows=summary.catalog_rows)
    return summary
