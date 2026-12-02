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


def test_parse_curve_usd_price_uses_official_field():
    from depeg_arb.adapters.onchain import parse_curve_usd_price

    payload = {
        "data": {
            "address": "0xd533a949740bb3306d119cc777fa900ba034cd52",
            "usd_price": 0.42,
            "last_updated": "2026-11-30T00:00:00Z",
        }
    }
    assert parse_curve_usd_price(payload) == Decimal("0.42")


def test_pick_deepest_filters_pancake_and_curve_dex_ids():
    from depeg_arb.adapters.onchain import CURVE_DEX_IDS, PANCAKESWAP_DEX_IDS, pick_deepest

    pairs = [
        {"dexId": "uniswap", "liquidity": {"usd": 9_000_000}, "pairAddress": "uni"},
        {"dexId": "pancakeswapv3", "liquidity": {"usd": 2_000_000}, "pairAddress": "cake"},
        {"dexId": "curve", "liquidity": {"usd": 3_000_000}, "pairAddress": "crv"},
        {"dexId": "pancakeswap", "liquidity": {"usd": 1_000_000}, "pairAddress": "cake2"},
    ]
    cake = pick_deepest(pairs, PANCAKESWAP_DEX_IDS)
    assert cake["pairAddress"] == "cake"
    crv = pick_deepest(pairs, CURVE_DEX_IDS)
    assert crv["pairAddress"] == "crv"



def test_select_instrument_pool_honors_configured_pair_not_deepest():
    from depeg_arb.adapters.onchain import UNISWAP_DEX_IDS, select_instrument_pool

    token = WETH
    pairs = [
        {**PAIR, "pairAddress": "0xusdc", "liquidity": {"usd": 1_000_000}, "quoteToken": {"address": USDC, "symbol": "USDC"}},
        {
            **PAIR,
            "pairAddress": "0xusdt-deep",
            "liquidity": {"usd": 9_000_000},
            "quoteToken": {"address": "0xdac17f958d2ee523a2206206994597c13d831ec7", "symbol": "USDT"},
        },
    ]
    inst_usdc = VenueInstrument(
        venue="uniswap",
        venue_symbol="WETH/USDC@ethereum",
        market_type=MarketType.SPOT,
        base_native="WETH",
        quote_native="USDC",
        chain="ethereum",
        contract=token,
        pair_address="0xusdc",
    )
    inst_usdt = VenueInstrument(
        venue="uniswap",
        venue_symbol="WETH/USDT@ethereum",
        market_type=MarketType.SPOT,
        base_native="WETH",
        quote_native="USDT",
        chain="ethereum",
        contract=token,
        pair_address="0xusdt-deep",
    )
    assert select_instrument_pool(pairs, inst_usdc, dex_ids=UNISWAP_DEX_IDS)["pairAddress"] == "0xusdc"
    assert select_instrument_pool(pairs, inst_usdt, dex_ids=UNISWAP_DEX_IDS)["pairAddress"] == "0xusdt-deep"
    missing = VenueInstrument(
        venue="uniswap",
        venue_symbol="WETH/DAI@ethereum",
        market_type=MarketType.SPOT,
        base_native="WETH",
        quote_native="DAI",
        chain="ethereum",
        contract=token,
        pair_address="0xmissing",
    )
    assert select_instrument_pool(pairs, missing, dex_ids=UNISWAP_DEX_IDS) is None


def test_uniswap_fetch_quotes_emits_both_usdt_and_usdc_mappings():
    from depeg_arb.adapters.onchain import UniswapAdapter
    from depeg_arb.config import VenueConfig

    insts = [
        VenueInstrument(
            venue="uniswap",
            venue_symbol="WETH/USDC@ethereum",
            market_type=MarketType.SPOT,
            base_native="WETH",
            quote_native="USDC",
            chain="ethereum",
            contract=WETH,
            pair_address="0xusdc",
        ),
        VenueInstrument(
            venue="uniswap",
            venue_symbol="WETH/USDT@ethereum",
            market_type=MarketType.SPOT,
            base_native="WETH",
            quote_native="USDT",
            chain="ethereum",
            contract=WETH,
            pair_address="0xusdt",
        ),
    ]
    pairs = [
        {**PAIR, "pairAddress": "0xusdc", "priceUsd": "10", "liquidity": {"usd": 1}},
        {
            **PAIR,
            "pairAddress": "0xusdt",
            "priceUsd": "11",
            "liquidity": {"usd": 9_000_000},
            "quoteToken": {"address": "0xdac17f958d2ee523a2206206994597c13d831ec7", "symbol": "USDT"},
        },
    ]

    class _Index:
        def tokens(self, chain, addresses):
            assert chain == "ethereum"
            return pairs, "https://api.dexscreener.com/tokens/v1/ethereum/x"

    adapter = UniswapAdapter(VenueConfig(name="uniswap", enabled=True, base_urls=["https://api.dexscreener.com"]))
    adapter.index = _Index()
    quotes = adapter.fetch_quotes(insts)
    assert len(quotes) == 2
    by_sym = {q.venue_symbol: q for q in quotes}
    assert set(by_sym) == {"WETH/USDC@ethereum", "WETH/USDT@ethereum"}
    assert by_sym["WETH/USDC@ethereum"].pair_address == "0xusdc"
    assert by_sym["WETH/USDT@ethereum"].pair_address == "0xusdt"
    assert by_sym["WETH/USDC@ethereum"].price == Decimal("10")
    assert by_sym["WETH/USDT@ethereum"].price == Decimal("11")



def test_robinhood_quote_native_relabeled_usd_for_comparison():
    """Robinhood mappings keep USDG, but the DexScreener price is already USD."""
    from datetime import datetime, timezone
    from depeg_arb.config import AppConfig
    from depeg_arb.normalize import normalize_quotes

    inst = VenueInstrument(
        venue="uniswap",
        venue_symbol="NVDA/USDG@robinhood",
        market_type=MarketType.SPOT,
        base_native="NVDA",
        quote_native="USDG",
        chain="robinhood",
        contract="0xnvda",
    )
    pair = {
        "chainId": "robinhood",
        "dexId": "uniswap",
        "pairAddress": "0xrh",
        "priceUsd": "152.20",
        "priceNative": "152.20",
        "baseToken": {"address": "0xnvda", "symbol": "NVDA"},
        "quoteToken": {"address": "0xusdg", "symbol": "USDG"},
        "volume": {"h24": 100000},
        "liquidity": {"usd": 200000},
    }
    q = quote_from_dex_pair(pair, venue="uniswap", inst=inst, notes=["t"], endpoint_used="x")
    assert q.price == Decimal("152.20")
    assert q.quote_native == "USD"
    assert q.venue_symbol == "NVDA/USDG@robinhood"
    assert q.chain == "robinhood"

    # Non-Robinhood Uniswap quotes must still keep the mapping quote currency.
    eth = quote_from_dex_pair(PAIR, venue="uniswap", inst=VenueInstrument(
        venue="uniswap",
        venue_symbol="WETH/USDC@ethereum",
        market_type=MarketType.SPOT,
        base_native="WETH",
        quote_native="USDC",
        chain="ethereum",
        contract=WETH,
    ), notes=["t"], endpoint_used="x")
    assert eth.quote_native == "USDC"

    used, skipped = normalize_quotes([q], AppConfig(min_liquidity_usd=0), datetime.now(timezone.utc))
    assert skipped == []
    assert len(used) == 1
    assert used[0].price_usd == Decimal("152.20")
    assert used[0].skip_reason is None
