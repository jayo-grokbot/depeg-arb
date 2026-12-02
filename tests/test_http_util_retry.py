from __future__ import annotations

import json

import pytest
import requests

from depeg_arb.http_util import (
    HttpError,
    _request,
    call_with_transient_retry,
    is_transient_transport_error,
)


SSL_WRONG_VERSION = (
    "HTTPSConnectionPool(host='api.dexscreener.com', port=443): Max retries exceeded "
    "with url: /tokens/v1/bsc/0xabc (Caused by SSLError(SSLError(1, "
    "'[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1029)')))"
)


class _Resp:
    def __init__(self, status: int, data, url: str):
        self.status_code = status
        self.url = url
        if isinstance(data, str):
            self.text = data
            self._data = None
            self._json_error = True
        else:
            self.text = json.dumps(data)
            self._data = data
            self._json_error = False

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._data


def _ssl_error() -> requests.exceptions.SSLError:
    return requests.exceptions.SSLError(SSL_WRONG_VERSION)


def test_request_retries_ssl_wrong_version_then_succeeds(monkeypatch):
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda _s: None)
    calls: list[str] = []
    official = "https://api.dexscreener.com"
    path = "/tokens/v1/bsc/0xabc"

    class Sess:
        def request(self, method, url, **_kwargs):
            calls.append(url)
            if len(calls) == 1:
                raise _ssl_error()
            return _Resp(200, {"ok": True}, url)

    result = _request("GET", [official], path, session=Sess(), timeout=5)
    assert result.data == {"ok": True}
    assert result.status == 200
    assert result.endpoint_used == official
    assert calls == [official + path, official + path]


def test_request_retries_ssl_up_to_three_then_raises(monkeypatch):
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda _s: None)
    calls: list[str] = []

    class Sess:
        def request(self, method, url, **_kwargs):
            calls.append(url)
            raise _ssl_error()

    with pytest.raises(HttpError) as ei:
        _request("GET", ["https://api.hyperliquid.xyz"], "/info", session=Sess(), timeout=5)
    assert ei.value.status is None
    assert "WRONG_VERSION_NUMBER" in str(ei.value)
    assert calls == ["https://api.hyperliquid.xyz/info"] * 3


@pytest.mark.parametrize("status", [404, 400, 429])
def test_request_does_not_short_retry_http_client_errors(monkeypatch, status):
    slept: list[float] = []
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda s: slept.append(s))
    calls = {"n": 0}

    class Sess:
        def request(self, method, url, **_kwargs):
            calls["n"] += 1
            return _Resp(status, f"err {status}", url)

    with pytest.raises(HttpError) as ei:
        _request("GET", ["https://api.dexscreener.com"], "/tokens/v1/bsc/0xabc", session=Sess(), timeout=5)
    assert ei.value.status == status
    assert calls["n"] == 1
    assert slept == []


def test_is_transient_transport_error_classifies_tls_and_http():
    assert is_transient_transport_error(_ssl_error()) is True
    wrapped = HttpError(f"Request failed https://api.dexscreener.com/x: {_ssl_error()}", url="https://api.dexscreener.com/x")
    assert is_transient_transport_error(wrapped) is True
    assert is_transient_transport_error(HttpError("HTTP 404 from x", status=404, url="x")) is False
    assert is_transient_transport_error(HttpError("HTTP 400 from x", status=400, url="x")) is False
    assert is_transient_transport_error(HttpError("HTTP 429 from x", status=429, url="x")) is False


def test_call_with_transient_retry_retries_then_succeeds(monkeypatch):
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda _s: None)
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        if calls["n"] == 1:
            raise HttpError(
                f"Request failed https://api.dexscreener.com/tokens/v1/bsc/0x: {_ssl_error()}",
                url="https://api.dexscreener.com/tokens/v1/bsc/0x",
            )
        return ("pairs", "https://api.dexscreener.com")

    assert call_with_transient_retry(fn) == ("pairs", "https://api.dexscreener.com")
    assert calls["n"] == 2


def test_call_with_transient_retry_does_not_retry_http_404(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda s: slept.append(s))
    calls = {"n": 0}

    def fn():
        calls["n"] += 1
        raise HttpError("HTTP 404 from https://api.dexscreener.com/x", status=404, url="https://api.dexscreener.com/x")

    with pytest.raises(HttpError) as ei:
        call_with_transient_retry(fn)
    assert ei.value.status == 404
    assert calls["n"] == 1
    assert slept == []


