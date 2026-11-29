"""Live probe of official public endpoints for every configured venue.

Records HTTP status, the host that answered, a sample symbol/price if any,
and the bypass used (official fallback host, ccxt, or user proxy). Never
fakes a passing result.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

import requests

from .config import (
    ASTER_OFFICIAL_BASES,
    BINANCE_SPOT_OFFICIAL_BASES,
    BINANCE_USD_M_FUTURES_OFFICIAL_BASES,
    BITGET_OFFICIAL_BASES,
    BYBIT_OFFICIAL_BASES,
    DEFAULT_TZ,
    DEXSCREENER_OFFICIAL_BASES,
    GATE_OFFICIAL_BASES,
    HYPERLIQUID_OFFICIAL_BASES,
    KRAKEN_FUTURES_OFFICIAL_BASES,
    KRAKEN_SPOT_OFFICIAL_BASES,
    LIGHTER_OFFICIAL_BASES,
    OKX_OFFICIAL_BASES,
    RAYDIUM_OFFICIAL_BASES,
    env_proxy,
)
from .http_util import looks_like_geo_block


def _probe_get(url: str, *, timeout: float, proxy: Optional[str], headers=None, params=None) -> dict[str, Any]:
    proxies = {"http": proxy, "https": proxy} if proxy else None
    row: dict[str, Any] = {
        "url": url,
        "ok": False,
        "status": None,
        "error": None,
        "geo_block": False,
        "body_preview": "",
    }
    try:
        resp = requests.get(url, params=params, headers=headers, proxies=proxies, timeout=timeout)
        row["status"] = resp.status_code
        body = resp.text or ""
        row["body_preview"] = body[:240]
        row["geo_block"] = looks_like_geo_block(resp.status_code, body)
        if resp.status_code < 400 and not row["geo_block"]:
            try:
                row["json"] = resp.json()
                row["ok"] = True
            except ValueError:
                row["error"] = "invalid_json"
        else:
            row["error"] = f"HTTP {resp.status_code}"
    except requests.RequestException as exc:
        row["error"] = str(exc)
    return row


def _probe_post(url: str, json_body: Any, *, timeout: float, proxy: Optional[str]) -> dict[str, Any]:
    proxies = {"http": proxy, "https": proxy} if proxy else None
    row: dict[str, Any] = {
        "url": url,
        "ok": False,
        "status": None,
        "error": None,
        "geo_block": False,
        "body_preview": "",
    }
    try:
        resp = requests.post(url, json=json_body, headers={"Content-Type": "application/json"}, proxies=proxies, timeout=timeout)
        row["status"] = resp.status_code
        body = resp.text or ""
        row["body_preview"] = body[:240]
        row["geo_block"] = looks_like_geo_block(resp.status_code, body)
        if resp.status_code < 400 and not row["geo_block"]:
            try:
                row["json"] = resp.json()
                row["ok"] = True
            except ValueError:
                row["error"] = "invalid_json"
        else:
            row["error"] = f"HTTP {resp.status_code}"
    except requests.RequestException as exc:
        row["error"] = str(exc)
    return row


def _sample_from_list(data: Any, *keys_price) -> Optional[dict[str, Any]]:
    rows = data
    if isinstance(data, dict):
        for k in ("data", "result", "tickers", "list", "pairs"):
            if isinstance(data.get(k), list) and data.get(k):
                rows = data[k]
                break
            if isinstance(data.get(k), dict) and data.get(k):
                # kraken result: {PAIR: {...}}
                first_k, first_v = next(iter(data[k].items()))
                if isinstance(first_v, dict):
                    return {"symbol": first_k, "price": _pick_price(first_v, *keys_price), "raw_keys": list(first_v)[:8]}
                rows = list(data[k].values())
                break
    if isinstance(rows, list) and rows:
        first = rows[0]
        if isinstance(first, dict):
            symbol = first.get("symbol") or first.get("instId") or first.get("currency_pair") or first.get("contract") or first.get("name")
            return {"symbol": symbol, "price": _pick_price(first, *keys_price)}
    return None


def _pick_price(row: dict, *keys) -> Any:
    for k in keys or (
        "price",
        "last",
        "lastPrice",
        "lastPr",
        "close",
        "markPx",
        "midPx",
        "markPrice",
        "last_trade_price",
    ):
        if k in row and row[k] not in (None, ""):
            v = row[k]
            if isinstance(v, (list, tuple)) and v:
                return v[0]
            return v
    return None


def _summarize(venue: str, market: str, attempts: list[dict[str, Any]], *, docs: str, bypass: str | None = None) -> dict[str, Any]:
    ok = next((a for a in attempts if a.get("ok")), None)
    chosen = ok or (attempts[-1] if attempts else {})
    sample = None
    if ok and "json" in ok:
        sample = _sample_from_list(ok["json"])
        # special cases filled by caller if needed
    return {
        "venue": venue,
        "market": market,
        "ok": bool(ok),
        "status": chosen.get("status"),
        "endpoint": (ok or chosen).get("url"),
        "docs_url": docs,
        "bypass": bypass if ok and bypass else (None if ok else "none_succeeded"),
        "geo_block": any(a.get("geo_block") for a in attempts),
        "sample": sample,
        "error": None if ok else (chosen.get("error") or "failed"),
        "attempts": [
            {
                "url": a.get("url"),
                "status": a.get("status"),
                "ok": a.get("ok"),
                "geo_block": a.get("geo_block"),
                "error": a.get("error"),
            }
            for a in attempts
        ],
    }



def _append_coingecko_probe_fills(rows: list[dict[str, Any]], *, timeout: float, proxy: Optional[str]) -> dict[str, Any]:
    """For venue probe rows that failed, attach a CoinGecko temporary substitute.

    Does not flip the original row to ok=true (that would hide the block).
    Extra rows are labelled source=coingecko and tradable=false.
    """
    from .adapters.coingecko import (
        CG_EXCHANGE_IDS,
        CoinGeckoAdapter,
        coingecko_base_url,
        pick_exchange_ticker,
    )
    from .config import VenueConfig

    failed = [r for r in rows if not r.get("ok")]
    meta: dict[str, Any] = {
        "temporary": True,
        "docs_url": "https://docs.coingecko.com/reference/coins-markets",
        "used": False,
        "note": "all_venues_ok",
        "fills": [],
        "errors": [],
    }
    if not failed:
        return meta
    try:
        vcfg = VenueConfig(
            name="coingecko",
            enabled=True,
            base_urls=[coingecko_base_url()],
            https_proxy=proxy,
            timeout_seconds=timeout,
        )
        gecko = CoinGeckoAdapter(vcfg, base_url=vcfg.base_urls[0], min_interval=1.2)
        markets = gecko.fetch_markets(["bitcoin"])
        btc = markets.get("bitcoin") or {}
        market_px = btc.get("current_price")
        market_vol = btc.get("total_volume")
        for r in failed:
            venue = r.get("venue") or ""
            market = r.get("market") or "spot"
            ex_id = CG_EXCHANGE_IDS.get((venue, market))
            sample = None
            endpoint = btc.get("_endpoint") or (vcfg.base_urls[0] + "/coins/markets")
            if ex_id:
                tickers = gecko.fetch_exchange_tickers(ex_id, ["bitcoin"])
                picked = pick_exchange_ticker(tickers, "bitcoin", market)
                if picked:
                    last = (picked.get("converted_last") or {}).get("usd") or picked.get("last")
                    vol = (picked.get("converted_volume") or {}).get("usd")
                    sample = {
                        "symbol": f"{picked.get('base')}/{picked.get('target')}",
                        "price": last,
                        "volume_24h_usd": vol,
                        "source": "coingecko",
                        "tradable": False,
                        "filling_for": venue,
                        "cg_exchange": ex_id,
                    }
                    endpoint = picked.get("_endpoint") or f"{vcfg.base_urls[0]}/exchanges/{ex_id}/tickers"
            if sample is None and market_px is not None:
                sample = {
                    "symbol": "bitcoin",
                    "price": market_px,
                    "volume_24h_usd": market_vol,
                    "source": "coingecko",
                    "tradable": False,
                    "filling_for": venue,
                    "field": "coins/markets",
                }
            r["coingecko_substitute"] = sample
            fill = {
                "venue": f"coingecko:{venue}",
                "market": market,
                "ok": bool(sample and sample.get("price") is not None),
                "status": 200 if sample and sample.get("price") is not None else None,
                "endpoint": endpoint,
                "docs_url": "https://docs.coingecko.com/reference/exchanges-id-tickers" if ex_id else "https://docs.coingecko.com/reference/coins-markets",
                "bypass": "temporary_coingecko_fallback",
                "geo_block": False,
                "sample": sample,
                "error": None if sample and sample.get("price") is not None else "coingecko_no_ticker_or_markets",
                "attempts": [],
                "source": "coingecko",
                "tradable": False,
                "temporary_fallback": True,
                "filling_for": venue,
            }
            rows.append(fill)
            meta["fills"].append({"filling_for": venue, "market": market, "ok": fill["ok"], "cg_exchange": ex_id})
        meta["used"] = any(f["ok"] for f in meta["fills"])
        meta["note"] = "temporary_fallback_for_failed_venues"
        if gecko.last_errors:
            # Never include request headers or keys.
            meta["errors"] = [
                {"exchange": e.get("exchange"), "status": e.get("status"), "market": e.get("market")}
                for e in gecko.last_errors
            ]
    except Exception as exc:
        meta["note"] = "coingecko_fallback_failed"
        meta["errors"] = [{"error": type(exc).__name__}]
    return meta


def run_probe(*, timeout: float = 20.0, https_proxy: Optional[str] = None, tz_name: str = DEFAULT_TZ) -> dict[str, Any]:
    proxy = https_proxy or env_proxy()
    rows: list[dict[str, Any]] = []

    # Binance spot: official + vision fallback
    attempts = []
    for base in BINANCE_SPOT_OFFICIAL_BASES:
        attempts.append(_probe_get(f"{base}/api/v3/ticker/price", timeout=timeout, proxy=proxy, params={"symbol": "BTCUSDT"}))
    bypass = None
    if attempts and not attempts[0].get("ok") and any(a.get("ok") and "binance.vision" in (a.get("url") or "") for a in attempts):
        bypass = "official_market_data_host data-api.binance.vision"
    row = _summarize("binance", "spot", attempts, docs="https://developers.binance.com/docs/binance-spot-api-docs/faqs/market_data_only", bypass=bypass)
    if row["ok"] and not row.get("sample"):
        js = next(a.get("json") for a in attempts if a.get("ok"))
        if isinstance(js, dict):
            row["sample"] = {"symbol": js.get("symbol"), "price": js.get("price")}
        elif isinstance(js, list) and js:
            row["sample"] = {"symbol": js[0].get("symbol"), "price": js[0].get("price")}
    rows.append(row)

    # Binance futures
    attempts = [_probe_get(f"{BINANCE_USD_M_FUTURES_OFFICIAL_BASES[0]}/fapi/v1/ticker/price", timeout=timeout, proxy=proxy, params={"symbol": "BTCUSDT"})]
    row = _summarize("binance", "swap", attempts, docs="https://developers.binance.com/docs/derivatives/usds-margined-futures", bypass="user_proxy_required" if not attempts[0].get("ok") else None)
    if row["ok"]:
        js = attempts[0].get("json")
        if isinstance(js, dict):
            row["sample"] = {"symbol": js.get("symbol"), "price": js.get("price")}
    rows.append(row)

    # Gate spot + swap
    attempts = [_probe_get(f"{GATE_OFFICIAL_BASES[0]}/api/v4/spot/tickers", timeout=timeout, proxy=proxy, params={"currency_pair": "BTC_USDT"})]
    row = _summarize("gate", "spot", attempts, docs="https://www.gate.com/docs/developers/apiv4/en/")
    if row["ok"]:
        js = attempts[0]["json"]
        if isinstance(js, list) and js:
            row["sample"] = {"symbol": js[0].get("currency_pair"), "price": js[0].get("last")}
    rows.append(row)
    attempts = [_probe_get(f"{GATE_OFFICIAL_BASES[0]}/api/v4/futures/usdt/tickers", timeout=timeout, proxy=proxy, params={"contract": "BTC_USDT"})]
    row = _summarize("gate", "swap", attempts, docs="https://www.gate.com/docs/developers/apiv4/en/")
    if row["ok"]:
        js = attempts[0]["json"]
        if isinstance(js, list) and js:
            row["sample"] = {"symbol": js[0].get("contract"), "price": js[0].get("last")}
        elif isinstance(js, dict):
            row["sample"] = {"symbol": js.get("contract"), "price": js.get("last")}
    rows.append(row)

    # Bitget
    attempts = [_probe_get(f"{BITGET_OFFICIAL_BASES[0]}/api/v2/spot/market/tickers", timeout=timeout, proxy=proxy, params={"symbol": "BTCUSDT"})]
    row = _summarize("bitget", "spot", attempts, docs="https://www.bitget.com/api-doc/spot/market/Get-Tickers")
    if row["ok"]:
        data = (attempts[0]["json"] or {}).get("data") if isinstance(attempts[0]["json"], dict) else attempts[0]["json"]
        if isinstance(data, list) and data:
            row["sample"] = {"symbol": data[0].get("symbol"), "price": data[0].get("lastPr")}
    rows.append(row)
    attempts = [_probe_get(f"{BITGET_OFFICIAL_BASES[0]}/api/v2/mix/market/tickers", timeout=timeout, proxy=proxy, params={"productType": "USDT-FUTURES"})]
    row = _summarize("bitget", "swap", attempts, docs="https://www.bitget.com/api-doc/contract/market/Get-All-Symbol-Ticker")
    if row["ok"]:
        data = (attempts[0]["json"] or {}).get("data") if isinstance(attempts[0]["json"], dict) else None
        if isinstance(data, list) and data:
            row["sample"] = {"symbol": data[0].get("symbol"), "price": data[0].get("lastPr")}
    rows.append(row)

    # Bybit official hosts
    attempts = []
    for base in BYBIT_OFFICIAL_BASES:
        attempts.append(_probe_get(f"{base}/v5/market/tickers", timeout=timeout, proxy=proxy, params={"category": "spot", "symbol": "BTCUSDT"}))
    bypass = None
    if attempts and not attempts[0].get("ok") and any(a.get("ok") and "bytick" in (a.get("url") or "") for a in attempts):
        bypass = "official_second_host api.bytick.com"
    row = _summarize("bybit", "spot", attempts, docs="https://bybit-exchange.github.io/docs/v5/market/tickers", bypass=bypass)
    if row["ok"]:
        js = next(a["json"] for a in attempts if a.get("ok"))
        lst = ((js or {}).get("result") or {}).get("list") or []
        if lst:
            row["sample"] = {"symbol": lst[0].get("symbol"), "price": lst[0].get("lastPrice")}
    rows.append(row)
    attempts = []
    for base in BYBIT_OFFICIAL_BASES:
        attempts.append(_probe_get(f"{base}/v5/market/tickers", timeout=timeout, proxy=proxy, params={"category": "linear", "symbol": "BTCUSDT"}))
    bypass = None
    if attempts and not attempts[0].get("ok") and any(a.get("ok") and "bytick" in (a.get("url") or "") for a in attempts):
        bypass = "official_second_host api.bytick.com"
    row = _summarize("bybit", "swap", attempts, docs="https://bybit-exchange.github.io/docs/v5/market/tickers", bypass=bypass)
    if row["ok"]:
        js = next(a["json"] for a in attempts if a.get("ok"))
        lst = ((js or {}).get("result") or {}).get("list") or []
        if lst:
            row["sample"] = {"symbol": lst[0].get("symbol"), "price": lst[0].get("lastPrice")}
    rows.append(row)

    # Kraken spot + futures
    attempts = [_probe_get(f"{KRAKEN_SPOT_OFFICIAL_BASES[0]}/0/public/Ticker", timeout=timeout, proxy=proxy, params={"pair": "XBTUSDT"})]
    row = _summarize("kraken", "spot", attempts, docs="https://docs.kraken.com/api/docs/rest-api/get-ticker-information")
    if row["ok"]:
        result = (attempts[0]["json"] or {}).get("result") or {}
        if result:
            k, v = next(iter(result.items()))
            last = (v.get("c") or [None])[0] if isinstance(v, dict) else None
            row["sample"] = {"symbol": k, "price": last}
    rows.append(row)
    attempts = [_probe_get(f"{KRAKEN_FUTURES_OFFICIAL_BASES[0]}/derivatives/api/v3/tickers", timeout=timeout, proxy=proxy)]
    row = _summarize("kraken", "swap", attempts, docs="https://docs.kraken.com/api/docs/futures-api/trading/get-tickers")
    if row["ok"]:
        tickers = (attempts[0]["json"] or {}).get("tickers") or []
        if tickers:
            row["sample"] = {"symbol": tickers[0].get("symbol"), "price": tickers[0].get("last")}
    rows.append(row)

    # OKX
    attempts = [_probe_get(f"{OKX_OFFICIAL_BASES[0]}/api/v5/market/ticker", timeout=timeout, proxy=proxy, params={"instId": "BTC-USDT"})]
    row = _summarize("okx", "spot", attempts, docs="https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers")
    if row["ok"]:
        data = (attempts[0]["json"] or {}).get("data") or []
        if data:
            row["sample"] = {"symbol": data[0].get("instId"), "price": data[0].get("last")}
    rows.append(row)
    attempts = [_probe_get(f"{OKX_OFFICIAL_BASES[0]}/api/v5/market/ticker", timeout=timeout, proxy=proxy, params={"instId": "BTC-USDT-SWAP"})]
    row = _summarize("okx", "swap", attempts, docs="https://www.okx.com/docs-v5/en/#order-book-trading-market-data-get-tickers")
    if row["ok"]:
        data = (attempts[0]["json"] or {}).get("data") or []
        if data:
            row["sample"] = {"symbol": data[0].get("instId"), "price": data[0].get("last")}
    rows.append(row)

    # Hyperliquid
    attempts = [_probe_post(f"{HYPERLIQUID_OFFICIAL_BASES[0]}/info", {"type": "allMids"}, timeout=timeout, proxy=proxy)]
    row = _summarize("hyperliquid", "swap", attempts, docs="https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint")
    if row["ok"]:
        js = attempts[0]["json"]
        if isinstance(js, dict) and "BTC" in js:
            row["sample"] = {"symbol": "BTC", "price": js.get("BTC")}
        elif isinstance(js, dict) and js:
            k, v = next(iter(js.items()))
            row["sample"] = {"symbol": k, "price": v}
    rows.append(row)

    # Aster
    attempts = []
    for path in ("/fapi/v3/ticker/price", "/fapi/v1/ticker/price"):
        attempts.append(_probe_get(f"{ASTER_OFFICIAL_BASES[0]}{path}", timeout=timeout, proxy=proxy, params={"symbol": "BTCUSDT"}))
        if attempts[-1].get("ok"):
            break
    row = _summarize("aster", "swap", attempts, docs="https://docs.asterdex.com/for-developers/aster-api/api-documentation")
    if row["ok"]:
        js = next(a["json"] for a in attempts if a.get("ok"))
        if isinstance(js, dict):
            row["sample"] = {"symbol": js.get("symbol"), "price": js.get("price")}
        elif isinstance(js, list) and js:
            row["sample"] = {"symbol": js[0].get("symbol"), "price": js[0].get("price")}
    rows.append(row)

    # Lighter
    attempts = [_probe_get(f"{LIGHTER_OFFICIAL_BASES[0]}/api/v1/orderBookDetails", timeout=timeout, proxy=proxy)]
    row = _summarize("lighter", "swap", attempts, docs="https://docs.lighter.xyz/developers/integration-guides/market-data")
    if row["ok"]:
        books = (attempts[0]["json"] or {}).get("order_book_details") or []
        if books:
            row["sample"] = {"symbol": books[0].get("symbol"), "price": books[0].get("last_trade_price") or books[0].get("mark_price")}
    rows.append(row)

    # Uniswap via DexScreener (WETH)
    weth = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
    attempts = [_probe_get(f"{DEXSCREENER_OFFICIAL_BASES[0]}/tokens/v1/ethereum/{weth}", timeout=timeout, proxy=proxy)]
    row = _summarize("uniswap", "spot", attempts, docs="https://docs.dexscreener.com/api/reference")
    if row["ok"]:
        pairs = attempts[0]["json"]
        if isinstance(pairs, list):
            uni = [p for p in pairs if str(p.get("dexId") or "").lower().startswith("uniswap")]
            pick = uni[0] if uni else (pairs[0] if pairs else None)
            if pick:
                row["sample"] = {
                    "symbol": f"{(pick.get('baseToken') or {}).get('symbol')}/{(pick.get('quoteToken') or {}).get('symbol')}",
                    "price": pick.get("priceUsd"),
                    "dexId": pick.get("dexId"),
                }
    rows.append(row)

    # Raydium official mint price (wSOL)
    wsol = "So11111111111111111111111111111111111111112"
    attempts = [_probe_get(f"{RAYDIUM_OFFICIAL_BASES[0]}/mint/price", timeout=timeout, proxy=proxy, params={"mints": wsol})]
    row = _summarize("raydium", "spot", attempts, docs="https://docs.raydium.io/api-reference/api-v3-endpoints/mint/get-mint-prices")
    if row["ok"]:
        data = (attempts[0]["json"] or {}).get("data") if isinstance(attempts[0]["json"], dict) else None
        if isinstance(data, dict) and data:
            k, v = next(iter(data.items()))
            row["sample"] = {"symbol": "SOL", "mint": k, "price": v}
    rows.append(row)

    now = datetime.now(ZoneInfo(tz_name))
    cg_meta = _append_coingecko_probe_fills(rows, timeout=timeout, proxy=proxy)
    return {
        "probed_at": now.isoformat(),
        "timezone": tz_name,
        "https_proxy_configured": bool(proxy),
        "coingecko_fallback": cg_meta,
        "results": rows,
    }
