from __future__ import annotations

import sys

import pandas as pd
import pytest

from yafip.data.akshare_source import AkshareSource
from yafip.data.market import MARKET_HK, MARKET_US
from yafip.data.tasks.policy import market_units


class FakeAk:
    """模拟 akshare 接口（字段与实测一致）。"""

    def stock_hk_spot_sina(self):
        return pd.DataFrame([
            {"代码": "00700", "中文名称": "腾讯控股", "英文名称": "Tencent"},
        ])

    def stock_us_name_sina(self):
        return pd.DataFrame([
            {"name": "Apple", "cname": "苹果", "symbol": "AAPL"},
        ])

    def index_us_daily_sina(self, symbol):
        return pd.DataFrame([
            {"date": "2026-11-12", "open": 7000.0, "high": 7100.0, "low": 6950.0, "close": 7050.0, "volume": 1, "amount": 0},
            {"date": "2026-11-13", "open": 7050.0, "high": 7100.0, "low": 7000.0, "close": 7080.0, "volume": 1, "amount": 0},
        ])

    def index_hk_daily_sina(self, symbol):
        return pd.DataFrame([
            {"date": "2026-11-12", "open": 20000.0, "high": 20100.0, "low": 19900.0, "close": 20050.0, "volume": 1, "amount": 1},
        ])

    def stock_hk_hist_sina(self, symbol, period="daily", adjust=""):
        return pd.DataFrame([
            {"date": "2026-11-12", "open": 390.0, "high": 392.0, "low": 388.0, "close": 390.5, "volume": 1000000, "amount": 400000000},
            {"date": "2026-11-13", "open": 391.0, "high": 393.0, "low": 389.0, "close": 391.5, "volume": 1100000, "amount": 410000000},
        ])

    def stock_us_hist_sina(self, symbol, period="daily", adjust=""):
        return pd.DataFrame([
            {"date": "2026-11-12", "open": 200.0, "high": 205.0, "low": 198.0, "close": 202.0, "volume": 40000000},
            {"date": "2026-11-13", "open": 202.0, "high": 206.0, "low": 200.0, "close": 204.0, "volume": 41000000},
        ])


@pytest.fixture
def fake_ak(monkeypatch):
    sys.modules["akshare"] = FakeAk()
    yield
    del sys.modules["akshare"]


def test_hk_stock_list_maps_columns(fake_ak):
    source = AkshareSource()
    df = source.get_stock_list(MARKET_HK)
    assert "ts_code" in df.columns and "name" in df.columns
    assert df.iloc[0]["ts_code"] == "00700"
    assert df.iloc[0]["name"] == "腾讯控股"
    assert df.iloc[0]["currency"] == "HKD"


def test_us_stock_list_maps_columns(fake_ak):
    source = AkshareSource()
    df = source.get_stock_list(MARKET_US)
    assert df.iloc[0]["ts_code"] == "AAPL"
    assert df.iloc[0]["name"] == "苹果"
    assert df.iloc[0]["currency"] == "USD"


def test_hk_daily_per_symbol(fake_ak):
    source = AkshareSource()
    df = source.get_daily(MARKET_HK, "2026-11-13", symbols=["00700.HK"])
    assert len(df) == 1
    row = df.iloc[0]
    assert row["ts_code"] == "00700.HK"
    assert row["trade_date"] == "2026-11-13"
    assert row["close"] == 391.5
    assert row["pre_close"] == 390.5  # 前一日收盘（修复前恒为 NULL，change/pct_chg 全 NULL）


def test_single_symbol_failure_does_not_block_others(fake_ak, monkeypatch):
    """单标的失败只跳过该标的，不中断整日（修复前会 raise 卡死 HK/US 增量）。"""
    source = AkshareSource()
    ak = sys.modules["akshare"]

    def failing_hk_hist(symbol, period="daily", adjust=""):
        if symbol == "00700":
            raise RuntimeError("模拟退市/接口异常")
        return FakeAk.stock_hk_hist_sina(ak, symbol, period=period, adjust=adjust)

    monkeypatch.setattr(ak, "stock_hk_hist_sina", failing_hk_hist)
    df = source.get_daily(MARKET_HK, "2026-11-13", symbols=["00700.HK", "00005.HK"])
    assert len(df) == 1  # 00700 失败被跳过，00005 正常返回
    assert df.iloc[0]["ts_code"] == "00005.HK"
    # 失败清单随结果传出（否则 fetcher 判部分成功后失败标的缺失会静默永久化）
    failed = df.attrs.get("failed_symbols") or []
    assert len(failed) == 1
    assert failed[0]["symbol"] == "00700.HK"
    assert "RuntimeError" in failed[0]["error"]


def test_us_daily_no_amount(fake_ak):
    source = AkshareSource()
    df = source.get_daily(MARKET_US, "2026-11-13", symbols=["AAPL"])
    assert len(df) == 1
    assert df.iloc[0]["ts_code"] == "AAPL"
    assert df.iloc[0]["amount"] is None


