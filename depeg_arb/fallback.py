"""Temporary CoinGecko fill for venue holes (price and volume).

Prefer live official/ccxt venue data. When a venue or field fails (geo
block, 451/403, timeout, missing instrument), attach CoinGecko quotes
labelled source=coingecko and tradable=false. No new canonical mappings
are invented: only tokens that already have a coingecko_id in the local
table are filled.
"""

from __future__ import annotations

from typing import Any, Iterable

from .logutil import log_event
from .adapters.coingecko import (
    CG_EXCHANGE_IDS,
    CoinGeckoAdapter,
    coingecko_base_url,
    is_coingecko_quote,
    pick_exchange_ticker,
    quote_from_exchange_ticker,
)
from .config import AppConfig, VenueConfig, env_proxy
from .mapping.table import TokenTable
from .models import MarketType, PriceKind, PriceQuote, utcnow
from .strategy.fetch_plan import FetchResult, VenueFetchResult
from .adapters.common import dec


def identify_gaps(result: FetchResult, cfg: AppConfig) -> list[tuple[str, str]]:
    """Return (venue, market_type) pairs missing a live price or 24h volume."""
    live_price: set[tuple[str, str]] = set()
    live_volume: set[tuple[str, str]] = set()
    for q in result.quotes:
        if is_coingecko_quote(q):
            continue
        key = (q.venue, q.market_type.value)
        if q.price is not None and q.price > 0:
            live_price.add(key)
        if q.volume_24h_quote is not None and q.volume_24h_quote > 0:
            live_volume.add(key)
    gaps: list[tuple[str, str]] = []
    for vcfg in cfg.enabled_venues():
        if vcfg.name == "coingecko":
            continue
        types = vcfg.market_types or ["spot"]
        for mt in types:
            key = (vcfg.name, mt)
            if key in live_price and key in live_volume:
                continue
            gaps.append(key)
    return gaps


def _adapter(cfg: AppConfig, session=None, min_interval: float = 1.2) -> CoinGeckoAdapter:
    vcfg = VenueConfig(
        name="coingecko",
        enabled=True,
        base_urls=[coingecko_base_url(cfg.coingecko_base)],
        https_proxy=env_proxy(),
        relay_url=cfg.relay_url,
        relay_token=cfg.relay_token,
        relay_mode=cfg.relay_mode,
        timeout_seconds=25,
    )
    return CoinGeckoAdapter(vcfg, session=session, base_url=vcfg.base_urls[0], min_interval=min_interval)


def apply_coingecko_fallback(
    cfg: AppConfig,
    table: TokenTable,
    result: FetchResult,
    *,
    session=None,
    min_interval: float = 1.2,
    adapter: CoinGeckoAdapter | None = None,
) -> FetchResult:
    """Fill price/volume holes with official CoinGecko data. Mutates result."""
    if not cfg.coingecko_fallback and not cfg.coingecko_enabled:
        return result
    gaps = identify_gaps(result, cfg)
    # Always-on aggregate (coingecko.enabled) even without gaps; otherwise only fill holes.
    if not gaps and not cfg.coingecko_enabled:
        return result

    ids_by_canonical: dict[str, str] = {}
    for cid, tok in table.canonical.items():
        if tok.coingecko_id:
            ids_by_canonical[cid] = tok.coingecko_id
    if not ids_by_canonical:
        return result

    gecko = adapter or _adapter(cfg, session=session, min_interval=min_interval)
    gecko.last_errors = []
    markets = gecko.fetch_markets(ids_by_canonical.values())

    exchange_ids: list[str] = []
    if gaps:
        for venue, mt in gaps:
            ex = CG_EXCHANGE_IDS.get((venue, mt))
            if ex and ex not in exchange_ids:
                exchange_ids.append(ex)
    tickers_by_ex: dict[str, list[dict]] = {}
    for ex_id in exchange_ids:
        tickers_by_ex[ex_id] = gecko.fetch_exchange_tickers(ex_id, ids_by_canonical.values())

    now = utcnow()
    new_quotes: list[PriceQuote] = []
    filled_pairs: set[tuple[str, str, str]] = set()  # cid, filling_for, mt

    for cid, gid in ids_by_canonical.items():
        tok = table.canonical[cid]
        row = markets.get(gid) or {}
        px = dec(row.get("current_price"))
        vol = dec(row.get("total_volume"))
        if row:
            notes = [
                "source=coingecko",
                "source=coingecko_markets",
                "tradable=false",
                "aggregate_reference",
                "field=price+total_volume",
            ]
            if gaps:
                notes.append("temporary_fallback")
                notes.append("filling_for=" + ",".join(sorted({v for v, _ in gaps})))
            new_quotes.append(
                PriceQuote(
                    venue="coingecko",
                    venue_symbol=gid,
                    market_type=MarketType.SPOT,
                    base_native=(tok.aliases[0] if tok.aliases else cid),
                    quote_native="USD",
                    price=px,
                    price_kind=PriceKind.AGGREGATE,
                    fetched_at=now,
                    quoted_at=now,
                    last=px,
                    volume_24h_quote=vol,
                    canonical_id=cid,
                    tradable=False,
                    endpoint_used=row.get("_endpoint"),
                    notes=notes,
                    raw={"id": gid, "current_price": row.get("current_price"), "total_volume": row.get("total_volume")},
                )
            )

        for venue, mt in gaps:
            ex_id = CG_EXCHANGE_IDS.get((venue, mt))
            if not ex_id:
                continue
            ticker = pick_exchange_ticker(tickers_by_ex.get(ex_id, []), gid, mt)
            if not ticker:
                continue
            key = (cid, venue, mt)
            if key in filled_pairs:
                continue
            q = quote_from_exchange_ticker(
                ticker,
                canonical_id=cid,
                filling_for=venue,
                market_type=mt,
                base_native=(tok.aliases[0] if tok.aliases else ""),
            )
            new_quotes.append(q)
            filled_pairs.add(key)

    result.quotes.extend(new_quotes)
    if new_quotes:
        log_event(
            f"coingecko fallback quotes={len(new_quotes)} gaps={len(gaps)} "
            f"filling={sorted({v for v, _ in gaps})}"
        )
    err = "; ".join(e.get("error", "") for e in gecko.last_errors) or None
    result.per_venue.append(
        VenueFetchResult(
            venue="coingecko",
            quotes=new_quotes,
            requested=len(ids_by_canonical),
            error=err,
            error_status=(gecko.last_errors or [{}])[0].get("status") if gecko.last_errors else None,
        )
    )
    return result


def gap_summary(gaps: Iterable[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"venue": v, "market_type": mt} for v, mt in gaps]
