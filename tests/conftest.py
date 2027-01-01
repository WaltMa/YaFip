from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.core.db import Database, now_iso
from yafip.data.base import (
    ADJ_COLUMNS,
    BASIC_COLUMNS,
    CALENDAR_COLUMNS,
    DAILY_COLUMNS,
    MV_COLUMNS,
    DataSource,
)
from yafip.strategy.metrics import MetricValue


class FakeContext:
    def __init__(self, task_id: str = "test-task"):
        self.task_id = task_id
        self.cancelled = False
        self.progress_log: list[tuple] = []
        self.logs: list[tuple] = []

    @property
    def is_cancelled(self) -> bool:
        return self.cancelled

    def checkpoint(self) -> None:
        return None

    def progress(self, percent, stage=None, message=None) -> None:
        self.progress_log.append((percent, stage, message))

    def log(self, level, message) -> None:
        self.logs.append((level, message))


class FakeSource(DataSource):
    """3 个交易日、3 只股票；最后一天因子翻倍，用于验证前复权锚点。"""

    name = "fake"
    OPEN_DATES = ["2025-01-02", "2025-01-03", "2025-01-06"]
    STOCKS = ["000001.SZ", "000002.SZ", "600519.SH"]

    def get_calendar(self, market: str, start: str, end: str) -> pd.DataFrame:
        rows = []
        for day in self.OPEN_DATES:
            if start <= day <= end:
                rows.append({"exchange": "SSE", "cal_date": day, "is_open": 1, "pretrade_date": None})
        return pd.DataFrame(rows, columns=CALENDAR_COLUMNS)

    def get_stock_list(self, market: str) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "ts_code": code,
                    "symbol": code.split(".")[0],
                    "name": "股票" + str(index),
                    "area": "深圳",
                    "industry": "测试",
                    "market": "主板",
                    "list_date": "2020-01-01",
                    "delist_date": None,
                    "list_status": "L",
                    "is_north": 0,
                }
                for index, code in enumerate(self.STOCKS)
            ],
            columns=BASIC_COLUMNS,
        )

    def get_daily(
        self,
        market: str,
        trade_date: str,
        symbols: list[str] | None = None,
    ) -> pd.DataFrame:
        if trade_date not in self.OPEN_DATES:
            return pd.DataFrame(columns=DAILY_COLUMNS)
        index = self.OPEN_DATES.index(trade_date)
        return pd.DataFrame(
            [
                {
                    "ts_code": code,
                    "trade_date": trade_date,
                    "open": 10.0 + index,
                    "high": 11.0 + index,
                    "low": 9.0 + index,
                    "close": 10.5 + index,
                    "pre_close": 10.0 + index,
                    "change": 0.5,
                    "pct_chg": 5.0,
                    "vol": 1000.0,
                    "amount": 10500.0,
                }
                for code in self.STOCKS
            ],
            columns=DAILY_COLUMNS,
        )

    def get_adj_factor(
        self, market: str, trade_date: str, symbols: list[str] | None = None
    ) -> pd.DataFrame:
        if trade_date not in self.OPEN_DATES:
            return pd.DataFrame(columns=ADJ_COLUMNS)
        factor = 2.0 if trade_date == self.OPEN_DATES[-1] else 1.0
        return pd.DataFrame(
            [{"ts_code": code, "trade_date": trade_date, "adj_factor": factor} for code in self.STOCKS],
            columns=ADJ_COLUMNS,
        )

    def get_daily_basic(self, market: str, trade_date: str) -> pd.DataFrame:
        if trade_date not in self.OPEN_DATES:
            return pd.DataFrame(columns=MV_COLUMNS)
        values = {"000001.SZ": 600000.0, "000002.SZ": 400000.0, "600519.SH": 800000.0}
        return pd.DataFrame(
            [
                {"ts_code": code, "trade_date": trade_date, "total_mv": value}
                for code, value in values.items()
            ],
            columns=MV_COLUMNS,
        )

    def test_connection(self) -> dict:
        return {"ok": True, "steps": []}


def make_db(tmp_path) -> Database:
    db = Database(tmp_path / "yafip_test.db")
    db.init_schema()  # 含版本守卫 + 迁移脚手架
    config = ConfigService(db)
    config.seed_defaults()
    return db


