from depeg_arb.official_hosts import is_official_url, OFFICIAL_HOSTS
from depeg_arb.relay import forward
from depeg_arb.http_util import looks_like_geo_block, proxy_dict


def test_unofficial_host_rejected():
    code, body = forward({"method": "GET", "url": "https://evil.example.com/api"})
    assert code == 403
    assert body["ok"] is False
    assert "host_not_allowlisted" in body["error"]


def test_official_hosts_include_fallbacks():
    assert "data-api.binance.vision" in OFFICIAL_HOSTS
    assert "api.bytick.com" in OFFICIAL_HOSTS
    assert "prices.curve.finance" in OFFICIAL_HOSTS
    assert is_official_url("https://fapi.binance.com/fapi/v1/ticker/price")
    assert not is_official_url("https://binance-unofficial.example/api")
    assert not is_official_url("ftp://api.binance.com/x")


def test_method_not_allowed():
    code, body = forward({"method": "DELETE", "url": "https://api.binance.com/api/v3/ping"})
    assert code == 400
    assert "method_not_allowed" in body["error"]


def test_geo_detector():
    assert looks_like_geo_block(451, "Eligibility")
    assert looks_like_geo_block(403, "CloudFront configured to block access from your country")
    assert not looks_like_geo_block(404, "not found")
    assert not looks_like_geo_block(200, "ok")


def test_proxy_dict_socks():
    d = proxy_dict("socks5h://127.0.0.1:1080")
    assert d["https"] == "socks5h://127.0.0.1:1080"
    assert proxy_dict(None) is None


def test_official_hosts_include_cmc_and_paprika():
    from depeg_arb.official_hosts import is_official_url
    assert is_official_url("https://pro-api.coinmarketcap.com/v1/exchange/map")
    assert is_official_url("https://api.coinpaprika.com/v1/exchanges")
    assert not is_official_url("https://unofficial-cmc-mirror.example/v1/exchange/map")
