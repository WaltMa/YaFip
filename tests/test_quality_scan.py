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


def _bar(db, symbol, day, *, high=11.0, low=9.0, close=10.0, pre_close=10.0):
    db.execute(
        "INSERT INTO bar_daily(market, symbol, trade_date, open, high, low, close, pre_close, "
        "vol, amount, currency, vol_unit, amount_unit, source) "
        "VALUES(?, ?, ?, 10.0, ?, ?, ?, ?, 1000.0, 10000.0, 'CNY', '股', '元', 'fake')",
        (MARKET_CN_A, symbol, day, high, low, close, pre_close),
    )


def _factor(db, symbol, day, value=1.0):
    db.execute(
        "INSERT INTO bar_adj_factor(market, symbol, trade_date, adj_factor) VALUES(?, ?, ?, ?)",
        (MARKET_CN_A, symbol, day, value),
    )


def test_scan_orchestrates_all_checks_and_writes_issues(tmp_path):
    """scan() 五类检查编排：进度、计数、落库、结果字典。"""
    db, repo, quality = _service(tmp_path)
    try:
        seed_calendar(db, days=DATES)
        for symbol in SYMBOLS:
            _instrument(db, symbol)
        for day in DATES:
            for symbol in SYMBOLS:
                # 000002.SZ 在首个交易日构造 high < low
                broken = symbol == "000002.SZ" and day == DATES[0]
                # 000002.SZ 第二个交易日前收错位（昨收 10，前收 9，因子没变）→ preclose_mismatch
                _bar(
                    db, symbol, day, high=8.0 if broken else 11.0, low=9.0,
                    pre_close=9.0 if symbol == "000002.SZ" and day == DATES[1] else 10.0,
                )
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
            "preclose_mismatch": 1,
            "missing_days": 0,
            "row_count_anomaly": 0,
        }
        assert result["written"] == 5, result
        assert result["removed"] == 0
        assert [item[0] for item in ctx.progress_log] == [3, 10, 24, 38, 54, 74, 86, 100]
        assert any("质量扫描完成" in message for _level, message in ctx.logs)

        issues = db.query("SELECT check_type, symbol, trade_date FROM data_quality_issue")
        assert sorted((row["check_type"], row["symbol"], row["trade_date"]) for row in issues) == [
            ("adj_missing", "600519.SH", DATES[0]),
            ("adj_missing", "600519.SH", DATES[1]),
            ("adj_missing", "600519.SH", DATES[2]),
            ("invalid_ohlc", "000002.SZ", DATES[0]),
            ("preclose_mismatch", "000002.SZ", DATES[1]),
        ]

        # 修正数据后重扫：preclose_mismatch 参与标记/清除，未复现的旧问题被清掉
        db.execute("UPDATE bar_daily SET pre_close=10 WHERE symbol='000002.SZ' AND trade_date=?", (DATES[1],))
        again = quality.scan(
            FakeContext("quality-scan-again"),
            {"market": MARKET_CN_A, "start": DATES[0], "end": DATES[-1], "symbols": SYMBOLS},
        )
        assert again["counts"]["preclose_mismatch"] == 0 and again["removed"] == 1
        assert db.scalar("SELECT COUNT(*) FROM data_quality_issue WHERE check_type='preclose_mismatch'") == 0
    finally:
        db.close_all()


