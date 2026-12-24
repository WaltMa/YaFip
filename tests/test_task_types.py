from __future__ import annotations

import pandas as pd
import pytest

from conftest import FakeContext, FakeSource, make_db, seed_calendar

from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.data.base import CALENDAR_COLUMNS, DataSourceError, MV_COLUMNS
from yafip.data.market import MARKET_CN_A, MARKET_HK, MARKET_US
from yafip.data.repository import Repository
from yafip.data.staging import StagingStore
from yafip.data.tasks import resolve_adj_policy
from yafip.data.tasks.handlers import build_task_handlers
from yafip.data.whitelist import WhitelistService
from yafip.data.fetcher import Fetcher

MARKET = MARKET_CN_A


def make_handlers(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    audit = AuditService(db)
    source = FakeSource()
    whitelist = WhitelistService(db, repo, config, audit)
    seed_calendar(db, MARKET)
    staging = StagingStore(tmp_path, db, repo)
    fetcher = Fetcher(db, repo, config, source, whitelist, staging)
    handlers = build_task_handlers(
        config=config, repo=repo, source=source, staging=staging,
        fetcher=fetcher, whitelist=whitelist,
    )
    return db, repo, handlers


def test_resolve_adj_policy():
    assert resolve_adj_policy(MARKET_CN_A) == ("FACTOR", None)
    assert resolve_adj_policy(MARKET_HK) == ("NONE", 1.0)
    assert resolve_adj_policy(MARKET_US) == ("NONE", 1.0)


def test_meta_sync_all_writes_instrument_and_metric(tmp_path):
    db, repo, handlers = make_handlers(tmp_path)
    result = handlers["tasks.meta_sync_all"](FakeContext("meta-1"), {"market": MARKET})
    assert result["instrument_rows"] == 3
    assert result["metric_rows"] == 3
    assert repo.instrument_count(MARKET) == 3
    metric = db.query_one(
        "SELECT * FROM instrument_metric WHERE market=? AND symbol=?", (MARKET, "600519.SH")
    )
    assert metric["metric_key"] == "total_mv"
    assert metric["unit"] == "万元"
    assert metric["metric_value"] == 800000.0


def test_meta_sync_symbols_filters(tmp_path):
    db, repo, handlers = make_handlers(tmp_path)
    result = handlers["tasks.meta_sync_symbols"](
        FakeContext("meta-2"), {"market": MARKET, "symbols": ["600519.SH"]}
    )
    assert result["instrument_rows"] == 1
    assert result["metric_rows"] == 1
    assert repo.instrument_count(MARKET) == 1
    assert repo.get_instrument(MARKET, "600519.SH") is not None


def test_meta_classifies_asset_types(tmp_path):
    """asset_type 分类：源不带类型列时按 A 股代码规则推断（STOCK/ETF/INDEX）。"""
    from conftest import FakeSource

    class ClassifySource(FakeSource):
        STOCKS = ["600519.SH", "513100.SH", "000688.SH"]  # 股票 / 纳指ETF / 科创50指数

    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    audit = AuditService(db)
    source = ClassifySource()
    whitelist = WhitelistService(db, repo, config, audit)
    seed_calendar(db, MARKET)
    staging = StagingStore(tmp_path, db, repo)
    handlers = build_task_handlers(
        config=config, repo=repo, source=source, staging=staging,
        fetcher=None, whitelist=whitelist,
    )
    result = handlers["tasks.meta_sync_all"](FakeContext("meta-cls"), {"market": MARKET})
    assert result["instrument_rows"] == 3
    types = {
        repo.get_instrument(MARKET, s)["asset_type"]
        for s in ("600519.SH", "513100.SH", "000688.SH")
    }
    assert types == {"STOCK", "ETF", "INDEX"}


def test_bars_range_handler_does_not_touch_watermark(tmp_path):
    db, repo, handlers = make_handlers(tmp_path)
    # 白名单加成员（A 股条码可被 FakeSource 覆盖）
    from yafip.data.whitelist import WhitelistService

    config = ConfigService(db)
    whitelist = WhitelistService(db, repo, config, AuditService(db))
    whitelist.add_member(MARKET, "600519.SH")

    result = handlers["tasks.bars_range"](
        FakeContext("br-1"),
        {"market": MARKET, "start": "2025-01-02", "end": "2025-01-03"},
    )
    assert result["dates_done"] == 2
    assert repo.bar_count(MARKET) == 2
    assert repo.sync_state_watermark(MARKET) is None  # range 永不推进水位


def test_whitelist_handler_delegates(tmp_path):
    db, repo, handlers = make_handlers(tmp_path)
    # ：先落市值指标（读表规则），再触发白名单更新
    for symbol, value in {
        "600519.SH": 800000.0, "000001.SZ": 600000.0, "000002.SZ": 400000.0,
    }.items():
        repo.upsert_instrument(MARKET, [{"symbol": symbol, "name": symbol, "asset_type": "STOCK", "status": "L"}], source="tushare")
        repo.upsert_instrument_metric(MARKET, symbol, "total_mv", value, unit="万元", as_of_date="2025-01-06", source="tushare")

    result = handlers["tasks.whitelist_update"](
        FakeContext("wl-1"),
        {"market": MARKET, "metric": "total_mv", "op": ">", "value": 500000},
    )
    assert result["hit_count"] == 2  # 600519 / 000001
    assert repo.member_count(MARKET) == 2


# ======================================================================
# I-25：meta 的市值口径日与空结果防线
# ======================================================================

class _MarketCapSource(FakeSource):
    """日历/市值按给定开市日给出，用于验证 meta 的市值口径日（as_of）。"""

    OPEN = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09"]

    def get_calendar(self, market, start, end):
        return pd.DataFrame(
            [
                {"exchange": "SSE", "cal_date": day, "is_open": 1, "pretrade_date": None}
                for day in self.OPEN
                if start <= day <= end
            ],
            columns=CALENDAR_COLUMNS,
        )

    def get_daily_basic(self, market, trade_date):
        return pd.DataFrame(
            [{"ts_code": code, "trade_date": trade_date, "total_mv": 800000.0} for code in self.STOCKS],
            columns=MV_COLUMNS,
        )


def _make_meta_handlers(tmp_path, source):
    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    audit = AuditService(db)
    whitelist = WhitelistService(db, repo, config, audit)
    # 库里日历只到 01-06：模拟“上一次日K任务补日历”之后又过了几个交易日
    seed_calendar(db, MARKET, ["2025-01-02", "2025-01-03", "2025-01-06"])
    staging = StagingStore(tmp_path, db, repo)
    handlers = build_task_handlers(
        config=config, repo=repo, source=source, staging=staging,
        fetcher=None, whitelist=whitelist,
    )
    return db, repo, handlers


def test_meta_sync_fails_when_market_cap_empty(tmp_path):
    """有市值源（CN_A）返回空必须失败：修复前以 0 行市值报“元数据同步完成”，
    白名单继续用旧的 instrument_metric，缺失被静默固化。"""
    class NoCapSource(FakeSource):
        def get_daily_basic(self, market, trade_date):
            return pd.DataFrame(columns=MV_COLUMNS)  # 接口正常但当日数据未发布

    db, repo, handlers = _make_meta_handlers(tmp_path, NoCapSource())
    with pytest.raises(DataSourceError, match="市值指标为空"):
        handlers["tasks.meta_sync_all"](FakeContext("meta-nocap"), {"market": MARKET})
    assert repo.instrument_count(MARKET) == 0
    assert db.scalar("SELECT COUNT(*) FROM instrument_metric") == 0


def test_meta_sync_as_of_is_last_closed_trade_day(tmp_path, monkeypatch):
    """市值口径日 = 市场本地最近已收盘交易日（与增量窗口同口径），且先补齐日历尾部。

    修复前 as_of 直接取“今天及以前的最新开市日”：盘中取到未发布的今天 → 市值 0 行；
    且日历只在为空时才拉，按「元数据 → 白名单 → 日K」顺序运行时 as_of 永远落后一天。
    """
    db, repo, handlers = _make_meta_handlers(tmp_path, _MarketCapSource())
    clock = {"closed": False}
    monkeypatch.setattr("yafip.data.tasks.meta.market_local_date", lambda market: "2025-01-09")
    monkeypatch.setattr("yafip.data.tasks.meta.market_closed", lambda market: clock["closed"])

    # 盘中（01-09 是开市日但未收盘）：截止到昨日 01-08；01-07/01-08 靠本次补日历尾部才可知
    result = handlers["tasks.meta_sync_all"](FakeContext("meta-intraday"), {"market": MARKET})
    assert result["as_of_date"] == "2025-01-08"
    assert result["metric_rows"] == 3
    assert {row["as_of_date"] for row in db.query("SELECT DISTINCT as_of_date FROM instrument_metric")} == {"2025-01-08"}

    # 已收盘：取今天 01-09
    clock["closed"] = True
    result = handlers["tasks.meta_sync_all"](FakeContext("meta-closed"), {"market": MARKET})
    assert result["as_of_date"] == "2025-01-09"
    assert {row["as_of_date"] for row in db.query("SELECT DISTINCT as_of_date FROM instrument_metric")} == {"2025-01-09"}


def test_meta_sync_fills_exchange_and_currency(tmp_path):
    """instrument.exchange / currency 不得为空：tushare stock_basic 不带这两列，
    修复前 A 股全库 NULL，与数据字典「币种与行情表 market_units 一致」不符。"""
    class ThreeExchanges(FakeSource):
        STOCKS = ["600519.SH", "000001.SZ", "920001.BJ"]

    db, repo, handlers = _make_meta_handlers(tmp_path, ThreeExchanges())
    result = handlers["tasks.meta_sync_all"](FakeContext("meta-exch"), {"market": MARKET})
    assert result["instrument_rows"] == 3
    rows = {row["symbol"]: (row["exchange"], row["currency"]) for row in repo.instruments(market=MARKET)[0]}
    assert rows == {
        "600519.SH": ("SSE", "CNY"),
        "000001.SZ": ("SZSE", "CNY"),
        "920001.BJ": ("BSE", "CNY"),
    }
