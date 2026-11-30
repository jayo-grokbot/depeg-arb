"""Build enabled venue adapters from config."""

from __future__ import annotations

from typing import Any

from ..config import AppConfig
from .binance import BinanceAdapter
from .cex_rest import BitgetAdapter, BybitAdapter, GateAdapter, KrakenAdapter, OkxAdapter
from .onchain import CurveAdapter, PancakeSwapAdapter, RaydiumAdapter, UniswapAdapter
from .perp_dex import AsterAdapter, HyperliquidAdapter, LighterAdapter


ADAPTERS = {
    "binance": BinanceAdapter,
    "gate": GateAdapter,
    "bitget": BitgetAdapter,
    "bybit": BybitAdapter,
    "kraken": KrakenAdapter,
    "okx": OkxAdapter,
    "hyperliquid": HyperliquidAdapter,
    "aster": AsterAdapter,
    "lighter": LighterAdapter,
    "uniswap": UniswapAdapter,
    "raydium": RaydiumAdapter,
    "curve": CurveAdapter,
    "pancakeswap": PancakeSwapAdapter,
}


def build_adapters(cfg: AppConfig, session=None) -> list[Any]:
    adapters = []
    for venue in cfg.enabled_venues():
        cls = ADAPTERS.get(venue.name)
        if cls is None:
            continue
        adapters.append(cls(venue, session=session))
    return adapters
