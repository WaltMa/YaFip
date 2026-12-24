from __future__ import annotations

import pandas as pd
import pytest

from conftest import FakeContext, FakeSource, make_db, seed_calendar

from yafip.config import ConfigService
from yafip.data.base import ADJ_COLUMNS, CALENDAR_COLUMNS, DAILY_COLUMNS, DataSourceError
from yafip.data.fetcher import Fetcher
from yafip.data.market import MARKET_CN_A
from yafip.data.repository import Repository
from yafip.data.staging import StagingStore
from yafip.data.whitelist import WhitelistError, WhitelistService
from yafip.core.audit import AuditService

MARKET = MARKET_CN_A


def build(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    audit = AuditService(db)
    source = FakeSource()
    whitelist = WhitelistService(db, repo, config, audit)
    for code in FakeSource.STOCKS:
        whitelist.add_member(MARKET, code)
    seed_calendar(db, MARKET)
    staging = StagingStore(tmp_path, db, repo)
    fetcher = Fetcher(db, repo, config, source, whitelist, staging)
    return db, config, repo, whitelist, fetcher


def test_empty_whitelist_blocks_fetch(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    whitelist = WhitelistService(db, repo, config, AuditService(db))
    seed_calendar(db, MARKET)
    fetcher = Fetcher(db, repo, config, FakeSource(), whitelist, StagingStore(tmp_path, db, repo))
    with pytest.raises(WhitelistError):
        fetcher.run(
            FakeContext("task-empty"),
            {"market": MARKET, "mode": "range", "start": "2025-01-01", "end": "2025-01-06"},
        )
    assert repo.bar_count() == 0


def test_full_fetch_and_adjustment(tmp_path):
    db, config, repo, whitelist, fetcher = build(tmp_path)
    ctx = FakeContext("task-1")
    result = fetcher.run(
        ctx,
        {"market": MARKET, "mode": "full", "start": "2025-01-01", "end": "2025-01-06"},
    )

    assert result["dates_total"] == 3
    assert result["dates_done"] == 3
    assert result["dates_failed"] == 0
    assert repo.bar_count() == 9
    assert repo.adj_count() == 9
    # full 模式不动水位
    assert repo.sync_state_watermark(MARKET) is None

    # 前复权：第一天 close=10.5，因子 1.0 / 最新 2.0 => 5.25
    rows = repo.daily_query(MARKET, "000001.SZ", "2025-01-02", "2025-01-02", price_type="qfq")
    assert rows[0]["close"] == 5.25
    # 后复权：10.5 * 1.0
    hfq = repo.daily_query(MARKET, "000001.SZ", "2025-01-02", "2025-01-02", price_type="hfq")
    assert hfq[0]["close"] == 10.5

    # 无逐日断点：full 重跑即重抓（幂等 upsert，行数不变）
    again = fetcher.run(
        FakeContext("task-2"),
        {"market": MARKET, "mode": "full", "start": "2025-01-01", "end": "2025-01-06"},
    )
    assert again["dates_done"] == 3
    assert repo.bar_count() == 9


def test_incremental_watermark_semantics(tmp_path):
    db, config, repo, whitelist, fetcher = build(tmp_path)
    first = fetcher.run(FakeContext("task-a"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert first["dates_done"] == 3
    assert first["watermark_advanced"] is True
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"

    # 水位已到最新：无新交易日
    second = fetcher.run(FakeContext("task-b"), {"market": MARKET, "mode": "incremental", "end": "2025-01-10"})
    assert second["dates_total"] == 0
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"


def test_incremental_empty_window_is_noop(tmp_path, monkeypatch):
    """水位最后交易日 = 市场本地今天时，start=水位+1 > end，增量应空窗口成功。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    repo.set_sync_state(MARKET, "2025-01-06", status="ok")
    monkeypatch.setattr("yafip.data.fetcher.market_local_date", lambda market: "2025-01-06")
    monkeypatch.setattr("yafip.data.fetcher.market_closed", lambda market: True)

    result = fetcher.run(FakeContext("task-empty-window"), {"market": MARKET, "mode": "incremental"})
    assert result["dates_total"] == 0
    assert result["dates_done"] == 0
    assert result["watermark_advanced"] is False
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"


def test_incremental_partial_failure_keeps_watermark(tmp_path, monkeypatch):
    db, config, repo, whitelist, fetcher = build(tmp_path)
    source = fetcher.source
    real_daily = source.get_daily

    def empty_for_0103(market, trade_date, symbols=None):
        if trade_date == "2025-01-03":
            return pd.DataFrame(columns=DAILY_COLUMNS)  # 模拟盘中未发布 / 积分不足
        return real_daily(market, trade_date, symbols=symbols)

    monkeypatch.setattr(source, "get_daily", empty_for_0103)
    first = fetcher.run(FakeContext("t1"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert first["dates_done"] == 2
    assert first["dates_failed"] == 1
    # 部分失败：水位不推进，下次从原水位重扫（失败日自然被重抓）
    assert repo.sync_state_watermark(MARKET) is None
    assert repo.bar_count() == 6

    monkeypatch.undo()
    second = fetcher.run(FakeContext("t2"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    # 重跑复用：01-02/01-06 已 applied 跳过，仅重抓失败日 01-03
    assert second["dates_total"] == 3
    assert second["dates_done"] == 1
    assert second["dates_reused"] == 2
    assert second["dates_failed"] == 0
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"
    assert repo.bar_count() == 9


def test_empty_adj_keeps_daily_but_failed(tmp_path, monkeypatch):
    db, config, repo, whitelist, fetcher = build(tmp_path)
    source = fetcher.source
    real_adj = source.get_adj_factor

    def empty_adj_for_0103(market, trade_date):
        if trade_date == "2025-01-03":
            return pd.DataFrame(columns=ADJ_COLUMNS)  # 因子晚于日 K 发布
        return real_adj(market, trade_date)

    monkeypatch.setattr(source, "get_adj_factor", empty_adj_for_0103)
    first = fetcher.run(FakeContext("t1"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    # 因子缺失日（01-03）整日回退：bars 也不入库（修复前 bars 先落库形成半截数据、复权价错误）；
    # 正常日 01-02/01-06 照常提交 → 6 行
    assert first["dates_failed"] == 1
    assert repo.bar_count() == 6
    assert repo.adj_count() == 6
    assert repo.sync_state_watermark(MARKET) is None

    monkeypatch.undo()
    second = fetcher.run(FakeContext("t2"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert second["dates_total"] == 3
    assert second["dates_done"] == 1   # 正常日已 applied 复用，01-03 整日（bars+adj）重抓补齐
    assert second["dates_reused"] == 2
    assert second["dates_failed"] == 0
    assert repo.bar_count() == 9
    assert repo.adj_count() == 9
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"


def test_whitelist_change_does_not_reset_watermark(tmp_path):
    """G8：白名单变动不再使增量退化为全量重扫。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    # 先删掉 600519，让首轮增量只同步 2 只
    whitelist.delete_member(MARKET, "600519.SH")
    first = fetcher.run(FakeContext("t1"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert first["dates_done"] == 3
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"
    assert repo.db.scalar("SELECT COUNT(*) FROM bar_daily WHERE symbol='600519.SH'") == 0

    # 新增白名单成员 → 水位不受影响；增量仍从 [水位+1, 最新] 规划
    whitelist.add_member(MARKET, "600519.SH")
    after = fetcher.run(FakeContext("t2"), {"market": MARKET, "mode": "incremental", "end": "2025-01-10"})
    assert after["dates_total"] == 0
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"

    # 新成员历史按  用指定同步（range）补
    backfill = fetcher.run(
        FakeContext("t3"),
        {"market": MARKET, "mode": "range", "start": "2025-01-01", "end": "2025-01-06", "symbols": ["600519.SH"]},
    )
    assert backfill["dates_done"] == 3
    assert repo.db.scalar("SELECT COUNT(*) FROM bar_daily WHERE symbol='600519.SH'") == 3
    # range 不动水位
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"


def test_range_requires_dates_and_ignores_watermark(tmp_path):
    db, config, repo, whitelist, fetcher = build(tmp_path)
    with pytest.raises(Exception):
        fetcher.run(FakeContext("t0"), {"market": MARKET, "mode": "range"})

    result = fetcher.run(
        FakeContext("t1"),
        {"market": MARKET, "mode": "range", "start": "2025-01-02", "end": "2025-01-03"},
    )
    assert result["dates_done"] == 2
    assert repo.sync_state_watermark(MARKET) is None  # 指定同步不涉及更新日期


def test_reuse_does_not_refetch_applied_days(tmp_path, monkeypatch):
    """验收 #3：重跑复用 staging 文件，数据源请求数不重复。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    source = fetcher.source
    calls = {"daily": 0, "adj": 0}
    real_daily, real_adj = source.get_daily, source.get_adj_factor

    def counted_daily(market, trade_date, symbols=None):
        calls["daily"] += 1
        return real_daily(market, trade_date, symbols=symbols)

    def counted_adj(market, trade_date):
        calls["adj"] += 1
        return real_adj(market, trade_date)

    monkeypatch.setattr(source, "get_daily", counted_daily)
    monkeypatch.setattr(source, "get_adj_factor", counted_adj)

    first = fetcher.run(FakeContext("t1"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert first["dates_done"] == 3
    assert calls["daily"] == 3
    assert calls["adj"] == 3

    # 模拟水位回退（如上次部分失败未推进）：整窗口重扫，全部复用
    repo.set_sync_state(MARKET, None)
    second = fetcher.run(FakeContext("t2"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert second["dates_reused"] == 3
    assert second["dates_done"] == 0
    assert calls["daily"] == 3  # 请求数不增加
    assert calls["adj"] == 3
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"


def test_killed_run_reuses_validated_files(tmp_path, monkeypatch):
    """kill 于 commit 前留下的 VALIDATED 文件，重跑复用（不重抓源、数据落库、水位推进）。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    market = MARKET
    source = fetcher.source
    calls = {"daily": 0, "adj": 0}
    real_daily, real_adj = source.get_daily, source.get_adj_factor

    def counted_daily(m, trade_date, symbols=None):
        calls["daily"] += 1
        return real_daily(m, trade_date, symbols=symbols)

    def counted_adj(m, trade_date):
        calls["adj"] += 1
        return real_adj(m, trade_date)

    monkeypatch.setattr(source, "get_daily", counted_daily)
    monkeypatch.setattr(source, "get_adj_factor", counted_adj)

    # 模拟被 kill 的旧任务：2025-01-02 已写单元并通过校验（VALIDATED），未提交
    staging = fetcher.staging
    codes = whitelist.state(market)
    day = "2025-01-02"
    mapped, _ = fetcher._map_filter(real_daily(market, day, symbols=sorted(codes)), market, codes)
    bars_csv = staging.write_unit(
        batch_id="old-kill", task_id="t-old", task_type="bars.incremental",
        executor="fake.bars.incremental", source="fake", market=market,
        dataset="bars", unit_key=day, kind="bars", df=mapped, params_snapshot={},
    )
    assert staging.validate_unit(bars_csv, market=market, kind="bars") == []
    staging.mark_unit_status("bars", market, "old-kill", bars_csv.name, "validated")
    adj_mapped, _ = fetcher._map_filter(real_adj(market, day), market, codes)
    adj_csv = staging.write_unit(
        batch_id="old-kill", task_id="t-old", task_type="bars.incremental",
        executor="fake.bars.incremental", source="fake", market=market,
        dataset="bars", unit_key=day, kind="adj", df=adj_mapped, params_snapshot={},
    )
    staging.validate_unit(adj_csv, market=market, kind="adj")
    staging.mark_unit_status("bars", market, "old-kill", adj_csv.name, "validated")

    # 重跑增量：01-02 复用提交（不重抓），01-03/01-06 正常抓
    result = fetcher.run(FakeContext("t-retry"), {"market": market, "mode": "incremental", "end": "2025-01-06"})
    assert calls["daily"] == 2  # 仅 01-03/01-06 请求源
    assert calls["adj"] == 2
    assert result["dates_done"] == 2
    assert result["dates_reused"] == 0  # 复用提交不计入"跳过"
    assert repo.bar_count(market) == 9
    assert repo.db.scalar(
        "SELECT COUNT(*) FROM bar_daily WHERE market=? AND trade_date='2025-01-02'", (market,)
    ) == 3  # 复用日数据落库
    assert repo.sync_state_watermark(market) == "2025-01-06"
    assert result["watermark_advanced"] is True


def test_incremental_does_not_reuse_range_files(tmp_path):
    """range 遗留文件不被 incremental 误用（任务类型/执行器/标的集合隔离），无永久空洞。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    market = MARKET
    # range 只显式拉 600519 两天（executor 与单元写入一致）
    range_result = fetcher.run(
        FakeContext("t-range"),
        {"market": market, "mode": "range", "start": "2025-01-02", "end": "2025-01-03",
         "symbols": ["600519.SH"], "executor": "fake.bars.range"},
    )
    assert range_result["dates_done"] == 2

    # incremental（白名单 3 只）→ 不复用 range 文件，窗口内全部重抓
    inc = fetcher.run(
        FakeContext("t-inc"),
        {"market": market, "mode": "incremental", "end": "2025-01-03", "executor": "fake.bars.incremental"},
    )
    assert inc["dates_reused"] == 0
    assert inc["dates_done"] == 3  # 窗口 = [2010-01-01, 最新开市日]（01-02/01-03/01-06）
    assert repo.bar_count(market) == 9  # 3 天 × 3 只（000001/000002 未因 range 文件被跳过而缺失）
    assert repo.sync_state_watermark(market) == "2025-01-06"


# ======================================================================
# 复权查询（沿袭 .. / A-10；market 维度）
# ======================================================================

def _seed_three_day_sample(repo) -> str:
    """构造 3 日样本：close=[10,10,20]、因子=[1,1,2]；返回 symbol。"""
    symbol = "000001.SZ"
    dates = ["2020-01-02", "2020-01-03", "2020-01-06"]
    closes = [10.0, 10.0, 20.0]
    pres = [9.0, 10.0, 10.0]
    changes = [1.0, 0.0, 10.0]
    pcts = [11.11, 0.0, 100.0]
    vols = [1000.0, 1000.0, 2000.0]
    amounts = [10000.0, 10000.0, 40000.0]
    daily = pd.DataFrame(
        [
            {
                "symbol": symbol, "trade_date": d, "open": 10.0, "high": 11.0, "low": 9.0,
                "close": c, "pre_close": pc, "change": ch, "pct_chg": pct,
                "vol": v, "amount": amt,
            }
            for d, c, pc, ch, pct, v, amt in zip(
                dates, closes, pres, changes, pcts, vols, amounts
            )
        ],
        columns=["symbol", "trade_date", "open", "high", "low", "close",
                 "pre_close", "change", "pct_chg", "vol", "amount"],
    )
    adj = pd.DataFrame(
        [
            {"symbol": symbol, "trade_date": d, "adj_factor": f}
            for d, f in zip(dates, [1.0, 1.0, 2.0])
        ],
        columns=["symbol", "trade_date", "adj_factor"],
    )
    repo.upsert_bars(MARKET, daily, source="fake")
    repo.upsert_adj(MARKET, adj, source="fake")
    return symbol


def test_a04_price_adjustment_numeric_regression(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    code = _seed_three_day_sample(repo)
    try:
        raw = repo.daily_query(MARKET, code, "2020-01-01", "2020-01-31", price_type="raw")
        hfq = repo.daily_query(MARKET, code, "2020-01-01", "2020-01-31", price_type="hfq")
        qfq = repo.daily_query(MARKET, code, "2020-01-01", "2020-01-31", price_type="qfq")
        assert [r["close"] for r in raw] == [10.0, 10.0, 20.0]
        assert [r["close"] for r in hfq] == [10.0, 10.0, 40.0]
        assert [r["close"] for r in qfq] == [5.0, 5.0, 20.0]
        assert [r["pre_close"] for r in hfq] == [9.0, 10.0, 20.0]
        assert [r["change"] for r in hfq] == [1.0, 0.0, 20.0]
        assert [r["pre_close"] for r in qfq] == [4.5, 5.0, 10.0]
        assert [r["change"] for r in qfq] == [0.5, 0.0, 10.0]
        assert [r["pct_chg"] for r in hfq] == [11.11, 0.0, 100.0]
        assert [r["vol"] for r in qfq] == [1000.0, 1000.0, 2000.0]
        assert [r["amount"] for r in qfq] == [10000.0, 10000.0, 40000.0]
    finally:
        db.close_all()


def test_a05_three_price_types_share_same_columns(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    code = _seed_three_day_sample(repo)
    expected = {
        "trade_date", "open", "high", "low", "close",
        "pre_close", "change", "pct_chg", "vol", "amount", "adj_factor",
    }
    try:
        for price_type in ("raw", "qfq", "hfq"):
            rows = repo.daily_query(MARKET, code, "2020-01-01", "2020-01-31", price_type=price_type)
            assert rows, price_type
            assert set(rows[0]) == expected, price_type
            assert len(rows[0]) == 11, price_type
    finally:
        db.close_all()


def test_a06_adj_factor_backfill_reflects_immediately(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    code = _seed_three_day_sample(repo)
    try:
        assert repo.daily_query(MARKET, code, "2020-01-02", "2020-01-02", price_type="qfq")[0]["close"] == 5.0
        assert repo.daily_query(MARKET, code, "2020-01-02", "2020-01-02", price_type="hfq")[0]["close"] == 10.0
        db.execute(
            "UPDATE bar_adj_factor SET adj_factor=? WHERE market=? AND symbol=? AND trade_date=?",
            (4.0, MARKET, code, "2020-01-02"),
        )
        assert repo.daily_query(MARKET, code, "2020-01-02", "2020-01-02", price_type="qfq")[0]["close"] == 20.0
        assert repo.daily_query(MARKET, code, "2020-01-02", "2020-01-02", price_type="hfq")[0]["close"] == 40.0
    finally:
        db.close_all()


def test_a07_raw_keeps_rows_with_missing_adj_factor(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    symbol = "000001.SZ"
    dates = ["2020-01-02", "2020-01-03", "2020-01-06"]
    daily = pd.DataFrame(
        [
            {
                "symbol": symbol, "trade_date": d, "open": 10.0, "high": 11.0, "low": 9.0,
                "close": 10.0, "pre_close": 9.0, "change": 1.0, "pct_chg": 5.0,
                "vol": 1000.0, "amount": 10000.0,
            }
            for d in dates
        ],
        columns=["symbol", "trade_date", "open", "high", "low", "close",
                 "pre_close", "change", "pct_chg", "vol", "amount"],
    )
    adj = pd.DataFrame(
        [
            {"symbol": symbol, "trade_date": d, "adj_factor": 1.0}
            for d in dates[:2]
        ],
        columns=["symbol", "trade_date", "adj_factor"],
    )
    repo.upsert_bars(MARKET, daily, source="fake")
    repo.upsert_adj(MARKET, adj, source="fake")
    try:
        rows = repo.daily_query(MARKET, symbol, "2020-01-01", "2020-01-31", price_type="raw")
        assert len(rows) == 3
        missing = [r for r in rows if r["adj_factor"] is None]
        assert len(missing) == 1
        assert missing[0]["trade_date"] == "2020-01-06"
    finally:
        db.close_all()


def test_adj_missing_keeps_qfq_hfq_rows(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    symbol = "000001.SZ"
    dates = ["2020-01-02", "2020-01-03", "2020-01-06"]
    daily = pd.DataFrame(
        [
            {
                "symbol": symbol, "trade_date": d, "open": 10.0, "high": 11.0, "low": 9.0,
                "close": 10.0, "pre_close": 9.0, "change": 1.0, "pct_chg": 5.0,
                "vol": 1000.0, "amount": 10000.0,
            }
            for d in dates
        ],
        columns=["symbol", "trade_date", "open", "high", "low", "close",
                 "pre_close", "change", "pct_chg", "vol", "amount"],
    )
    repo.upsert_bars(MARKET, daily, source="fake")
    try:
        for price_type in ("qfq", "hfq"):
            rows = repo.daily_query(MARKET, symbol, "2020-01-01", "2020-01-31", price_type=price_type)
            assert len(rows) == 3, price_type
            assert all(r["close"] == 10.0 for r in rows), price_type
            assert all(r["adj_factor"] == 1.0 for r in rows), price_type
        repo.upsert_adj(
            MARKET,
            pd.DataFrame(
                [
                    {"symbol": symbol, "trade_date": "2020-01-02", "adj_factor": 1.0},
                    {"symbol": symbol, "trade_date": "2020-01-06", "adj_factor": 2.0},
                ],
                columns=["symbol", "trade_date", "adj_factor"],
            ),
            source="fake",
        )
        rows = repo.daily_query(MARKET, symbol, "2020-01-01", "2020-01-31", price_type="qfq")
        assert len(rows) == 3
        # 缺因子日（01-03）前向填充为前一日因子 1.0：close=10*1.0/2.0=5.0，
        # 而不是用最新因子 2.0 兜底出 10.0（那会把缺因子日误当除权日，制造伪跳空）
        assert [r["close"] for r in rows] == [5.0, 5.0, 10.0]
        assert [r["adj_factor"] for r in rows] == [1.0, 1.0, 2.0]
    finally:
        db.close_all()


def test_a10_qfq_query_plan_materializes_anchor(tmp_path, monkeypatch):
    """前复权查询必须由生产 SQL 生成可物化的 anchor CTE，不退化成因子表全表扫描。

    直接从 Repository.daily_query 拦截真实执行的 SQL 再做 EXPLAIN，
    避免测试内联手写 SQL 与生产实现不一致导致恒过。
    """
    db = make_db(tmp_path)
    repo = Repository(db)
    code = _seed_three_day_sample(repo)
    captured: dict = {}
    original_query = db.query

    def capture(sql, params=()):
        captured["sql"] = sql
        captured["params"] = tuple(params)
        return original_query(sql, params)

    monkeypatch.setattr(db, "query", capture)
    try:
        rows = repo.daily_query(MARKET, code, "2020-01-01", "2020-01-31", price_type="qfq")
        assert rows, "前复权查询应有样例数据返回，否则捕获不到真实 SQL"
        assert "WITH anchor AS" in captured["sql"], "捕获的必须是复权 CTE 生产 SQL"
        plan = original_query("EXPLAIN QUERY PLAN " + captured["sql"], captured["params"])
        text = " ".join(str(dict(r).get("detail") or "") for r in plan)
        assert "MATERIALIZE" in text and "anchor" in text, text
        assert "SCAN bar_adj_factor" not in text, text
    finally:
        db.close_all()


# ======================================================================
# 质量三段式（market 维度）
# ======================================================================

def test_a06_issue_three_stage_scan_keeps_resolved(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    check = "invalid_ohlc"
    issue_a = {"check_type": check, "market": MARKET, "symbol": "600519.SH", "trade_date": "2025-01-02", "detail": "bad"}
    issue_b = {"check_type": check, "market": MARKET, "symbol": "000001.SZ", "trade_date": "2025-01-02", "detail": "bad"}

    repo.mark_scan_start(check, MARKET, "2025-01-01", "2025-01-31")
    repo.insert_issues([issue_a, issue_b])
    repo.purge_stale_issues(check, MARKET, "2025-01-01", "2025-01-31")
    assert repo.db.scalar("SELECT COUNT(*) FROM data_quality_issue") == 2

    ids = [
        r["id"] for r in repo.issues(check_type=check, resolved=0)[0]
        if r["symbol"] == "600519.SH"
    ]
    repo.resolve_issues(ids)
    row = repo.db.query_one(
        "SELECT resolved, resolved_at FROM data_quality_issue WHERE symbol='600519.SH'"
    )
    assert row["resolved"] == 1 and row["resolved_at"] is not None

    repo.mark_scan_start(check, MARKET, "2025-01-01", "2025-01-31")
    repo.insert_issues([{**issue_a, "detail": "bad again"}])
    repo.purge_stale_issues(check, MARKET, "2025-01-01", "2025-01-31")
    rows = repo.db.query("SELECT symbol, resolved, resolved_at FROM data_quality_issue ORDER BY id")
    assert len(rows) == 1
    assert rows[0]["symbol"] == "600519.SH"
    assert rows[0]["resolved"] == 0
    assert rows[0]["resolved_at"] is None

    repo.mark_scan_start(check, MARKET, "2025-01-01", "2025-01-31")
    repo.insert_issues([])
    repo.purge_stale_issues(check, MARKET, "2025-01-01", "2025-01-31")
    assert repo.db.scalar("SELECT COUNT(*) FROM data_quality_issue") == 0


def test_purge_stale_scoped_to_scan_range(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    check = "invalid_ohlc"
    issue_outside = {"check_type": check, "market": MARKET, "symbol": "600519.SH", "trade_date": "2025-02-01", "detail": ""}
    issue_inside = {"check_type": check, "market": MARKET, "symbol": "000001.SZ", "trade_date": "2025-05-01", "detail": ""}
    repo.insert_issues([issue_outside, issue_inside])

    repo.mark_scan_start(check, MARKET, "2025-01-01", "2025-12-31")
    assert repo.db.scalar("SELECT COUNT(*) FROM data_quality_issue WHERE detected_at=''") == 2

    repo.mark_scan_start(check, MARKET, "2025-04-01", "2025-06-30")
    repo.insert_issues([{**issue_inside, "detail": "bad again"}])
    repo.purge_stale_issues(check, MARKET, "2025-04-01", "2025-06-30")

    rows = {r["symbol"]: dict(r) for r in repo.db.query("SELECT * FROM data_quality_issue")}
    assert set(rows) == {"600519.SH", "000001.SZ"}
    assert rows["600519.SH"]["detected_at"] == ""
    assert rows["000001.SZ"]["detected_at"] != ""

    repo.mark_scan_start(check, MARKET, "2025-01-01", "2025-12-31")
    repo.insert_issues([])
    repo.purge_stale_issues(check, MARKET, "2025-01-01", "2025-12-31")
    assert repo.db.scalar("SELECT COUNT(*) FROM data_quality_issue") == 0


class CountingCalendarSource(FakeSource):
    """记录日历调用次数，并按指定开市日返回源侧日历。"""

    def __init__(self, calendar_dates: list[str]):
        self.calendar_dates = calendar_dates
        self.calendar_calls: list[tuple[str, str, str]] = []

    def get_calendar(self, market: str, start: str, end: str) -> pd.DataFrame:
        self.calendar_calls.append((market, start, end))
        return pd.DataFrame(
            [
                {"exchange": "SSE", "cal_date": day, "is_open": 1, "pretrade_date": None}
                for day in self.calendar_dates if start <= day <= end
            ],
            columns=CALENDAR_COLUMNS,
        )


def test_calendar_hole_refetches_only_missing_window(tmp_path):
    """首尾覆盖但中间大段缺失（1/2 → 3/1，58 天）→ 只重拉洞段，不重抓已覆盖首尾。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    seed_calendar(db, MARKET, ["2025-01-02", "2025-03-01"])
    assert repo.calendar_count(MARKET) == 2

    source = CountingCalendarSource(["2025-01-02", "2025-01-20", "2025-02-10", "2025-03-01"])
    fetcher.source = source
    ctx = FakeContext("cal-gap")
    fetcher._ensure_calendar(ctx, MARKET, "2025-01-02", "2025-03-01")

    assert source.calendar_calls == [(MARKET, "2025-01-03", "2025-02-28")]
    assert repo.open_dates(MARKET, "2025-01-02", "2025-03-01") == source.calendar_dates
    assert any("补齐交易日历" in message for _level, message in ctx.logs)


def test_dense_calendar_does_not_refetch(tmp_path):
    """覆盖完整且最大间隔 <= MAX_CAL_GAP_DAYS → 不调用数据源。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    seed_calendar(db, MARKET, ["2025-01-01", "2025-01-20", "2025-02-10"])

    source = CountingCalendarSource(["2025-01-01", "2025-01-20", "2025-02-10"])
    fetcher.source = source
    ctx = FakeContext("cal-dense")
    fetcher._ensure_calendar(ctx, MARKET, "2025-01-01", "2025-02-10")

    assert source.calendar_calls == []
    assert repo.open_dates(MARKET, "2025-01-01", "2025-02-10") == ["2025-01-01", "2025-01-20", "2025-02-10"]


def test_calendar_partial_chunk_persisted_and_resumed(tmp_path):
    """第一段成功、第二段限频失败：已抓段立即落库，重跑只补剩余窗口。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))

    class DenseChunkedSource(FakeSource):
        """dense 形态：返回窗口内全部自然日，模拟 tushare trade_cal。"""
        calendar_dense = True
        calendar_chunk_years = 10

        def __init__(self):
            self.calls: list[tuple[str, str]] = []
            self.fail_second = True

        def get_calendar(self, market: str, start: str, end: str) -> pd.DataFrame:
            self.calls.append((start, end))
            if self.fail_second and start >= "2020-01-01":
                raise DataSourceError("trade_cal 频率超限（1 次/3600 秒）")
            from datetime import date as _date, timedelta as _td
            cursor, last = _date.fromisoformat(start), _date.fromisoformat(end)
            days = []
            while cursor <= last:
                days.append(cursor.isoformat())
                cursor += _td(days=1)
            return pd.DataFrame(
                [{"exchange": "SSE", "cal_date": d, "is_open": 1, "pretrade_date": None} for d in days],
                columns=CALENDAR_COLUMNS,
            )

    source = DenseChunkedSource()
    fetcher.source = source
    with pytest.raises(DataSourceError):
        fetcher._ensure_calendar(FakeContext("cal-partial"), MARKET, "2010-01-01", "2026-11-22")

    assert source.calls == [("2010-01-01", "2019-12-31"), ("2020-01-01", "2026-11-22")]
    assert repo.calendar_count(MARKET) == 3652  # 第一段已落库（2010-01-01 ~ 2019-12-31 全部自然日）

    source.fail_second = False
    source.calls.clear()
    fetcher._ensure_calendar(FakeContext("cal-resume"), MARKET, "2010-01-01", "2026-11-22")
    assert source.calls == [("2020-01-01", "2026-11-22")]
    assert repo.calendar_count(MARKET) > 3652


# ===========================================================================
# 日历缺失区间补拉（P0-3 回归：首尾齐全 + 中间洞不得绕过检测）
# ===========================================================================
def _all_natural_days(start: str, end: str) -> list[str]:
    from datetime import date as _date, timedelta as _td
    cursor, last = _date.fromisoformat(start), _date.fromisoformat(end)
    days: list[str] = []
    while cursor <= last:
        days.append(cursor.isoformat())
        cursor += _td(days=1)
    return days


class DenseCalendarSource(FakeSource):
    """dense 形态：返回窗口内全部自然日（含休市日 is_open=0）。"""
    calendar_dense = True

    def __init__(self, days: list[str]):
        self.calendar_dates = days
        self.calendar_calls: list[tuple[str, str, str]] = []

    def get_calendar(self, market: str, start: str, end: str) -> pd.DataFrame:
        self.calendar_calls.append((market, start, end))
        return pd.DataFrame(
            [
                {"exchange": "SSE", "cal_date": d, "is_open": 0, "pretrade_date": None}
                for d in self.calendar_dates if start <= d <= end
            ],
            columns=CALENDAR_COLUMNS,
        )


def _seed_full_natural_days(db, market, days):
    db.execute("DELETE FROM trade_calendar WHERE market=?", (market,))
    db.executemany(
        "INSERT INTO trade_calendar(market, cal_date, is_open, pretrade_date) VALUES(?, ?, 0, NULL)",
        [(market, d) for d in days],
    )



def test_dense_calendar_middle_hole_only_fetches_hole(tmp_path):
    """事故复现：首尾覆盖 + 中间 6.7 年洞 → 只补洞段，不重抓已覆盖段。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    all_days = _all_natural_days("2010-01-01", "2026-12-06")
    head = [d for d in all_days if d <= "2019-12-31"]
    tail = [d for d in all_days if d >= "2026-09-23"]
    _seed_full_natural_days(db, MARKET, head + tail)

    source = DenseCalendarSource(all_days)
    fetcher.source = source
    ctx = FakeContext("cal-middle-hole")
    fetcher._ensure_calendar(ctx, MARKET, "2010-01-01", "2026-12-06")

    assert source.calendar_calls == [(MARKET, "2020-01-01", "2026-09-22")]
    assert repo.calendar_count(MARKET) == len(all_days)
    assert any("补齐交易日历" in message for _level, message in ctx.logs)


def test_dense_calendar_only_tail_missing(tmp_path):
    """仅缺尾部：已覆盖至 11-22，end=12-06 → 只补 11-23 ~ 12-06。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    all_days = _all_natural_days("2010-01-01", "2026-11-22")
    _seed_full_natural_days(db, MARKET, all_days)

    source = DenseCalendarSource(_all_natural_days("2010-01-01", "2026-12-06"))
    fetcher.source = source
    fetcher._ensure_calendar(FakeContext("cal-tail"), MARKET, "2010-01-01", "2026-12-06")

    assert source.calendar_calls == [(MARKET, "2026-11-23", "2026-12-06")]


def test_dense_calendar_empty_fetches_whole_window(tmp_path):
    """全空日历：整窗缺失，按 10 年分段抓取。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    _seed_full_natural_days(db, MARKET, [])

    class ChunkedDenseSource(DenseCalendarSource):
        calendar_chunk_years = 10

    source = ChunkedDenseSource(_all_natural_days("2010-01-01", "2026-11-22"))
    fetcher.source = source
    fetcher._ensure_calendar(FakeContext("cal-empty"), MARKET, "2010-01-01", "2026-11-22")

    assert source.calendar_calls == [
        (MARKET, "2010-01-01", "2019-12-31"),
        (MARKET, "2020-01-01", "2026-11-22"),
    ]


def test_sparse_calendar_ignores_weekends_and_holidays(tmp_path):
    """sparse 源：正常周末/长假间隔不误报，人为大洞只补洞段。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    # 正常形态：仅开市日，含 2025-01-31 ~ 2025-02-07 的春节长假
    normal = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-30", "2025-02-10"]
    seed_calendar(db, MARKET, normal)
    source = CountingCalendarSource(normal + ["2025-03-01"])
    fetcher.source = source
    fetcher._ensure_calendar(FakeContext("cal-normal"), MARKET, "2025-01-02", "2025-02-10")
    assert source.calendar_calls == []  # 最大间隔 11 天 < 31

    # 人为删出 > 31 天洞（01-06 → 03-01，54 天）：种入 03-01 并清掉中间日期
    db.execute("DELETE FROM trade_calendar WHERE market=? AND cal_date>'2025-01-06'", (MARKET,))
    seed_calendar(db, MARKET, ["2025-03-01"])
    source.calendar_calls.clear()
    fetcher._ensure_calendar(FakeContext("cal-sparse-hole"), MARKET, "2025-01-02", "2025-03-01")
    assert source.calendar_calls == [(MARKET, "2025-01-07", "2025-02-28")]


def test_sparse_calendar_fetches_missing_head_and_tail(tmp_path):
    """sparse 源：日历未覆盖窗口首尾时必须补拉（否则新交易日永不进入日历）。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    seed_calendar(db, MARKET, ["2025-01-02", "2025-01-03"])
    source = CountingCalendarSource(["2025-01-02", "2025-01-03", "2025-01-06"])
    fetcher.source = source

    fetcher._ensure_calendar(FakeContext("cal-edges"), MARKET, "2024-12-30", "2025-01-10")

    assert source.calendar_calls == [
        (MARKET, "2024-12-30", "2025-01-01"),
        (MARKET, "2025-01-04", "2025-01-10"),
    ]
    assert repo.open_dates(MARKET, "2024-12-30", "2025-01-10") == [
        "2025-01-02", "2025-01-03", "2025-01-06",
    ]


def test_calendar_outside_window_does_not_affect_detection(tmp_path):
    """窗口外的已有日历不参与缺失判定。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    all_days = _all_natural_days("2000-01-01", "2026-12-06")
    # 只覆盖窗口外（2000-2009）+ 窗口内第一天
    seed_days = [d for d in all_days if d < "2010-01-01"]
    _seed_full_natural_days(db, MARKET, seed_days)

    source = DenseCalendarSource(all_days)
    fetcher.source = source
    fetcher._ensure_calendar(FakeContext("cal-outside"), MARKET, "2010-01-01", "2026-12-06")

    assert source.calendar_calls == [(MARKET, "2010-01-01", "2026-12-06")]


def test_window_without_open_days_logs_reason(tmp_path):
    """空窗口留痕：窗口内无开市日时日志说明原因（区分休市与日历未覆盖），不再只留一句“完成”。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    ctx = FakeContext("t-weekend")
    # 2025-01-04 / 01-05 为周末
    result = fetcher.run(
        ctx, {"market": MARKET, "mode": "range", "start": "2025-01-04", "end": "2025-01-05"},
    )
    assert result["dates_total"] == 0
    assert any("内无开市日" in message for _level, message in ctx.logs)


class _SilentHoleSource(DenseCalendarSource):
    """dense 源，但对 start >= silent_from 的窗口返回空表且不抛异常。

    模拟真实链路：tushare 客户端 `if res:` 对 HTTP ≥ 400 为假 → 直接返回空 DataFrame，
    上层既不重试也看不到错误（服务端 5xx / 429 / api_url 路径错误 404 都是这个形态）。
    """

    def __init__(self, days: list[str], silent_from: str):
        super().__init__(days)
        self.silent_from = silent_from

    def get_calendar(self, market, start, end):
        self.calendar_calls.append((market, start, end))
        if start >= self.silent_from:
            return pd.DataFrame(columns=CALENDAR_COLUMNS)
        return super().get_calendar(market, start, end)


def test_dense_calendar_empty_response_fails_closed(tmp_path):
    """I-25：dense 源对非未来窗口返回空必须判失败，不得静默留洞后继续。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    all_days = _all_natural_days("2010-01-01", "2026-11-22")
    head = [d for d in all_days if d <= "2019-12-31"]
    tail = [d for d in all_days if d >= "2026-09-23"]
    _seed_full_natural_days(db, MARKET, head + tail)
    source = _SilentHoleSource(all_days, silent_from="2020-01-01")
    fetcher.source = source

    with pytest.raises(DataSourceError, match="仍缺失"):
        fetcher._ensure_calendar(FakeContext("cal-silent"), MARKET, "2010-01-01", "2026-11-22")
    # 洞原样保留（没有假装补齐），已覆盖段不受影响
    assert repo.calendar_count(MARKET) == len(head) + len(tail)


def test_dense_calendar_all_empty_fails_instead_of_fake_success(tmp_path):
    """全新库 + 日历接口全程返回空：必须失败，而不是“0 行入库 + 任务成功”。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    source = _SilentHoleSource(_all_natural_days("2010-01-01", "2026-11-22"), silent_from="0000-00-00")
    source.calendar_chunk_years = 10
    fetcher.source = source

    with pytest.raises(DataSourceError, match="仍缺失"):
        fetcher._ensure_calendar(FakeContext("cal-all-empty"), MARKET, "2010-01-01", "2026-11-22")
    assert repo.calendar_count(MARKET) == 0
    assert len(source.calendar_calls) == 1, "首段即失败，不应继续请求后续分段"


def test_dense_calendar_soft_tail_empty_only_warns(tmp_path):
    """纯尾部请求（窗口起点在已有日历之后，日常增量/元数据同步的常态）源未返回数据：
    只告警不阻断——计划清单不会越过日历末端，下次任务会再补，不产生数据空洞。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    covered = _all_natural_days("2026-10-01", "2026-11-20")
    _seed_full_natural_days(db, MARKET, covered)
    source = _SilentHoleSource(covered, silent_from="2026-11-21")
    fetcher.source = source

    ctx = FakeContext("cal-soft-tail")
    fetcher._ensure_calendar(ctx, MARKET, "2026-10-01", "2026-11-22")
    assert repo.calendar_count(MARKET) == len(covered)
    assert any(level == "WARN" and "未返回数据" in message for level, message in ctx.logs)


def test_dense_calendar_soft_tail_gap_before_later_data_fails(tmp_path):
    """纯尾部请求分多段：前段为空、后段有数据 → 前段成了已覆盖日期之前的洞，必须失败。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    all_days = _all_natural_days("2003-12-01", "2026-11-22")
    _seed_full_natural_days(db, MARKET, [d for d in all_days if d <= "2010-12-31"])

    class LateOnlySource(DenseCalendarSource):
        calendar_chunk_years = 10

        def get_calendar(self, market, start, end):
            if start < "2021-01-01":
                self.calendar_calls.append((market, start, end))
                return pd.DataFrame(columns=CALENDAR_COLUMNS)
            return super().get_calendar(market, start, end)

    source = LateOnlySource(all_days)
    fetcher.source = source
    with pytest.raises(DataSourceError, match="2011-01-01 ~ 2020-12-31 仍缺失"):
        fetcher._ensure_calendar(FakeContext("cal-soft-gap"), MARKET, "2011-01-01", "2026-11-22")
    assert [call[1:] for call in source.calendar_calls] == [
        ("2011-01-01", "2020-12-31"), ("2021-01-01", "2026-11-22"),
    ]


def test_dense_calendar_tolerates_future_and_prehistory(tmp_path):
    """两类合法空结果不得误报：源尚未发布的未来日期、源日历起点之前的历史。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    published = _all_natural_days("2026-10-01", "2026-11-22")
    source = DenseCalendarSource(published)  # 窗口超出 published 的部分一律返回空
    fetcher.source = source

    # 纯未来窗口：不报错、不落库
    fetcher._ensure_calendar(FakeContext("cal-future"), MARKET, "2030-01-01", "2030-12-31")
    assert repo.calendar_count(MARKET) == 0

    # 起点之前的历史：允许缺失，已发布段落库
    fetcher._ensure_calendar(FakeContext("cal-prehistory"), MARKET, "2026-09-01", "2026-11-22")
    assert repo.calendar_count(MARKET) == len(published)


def test_incremental_fails_when_calendar_hole_cannot_be_filled(tmp_path):
    """事故复现（I-25）：日历补拉静默返回空 → 修复前任务报“抓取完成”且水位越过洞，
    洞内交易日永久不再被抓取；修复后任务失败、零入库、水位不动。"""
    from datetime import date as _date, timedelta as _td

    db, config, repo, whitelist, fetcher = build(tmp_path)
    config.set_many({"data.start_date": "2025-01-01"})
    cursor, last = _date.fromisoformat("2025-01-01"), _date.fromisoformat("2025-01-27")
    natural_days: list[str] = []
    while cursor <= last:
        natural_days.append(cursor.isoformat())
        cursor += _td(days=1)
    open_days = [d for d in natural_days if _date.fromisoformat(d).weekday() < 5]
    hole = [d for d in open_days if "2025-01-14" <= d <= "2025-01-17"]

    class Source(_SilentHoleSource):
        calendar_chunk_years = None

        def __init__(self):
            super().__init__(natural_days, silent_from="2025-01-14")

        def get_calendar(self, market, start, end):
            frame = super().get_calendar(market, start, end)
            if not frame.empty:
                frame["is_open"] = frame["cal_date"].map(lambda d: 1 if d in open_days else 0)
            return frame

        def get_daily(self, market, trade_date, symbols=None):
            return pd.DataFrame(
                [
                    {"ts_code": code, "trade_date": trade_date, "open": 10.0, "high": 11.0, "low": 9.0,
                     "close": 10.5, "pre_close": 10.0, "vol": 1000.0, "amount": 10500.0}
                    for code in self.STOCKS
                ],
                columns=DAILY_COLUMNS,
            )

        def get_adj_factor(self, market, trade_date):
            return pd.DataFrame(
                [{"ts_code": code, "trade_date": trade_date, "adj_factor": 1.0} for code in self.STOCKS]
            )

    fetcher.source = Source()
    # 洞之前 / 之后的日历已在库（模拟此前某次任务留下中间洞）
    _seed_full_natural_days(
        db, MARKET, [d for d in natural_days if not ("2025-01-14" <= d <= "2025-01-19")]
    )
    db.execute(
        "UPDATE trade_calendar SET is_open=1 WHERE market=? AND cal_date IN (%s)"
        % ",".join("?" for _ in open_days),
        (MARKET, *open_days),
    )

    ctx = FakeContext("t-silent-hole")
    with pytest.raises(DataSourceError, match="仍缺失"):
        fetcher.run(ctx, {"market": MARKET, "mode": "incremental"})
    assert repo.sync_state_watermark(MARKET) is None
    assert repo.bar_count() == 0
    assert any("2025-01-14" in message for _level, message in ctx.logs)
    assert hole  # 洞内确实有交易日（否则用例无意义）


# ===========================================================================
# 水位推进前密度守卫（P0-3 双保险）
# ===========================================================================
def _seed_instruments(repo, codes, list_date="2020-01-01"):
    repo.upsert_instrument(
        MARKET,
        [
            {
                "symbol": code, "name": code, "asset_type": "STOCK",
                "exchange": "SZ", "currency": "CNY", "list_date": list_date,
                "delist_date": None, "status": "L", "ext_json": None,
            }
            for code in codes
        ],
        source="fake",
    )


def test_zero_hit_for_known_symbols_is_skipped(tmp_path, monkeypatch):
    """源有全市场数据但目标标的均无成交（上市前/停牌）：按无数据跳过，水位正常推进。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    _seed_instruments(repo, FakeSource.STOCKS)
    source = fetcher.source
    real_daily = source.get_daily

    def only_uncovered(market, trade_date, symbols=None):
        df = real_daily(market, trade_date, symbols=symbols)
        temp = df.copy()
        temp["ts_code"] = "999999.SZ"
        return temp

    monkeypatch.setattr(source, "get_daily", only_uncovered)
    ctx = FakeContext("zero-hit-known")
    result = fetcher.run(ctx, {"market": MARKET, "mode": "incremental"})

    assert result["dates_done"] == 3 and result["dates_failed"] == 0
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"
    assert repo.bar_count() == 0
    assert any(level == "WARN" and "均无成交" in message for level, message in ctx.logs)


def test_first_incremental_start_narrowed_by_list_date(tmp_path, monkeypatch):
    """首次增量按 instrument.list_date 收窄起点，避免上市前的日期空跑。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    _seed_instruments(repo, FakeSource.STOCKS, list_date="2025-01-03")
    calls: list[str] = []
    real_daily = fetcher.source.get_daily

    def record(market, trade_date, symbols=None):
        calls.append(trade_date)
        return real_daily(market, trade_date, symbols=symbols)

    monkeypatch.setattr(fetcher.source, "get_daily", record)
    result = fetcher.run(FakeContext("narrow"), {"market": MARKET, "mode": "incremental"})

    assert calls == ["2025-01-03", "2025-01-06"]
    assert result["dates_done"] == 2 and result["dates_total"] == 2
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"


def test_watermark_density_guard_rejects_holey_plan(tmp_path, monkeypatch):
    """洞密度清单：数据照常提交，但水位不推进、ERROR 日志 + result.message 提示。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    # 5 年仅 500 个交易日（100/年）→ 命中下限；间隔约 3.6 天 < 31 不触发日历补拉
    _span = _all_natural_days("2020-01-01", "2025-01-01")
    dates = [_span[round(i * (len(_span) - 1) / 499)] for i in range(500)]
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    seed_calendar(db, MARKET, dates)
    assert len(dates) == 500

    # 让每一天都“抓取成功”（不做真实 staging 写入），把测试焦点放在水位守卫上
    monkeypatch.setattr(
        fetcher, "_process_unit",
        lambda ctx, market, trade_date, codes, batch_id, task_type, executor_name:
        ("done", [], 0, 0, 0, None, []),
    )

    # 日历源返回空：避免稀疏日历补拉把 FakeSource 的 2025 开市日追加进清单，
    # 本用例只验证密度守卫（补拉逻辑由日历用例覆盖）。
    fetcher.source = CountingCalendarSource([])
    ctx = FakeContext("wm-hole")
    set_calls = []
    real_set = repo.set_sync_state
    monkeypatch.setattr(repo, "set_sync_state", lambda *a, **kw: set_calls.append((a, kw)) or real_set(*a, **kw))

    result = fetcher.run(ctx, {"market": MARKET, "mode": "incremental", "end": "2026-12-04"})
    # 500 个日期全部抓取成功 → 数据照常提交，但密度守卫拒绝推进水位
    assert result["dates_failed"] == 0
    assert result["dates_done"] == 500
    assert set_calls == []
    assert result["watermark_advanced"] is False
    assert repo.sync_state_watermark(MARKET) is None
    assert "日历疑似空洞" in result["message"]
    assert any(level == "ERROR" and "日历疑似空洞" in message for level, message in ctx.logs)


def test_watermark_density_guard_allows_normal_and_short(tmp_path):
    """正常密度（>150/年）与短窗口（<1 年）放行。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    ctx = FakeContext("wm-density")
    normal = _all_natural_days("2010-01-01", "2026-12-04")
    assert fetcher._watermark_density_ok(ctx, MARKET, "2010-01-01", "2026-12-04", normal) is True
    assert fetcher._watermark_density_ok(ctx, MARKET, "2025-01-01", "2025-01-06", normal[:3]) is True
    assert not any("日历疑似空洞" in message for _level, message in ctx.logs)


def test_watermark_density_guard_all_reuse_branch(tmp_path, monkeypatch):
    """全复用早退分支同样受密度守卫。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    _span = _all_natural_days("2010-01-01", "2026-12-04")
    # 2478 个交易日 / 16.9 年 ≈ 146/年，低于 150 下限；间隔约 2.5 天 < 31 不触发日历补拉
    dates = [_span[round(i * (len(_span) - 1) / 2477)] for i in range(2478)]  # 全跨度均分 2478 点
    db.execute("DELETE FROM trade_calendar WHERE market=?", (MARKET,))
    seed_calendar(db, MARKET, dates)

    # 让所有日期的 bars+adj 单元都被判为 applied → 走全复用早退
    units = []
    for d in dates:
        for kind in ("bars", "adj"):
            units.append({"unit_key": d, "kind": kind, "status": "applied", "path": "nonexistent"})
    monkeypatch.setattr(fetcher.staging, "reusable_units", lambda *a, **kw: units)

    ctx = FakeContext("wm-reuse")
    set_calls = []
    monkeypatch.setattr(repo, "set_sync_state", lambda *a, **kw: set_calls.append((a, kw)))

    result = fetcher.run(ctx, {"market": MARKET, "mode": "incremental", "end": "2026-12-04"})

    assert set_calls == []
    assert result["watermark_advanced"] is False
    assert "日历疑似空洞" in result["message"]


class FakeWindowSource(FakeSource):
    """symbol-centric 形态：get_daily_window 一次返回窗口内全部日线。

    记录每次调用的窗口与标的批，验证请求数从「天数×标的」降为「标的批数」。
    """

    name = "fake-window"
    fetch_unit = "symbol"

    def __init__(self):
        super().__init__()
        self.window_calls: list[tuple[str, str, tuple[str, ...]]] = []

    def get_daily_window(self, market, symbols, start, end):
        self.window_calls.append((start, end, tuple(sorted(symbols))))
        frames = [self.get_daily(market, day, symbols=list(symbols)) for day in self.OPEN_DATES]
        frames = [f for f in frames if not f.empty]
        if not frames:
            return pd.DataFrame(columns=DAILY_COLUMNS)
        return pd.concat(frames, ignore_index=True)


def build_window(tmp_path):
    db = make_db(tmp_path)
    config = ConfigService(db)
    repo = Repository(db)
    audit = AuditService(db)
    source = FakeWindowSource()
    whitelist = WhitelistService(db, repo, config, audit)
    for code in FakeSource.STOCKS:
        whitelist.add_member(MARKET, code)
    seed_calendar(db, MARKET)
    staging = StagingStore(tmp_path, db, repo)
    fetcher = Fetcher(db, repo, config, source, whitelist, staging)
    return db, config, repo, whitelist, fetcher, source


def test_symbol_centric_window_fetch(tmp_path):
    """symbol-centric 源走窗口路径：按标的批取数一次，按日写单元，
    水位/复权/入库语义与 date 源完全一致。"""
    db, config, repo, whitelist, fetcher, source = build_window(tmp_path)
    result = fetcher.run(
        FakeContext("task-win"),
        {"market": MARKET, "mode": "incremental", "end": "2025-01-06"},
    )
    assert result["dates_done"] == 3
    assert result["dates_failed"] == 0
    assert result["watermark_advanced"] is True
    assert repo.bar_count() == 9
    assert repo.adj_count() == 9
    # 请求数 = 1 个标的批（3 标的 < SYMBOL_WINDOW_BATCH），而非 3 天 × 3 标的
    assert len(source.window_calls) == 1
    assert source.window_calls[0][2] == tuple(sorted(FakeSource.STOCKS))
    # 前复权口径与 date 源一致（末日因子 2.0）
    rows = repo.daily_query(MARKET, "600519.SH", "2025-01-02", "2025-01-02", price_type="qfq")
    assert rows[0]["close"] == 5.25

    # 增量复用：模拟水位回退后重扫，全窗口复用（单元已 applied），不再发窗口请求
    repo.set_sync_state(MARKET, None)
    second = fetcher.run(
        FakeContext("task-win-2"),
        {"market": MARKET, "mode": "incremental", "end": "2025-01-06"},
    )
    assert second["watermark_advanced"] is True
    assert second["dates_done"] == 0
    assert second["dates_reused"] == 3
    assert len(source.window_calls) == 1


def test_symbol_centric_failed_symbol_recorded(tmp_path):
    """窗口路径单标的失败经 attrs 透传：写进任务结果 failed_symbols，
    含失败标的的单元不被复用（重跑强制重抓）。"""
    db, config, repo, whitelist, fetcher, source = build_window(tmp_path)

    real_window = source.get_daily_window

    def window_with_failure(market, symbols, start, end):
        df = real_window(market, symbols, start, end)
        df.attrs["failed_symbols"] = [{"symbol": "000002.SZ", "error": "返回空"}]
        return df

    source.get_daily_window = window_with_failure
    result = fetcher.run(
        FakeContext("task-win-fail"),
        {"market": MARKET, "mode": "incremental", "end": "2025-01-06"},
    )
    assert result["failed_symbols"] == [{"symbol": "000002.SZ", "error": "返回空"}]
    assert result["dates_done"] == 3
    # 单元 manifest 带 failed_symbols：水位回退后重扫不复用，强制重抓
    repo.set_sync_state(MARKET, None)
    reused = fetcher.run(
        FakeContext("task-win-fail-2"),
        {"market": MARKET, "mode": "incremental", "end": "2025-01-06"},
    )
    assert reused["dates_reused"] == 0
    assert reused["dates_done"] == 3


def test_symbol_centric_all_empty_keeps_watermark(tmp_path):
    """窗口数据全空（全部标的失败）：每天判失败、水位不推进——与 date 源语义一致。"""
    db, config, repo, whitelist, fetcher, source = build_window(tmp_path)

    source.get_daily_window = lambda market, symbols, start, end: pd.DataFrame(columns=DAILY_COLUMNS)
    result = fetcher.run(
        FakeContext("task-win-empty"),
        {"market": MARKET, "mode": "incremental", "end": "2025-01-06"},
    )
    assert result["dates_failed"] == 3
    assert result["dates_done"] == 0
    assert result["watermark_advanced"] is False
    assert repo.sync_state_watermark(MARKET) is None


def test_incremental_start_narrows_by_list_date_after_range(tmp_path):
    """无水位即收窄起点：先 range 补过部分历史（bar_count>0、无水位）再跑增量，
    起点按上市日期收窄，不再从 2003 全窗扫。"""
    db, config, repo, whitelist, fetcher, source = build_window(tmp_path)
    # 先对单标的 range 一天：bar_count>0、水位仍为空
    fetcher.run(
        FakeContext("t-range"),
        {"market": MARKET, "mode": "range", "start": "2025-01-02", "end": "2025-01-02",
         "symbols": ["600519.SH"]},
    )
    assert repo.bar_count(MARKET) > 0
    assert repo.sync_state_watermark(MARKET) is None

    # 元数据齐全（list_date=2025-01-02）→ 增量应收窄起点
    from datetime import date as _date
    db.execute(
        "INSERT INTO instrument(market, symbol, name, asset_type, currency, list_date, source, updated_at) "
        "VALUES(?, ?, '测试', 'STOCK', 'CNY', '2025-01-02', 'fake', '2025-01-01T00:00:00')",
        (MARKET, "600519.SH"),
    )
    db.execute(
        "INSERT INTO instrument(market, symbol, name, asset_type, currency, list_date, source, updated_at) "
        "VALUES(?, ?, '测试', 'STOCK', 'CNY', '2025-01-02', 'fake', '2025-01-01T00:00:00')",
        (MARKET, "000001.SZ"),
    )
    db.execute(
        "INSERT INTO instrument(market, symbol, name, asset_type, currency, list_date, source, updated_at) "
        "VALUES(?, ?, '测试', 'STOCK', 'CNY', '2025-01-02', 'fake', '2025-01-01T00:00:00')",
        (MARKET, "000002.SZ"),
    )
    ctx = FakeContext("t-inc")
    result = fetcher.run(ctx, {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert result["dates_done"] == 3
    assert any("按上市日期收窄增量起点" in message for _level, message in ctx.logs)


def test_zero_hit_circuit_breaker_aborts_early(tmp_path):
    """断路器：白名单含源不覆盖标的且逐日同因失败时，连续 3 天即提前终止，
    不再扫完整窗（原实现会打满全部请求才 FAILED）。"""
    db, config, repo, whitelist, fetcher = build(tmp_path)
    source = fetcher.source
    calls = {"n": 0}

    def stranger_daily(market, trade_date, symbols=None):
        calls["n"] += 1
        # 源返回数据但不含任何白名单标的（模拟白名单含源不覆盖的代码段）
        return pd.DataFrame(
            [
                {"ts_code": "999999.SH", "trade_date": trade_date, "open": 10.0, "high": 11.0,
                 "low": 9.0, "close": 10.5, "pre_close": 10.0, "change": 0.5, "pct_chg": 5.0,
                 "vol": 1000.0, "amount": 10500.0}
            ],
            columns=DAILY_COLUMNS,
        )

    source.get_daily = stranger_daily
    with pytest.raises(Exception, match="连续 3 个交易日因同一原因失败"):
        fetcher.run(FakeContext("t-circuit"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    # 3 天即断路，而不是打满 3 个日历请求后继续
    assert calls["n"] == 3


# ======================================================================
# 分批提交（CHUNK_COMMIT_UNITS）
# ======================================================================
def test_incremental_commits_in_chunks(tmp_path, monkeypatch):
    """每 CHUNK_COMMIT_UNITS 个单元提交一段（段内 batch_id 独立）：
    单批 manifest 规模被封顶（O(N²)→O(N)）、写事务秒级；水位只在全部成功后推进一次。"""
    import yafip.data.fetcher as fetcher_mod

    db, config, repo, whitelist, fetcher = build(tmp_path)
    monkeypatch.setattr(fetcher_mod, "CHUNK_COMMIT_UNITS", 4)
    ctx = FakeContext("chunked")
    result = fetcher.run(ctx, {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})

    # 3 天 × 2 单元 = 6 单元 → 第 4 个单元触发段提交 + 收尾提交 = 2 段
    rows = db.query("SELECT batch_id, status FROM staging_batch ORDER BY batch_id")
    assert len(rows) == 2
    assert {r["status"] for r in rows} == {"applied"}
    assert len({r["batch_id"] for r in rows}) == 2, "每段独立 batch_id"
    assert result["units_committed"] == 6
    assert repo.bar_count() == 9
    assert repo.adj_count() == 9
    assert result["watermark_advanced"] is True
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"
    assert any("分段提交入库" in message for _level, message in ctx.logs)


def test_chunked_commit_survives_commit_failure_midway(tmp_path, monkeypatch):
    """某段提交失败：已提交段 applied 落库、任务失败；未提交段保持 validated，
    重跑复用提交（零重抓），数据完整。"""
    import yafip.data.fetcher as fetcher_mod

    from yafip.data.staging import StagingError

    db, config, repo, whitelist, fetcher = build(tmp_path)
    monkeypatch.setattr(fetcher_mod, "CHUNK_COMMIT_UNITS", 4)
    real = fetcher.staging.commit_units
    calls = {"n": 0}

    def flaky(dataset, market, units, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return real(dataset, market, units, **kwargs)  # 第一段（2 天）成功
        raise StagingError("模拟第二段提交失败")

    monkeypatch.setattr(fetcher.staging, "commit_units", flaky)
    with pytest.raises(StagingError):
        fetcher.run(FakeContext("chunk-fail"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert repo.bar_count() == 6, "第一段（2 天 × 3 标的）已落库，不因后续段失败丢失"
    assert repo.sync_state_watermark(MARKET) is None, "整次有失败，水位不推进"

    # 重跑：前 2 天按 applied 复用跳过，未提交段（validated）直接复用提交，零重抓
    monkeypatch.setattr(fetcher.staging, "commit_units", real)
    result = fetcher.run(FakeContext("chunk-retry"), {"market": MARKET, "mode": "incremental", "end": "2025-01-06"})
    assert result["dates_reused"] == 2
    assert result["dates_done"] == 0
    assert result["units_committed"] == 2  # 第 3 天的 validated 单元复用提交
    assert repo.bar_count() == 9
    assert repo.adj_count() == 9
    assert repo.sync_state_watermark(MARKET) == "2025-01-06"
