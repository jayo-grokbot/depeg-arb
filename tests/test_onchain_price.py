from depeg_arb.adapters.onchain import usd_price_for_requested, quote_from_dex_pair
from depeg_arb.models import MarketType, VenueInstrument
from decimal import Decimal


WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"

PAIR = {
    "chainId": "ethereum",
    "dexId": "uniswap",
    "pairAddress": "0xpair",
    "priceUsd": "1619.10",
    "priceNative": "1619.10",
    "baseToken": {"address": WETH, "symbol": "WETH"},
    "quoteToken": {"address": USDC, "symbol": "USDC"},
    "volume": {"h24": 10000000},
    "liquidity": {"usd": 50000000},
}


def test_weth_uses_price_usd():
    px, base, quote, inverted = usd_price_for_requested(PAIR, WETH, "ethereum")
    assert inverted is False
    assert px == Decimal("1619.10")
    assert base["symbol"] == "WETH"


def test_usdc_as_quote_is_inverted_to_about_one():
    px, base, quote, inverted = usd_price_for_requested(PAIR, USDC, "ethereum")
    assert inverted is True
    assert px == Decimal("1")
    assert base["symbol"] == "USDC"


def test_quote_object_for_usdc_not_weth_price():
    inst = VenueInstrument(
        venue="uniswap",
        venue_symbol="USDC/USD",
        market_type=MarketType.SPOT,
        base_native="USDC",
        quote_native="USD",
        chain="ethereum",
        contract=USDC,
    )
    q = quote_from_dex_pair(PAIR, venue="uniswap", inst=inst, notes=["t"], endpoint_used="x")
    assert q.price == Decimal("1")
    assert q.contract == USDC
    assert "price_inverted_from_quote_side" in q.notes
