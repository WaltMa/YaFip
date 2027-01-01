"""tushare A 股端到端冒烟。

- 需真实 token：环境变量 `YAFIP_TUSHARE_TOKEN`（仅测试用；产品路径从「数据源配置」页读取）；
- 无 token 时自动 skip；断网/接口错误会真实 FAIL（slow 用例默认不进常规 CI）；
- 只做小日期区间，避免触发限频惩罚窗口。
"""
from __future__ import annotations

import os

import pytest

TOKEN = os.environ.get("YAFIP_TUSHARE_TOKEN", "").strip()

pytestmark = pytest.mark.skipif(not TOKEN, reason="未设置 YAFIP_TUSHARE_TOKEN（真实接口冒烟）")


def _source():
    from yafip.config import ConfigService
    from yafip.core.db import Database
    from yafip.data.repository import Repository
    from yafip.data.tushare_source import TushareSource

    db = Database(":memory:")
    db.init_schema()
    repo = Repository(db)
    config = ConfigService(db)
    repo.save_datasource("tushare", token=TOKEN)
    return TushareSource(repo, config)


@pytest.mark.slow
def test_real_calendar_small_range():
    source = _source()
    df = source.get_calendar("CN_A", "2026-11-01", "2026-11-15")
    assert not df.empty
    assert "cal_date" in df.columns


@pytest.mark.slow
def test_real_daily_one_date():
    source = _source()
    df = source.get_daily("CN_A", "2026-11-13")
    assert df is not None and not df.empty, "真实接口返回空数据必须 FAIL，不允许静默通过"
    assert "ts_code" in df.columns
    assert "close" in df.columns


@pytest.mark.slow
def test_real_adj_factor_one_date():
    source = _source()
    df = source.get_adj_factor("CN_A", "2026-11-13")
    assert df is not None and not df.empty, "真实接口返回空数据必须 FAIL，不允许静默通过"
    assert "adj_factor" in df.columns


@pytest.mark.slow
def test_real_stock_list():
    source = _source()
    df = source.get_stock_list("CN_A")
    assert not df.empty
    assert "ts_code" in df.columns


@pytest.mark.slow
def test_real_meta_chain_via_handlers(tmp_path):
    """真实接口端到端链路（需 token + 网络，slow）：meta.sync_all → instrument + metric 落库。"""
    from conftest import FakeContext
    from yafip.config import ConfigService
    from yafip.core.audit import AuditService
    from yafip.core.db import Database
    from yafip.data.market import MARKET_CN_A
    from yafip.data.repository import Repository
    from yafip.data.staging import StagingStore
    from yafip.data.tasks.handlers import build_task_handlers
    from yafip.data.tushare_source import TushareSource
    from yafip.data.whitelist import WhitelistService

    db = Database(tmp_path / "e2e.db")
    db.init_schema()
    repo = Repository(db)
    config = ConfigService(db)
    audit = AuditService(db)
    source = TushareSource(repo, config)
    repo.save_datasource("tushare", token=TOKEN)
    whitelist = WhitelistService(db, repo, config, audit)
    staging = StagingStore(tmp_path, db, repo)
    handlers = build_task_handlers(
        config=config, repo=repo, source=source, staging=staging,
        fetcher=None, whitelist=whitelist,
    )
    result = handlers["tasks.meta_sync_all"](FakeContext("e2e-meta"), {"market": MARKET_CN_A})
    assert result["instrument_rows"] > 0
    assert repo.instrument_count(MARKET_CN_A) > 0
    metric = db.query_one(
        "SELECT * FROM instrument_metric WHERE market=? AND metric_key='total_mv' LIMIT 1",
        (MARKET_CN_A,),
    )
    assert metric is not None, "元数据端到端链路应有 total_mv 落库，不允许静默通过"
    assert metric["unit"] == "万元"
    db.close_all()


@pytest.mark.slow
def test_real_fund_list():
    """场内基金名单（真实接口，slow）：名称规则识别出的 ETF 正向名单。"""
    source = _source()
    df = source.get_fund_list("CN_A")
    assert not df.empty, "真实接口返回空数据必须 FAIL，不允许静默通过"
    assert (df["asset_type"] == "ETF").all()
    assert {"513100.SH", "510880.SH"} <= set(df["ts_code"])
    # 刚成立尚未上市的基金没有上市日（实测 1,772 只里有个位数），其余都应是 ISO 日期
    assert df["list_date"].notna().mean() > 0.99
    assert df["list_date"].dropna().str.len().eq(10).all()


@pytest.mark.slow
def test_real_mixed_daily_and_adj_route_by_asset_type():
    """股票 + ETF 混编按日分流（真实接口，slow）：两类接口都必须返回数据（I-26）。"""
    source = _source()
    source.repo.upsert_instrument(
        "CN_A",
        [
            {"symbol": "000001.SZ", "asset_type": "STOCK", "list_date": "1991-04-03"},
            {"symbol": "513100.SH", "asset_type": "ETF", "list_date": "2013-05-15"},
        ],
        source="test",
    )
    trade_date = "2026-12-24"
    daily = source.get_daily("CN_A", trade_date, symbols=["000001.SZ", "513100.SH"])
    assert {"000001.SZ", "513100.SH"} <= set(daily["ts_code"])
    adj = source.get_adj_factor("CN_A", trade_date, symbols=["000001.SZ", "513100.SH"])
    assert {"000001.SZ", "513100.SH"} <= set(adj["ts_code"])


@pytest.mark.slow
def test_real_etf_window_history_pages():
    """ETF 历史逐标的分页（真实接口，slow）：行情与因子都回溯到上市日且逐日对齐。"""
    source = _source()
    source.repo.upsert_instrument(
        "CN_A",
        [{"symbol": "513100.SH", "asset_type": "ETF", "list_date": "2013-05-15"}],
        source="test",
    )
    daily = source.get_daily_window("CN_A", ["513100.SH"], "2010-01-01", "2026-12-25")
    assert daily.attrs["failed_symbols"] == []
    assert len(daily) > 3000, "分页后应取到 2013 年至今的完整历史（单次上限只有 5,000 行）"
    assert daily["trade_date"].min() == "2013-05-15"
    adj = source.get_adj_window("CN_A", ["513100.SH"], "2010-01-01", "2026-12-25")
    assert adj.attrs["failed_symbols"] == []
    bars = set(zip(daily["ts_code"], daily["trade_date"]))
    factors = set(zip(adj["ts_code"], adj["trade_date"]))
    assert bars <= factors, "每个行情日都必须有因子：缺因子的日K前复权会出错"
    # 反方向不要求相等：停牌日（如 513100 在 2022-01-13 份额拆分停牌）有因子而无行情