def test_uniswap_retries_transient_failure_on_one_chain_only(monkeypatch):
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda _s: None)
    from depeg_arb.adapters.onchain import UniswapAdapter
    from depeg_arb.config import VenueConfig
    from depeg_arb.models import MarketType, VenueInstrument

    weth = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    cake = "0x0e09fabb73bd3ade0a17ecc321fd13a19e81ce82"
    insts = [
        VenueInstrument(
            venue="uniswap",
            venue_symbol="WETH/USDC@ethereum",
            market_type=MarketType.SPOT,
            base_native="WETH",
            quote_native="USDC",
            chain="ethereum",
            contract=weth,
            pair_address="0xethpool",
        ),
        VenueInstrument(
            venue="uniswap",
            venue_symbol="CAKE/USDT@bsc",
            market_type=MarketType.SPOT,
            base_native="CAKE",
            quote_native="USDT",
            chain="bsc",
            contract=cake,
            pair_address="0xbscpool",
        ),
    ]
    eth_pair = {
        "chainId": "ethereum",
        "dexId": "uniswap",
        "pairAddress": "0xethpool",
        "priceUsd": "10",
        "priceNative": "10",
        "baseToken": {"address": weth, "symbol": "WETH"},
        "quoteToken": {"address": "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48", "symbol": "USDC"},
        "volume": {"h24": 1},
        "liquidity": {"usd": 1},
    }
    bsc_pair = {
        "chainId": "bsc",
        "dexId": "uniswap",
        "pairAddress": "0xbscpool",
        "priceUsd": "2",
        "priceNative": "2",
        "baseToken": {"address": cake, "symbol": "CAKE"},
        "quoteToken": {"address": "0x55d398326f99059ff775485246999027b3197955", "symbol": "USDT"},
        "volume": {"h24": 1},
        "liquidity": {"usd": 1},
    }
    seen: list[str] = []

    class _Index:
        def tokens(self, chain, addresses):
            seen.append(chain)
            if chain == "ethereum" and seen.count("ethereum") == 1:
                raise HttpError(
                    f"Request failed https://api.dexscreener.com/tokens/v1/ethereum/x: {_ssl_error()}",
                    url="https://api.dexscreener.com/tokens/v1/ethereum/x",
                )
            if chain == "ethereum":
                return [eth_pair], "https://api.dexscreener.com"
            return [bsc_pair], "https://api.dexscreener.com"

    adapter = UniswapAdapter(VenueConfig(name="uniswap", enabled=True, base_urls=["https://api.dexscreener.com"]))
    adapter.index = _Index()
    quotes = adapter.fetch_quotes(insts)
    assert adapter.last_errors == []
    assert {q.venue_symbol for q in quotes} == {"WETH/USDC@ethereum", "CAKE/USDT@bsc"}
    assert seen.count("ethereum") == 2
    assert seen.count("bsc") == 1


def test_uniswap_does_not_endlessly_retry_http_400(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("depeg_arb.http_util.time.sleep", lambda s: slept.append(s))
    from depeg_arb.adapters.onchain import UniswapAdapter
    from depeg_arb.config import VenueConfig
    from depeg_arb.models import MarketType, VenueInstrument

    weth = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
    insts = [
        VenueInstrument(
            venue="uniswap",
            venue_symbol="WETH/USDC@ethereum",
            market_type=MarketType.SPOT,
            base_native="WETH",
            quote_native="USDC",
            chain="ethereum",
            contract=weth,
        ),
    ]
    calls = {"n": 0}

    class _Index:
        def tokens(self, chain, addresses):
            calls["n"] += 1
            raise HttpError("HTTP 400 from https://api.dexscreener.com/tokens/v1/ethereum/x", status=400, url="https://api.dexscreener.com/tokens/v1/ethereum/x")

    adapter = UniswapAdapter(VenueConfig(name="uniswap", enabled=True, base_urls=["https://api.dexscreener.com"]))
    adapter.index = _Index()
    quotes = adapter.fetch_quotes(insts)
    assert quotes == []
    assert calls["n"] == 1
    assert slept == []
    assert len(adapter.last_errors) == 1
    assert adapter.last_errors[0]["status"] == 400
    assert adapter.last_errors[0]["chain"] == "ethereum"