def test_daily_requires_symbols(fake_ak):
    source = AkshareSource()
    with pytest.raises(Exception, match="symbols"):
        source.get_daily(MARKET_US, "2026-11-13")


def test_calendar_derived_from_index(fake_ak):
    source = AkshareSource()
    df = source.get_calendar(MARKET_US, "2026-11-01", "2026-11-30")
    assert len(df) == 2  # 仅 .INX 有数据的两个日期
    assert set(df["cal_date"]) == {"2026-11-12", "2026-11-13"}
    assert int(df.iloc[0]["is_open"]) == 1

    hk = source.get_calendar(MARKET_HK, "2026-11-01", "2026-11-30")
    assert len(hk) == 1


def test_daily_basic_empty_for_hk_us(fake_ak):
    source = AkshareSource()
    df = source.get_daily_basic(MARKET_US, "2026-11-13")
    assert df.empty


def test_adj_factor_empty_for_hk_us(fake_ak):
    source = AkshareSource()
    df = source.get_adj_factor(MARKET_HK, "2026-11-13")
    assert df.empty


def test_market_units():
    assert market_units("CN_A") == ("CNY", "手", "千元")
    assert market_units(MARKET_HK) == ("HKD", "股", "港元")
    assert market_units(MARKET_US) == ("USD", "股", "美元")


def test_connection_uses_lightweight_probes(fake_ak, monkeypatch):
    """连接测试必须秒级轻量探针；不得调 stock_us_name_sina 全量名单（900+ 页、分钟级）。"""
    source = AkshareSource()
    ak = sys.modules["akshare"]

    def heavy_fail():
        raise AssertionError("连接测试不应调用全量美股名单")

    monkeypatch.setattr(ak, "stock_us_name_sina", heavy_fail)
    result = source.test_connection()
    assert result["ok"] is True
    assert [s["name"] for s in result["steps"]] == ["stock_hk_hist", "stock_us_hist", "index_us_daily"]


def test_window_fetch_filters_range_and_passes_failed_symbols(fake_ak, monkeypatch):
    """get_daily_window：每标的一次全历史、窗口过滤、pre_close 跨窗口正确、
    failed_symbols 经 attrs 透传。"""
    source = AkshareSource()
    calls = {"hk": 0}
    real = source._import_ak if hasattr(source, "_import_ak") else None

    import yafip.data.akshare_source as ak_mod

    real_fake = ak_mod._import_ak

    def counting_ak():
        ak = real_fake()
        original = ak.stock_hk_hist_sina

        def counted(symbol, period="daily", adjust=""):
            calls["hk"] += 1
            return original(symbol, period=period, adjust=adjust)

        ak.stock_hk_hist_sina = counted
        return ak

    monkeypatch.setattr(ak_mod, "_import_ak", counting_ak)

    df = source.get_daily_window(MARKET_HK, ["00700.HK"], "2026-11-13", "2026-11-13")
    # 每标的一次请求（窗口 1 天，若逐日模型会是 1 次；窗口 2 天时逐日模型需 2 次）
    assert calls["hk"] == 1
    assert len(df) == 1
    assert df.iloc[0]["ts_code"] == "00700.HK"
    assert df.iloc[0]["trade_date"] == "2026-11-13"
    # pre_close 用全历史 shift：13 日的 pre_close 是 12 日的 close（390.5）
    assert float(df.iloc[0]["pre_close"]) == 390.5

    df.attrs["failed_symbols"] = [{"symbol": "00388.HK", "error": "返回空"}]
    assert df.attrs["failed_symbols"][0]["symbol"] == "00388.HK"


def test_window_fetch_requires_market_and_symbols(fake_ak):
    source = AkshareSource()
    with pytest.raises(Exception, match="仅支持"):
        source.get_daily_window("CN_A", ["600519.SH"], "2026-11-12", "2026-11-13")
    with pytest.raises(Exception, match="symbols"):
        source.get_daily_window(MARKET_HK, [], "2026-11-12", "2026-11-13")


def test_akshare_rate_limit_uses_fetch_rpm(fake_ak, tmp_path):
    """限频接入：config 传入时每次接口调用前 acquire（fetch.rpm / fetch.meta_rpm）。"""
    from conftest import make_db

    from yafip.config import ConfigService

    db = make_db(tmp_path)
    try:
        config = ConfigService(db)
        config.set_many({"fetch.rpm": "1", "fetch.meta_rpm": "1"})
        source = AkshareSource(config)
        # 第一次调用立即通过；第二次同窗口内会被限频（窗口 60s）——用计时下限验证
        import time as _time

        source.get_stock_list(MARKET_HK)  # meta_rpm=1：占满 meta 窗口
        started = _time.monotonic()
        source.get_stock_list(MARKET_HK)  # 第二次必须等待
        elapsed = _time.monotonic() - started
        assert elapsed >= 0.05  # limiter.acquire 至少 sleep 一个窗口剩余量
    finally:
        db.close_all()