def seed_calendar(db: Database, market: str = "CN_A", days: list[str] | None = None) -> None:
    """按市场写入 FakeSource 的交易日历。"""
    for day in days or FakeSource.OPEN_DATES:
        db.execute(
            "INSERT OR REPLACE INTO trade_calendar(market, cal_date, is_open, pretrade_date) "
            "VALUES(?, ?, 1, NULL)",
            (market, day),
        )


# ---------------------------------------------------------------------------
# 选股策略子系统：指标视图夹具
# ---------------------------------------------------------------------------
# 一只「各项都达标」的标的：内置字段（前 5 个）与旁路字段
STRATEGY_INTERNAL_KEYS = ("is_st", "list_years", "total_mv", "avg_amount_20d", "in_whitelist")
STRATEGY_PASS_VALUES = {
    "is_st": 0.0, "list_years": 10.0, "total_mv": 3_000_000.0, "avg_amount_20d": 500_000.0,
    "in_whitelist": 1.0, "deduct_np_5y_min": 1e8, "roe_5y_mean": 0.20, "ocf_np_ratio_3y": 1.10,
    "deduct_ratio": 0.90, "debt_ratio": 0.40, "fcf_div_cover": 2.0, "pledge_ratio": 0.05,
    "goodwill_ratio": 0.02, "pe_pct_5y": 0.30,
}
STRATEGY_PASS_TEXTS = {"audit_opinion": "标准无保留", "industry_code": "C39"}


def strategy_view(**overrides) -> dict[str, MetricValue]:
    """一只「各项都达标」的标的的指标视图（evaluator 的输入）。

    overrides 覆盖数值；键以 ! 开头表示删除该指标（模拟字段缺失）；
    str 值写进 text，tuple 值写进 values（事件列表）。
    """
    view = {
        key: MetricValue(key, value=value, source=None if key in STRATEGY_INTERNAL_KEYS else "external")
        for key, value in STRATEGY_PASS_VALUES.items()
    }
    for key, text in STRATEGY_PASS_TEXTS.items():
        view[key] = MetricValue(key, text=text, source="external")
    view["event_type"] = MetricValue("event_type", values=())
    for key, value in overrides.items():
        if key.startswith("!"):
            view.pop(key[1:], None)
        elif isinstance(value, str):
            view[key] = MetricValue(key, text=value, source="external")
        elif isinstance(value, tuple):
            view[key] = MetricValue(key, values=value, source="external")
        else:
            view[key] = MetricValue(key, value=value, source=None if key in STRATEGY_INTERNAL_KEYS else "external")
    return view


# 选股筛选测试的基准日（FakeSource 交易日历的最后一日）：不依赖机器当前日期
SCREEN_AS_OF = "2025-01-06"
SCREEN_NEXT_DAY = "2025-01-07"
SCREEN_PASS_MV, SCREEN_PASS_AMOUNT = 3_000_000.0, 500_000.0

# 7 只股票：A 各项内置条件达标；B 是 ST；C 市值不足；D 成交额不足；E 无日 K；F 上市不满 5 年；G 与 A 相同但不在白名单
SCREEN_STOCK_A, SCREEN_STOCK_G = "600519.SH", "601318.SH"
SCREEN_STOCKS = [
    {"symbol": SCREEN_STOCK_A, "name": "贵州茅台", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT, "whitelist": True},
    {"symbol": "000001.SZ", "name": "*ST平安", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT},
    {"symbol": "000002.SZ", "name": "万科A", "mv": 1_000.0, "amount": SCREEN_PASS_AMOUNT},
    {"symbol": "600000.SH", "name": "浦发银行", "mv": SCREEN_PASS_MV, "amount": 1_000.0},
    {"symbol": "600036.SH", "name": "招商银行", "mv": SCREEN_PASS_MV, "amount": None},
    {"symbol": "301999.SZ", "name": "新股", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT, "list_date": "2023-06-01"},
    {"symbol": SCREEN_STOCK_G, "name": "中国平安", "mv": SCREEN_PASS_MV, "amount": SCREEN_PASS_AMOUNT},
]


def weekdays_ending(as_of: str, count: int) -> list[str]:
    """截止 as_of（含）往前数的 count 个工作日，升序。"""
    day = date.fromisoformat(as_of)
    days: list[str] = []
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return sorted(days)


