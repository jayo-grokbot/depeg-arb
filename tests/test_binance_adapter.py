from depeg_arb.adapters.binance import BinanceAdapter, is_usd_m_perpetual
from depeg_arb.config import VenueConfig
from depeg_arb.models import MarketType


EXCHANGE_INFO = {
    "symbols": [
        {
            "symbol": "CXMTUSDT",
            "pair": "CXMTUSDT",
            "contractType": "TRADIFI_PERPETUAL",
            "status": "TRADING",
            "baseAsset": "CXMT",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "underlyingType": "CN_EQUITY",
            "deliveryDate": 4133404800000,
        },
        {
            "symbol": "XAUUSDT",
            "pair": "XAUUSDT",
            "contractType": "TRADIFI_PERPETUAL",
            "status": "TRADING",
            "baseAsset": "XAU",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "underlyingType": "COMMODITY",
            "deliveryDate": 4133404800000,
        },
        {
            "symbol": "BTCUSDT",
            "pair": "BTCUSDT",
            "contractType": "PERPETUAL",
            "status": "TRADING",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
        },
        {
            "symbol": "BTCUSDT_250328",
            "pair": "BTCUSDT",
            "contractType": "CURRENT_QUARTER",
            "status": "TRADING",
            "baseAsset": "BTC",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "deliveryDate": 1743120000000,
        },
        {
            "symbol": "ETHUSDT_250627",
            "pair": "ETHUSDT",
            "contractType": "NEXT_QUARTER",
            "status": "TRADING",
            "baseAsset": "ETH",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "deliveryDate": 1750982400000,
        },
        {
            "symbol": "AAPLUSDT",
            "pair": "AAPLUSDT",
            "contractType": "TRADIFI_PERPETUAL",
            "status": "PENDING_TRADING",
            "baseAsset": "AAPL",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "underlyingType": "EQUITY",
        },
    ]
}


class _FakeRes:
    def __init__(self, data):
        self.data = data
        self.endpoint_used = "https://fapi.binance.com/fapi/v1/exchangeInfo"


class _FakeClient:
    def __init__(self, data):
        self.data = data
        self.paths = []

    def get(self, bases, path, params=None):
        self.paths.append(path)
        return _FakeRes(self.data)


def _adapter(market_types):
    cfg = VenueConfig(
        name="binance",
        enabled=True,
        market_types=list(market_types),
        base_urls=["https://data-api.binance.vision"],
        futures_base_urls=["https://fapi.binance.com"],
    )
    adapter = BinanceAdapter(cfg)
    adapter.fut_client = _FakeClient(EXCHANGE_INFO)
    return adapter


def test_is_usd_m_perpetual_includes_tradifi_only():
    assert is_usd_m_perpetual("PERPETUAL")
    assert is_usd_m_perpetual("TRADIFI_PERPETUAL")
    assert not is_usd_m_perpetual("CURRENT_QUARTER")
    assert not is_usd_m_perpetual("NEXT_QUARTER")
    assert not is_usd_m_perpetual("")
    assert not is_usd_m_perpetual(None)


def test_tradifi_perpetual_listed_as_swap_like_regular_perp():
    items = _adapter(["swap"])._list_usd_m()
    by_id = {i.venue_instrument_id: i for i in items}
    assert set(by_id) == {"CXMTUSDT", "XAUUSDT", "BTCUSDT"}

    cxmt = by_id["CXMTUSDT"]
    assert cxmt.market_type == MarketType.SWAP
    assert cxmt.venue_symbol == "CXMT/USDT:USDT"
    assert cxmt.base_native == "CXMT"
    assert cxmt.quote_native == "USDT"
    assert cxmt.settle == "USDT"

    assert by_id["BTCUSDT"].market_type == MarketType.SWAP
    assert by_id["BTCUSDT"].venue_symbol == "BTC/USDT:USDT"
    assert by_id["XAUUSDT"].market_type == MarketType.SWAP
    assert by_id["XAUUSDT"].venue_symbol == "XAU/USDT:USDT"


def test_dated_futures_excluded_when_only_swap_wanted():
    items = _adapter(["swap"])._list_usd_m()
    types = {i.venue_instrument_id: i.market_type for i in items}
    assert "BTCUSDT_250328" not in types
    assert "ETHUSDT_250627" not in types
    assert all(i.market_type == MarketType.SWAP for i in items)


def test_dated_futures_are_future_when_futures_wanted():
    items = _adapter(["swap", "future"])._list_usd_m()
    by_id = {i.venue_instrument_id: i for i in items}
    assert by_id["CXMTUSDT"].market_type == MarketType.SWAP
    assert by_id["BTCUSDT_250328"].market_type == MarketType.FUTURE
    assert by_id["ETHUSDT_250627"].market_type == MarketType.FUTURE
    assert by_id["BTCUSDT_250328"].venue_symbol == "BTCUSDT_250328"


def test_non_trading_tradifi_is_skipped():
    items = _adapter(["swap"])._list_usd_m()
    assert all(i.venue_instrument_id != "AAPLUSDT" for i in items)
