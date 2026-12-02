"""Quote normalization: USD conversion and liquidity filters."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Optional

from .config import AppConfig
from .models import NormalizedQuote, PriceKind, PriceQuote


def _age_seconds(quote: PriceQuote, now: datetime) -> Optional[float]:
    ts = quote.quoted_at or quote.fetched_at
    if ts is None:
        return None
    if ts.tzinfo is None or now.tzinfo is None:
        return None
    return (now - ts).total_seconds()


def build_fx_table(quotes: list[PriceQuote], stable_quotes: list[str]) -> dict[str, Decimal]:
    """Best-effort conversion rates into USD from the same snapshot.

    Stable quotes are assumed ~1 USD (documented assumption) unless a
    same-snapshot quote against USD is present.
    """
    fx: dict[str, Decimal] = {q.upper(): Decimal(1) for q in stable_quotes}
    fx["USD"] = Decimal(1)
    ranked: dict[str, tuple[int, Decimal]] = {}
    kind_rank = {
        PriceKind.BID_ASK_MID: 3,
        PriceKind.LAST: 2,
        PriceKind.MARK: 1,
        PriceKind.INDEX: 1,
        PriceKind.AGGREGATE: 0,
    }
    for q in quotes:
        if q.price is None or q.price <= 0:
            continue
        quote_ccy = (q.quote_native or "").upper()
        base = (q.base_native or "").upper()
        if quote_ccy not in fx:
            continue
        if base in fx and base != "USD":
            continue
        usd = q.price * fx[quote_ccy]
        rank = kind_rank.get(q.price_kind, 0)
        if q.tradable:
            rank += 5
        if q.market_type.value == "spot":
            rank += 2
        prev = ranked.get(base)
        if prev is None or rank > prev[0]:
            ranked[base] = (rank, usd)
    for base, (_rank, usd) in ranked.items():
        fx.setdefault(base, usd)
    return fx


def price_in_usd(quote: PriceQuote, fx: dict[str, Decimal]) -> tuple[Optional[Decimal], Optional[str]]:
    if quote.price is None or quote.price <= 0:
        return None, "no_price"
    ccy = (quote.quote_native or "").upper()
    if ccy in fx:
        rate = fx[ccy]
        note = None
        if ccy in {"USDT", "USDC", "FDUSD", "USDE", "DAI"} and rate == Decimal(1):
            note = f"assumed_{ccy}_equals_usd"
        return quote.price * rate, note
    return None, f"unsupported_quote:{ccy}"


def volume_in_usd(quote: PriceQuote, fx: dict[str, Decimal]) -> Optional[Decimal]:
    if quote.volume_24h_quote is None:
        return None
    ccy = (quote.quote_native or "").upper()
    if ccy in fx:
        return quote.volume_24h_quote * fx[ccy]
    return quote.volume_24h_quote if ccy in {"USD", "USDT", "USDC"} else None


def normalize_quotes(
    quotes: list[PriceQuote],
    cfg: AppConfig,
    now: datetime,
) -> tuple[list[NormalizedQuote], list[dict]]:
    fx = build_fx_table(quotes, cfg.stable_quotes)
    used: list[NormalizedQuote] = []
    skipped: list[dict] = []
    for q in quotes:
        age = _age_seconds(q, now)
        # 本轮扫描拉到的价格一律进入比价，不再按 quoted_at / fetched_at 做过期过滤。
        # 交易所返回里的时间常常是上一笔成交时间，和实际采用的买卖盘中间价不是同一时钟，
        # 用它过滤会把此刻的盘口价丢掉。配置里的 stale_after_seconds 已忽略。
        usd, conv = price_in_usd(q, fx)
        thin = False
        skip = None
        if q.price is None or q.price <= 0:
            skip = "no_price"
        elif usd is None:
            skip = conv or "no_usd"
        else:
            if q.liquidity_usd is not None and q.liquidity_usd < Decimal(str(cfg.min_liquidity_usd)):
                thin = True
            elif cfg.min_quote_volume_24h_usd > 0:
                vol_usd = volume_in_usd(q, fx)
                if vol_usd is not None and vol_usd < Decimal(str(cfg.min_quote_volume_24h_usd)):
                    thin = True
            if thin:
                skip = "thin"
        nq = NormalizedQuote(
            quote=q,
            price_usd=usd,
            stale=False,
            thin=thin,
            skip_reason=skip,
            conversion_note=conv,
        )
        if skip:
            skipped.append(
                {
                    "venue": q.venue,
                    "symbol": q.venue_symbol,
                    "market_type": q.market_type.value,
                    "canonical_id": q.canonical_id,
                    "reason": skip,
                    "age_seconds": age,
                }
            )
        else:
            used.append(nq)
    return used, skipped
