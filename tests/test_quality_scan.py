"""质量扫描服务测试：scan 编排及此前零覆盖的三个检查方法。"""
from __future__ import annotations

import pytest

from conftest import FakeContext, make_db, seed_calendar

from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.data.market import MARKET_CN_A
from yafip.data.quality import QualityService
from yafip.data.repository import Repository
from yafip.data.whitelist import WhitelistService

DATES = ["2025-01-02", "2025-01-03", "2025-01-06"]
SYMBOLS = ["000001.SZ", "000002.SZ", "600519.SH"]


def _service(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    config = ConfigService(db)
    quality = QualityService(db, repo, config, WhitelistService(db, repo, config, AuditService(db)))
    return db, repo, quality


def _instrument(db, symbol):
    db.execute(
        "INSERT INTO instrument(market, symbol, name, asset_type, currency, list_date, source, updated_at) "
        "VALUES(?, ?, '测试', 'STOCK', 'CNY', '2024-01-01', 'fake', '2025-01-01T00:00:00')",
        (MARKET_CN_A, symbol),
    )


def _bar(db, symbol, day, *, high=11.0, low=9.0, close=10.0):
    db.execute(
        "INSERT INTO bar_daily(market, symbol, trade_date, open, high, low, close, pre_close, "
        "vol, amount, currency, vol_unit, amount_unit, source) "
        "VALUES(?, ?, ?, 10.0, ?, ?, ?, 10.0, 1000.0, 10000.0, 'CNY', '股', '元', 'fake')",
        (MARKET_CN_A, symbol, day, high, low, close),
    )


def _factor(db, symbol, day, value=1.0):
    db.execute(
        "INSERT INTO bar_adj_factor(market, symbol, trade_date, adj_factor) VALUES(?, ?, ?, ?)",
        (MARKET_CN_A, symbol, day, value),
    )


def test_scan_orchestrates_all_checks_and_writes_issues(tmp_path):
    """scan() 四类检查编排：进度、计数、落库、结果字典。"""
    db, repo, quality = _service(tmp_path)
    try:
        seed_calendar(db, days=DATES)
        for symbol in SYMBOLS:
            _instrument(db, symbol)
        for day in DATES:
            for symbol in SYMBOLS:
                # 000002.SZ 在首个交易日构造 high < low
                broken = symbol == "000002.SZ" and day == DATES[0]
                _bar(db, symbol, day, high=8.0 if broken else 11.0, low=9.0)
            # 600519.SH 刻意不写复权因子 → adj_missing × 3
            for symbol in SYMBOLS[:2]:
                _factor(db, symbol, day)

        ctx = FakeContext("quality-scan")
        result = quality.scan(
            ctx,
            {"market": MARKET_CN_A, "start": DATES[0], "end": DATES[-1], "symbols": SYMBOLS},
        )

        assert result["market"] == MARKET_CN_A
        assert result["range"] == {"start": DATES[0], "end": DATES[-1]}
        assert result["counts"] == {
            "invalid_ohlc": 1,
            "adj_missing": 3,
            "missing_days": 0,
            "row_count_anomaly": 0,
        }
        assert result["written"] == 4, result
        assert result["removed"] == 0
        assert [item[0] for item in ctx.progress_log] == [3, 10, 28, 48, 72, 85, 100]
        assert any("质量扫描完成" in message for _level, message in ctx.logs)

        issues = db.query(
            "SELECT check_type, symbol FROM data_quality_issue ORDER BY check_type, symbol"
        )
        assert [(row["check_type"], row["symbol"]) for row in issues] == [
            ("adj_missing", "600519.SH"),
            ("adj_missing", "600519.SH"),
            ("adj_missing", "600519.SH"),
            ("invalid_ohlc", "000002.SZ"),
        ]
    finally:
        db.close_all()


def test_scan_purges_stale_unresolved_issues(tmp_path):
    """上轮标记但未复现的问题在 scan 后被清除（mark_scan_start + purge）。"""
    db, repo, quality = _service(tmp_path)
    try:
        seed_calendar(db, days=DATES)
        db.execute(
            "INSERT INTO data_quality_issue(check_type, market, symbol, trade_date, detail, detected_at, resolved) "
            "VALUES('invalid_ohlc', ?, 'STALE.SZ', ?, '旧问题', '', 0)",
            (MARKET_CN_A, DATES[0]),
        )
        ctx = FakeContext("quality-scan-purge")
        result = quality.scan(
            ctx,
            {"market": MARKET_CN_A, "start": DATES[0], "end": DATES[-1], "symbols": []},
        )
        assert result["removed"] == 1
        assert db.scalar("SELECT COUNT(*) FROM data_quality_issue") == 0
    finally:
        db.close_all()


def test_row_count_anomaly_needs_five_days_and_uses_median(tmp_path):
    """单日行数异常：少于 5 天早退；5 天以上按中位数一半判定。"""
    db, repo, quality = _service(tmp_path)
    try:
        days = ["2025-01-0%d" % index for index in range(2, 8)]  # 6 天
        seed_calendar(db, days=days)
        for day in days:
            for index in range(4):
                _bar(db, "S%d.SZ" % index, day)
        # 最后一天只有 1 行（中位数 4 的一半为 2）
        db.execute(
            "DELETE FROM bar_daily WHERE market=? AND trade_date=? AND symbol IN ('S1.SZ','S2.SZ','S3.SZ')",
            (MARKET_CN_A, days[-1]),
        )

        issues = quality._row_count_anomaly(MARKET_CN_A, days[0], days[-1])
        assert len(issues) == 1
        assert issues[0]["symbol"] == ""
        assert issues[0]["trade_date"] == days[-1]
        assert "median=4" in issues[0]["detail"]

        # 不足 5 天直接早退
        assert quality._row_count_anomaly(MARKET_CN_A, days[0], days[4]) == []
    finally:
        db.close_all()


def test_invalid_rows_and_adj_missing_respect_symbols_filter(tmp_path):
    """两个检查方法必须按 symbols 过滤，不能把其他标的问题混进来。"""
    db, repo, quality = _service(tmp_path)
    try:
        for symbol in ("TARGET.SZ", "OTHER.SZ"):
            _instrument(db, symbol)
            for day in DATES:
                _bar(db, symbol, day, high=8.0)  # 两只都有异常行情

        invalid = quality._invalid_rows(MARKET_CN_A, DATES[0], DATES[-1], ["TARGET.SZ"])
        assert {row["symbol"] for row in invalid} == {"TARGET.SZ"}
        assert all(row["check_type"] == "invalid_ohlc" for row in invalid)

        adj = quality._adj_missing(MARKET_CN_A, DATES[0], DATES[-1], ["TARGET.SZ"])
        assert {row["symbol"] for row in adj} == {"TARGET.SZ"}
        assert len(adj) == 3
    finally:
        db.close_all()


def test_scan_does_not_purge_missing_days_or_out_of_subset(tmp_path):
    """三组防误删场景：
    a) missing_days 问题为段级（trade_date=''）：改日期范围重扫不清除；
    b) 子集扫描不清集合外标的的问题；
    c) 全量扫描仍清除本轮标记未复现的问题。"""
    db, repo, quality = _service(tmp_path)
    try:
        seed_calendar(db, days=DATES)
        # 两条旧问题：missing_days（段级）与另一个标的的 invalid_ohlc
        db.execute(
            "INSERT INTO data_quality_issue(check_type, market, symbol, trade_date, detail, detected_at, resolved) "
            "VALUES('missing_days', ?, '000001.SZ', '', 'missing=3/3（2024-01-01~2024-12-31，可能含停牌）', '2024-12-01T00:00:00', 0)",
            (MARKET_CN_A,),
        )
        db.execute(
            "INSERT INTO data_quality_issue(check_type, market, symbol, trade_date, detail, detected_at, resolved) "
            "VALUES('invalid_ohlc', ?, '000002.SZ', ?, '旧问题', '2024-12-01T00:00:00', 0)",
            (MARKET_CN_A, DATES[0]),
        )

        # 子集扫描：只扫 000001.SZ
        ctx = FakeContext("quality-subset")
        quality.scan(
            ctx,
            {"market": MARKET_CN_A, "start": DATES[0], "end": DATES[-1], "symbols": ["000001.SZ"]},
        )
        rows = {
            (str(r["check_type"]), str(r["symbol"])): str(r["detected_at"])
            for r in db.query("SELECT * FROM data_quality_issue")
        }
        # a) missing_days 不参与标记/清除：detected_at 保持旧值
        assert rows[("missing_days", "000001.SZ")] == "2024-12-01T00:00:00"
        # b) 集合外的 invalid_ohlc（000002.SZ）未被标记/清除
        assert rows[("invalid_ohlc", "000002.SZ")] == "2024-12-01T00:00:00"

        # 全量扫描（symbols 为空 → 白名单全量，本测试库白名单为空 → 全市场）
        ctx = FakeContext("quality-full")
        quality.scan(
            ctx,
            {"market": MARKET_CN_A, "start": DATES[0], "end": DATES[-1], "symbols": []},
        )
        remaining = {
            (str(r["check_type"]), str(r["symbol"]))
            for r in db.query("SELECT * FROM data_quality_issue")
        }
        # c) invalid_ohlc 未复现被清除；missing_days 恒保留
        assert ("invalid_ohlc", "000002.SZ") not in remaining
        assert ("missing_days", "000001.SZ") in remaining
    finally:
        db.close_all()


def test_quality_scan_api_validates_and_audits(tmp_path):
    """API 提交校验（本轮 #5）：非法 market/串市场 symbols 400 不进队列；
    合法提交写审计并正常跑完（空库扫描应 SUCCESS）。"""
    import time as _time

    from fastapi.testclient import TestClient

    from yafip.server import create_app

    with TestClient(create_app(tmp_path), base_url="http://127.0.0.1") as client:
        resp = client.post("/api/data/quality-scan", json={"market": "XX"})
        assert resp.status_code == 400
        assert resp.json()["code"] == 6001

        resp = client.post(
            "/api/data/quality-scan", json={"market": "CN_A", "symbols": ["00700.HK"]}
        )
        assert resp.status_code == 400

        resp = client.post(
            "/api/data/quality-scan",
            json={"market": "CN_A", "start": "2025-01-01", "end": "2025-01-31"},
        )
        assert resp.status_code == 202
        task_id = resp.json()["data"]["task_id"]
        rows = client.app.state.ctx.db.query(
            "SELECT action, target FROM audit_log WHERE action='quality.scan.submit'"
        )
        assert len(rows) == 1 and rows[0]["target"] == "CN_A"

        ctx = client.app.state.ctx
        deadline = _time.monotonic() + 5
        while _time.monotonic() < deadline:
            if ctx.tasks.get(task_id)["status"] in ("SUCCESS", "FAILED", "KILLED"):
                break
            _time.sleep(0.05)
        assert ctx.tasks.get(task_id)["status"] == "SUCCESS"