def test_preclose_mismatch_only_when_factor_unchanged(tmp_path):
    """前收不连续：因子与上一根 K 线相同、前收却≠上一根收盘才报。

    除权日（因子变了）与停牌期间除权（因子在没有 K 线的日子里变化）都不算；按上一根 K 线比，
    不按前一个自然日比。
    """
    db, repo, quality = _service(tmp_path)
    try:
        days = ["2025-01-02", "2025-01-03", "2025-01-06", "2025-01-07", "2025-01-08"]
        # A.SZ：前收错位，因子没变 → 报
        _bar(db, "A.SZ", days[0], close=10.0)
        _bar(db, "A.SZ", days[1], close=9.6, pre_close=9.5)
        _factor(db, "A.SZ", days[0])
        _factor(db, "A.SZ", days[1])
        # B.SZ：除权日，前收按除权参考价调整，因子同步变化 → 不报
        _bar(db, "B.SZ", days[0], close=10.0)
        _bar(db, "B.SZ", days[1], close=9.6, pre_close=9.5)
        _factor(db, "B.SZ", days[0], 1.0)
        _factor(db, "B.SZ", days[1], 1.05)
        # C.SZ：停牌三个交易日后复牌，除权发生在停牌期间（因子表逐日存，中间没有 K 线）→ 不报
        _bar(db, "C.SZ", days[0], close=10.0)
        _bar(db, "C.SZ", days[4], close=5.0, pre_close=5.0)
        _factor(db, "C.SZ", days[0], 1.0)
        _factor(db, "C.SZ", days[1], 1.0)
        _factor(db, "C.SZ", days[4], 2.0)

        issues = quality._preclose_mismatch(MARKET_CN_A, days[0], days[-1], ["A.SZ", "B.SZ", "C.SZ"])
        assert [(item["symbol"], item["trade_date"]) for item in issues] == [("A.SZ", days[1])]
        assert issues[0]["check_type"] == "preclose_mismatch"
        assert "9.5" in issues[0]["detail"] and days[0] in issues[0]["detail"]

        # 末位级别的错位也要报（ETF 三位小数），并按 symbols / 日期区间过滤
        _bar(db, "E.SZ", days[0], close=1.234, pre_close=1.234)
        _bar(db, "E.SZ", days[1], close=1.235, pre_close=1.236)
        _factor(db, "E.SZ", days[0])
        _factor(db, "E.SZ", days[1])
        # G.SZ：因子表晚于行情开始（600018 式：新主体只有后半段历史）——
        # 前段行情无因子行，按前向填充当 1.0（与派生层 adjuster 同口径），同样要报
        _bar(db, "G.SZ", days[0], close=10.0)
        _bar(db, "G.SZ", days[1], close=9.6, pre_close=9.5)
        _factor(db, "G.SZ", days[2], 1.0)
        _bar(db, "G.SZ", days[2], close=9.6, pre_close=9.6)
        assert {item["symbol"] for item in quality._preclose_mismatch(MARKET_CN_A, days[0], days[-1], [])} == {
            "A.SZ", "E.SZ", "G.SZ",
        }
        assert quality._preclose_mismatch(MARKET_CN_A, days[2], days[-1], []) == []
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


def test_subset_scan_marks_and_purges_stale_issue_in_subset(tmp_path):
    """子集扫描 + 日期区间：集合内未复现的旧问题要被清除，集合外的不动。

    回归：mark_scan_start 的参数顺序曾与占位符不一致（标的代码绑到了 BETWEEN 上），
    SQLite 不报错但匹配不到任何行，子集扫描从不标记、过期问题只能等全量扫描才清。
    """
    db, repo, quality = _service(tmp_path)
    try:
        seed_calendar(db, days=DATES)
        for symbol in ("IN.SZ", "OUT.SZ"):
            _instrument(db, symbol)
            db.execute(
                "INSERT INTO data_quality_issue(check_type, market, symbol, trade_date, detail, detected_at, resolved) "
                "VALUES('preclose_mismatch', ?, ?, ?, '旧问题', '2024-12-01T00:00:00', 0)",
                (MARKET_CN_A, symbol, DATES[0]),
            )
        result = quality.scan(
            FakeContext("quality-subset-purge"),
            {"market": MARKET_CN_A, "start": DATES[0], "end": DATES[-1], "symbols": ["IN.SZ"]},
        )
        assert result["removed"] == 1
        rows = {str(r["symbol"]): str(r["detected_at"]) for r in db.query(
            "SELECT symbol, detected_at FROM data_quality_issue WHERE check_type='preclose_mismatch'"
        )}
        assert rows == {"OUT.SZ": "2024-12-01T00:00:00"}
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
