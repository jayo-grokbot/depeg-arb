"""Official CoinMarketCap Pro API — mapping/identity enrichment only.

Docs:
- https://coinmarketcap.com/api/documentation/pro-api-reference/exchange
- GET https://pro-api.coinmarketcap.com/v1/exchange/market-pairs/latest
- GET https://pro-api.coinmarketcap.com/v1/exchange/map
- GET https://pro-api.coinmarketcap.com/v1/cryptocurrency/map

Keyless public map (not market-pairs):
- GET https://pro-api.coinmarketcap.com/public-api/v1/exchange/map

Auth header: X-CMC_PRO_API_KEY from CMC_PRO_API_KEY, COINMARKETCAP_API_KEY, or
CMC_API_KEY. Official market-pairs responses require a key (HTTP 403 / error
1005 without one). Never log the key value.

Pairs from this API are used only to attach a coin identity (CMC slug, matched
to a CoinGecko id when unique) so auto-mapping can succeed. They must not
qualify a trading pair's 30-day volume admission.
"""

from __future__ import annotations

import os
from typing import Any, Iterable, Optional

from ..config import VenueConfig
from ..http_util import HttpError
from ..retryutil import retry_call
from .common import RestClient
from .coingecko import CG_EXCHANGE_IDS

CMC_PRO_BASE = "https://pro-api.coinmarketcap.com"
CMC_PUBLIC_BASE = "https://pro-api.coinmarketcap.com/public-api"

# Official CoinMarketCap exchange slugs. Spot and swap may share a slug; we
# then filter on market_pairs[].category. Futures-only slugs are tried first
# for swap. These are CMC's own URL slugs, not invented hosts.
CMC_EXCHANGE_SLUGS: dict[tuple[str, str], list[str]] = {
    ("binance", "spot"): ["binance"],
    ("binance", "swap"): ["binance-futures", "binance"],
    ("bybit", "spot"): ["bybit"],
    ("bybit", "swap"): ["bybit"],
    ("okx", "spot"): ["okx"],
    ("okx", "swap"): ["okx"],
    ("gate", "spot"): ["gate-io"],
    ("gate", "swap"): ["gate-io-futures", "gate-io"],
    ("bitget", "spot"): ["bitget"],
    ("bitget", "swap"): ["bitget"],
    ("kraken", "spot"): ["kraken"],
    ("kraken", "swap"): ["kraken-futures"],
    ("hyperliquid", "swap"): ["hyperliquid"],
    ("aster", "swap"): ["aster", "aster-dex"],
    ("lighter", "swap"): ["lighter"],
}

SPOT_CATEGORIES = {"spot", "spots", ""}
# Dated "futures" are excluded from swap identity (same rule as the table).
SWAP_CATEGORIES = {"perpetual", "perpetuals", "swap", "swaps", "derivatives"}
DATED_FUTURE_CATEGORIES = {"futures", "future", "dated", "delivery"}

# Invert CG exchange ids so CMC rows can be merged into the same enrich index.
CG_ID_TO_VENUE_MT: dict[str, tuple[str, str]] = {ex: key for key, ex in CG_EXCHANGE_IDS.items()}


class CoinMarketCapKeyMissing(RuntimeError):
    """Market-pairs cannot be fetched because no official CMC API key is set."""


def cmc_api_key() -> Optional[str]:
    """Return the first configured official key. Never log the value."""
    for name in ("CMC_PRO_API_KEY", "COINMARKETCAP_API_KEY", "CMC_API_KEY"):
        val = os.environ.get(name)
        if val and val.strip():
            return val.strip()
    return None


def cmc_api_headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    key = cmc_api_key()
    if key:
        headers["X-CMC_PRO_API_KEY"] = key
    return headers


def _category_ok(category: str, market_type: str) -> bool:
    cat = (category or "").strip().lower()
    if market_type == "spot":
        return cat in SPOT_CATEGORIES or cat == "spot"
    if cat in DATED_FUTURE_CATEGORIES:
        return False
    if not cat:
        # Futures-only slugs often omit a useful category; allow and let the
        # caller decide via slug choice.
        return True
    return cat in SWAP_CATEGORIES