def seed_screen_data(
    db: Database,
    stocks: list[dict],
    *,
    as_of: str = SCREEN_AS_OF,
    days: list[str] | None = None,
    mv_unit: str = "万元",
    amount_unit: str = "千元",
) -> list[str]:
    """选股筛选的原始层测试数据（直接写表，仅测试用；生产写入只走 staging）。

    每只股票一个 dict：symbol（必填）、name、list_date、mv（万元；None = 不写市值行）、
    amount（窗口内每日成交额，千元；None = 不写行情）、whitelist（是否在白名单）。
    交易日历写到 as_of（含）为止的前 20 个工作日。返回交易日列表。
    """
    days = days or weekdays_ending(as_of, 20)
    for day in days:
        db.execute(
            "INSERT OR REPLACE INTO trade_calendar(market, cal_date, is_open, pretrade_date) VALUES('CN_A', ?, 1, NULL)",
            (day,),
        )
    stamp = f"{as_of}T15:30:00"
    for stock in stocks:
        symbol = stock["symbol"]
        db.execute(
            "INSERT INTO instrument(market, symbol, name, asset_type, exchange, currency, list_date, status, source, updated_at) "
            "VALUES('CN_A', ?, ?, 'STOCK', 'SSE', 'CNY', ?, 'L', 'test', ?)",
            (symbol, stock.get("name", f"股票{symbol[:2]}"), stock.get("list_date", "2000-01-01"), stamp),
        )
        if stock.get("mv") is not None:
            db.execute(
                "INSERT INTO instrument_metric(market, symbol, metric_key, metric_value, unit, as_of_date, source, updated_at) "
                "VALUES('CN_A', ?, 'total_mv', ?, ?, ?, 'test', ?)",
                (symbol, float(stock["mv"]), mv_unit, as_of, stamp),
            )
        amount = stock.get("amount")
        if amount is not None:
            for index, day in enumerate(days):
                db.execute(
                    "INSERT INTO bar_daily(market, symbol, trade_date, open, high, low, close, pre_close, vol, amount, "
                    "currency, vol_unit, amount_unit, source) VALUES('CN_A', ?, ?, 10, 11, 9, 10.5, 10, 1000, ?, 'CNY', '手', ?, 'test')",
                    (symbol, day, float(amount) + index, amount_unit),
                )
        if stock.get("whitelist"):
            db.execute(
                "INSERT INTO whitelist_member(market, symbol, source, computed_at) VALUES('CN_A', ?, 'manual', ?)",
                (symbol, stamp),
            )
    return days


def run_screen(service, params=None, task_id: str = "run-1") -> tuple[FakeContext, dict]:
    """直接调用 strategy.screen 的 handler 主体（不经任务线程）。"""
    ctx = FakeContext(task_id)
    return ctx, service.screen(ctx, params)


def make_strategy_service(tmp_path, stocks: list[dict] | None = None, *, seed: bool = True, db: Database | None = None):
    """装配研究域服务（真实 TaskCenter + 已注册的 strategy.screen handler）→ (db, service, tasks)。

    默认新建库并写入 SCREEN_STOCKS（7 只股票：达标 / ST / 市值不足 / 成交额不足 / 无日 K /
    次新 / 达标不在白名单）；传入 db 则直接用已有库（此时 seed 必须为 False）。
    """
    from yafip.core.sse import SSEBroker
    from yafip.core.task_center import TaskCenter
    from yafip.data.repository import Repository
    from yafip.strategy.handlers import HANDLER_INGEST, HANDLER_SCREEN, make_ingest_handler, make_screen_handler
    from yafip.strategy.service import StrategyService

    if db is None:
        db = make_db(tmp_path)
    else:
        assert not seed, "传入已有库时不能再写入默认夹具"
    if seed:
        seed_screen_data(db, SCREEN_STOCKS if stocks is None else stocks)
    config = ConfigService(db)
    tasks = TaskCenter(db, SSEBroker(), config=config)
    service = StrategyService(tmp_path, db, Repository(db), config, AuditService(db), tasks)
    tasks.register(HANDLER_SCREEN, make_screen_handler(service))
    tasks.register(HANDLER_INGEST, make_ingest_handler(service))
    return db, service, tasks


def run_ingest(service, task_id: str = "ingest-1") -> tuple[FakeContext, dict]:
    """直接调用 strategy.ingest 的 handler 主体（扫描接入目录，不经任务线程）。"""
    ctx = FakeContext(task_id)
    return ctx, service.ingest(ctx, {})
