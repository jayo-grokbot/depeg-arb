"""Shared helpers for official REST adapters."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

from ..config import VenueConfig
from ..http_util import get_json, post_json
from ..models import PriceQuote, utcnow


def dec(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def ms(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    # Heuristic: seconds vs milliseconds vs microseconds
    if n > 10**15:
        n //= 1000
    if n > 10**12:
        n //= 1000
    if n < 10**11:
        n *= 1000
    return datetime.fromtimestamp(n / 1000, tz=timezone.utc)


class RestClient:
    def __init__(self, cfg: VenueConfig, session=None):
        self.cfg = cfg
        self.session = session
        self.https_proxy = cfg.https_proxy
        self.timeout = cfg.timeout_seconds
        self.relay_url = getattr(cfg, "relay_url", None)
        self.relay_token = getattr(cfg, "relay_token", None)
        self.relay_mode = getattr(cfg, "relay_mode", "fallback") or "fallback"

    def _relay_kwargs(self) -> dict:
        return {
            "relay_url": self.relay_url,
            "relay_token": self.relay_token,
            "relay_mode": self.relay_mode,
        }

    def get(self, bases: list[str], path: str, params: Optional[dict[str, Any]] = None, headers=None):
        return get_json(
            bases,
            path,
            params=params,
            headers=headers,
            https_proxy=self.https_proxy,
            timeout=self.timeout,
            session=self.session,
            **self._relay_kwargs(),
        )

    def post(self, bases: list[str], path: str, json_body: Any = None, headers=None):
        return post_json(
            bases,
            path,
            json_body=json_body,
            headers=headers,
            https_proxy=self.https_proxy,
            timeout=self.timeout,
            session=self.session,
            **self._relay_kwargs(),
        )


def quote_from_parts(
    *,
    venue: str,
    venue_symbol: str,
    market_type,
    base_native: str,
    quote_native: str,
    last=None,
    bid=None,
    ask=None,
    mark=None,
    volume_24h_quote=None,
    liquidity_usd=None,
    funding_rate=None,
    quoted_at=None,
    tradable: bool = True,
    endpoint_used: Optional[str] = None,
    notes: Optional[list[str]] = None,
    chain=None,
    contract=None,
    pair_address=None,
    dex_id=None,
    raw: Optional[dict] = None,
) -> PriceQuote:
    last_d, bid_d, ask_d, mark_d = dec(last), dec(bid), dec(ask), dec(mark)
    price, kind = PriceQuote.mid_or_last(last_d, bid_d, ask_d, mark_d)
    now = utcnow()
    return PriceQuote(
        venue=venue,
        venue_symbol=venue_symbol,
        market_type=market_type,
        base_native=base_native,
        quote_native=quote_native,
        price=price,
        price_kind=kind,
        fetched_at=now,
        quoted_at=quoted_at or now,
        bid=bid_d,
        ask=ask_d,
        last=last_d,
        mark=mark_d,
        volume_24h_quote=dec(volume_24h_quote),
        liquidity_usd=dec(liquidity_usd),
        funding_rate=dec(funding_rate),
        tradable=tradable,
        endpoint_used=endpoint_used,
        notes=list(notes or []),
        chain=chain,
        contract=contract,
        pair_address=pair_address,
        dex_id=dex_id,
        raw=raw or {},
    )