def normalize_cmc_pair(
    row: dict[str, Any],
    *,
    cg_exchange_id: str,
    market_type: str,
    slug_by_currency_id: Optional[dict[int, str]] = None,
    known_gecko_ids: Optional[set[str]] = None,
) -> Optional[dict[str, Any]]:
    """Turn one official CMC market pair into a ticker-shaped identity row."""
    if not isinstance(row, dict):
        return None
    if not _category_ok(str(row.get("category") or ""), market_type):
        return None
    base_obj = row.get("market_pair_base") or {}
    quote_obj = row.get("market_pair_quote") or {}
    base = str(base_obj.get("exchange_symbol") or base_obj.get("currency_symbol") or "").upper().strip()
    quote = str(quote_obj.get("exchange_symbol") or quote_obj.get("currency_symbol") or "").upper().strip()
    if not base or not quote:
        pair = str(row.get("market_pair") or "")
        if "/" in pair:
            base, quote = pair.split("/", 1)
            base, quote = base.upper().strip(), quote.upper().strip()
    if not base or not quote:
        return None
    currency_id = base_obj.get("currency_id")
    slug = None
    if slug_by_currency_id and currency_id is not None:
        try:
            slug = slug_by_currency_id.get(int(currency_id))
        except (TypeError, ValueError):
            slug = slug_by_currency_id.get(currency_id)  # type: ignore[arg-type]
    slug = (slug or "").strip().lower() or None
    gecko_id = None
    if slug and known_gecko_ids and slug in known_gecko_ids:
        gecko_id = slug
    elif slug and not known_gecko_ids:
        # Tests / callers that already know the slug is a gecko id may omit the set.
        gecko_id = slug
    if not gecko_id:
        return None
    out = dict(row)
    out["base"] = base
    out["target"] = quote
    out["coin_id"] = gecko_id
    out["_exchange_id"] = cg_exchange_id
    out["_source"] = "coinmarketcap"
    out["_cmc_slug"] = slug
    out["_cmc_category"] = row.get("category")
    return out


