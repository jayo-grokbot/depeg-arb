"""Official CoinPaprika public API — mapping/identity enrichment only.

Docs: https://api.coinpaprika.com/
Host: https://api.coinpaprika.com/v1  (no API key required for these public routes)

- GET /exchanges
- GET /exchanges/{exchange_id}/markets

Used to attach a coin identity to a venue listing (CoinPaprika base id such as
`btc-bitcoin` is matched to a CoinGecko id when the slug is already known).
Must not qualify a trading pair's 30-day volume admission.

Coverage is whatever the official API returns. As of 2026-11-29 this box saw
useful derivatives markets for binance-futures and kraken-futures; several
other perp venues had 0, 1, or a handful of markets, or no derivatives id.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from ..config import VenueConfig
from ..retryutil import retry_call
from .common import RestClient
from .coingecko import CG_EXCHANGE_IDS

COINPAPRIKA_BASE = "https://api.coinpaprika.com/v1"

# Official CoinPaprika exchange ids (from GET /exchanges).
PAPRIKA_EXCHANGE_IDS: dict[tuple[str, str], str] = {
    ("binance", "spot"): "binance",
    ("binance", "swap"): "binance-futures",
    ("bybit", "spot"): "bybit-spot",
    ("bybit", "swap"): "bybit-ex",  # listed officially; may have 0 markets
    ("gate", "spot"): "gateio",
    ("gate", "swap"): "gateio-futures",
    ("bitget", "spot"): "bitget",
    ("okx", "spot"): "okx",
    ("kraken", "spot"): "kraken",
    ("kraken", "swap"): "kraken-futures",
    ("hyperliquid", "swap"): "hyperliquid",
    ("aster", "swap"): "aster-dex",
}

CG_ID_TO_VENUE_MT: dict[str, tuple[str, str]] = {ex: key for key, ex in CG_EXCHANGE_IDS.items()}

SPOT_CATEGORIES = {"spot", "spots", ""}
SWAP_CATEGORIES = {"derivatives", "derivative", "perpetual", "perpetuals", "swap", "futures"}
# Paprika labels perps as "Derivatives" and does not always split dated futures.
# We still drop obvious dated symbols later if contract_type is present.


def paprika_id_to_gecko_id(paprika_id: str, known_gecko_ids: Optional[set[str]] = None) -> Optional[str]:
    """Map a CoinPaprika coin id (e.g. btc-bitcoin) onto a known CoinGecko id.

    Only returns a value when it matches `known_gecko_ids`. Never invents an id
    that CoinGecko has not already listed in the current markets/contract index.
    """
    pid = (paprika_id or "").strip().lower()
    if not pid:
        return None
    known = known_gecko_ids or set()
    if pid in known:
        return pid
    if "-" in pid:
        slug = pid.split("-", 1)[1].strip()
        if slug and slug in known:
            return slug
    return None


def normalize_paprika_market(
    row: dict[str, Any],
    *,
    cg_exchange_id: str,
    market_type: str,
    known_gecko_ids: Optional[set[str]] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(row, dict):
        return None
    cat = str(row.get("category") or "").strip().lower()
    if market_type == "spot":
        if cat and cat not in SPOT_CATEGORIES:
            return None
    else:
        if cat and cat not in SWAP_CATEGORIES:
            return None
    pair = str(row.get("pair") or "")
    base = str(row.get("base_currency_symbol") or "").upper().strip()
    quote = str(row.get("quote_currency_symbol") or "").upper().strip()
    if (not base or not quote) and "/" in pair:
        left, right = pair.split("/", 1)
        base = base or left.upper().strip()
        quote = quote or right.upper().strip()
    if not base or not quote:
        return None
    gecko_id = paprika_id_to_gecko_id(str(row.get("base_currency_id") or ""), known_gecko_ids)
    if not gecko_id:
        return None
    out = dict(row)
    out["base"] = base
    out["target"] = quote
    out["coin_id"] = gecko_id
    out["_exchange_id"] = cg_exchange_id
    out["_source"] = "coinpaprika"
    return out


class CoinPaprikaAdapter:
    name = "coinpaprika"
    docs_url = "https://api.coinpaprika.com/"

    def __init__(
        self,
        cfg: VenueConfig | None = None,
        session=None,
        base_url: str | None = None,
        *,
        attempts: int = 8,
    ):
        base = (base_url or (cfg.base_urls[0] if cfg and cfg.base_urls else COINPAPRIKA_BASE)).rstrip("/")
        self.cfg = cfg or VenueConfig(name="coinpaprika", enabled=True, base_urls=[base])
        if not self.cfg.base_urls:
            self.cfg.base_urls = [base]
        self.client = RestClient(self.cfg, session=session)
        self.last_errors: list[dict] = []
        self.attempts = max(1, int(attempts))

    def _get(self, path: str, params: Optional[dict[str, Any]] = None):
        def _once():
            return self.client.get(self.cfg.base_urls, path, params=params, headers={"Accept": "application/json"})

        return retry_call(_once, attempts=self.attempts, label=f"coinpaprika {path}", initial_sleep=1.2)

    def fetch_markets(self, exchange_id: str) -> list[dict[str, Any]]:
        if not exchange_id:
            return []
        try:
            res = self._get(f"/exchanges/{exchange_id}/markets")
        except Exception as exc:
            self.last_errors.append(
                {"market": "exchange_markets", "exchange": exchange_id, "error": str(exc), "status": getattr(exc, "status", None)}
            )
            return []
        rows = res.data if isinstance(res.data, list) else []
        if not rows:
            self.last_errors.append(
                {"market": "exchange_markets", "exchange": exchange_id, "error": "empty_markets", "status": 200}
            )
            return []
        return [r for r in rows if isinstance(r, dict)]

    def fetch_tickers_for_venue(
        self,
        venue: str,
        market_type: str,
        *,
        cg_exchange_id: str,
        known_gecko_ids: Optional[Iterable[str]] = None,
    ) -> list[dict[str, Any]]:
        ex_id = PAPRIKA_EXCHANGE_IDS.get((venue, market_type))
        if not ex_id:
            return []
        known = set(known_gecko_ids or [])
        rows = self.fetch_markets(ex_id)
        out: list[dict[str, Any]] = []
        seen = set()
        for row in rows:
            t = normalize_paprika_market(
                row, cg_exchange_id=cg_exchange_id, market_type=market_type, known_gecko_ids=known or None
            )
            if not t:
                continue
            key = (t["base"], t["target"], t["coin_id"])
            if key in seen:
                continue
            seen.add(key)
            out.append(t)
        return out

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
