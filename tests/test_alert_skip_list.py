"""Alert skip list: match by canonical_id / coingecko_id, never by ticker alone."""

from pathlib import Path

from depeg_arb.config import load_alert_skip_canonical_ids, load_config, resolve_alert_skip_ids
from depeg_arb.models import AlertClass
from depeg_arb.scan.alerts import format_scan_report, scan_quotes, tradable_depegs
from tests.conftest import make_cfg, q
from tests.test_alerts import NOW


def test_skip_list_file_matches_canonical_and_coingecko_not_ticker(tmp_path: Path):
    path = tmp_path / "alert_skip_list.yaml"
    path.write_text(
        """
items:
  - canonical_id: asset:initia
    coingecko_id: initia
    aliases: [INIT]
  - canonical_id: asset:endurance
    coingecko_id: endurance
    aliases: [ACE]
  - canonical_id: asset:openai-prestocks-2
    coingecko_id: openai-prestocks-2
    aliases: [OPENAI]
  - canonical_id: asset:kor-protocol
    coingecko_id: kor-protocol
    aliases: [KOR]
""",
        encoding="utf-8",
    )
    ids = load_alert_skip_canonical_ids(path)
    assert "asset:initia" in ids
    assert "asset:endurance" in ids
    assert "asset:openai-prestocks-2" in ids
    assert "asset:kor-protocol" in ids
    # ticker-only or alias-only must not be treated as a match key
    assert "INIT" not in ids
    assert "ACE" not in ids
    assert "OPENAI" not in ids
    assert "KOR" not in ids
    assert "asset:INIT" not in ids


def test_bare_ticker_string_entries_are_ignored(tmp_path: Path):
    path = tmp_path / "skip.yaml"
    path.write_text("items: [INIT, ACE, OPENAI, KOR, asset:initia, initia]\n", encoding="utf-8")
    ids = load_alert_skip_canonical_ids(path)
    assert ids == frozenset({"asset:initia"})
    assert "INIT" not in ids
    assert "asset:ACE" not in ids


def test_alias_only_item_does_not_skip(tmp_path: Path):
    path = tmp_path / "skip.yaml"
    path.write_text("items:\n  - aliases: [ACE, INIT]\n    display_name: nope\n", encoding="utf-8")
    assert load_alert_skip_canonical_ids(path) == frozenset()


def test_format_scan_report_omits_skip_list_tokens_but_keeps_findings():
    quotes = [
        q("binance", "ACE/USDT", 100, now=NOW, canonical_id="asset:endurance", base="ACE"),
        q("okx", "ACE-USDT", 130, now=NOW, canonical_id="asset:endurance", base="ACE"),
        q("binance", "BTC/USDT", 100, now=NOW, canonical_id="asset:btc"),
        q("okx", "BTC-USDT", 130, now=NOW, canonical_id="asset:btc"),
    ]
    cfg = make_cfg(alert_skip_canonical_ids=frozenset({"asset:endurance"}))
    report = scan_quotes(quotes, cfg, now=NOW)
    cids = {f.canonical_id for f in tradable_depegs(report)}
    assert "asset:endurance" in cids
    assert "asset:btc" in cids
    block = format_scan_report(report)
    assert "【asset:endurance】" not in block
    assert "【asset:btc】" in block
    assert "已省略" not in block
    assert "ACE/USDT" not in block
    assert "BTC/USDT" in block


def test_skip_list_does_not_drop_unlisted_same_ticker():
    # Another ACE ticker (not Fusionist / asset:endurance) must still alert.
    quotes = [
        q("binance", "ACE/USDT", 100, now=NOW, canonical_id="asset:other-ace", base="ACE"),
        q("okx", "ACE-USDT", 130, now=NOW, canonical_id="asset:other-ace", base="ACE"),
    ]
    cfg = make_cfg(alert_skip_canonical_ids=frozenset({"asset:endurance", "asset:initia"}))
    report = scan_quotes(quotes, cfg, now=NOW)
    block = format_scan_report(report)
    assert "【asset:other-ace】" in block
    assert "已省略" not in block


def test_all_alerts_skipped_prints_nothing():
    quotes = [
        q("binance", "KOR/USDT", 100, now=NOW, canonical_id="asset:kor-protocol", base="KOR"),
        q("okx", "KOR-USDT", 130, now=NOW, canonical_id="asset:kor-protocol", base="KOR"),
    ]
    cfg = make_cfg(alert_skip_canonical_ids=frozenset({"asset:kor-protocol"}))
    report = scan_quotes(quotes, cfg, now=NOW)
    assert tradable_depegs(report)
    block = format_scan_report(report)
    assert block == ""
    assert "本轮无预警" not in block
    assert "【asset:kor-protocol】" not in block
    assert "已省略" not in block
    # Findings stay in the JSON/report object.
    assert any(f.canonical_id == "asset:kor-protocol" for f in report.findings)


def test_seeded_production_skip_list_has_all_four():
    path = Path(__file__).resolve().parents[1] / "fixtures" / "alert_skip_list.yaml"
    ids = load_alert_skip_canonical_ids(path)
    assert ids >= frozenset(
        {
            "asset:initia",
            "asset:endurance",
            "asset:openai-prestocks-2",
            "asset:kor-protocol",
        }
    )


def test_load_config_points_at_skip_list(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    skip = tmp_path / "skip.yaml"
    skip.write_text(
        "items:\n  - canonical_id: asset:initia\n    aliases: [INIT]\n",
        encoding="utf-8",
    )
    cfg_path.write_text(
        "timezone: Asia/Hong_Kong\n"
        "depeg:\n"
        "  default_threshold_bps: 1000\n"
        "  alert_skip_list: skip.yaml\n"
        "venues:\n"
        "  binance:\n"
        "    enabled: true\n"
        "    market_types: [spot]\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.alert_skip_list_path == skip.resolve()
    assert "asset:initia" in resolve_alert_skip_ids(cfg)
    assert "INIT" not in resolve_alert_skip_ids(cfg)