class CoinMarketCapAdapter:
    name = "coinmarketcap"
    docs_url = "https://coinmarketcap.com/api/documentation/pro-api-reference/exchange"

    def __init__(
        self,
        cfg: VenueConfig | None = None,
        session=None,
        base_url: str | None = None,
        *,
        attempts: int = 8,
    ):
        base = (base_url or (cfg.base_urls[0] if cfg and cfg.base_urls else CMC_PRO_BASE)).rstrip("/")
        self.cfg = cfg or VenueConfig(name="coinmarketcap", enabled=True, base_urls=[base])
        if not self.cfg.base_urls:
            self.cfg.base_urls = [base]
        self.client = RestClient(self.cfg, session=session)
        self.last_errors: list[dict] = []
        self.attempts = max(1, int(attempts))
        self._crypto_map: Optional[dict[int, str]] = None

    def has_key(self) -> bool:
        return bool(cmc_api_key())

    def _headers(self) -> dict[str, str]:
        return cmc_api_headers()

    def _get(self, bases: list[str], path: str, params: Optional[dict[str, Any]] = None):
        def _once():
            return self.client.get(bases, path, params=params, headers=self._headers())

        return retry_call(_once, attempts=self.attempts, label=f"coinmarketcap {path}", initial_sleep=1.5)

    def require_key(self) -> str:
        key = cmc_api_key()
        if not key:
            raise CoinMarketCapKeyMissing(
                "CoinMarketCap market-pairs require an official API key "
                "(CMC_PRO_API_KEY, COINMARKETCAP_API_KEY, or CMC_API_KEY). "
                "The keyless public-api path only covers /v1/exchange/map; "
                "/v1/exchange/market-pairs/latest officially returns error 1005 without a key."
            )
        return key

    def fetch_crypto_slug_map(self) -> dict[int, str]:
        """Official /v1/cryptocurrency/map -> currency id to slug."""
        if self._crypto_map is not None:
            return self._crypto_map
        self.require_key()
        out: dict[int, str] = {}
        start = 1
        limit = 5000
        while True:
            try:
                res = self._get(
                    self.cfg.base_urls,
                    "/v1/cryptocurrency/map",
                    params={"listing_status": "active", "start": start, "limit": limit},
                )
            except Exception as exc:
                self.last_errors.append(
                    {"market": "cryptocurrency_map", "error": str(exc), "status": getattr(exc, "status", None)}
                )
                break
            payload = res.data if isinstance(res.data, dict) else {}
            status = payload.get("status") or {}
            if status.get("error_code") not in (0, None, "0"):
                self.last_errors.append(
                    {
                        "market": "cryptocurrency_map",
                        "error": status.get("error_message") or "cmc_error",
                        "status": status.get("error_code"),
                    }
                )
                break
            rows = payload.get("data") or []
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    cid = int(row.get("id"))
                except (TypeError, ValueError):
                    continue
                slug = str(row.get("slug") or "").strip().lower()
                if slug:
                    out[cid] = slug
            if len(rows) < limit:
                break
            start += limit
        self._crypto_map = out
        return out

    def fetch_market_pairs(self, slug: str, *, start: int = 1, limit: int = 5000) -> list[dict[str, Any]]:
        """Paginate official /v1/exchange/market-pairs/latest for one slug."""
        self.require_key()
        collected: list[dict[str, Any]] = []
        cursor = start
        page_limit = min(max(int(limit), 1), 5000)
        while True:
            try:
                res = self._get(
                    self.cfg.base_urls,
                    "/v1/exchange/market-pairs/latest",
                    params={"slug": slug, "start": cursor, "limit": page_limit},
                )
            except Exception as exc:
                self.last_errors.append(
                    {"market": "market_pairs", "exchange": slug, "error": str(exc), "status": getattr(exc, "status", None)}
                )
                break
            payload = res.data if isinstance(res.data, dict) else {}
            status = payload.get("status") or {}
            if status.get("error_code") not in (0, None, "0"):
                self.last_errors.append(
                    {
                        "market": "market_pairs",
                        "exchange": slug,
                        "error": status.get("error_message") or "cmc_error",
                        "status": status.get("error_code"),
                    }
                )
                break
            data = payload.get("data") or {}
            pairs = data.get("market_pairs") if isinstance(data, dict) else None
            if not isinstance(pairs, list) or not pairs:
                if cursor == start:
                    self.last_errors.append(
                        {"market": "market_pairs", "exchange": slug, "error": "empty_market_pairs", "status": 200}
                    )
                break
            collected.extend(p for p in pairs if isinstance(p, dict))
            if len(pairs) < page_limit:
                break
            cursor += page_limit
        return collected

    def fetch_tickers_for_venue(
        self,
        venue: str,
        market_type: str,
        *,
        cg_exchange_id: str,
        known_gecko_ids: Optional[Iterable[str]] = None,
    ) -> list[dict[str, Any]]:
        slugs = CMC_EXCHANGE_SLUGS.get((venue, market_type)) or []
        if not slugs:
            return []
        known = set(known_gecko_ids or [])
        try:
            slug_map = self.fetch_crypto_slug_map()
        except CoinMarketCapKeyMissing:
            raise
        except Exception as exc:
            self.last_errors.append({"market": "cryptocurrency_map", "error": str(exc), "status": getattr(exc, "status", None)})
            slug_map = {}
        collected: list[dict[str, Any]] = []
        seen = set()
        for slug in slugs:
            rows = self.fetch_market_pairs(slug)
            for row in rows:
                t = normalize_cmc_pair(
                    row,
                    cg_exchange_id=cg_exchange_id,
                    market_type=market_type,
                    slug_by_currency_id=slug_map,
                    known_gecko_ids=known or None,
                )
                if not t:
                    continue
                key = (t["base"], t["target"], t["coin_id"])
                if key in seen:
                    continue
                seen.add(key)
                collected.append(t)
            if collected:
                break
        return collected

    def fetch_tickers_for_cg_exchange(
        self,
        cg_exchange_id: str,
        *,
        known_gecko_ids: Optional[Iterable[str]] = None,
    ) -> list[dict[str, Any]]:
        venue_mt = CG_ID_TO_VENUE_MT.get(cg_exchange_id)
        if not venue_mt:
            return []
        venue, market_type = venue_mt
        return self.fetch_tickers_for_venue(
            venue, market_type, cg_exchange_id=cg_exchange_id, known_gecko_ids=known_gecko_ids
        )
