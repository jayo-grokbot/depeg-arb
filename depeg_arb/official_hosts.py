"""Allow-list of official public market-data hosts used by this project.

The VPS relay will only forward to these hostnames. Never add unofficial
mirrors here.
"""

from __future__ import annotations

from urllib.parse import urlparse

OFFICIAL_HOSTS = frozenset(
    {
        "api.binance.com",
        "data-api.binance.vision",
        "fapi.binance.com",
        "api.gateio.ws",
        "api.bitget.com",
        "api.bybit.com",
        "api.bytick.com",
        "api.kraken.com",
        "futures.kraken.com",
        "www.okx.com",
        "api.hyperliquid.xyz",
        "fapi.asterdex.com",
        "mainnet.zklighter.elliot.ai",
        "api-v3.raydium.io",
        "api.dexscreener.com",
        "prices.curve.finance",
        "api.geckoterminal.com",
        "api.coingecko.com",
        "pro-api.coingecko.com",
        "api.coinpaprika.com",
        "pro-api.coinmarketcap.com",
    }
)


def hostname_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_official_url(url: str) -> bool:
    host = hostname_of(url)
    if not host:
        return False
    scheme = (urlparse(url).scheme or "").lower()
    if scheme not in {"https", "http"}:
        return False
    return host in OFFICIAL_HOSTS
