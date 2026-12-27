"""派生层重建：存储层（指纹、分批写入、回滚）与 derived.rebuild 任务。"""
from __future__ import annotations

import threading

import pandas as pd
import pytest

from conftest import FakeContext, make_db
from yafip.data.derived import state
from yafip.data.derived.adjuster import adjust
from yafip.data.derived.aggregate import PERIODS, build_periods
from yafip.data.derived.errors import DerivedDataError
from yafip.data.derived.repository import BuiltGroup, DerivedRepository
from yafip.data.repository import Repository

DATES = ["2024-01-02", "2024-01-03", "2024-01-04"]


def seed_symbol(db, symbol="600519.SH", market="CN_A", closes=(10.0, 11.0, 12.0), factor=1.0):
    dates = DATES[: len(closes)]
    bars = pd.DataFrame(
        {
            "symbol": symbol,
            "trade_date": dates,
            "open": [value - 0.5 for value in closes],
            "high": [value + 1.0 for value in closes],
            "low": [value - 1.0 for value in closes],
            "close": list(closes),
            "pre_close": [value - 1.0 for value in closes],
            "vol": [100.0] * len(closes),
            "amount": [1000.0] * len(closes),
        }
    )
    factors = pd.DataFrame({"symbol": symbol, "trade_date": dates, "adj_factor": [factor] * len(closes)})
    repo = Repository(db)
    repo.upsert_bars(market, bars, source="test")
    repo.upsert_adj(market, factors, source="test")


def build_groups(repo: DerivedRepository, market: str, symbol: str, *, today="2024-03-01", built_at=None) -> list[BuiltGroup]:
    bars, factors, fingerprint = repo.read_symbol(market, symbol)
    daily = adjust(bars, factors, market=market)
    periods = build_periods(daily, calendar=repo.open_dates(market), today=today)
    stamp = built_at or "2024-03-01T10:00:00"
    groups = []
    for period in PERIODS:
        frame = periods[period]
        anchor = float(frame["anchor_factor"].iloc[0])
        groups.append(BuiltGroup(symbol, period, frame, fingerprint, state.data_version(fingerprint, anchor), stamp))
    return groups


def lock():
    from yafip.data.staging import commit_lock

    return commit_lock()


# ---------------------------------------------------------------------------
# 存储层
# ---------------------------------------------------------------------------
def test_fingerprint_is_stable_and_tracks_in_place_edits(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        before = repo.current_fingerprint("CN_A", "600519.SH")
        assert repo.current_fingerprint("CN_A", "600519.SH") == before
        # 重建路径（DataFrame）与检测路径（SQL 行）结果逐位一致
        bars, factors, fingerprint = repo.read_symbol("CN_A", "600519.SH")
        assert fingerprint == before
        assert state.fingerprint_from_frame(bars, factors) == state.fingerprint_from_rows(
            [
                tuple(row) for row in db.query(
                    "SELECT trade_date, open, high, low, close, pre_close, vol, amount, "
                    "currency, vol_unit, amount_unit FROM bar_daily"
                )
            ],
            [tuple(row) for row in db.query("SELECT trade_date, adj_factor FROM bar_adj_factor")],
        )

        def fingerprint_after(sql, params):
            db.execute(sql, params)
            return repo.current_fingerprint("CN_A", "600519.SH")

        # 等行数、最大日期不变的覆盖修正也必须能识别
        assert fingerprint_after("UPDATE bar_daily SET close=99 WHERE trade_date=?", (DATES[1],)) != before
        assert fingerprint_after("UPDATE bar_daily SET high=88 WHERE trade_date=?", (DATES[1],)) != before
        assert fingerprint_after("UPDATE bar_daily SET vol=7 WHERE trade_date=?", (DATES[1],)) != before
        assert fingerprint_after("UPDATE bar_adj_factor SET adj_factor=3 WHERE trade_date=?", (DATES[1],)) != before
        db.execute("UPDATE bar_daily SET close=11 WHERE trade_date=?", (DATES[1],))
    finally:
        db.close_all()


def test_fingerprint_ignores_non_positive_factors(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        before = repo.current_fingerprint("CN_A", "600519.SH")
        db.execute("INSERT INTO bar_adj_factor(market, symbol, trade_date, adj_factor) VALUES('CN_A','600519.SH','2024-01-05',0)")
        assert repo.current_fingerprint("CN_A", "600519.SH") == before
    finally:
        db.close_all()


def test_fingerprint_tracks_pre_close_and_units(tmp_path):
    """pre_close 参与派生计算、单位列会被复制：任一变化都必须让派生数据显式过期。"""
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        before = repo.current_fingerprint("CN_A", "600519.SH")

        db.execute("UPDATE bar_daily SET pre_close=1.23 WHERE symbol='600519.SH'")
        after_pre_close = repo.current_fingerprint("CN_A", "600519.SH")
        assert after_pre_close != before

        db.execute("UPDATE bar_daily SET vol_unit='股' WHERE symbol='600519.SH'")
        assert repo.current_fingerprint("CN_A", "600519.SH") != after_pre_close
    finally:
        db.close_all()


def test_scaled_rounds_and_keeps_adjacent_third_decimals_apart():
    """整数化必须四舍五入：向零截断时 1.000 与 1.001 都得 1000，末位修正检测不到。"""
    assert [state._scaled([value], 1000.0) for value in (1.0, 1.001, 1.002, 1.003)] == [1000, 1001, 1002, 1003]
    assert state._scaled([None, float("nan"), 1234.567, 2], 1000.0) == 1234567 + 2000
    for k in range(1000, 3000):
        assert state._scaled([k / 1000.0], 1000.0) == k


def test_fingerprint_detects_third_decimal_changes(tmp_path):
    """行情数值列按 0.001 入指纹：ETF 的三位小数价格、带小数的量额，末位被修正都要显式过期。"""
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        db.execute(
            "UPDATE bar_daily SET close=1.000, amount=1234.567, vol=100.001 WHERE trade_date=?", (DATES[1],)
        )
        before = repo.current_fingerprint("CN_A", "600519.SH")
        db.execute("UPDATE bar_daily SET close=1.001 WHERE trade_date=?", (DATES[1],))
        assert repo.current_fingerprint("CN_A", "600519.SH") != before, "收盘价末位 +0.001 必须改变指纹"
        db.execute("UPDATE bar_daily SET amount=1234.568 WHERE trade_date=?", (DATES[1],))
        after_amount = repo.current_fingerprint("CN_A", "600519.SH")
        assert after_amount != before, "成交额小数部分修正必须改变指纹"
        db.execute("UPDATE bar_daily SET vol=100.002 WHERE trade_date=?", (DATES[1],))
        assert repo.current_fingerprint("CN_A", "600519.SH") != after_amount, "成交量小数部分修正必须改变指纹"
        # 重建路径（DataFrame）与检测路径（SQL 行）仍逐位一致
        bars, factors, fingerprint = repo.read_symbol("CN_A", "600519.SH")
        assert fingerprint == state.fingerprint_from_frame(bars, factors) == repo.current_fingerprint("CN_A", "600519.SH")
    finally:
        db.close_all()


def test_read_snapshot_is_deferred_and_released(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        with repo.read_snapshot() as conn:
            assert conn.in_transaction
        assert not conn.in_transaction
        bars, factors, fingerprint = repo.read_symbol("CN_A", "600519.SH")
        assert list(bars["trade_date"]) == DATES
        assert list(factors["adj_factor"]) == [1.0, 1.0, 1.0]
        assert fingerprint
    finally:
        db.close_all()


def test_replace_writes_rows_and_state(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        groups = build_groups(repo, "CN_A", "600519.SH")
        written = repo.replace("CN_A", None, groups, lock=lock())
        assert written == {"D": 3, "W": 1, "M": 1, "Q": 1, "Y": 1}
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 7
        assert db.scalar("SELECT COUNT(*) FROM derived_state") == 5
        row = repo.get_state("CN_A", "600519.SH", "D")
        assert row["status"] == "success" and row["row_count"] == 3
        assert row["built_through"] == DATES[-1] and row["last_built_at"] == "2024-03-01T10:00:00"
        assert row["config_version"] == state.CONFIG_VERSION
        assert row["data_version"] == state.data_version(row["raw_fingerprint"], row["anchor_factor"])
        loaded = repo.load_bars("CN_A", "600519.SH", "D")
        assert [item["bar_date"] for item in loaded] == DATES
        assert [item["close_qfq"] for item in loaded] == [10.0, 11.0, 12.0]
        assert [item["period"] for item in repo.load_bars("CN_A", "600519.SH", "Y")] == ["Y"]
        assert repo.count_bars("CN_A", "D", "2024-01-01", "2024-12-31") == 3
        assert repo.count_bars("CN_A", "D", "2024-01-01", "2024-12-31", symbols=["000001.SZ"]) == 0
        totals = repo.state_totals("CN_A")
        assert totals["D"] == {
            "symbols": 1, "rows": 3, "last_built_at": "2024-03-01T10:00:00",
            "first_built_at": "2024-03-01T10:00:00", "built_through": DATES[-1], "data_version": row["data_version"],
            "config_stale": 0,
        }
    finally:
        db.close_all()


def test_replace_is_idempotent(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        repo.replace("CN_A", None, build_groups(repo, "CN_A", "600519.SH", built_at="2024-03-01T10:00:00"), lock=lock())
        first = [dict(row) for row in db.query("SELECT * FROM derived_bar ORDER BY period, bar_date")]
        repo.replace("CN_A", None, build_groups(repo, "CN_A", "600519.SH", built_at="2024-03-02T10:00:00"), lock=lock())
        second = [dict(row) for row in db.query("SELECT * FROM derived_bar ORDER BY period, bar_date")]
        assert len(first) == len(second) == 7
        for before, after in zip(first, second):
            after.pop("built_at")
            assert after == {key: value for key, value in before.items() if key != "built_at"}
        assert db.scalar("SELECT COUNT(*) FROM derived_state") == 5
    finally:
        db.close_all()


def test_replace_rolls_back_and_keeps_previous_data(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        repo.replace("CN_A", None, build_groups(repo, "CN_A", "600519.SH"), lock=lock())
        before = [dict(row) for row in db.query("SELECT * FROM derived_bar ORDER BY period, bar_date")]
        groups = build_groups(repo, "CN_A", "600519.SH", built_at="2024-03-05T10:00:00")
        groups[1].frame.loc[:, "first_date"] = None  # 非空列写入 NULL，触发约束失败
        with pytest.raises(Exception, match="NOT NULL"):
            repo.replace("CN_A", None, groups, lock=lock())
        assert [dict(row) for row in db.query("SELECT * FROM derived_bar ORDER BY period, bar_date")] == before
        assert db.scalar("SELECT MAX(last_built_at) FROM derived_state") == "2024-03-01T10:00:00"
    finally:
        db.close_all()


def test_replace_with_symbols_only_touches_listed_symbols(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db, "600519.SH", closes=(10.0, 11.0, 12.0))
        seed_symbol(db, "000001.SZ", closes=(20.0, 21.0, 22.0))
        repo = DerivedRepository(db)
        all_groups = build_groups(repo, "CN_A", "600519.SH") + build_groups(repo, "CN_A", "000001.SZ")
        repo.replace("CN_A", None, all_groups, lock=lock())
        other = [dict(row) for row in db.query("SELECT * FROM derived_bar WHERE symbol='000001.SZ' ORDER BY period, bar_date")]

        seed_symbol(db, "600519.SH", closes=(30.0, 31.0, 32.0))
        repo.replace("CN_A", ["600519.SH"], build_groups(repo, "CN_A", "600519.SH", built_at="2024-03-06T10:00:00"), lock=lock())
        assert db.scalar("SELECT close_qfq FROM derived_bar WHERE symbol='600519.SH' AND period='D' ORDER BY bar_date DESC LIMIT 1") == 32.0
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 14
        assert [dict(row) for row in db.query("SELECT * FROM derived_bar WHERE symbol='000001.SZ' ORDER BY period, bar_date")] == other
        assert db.scalar("SELECT MAX(last_built_at) FROM derived_state WHERE symbol='000001.SZ'") == "2024-03-01T10:00:00"
    finally:
        db.close_all()


def test_replace_commits_per_symbol_batch_and_keeps_failed_batch(tmp_path):
    """按标的分批提交：后一批失败只回滚本批，前一批已提交、失败标的保留旧数据。"""
    db = make_db(tmp_path)
    try:
        symbols = [f"60000{i}.SH" for i in range(1, 7)]
        for symbol in symbols:
            seed_symbol(db, symbol)
        repo = DerivedRepository(db)

        first = []
        for symbol in symbols:
            first.extend(build_groups(repo, "CN_A", symbol, built_at="2024-03-01T10:00:00"))
        repo.replace("CN_A", None, first, lock=lock())
        old = db.scalar(
            "SELECT MAX(last_built_at) FROM derived_state WHERE symbol=?", (symbols[-1],)
        )
        assert old == "2024-03-01T10:00:00"

        second = []
        for symbol in symbols:
            second.extend(build_groups(repo, "CN_A", symbol, built_at="2024-03-02T10:00:00"))
        # 第 6 个标的属于第二批：写 W 周期时非空列写入 NULL，触发约束失败
        second[-4].frame.loc[:, "first_date"] = None
        with pytest.raises(Exception, match="NOT NULL"):
            repo.replace("CN_A", None, second, lock=lock())

        # 前 5 个标的（第一批）已提交，第 6 个标的整批回滚、旧数据仍在
        assert db.scalar(
            "SELECT MAX(last_built_at) FROM derived_state WHERE symbol=?", (symbols[4],)
        ) == "2024-03-02T10:00:00"
        assert db.scalar(
            "SELECT MAX(last_built_at) FROM derived_state WHERE symbol=?", (symbols[5],)
        ) == old
        assert db.scalar("SELECT COUNT(*) FROM derived_bar WHERE symbol=?", (symbols[5],)) == 7
    finally:
        db.close_all()


def test_replace_waits_for_commit_queue(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        gate = lock()
        groups = build_groups(repo, "CN_A", "600519.SH")
        gate.acquire()
        try:
            worker = threading.Thread(target=lambda: repo.replace("CN_A", None, groups, lock=gate))
            worker.start()
            worker.join(0.4)
            assert worker.is_alive(), "提交单写队列被占用时，派生写入必须等待"
            gate.release()
            worker.join(5)
            assert not worker.is_alive()
        finally:
            if gate.locked():
                gate.release()
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 7
    finally:
        db.close_all()


def test_data_version_inputs():
    base = state.data_version("fp", 2.0)
    assert base == state.data_version("fp", 2.0)
    assert base != state.data_version("fp2", 2.0)
    assert base != state.data_version("fp", 3.0)
    assert len(base) == 16


def test_helpers_on_empty_database(tmp_path):
    db = make_db(tmp_path)
    try:
        repo = DerivedRepository(db)
        assert repo.bar_count("CN_A") == 0 and repo.bar_count() == 0
        assert repo.symbols_with_bars("CN_A") == []
        assert repo.open_dates("CN_A") == []
        assert repo.get_state("CN_A", "600519.SH") is None
        assert repo.states() == [] and repo.state_totals("CN_A") == {}
        assert repo.raw_totals("CN_A") == {"rows": 0, "max_date": ""}
        assert repo.latest_bars_task_finished("CN_A") == ""
        assert repo.current_fingerprint("CN_A", "600519.SH") == "0::0:0:0:0:0:0:0:||:0::0"
        assert repo.load_bars("CN_A", "600519.SH", "D") == []
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# derived.rebuild 任务
# ---------------------------------------------------------------------------
import json  # noqa: E402
import time  # noqa: E402

from yafip.config import ConfigService  # noqa: E402
from yafip.core.cancel_token import TaskCancelled  # noqa: E402
from yafip.core.sse import SSEBroker  # noqa: E402
from yafip.core.task_center import TaskCenter, TaskConflict  # noqa: E402
from yafip.data.derived.errors import DerivedNotBuiltError, DerivedParamError  # noqa: E402
from yafip.data.derived.service import DerivedService  # noqa: E402
from yafip.data.executors import build_default_registry  # noqa: E402
from yafip.data.market import MarketError  # noqa: E402
from yafip.data.service import DataService  # noqa: E402
from yafip.data.tasks.derived import EXECUTOR, HANDLER, TASK_TYPE, make_rebuild_handler  # noqa: E402

TERMINAL = ("SUCCESS", "FAILED", "KILLED")


def make_service(db) -> DerivedService:
    return DerivedService(db, DerivedRepository(db), base_date="2024-03-01")


def make_stack(db):
    center = TaskCenter(db, SSEBroker())
    service = make_service(db)
    center.register(HANDLER, make_rebuild_handler(service))
    data = DataService(center, build_default_registry(), ConfigService(db))
    return center, service, data


def wait_for(center, task_id, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        record = center.get(task_id)
        if record["status"] in TERMINAL:
            return record
        time.sleep(0.05)
    raise AssertionError("任务未在限定时间内结束")


def test_rebuild_task_succeeds_and_writes_all_periods(tmp_path):
    db = make_db(tmp_path)
    center, service, data = make_stack(db)
    try:
        seed_symbol(db, "600519.SH")
        seed_symbol(db, "000001.SZ", closes=(20.0, 21.0, 22.0))
        task_id = data.create_derived_rebuild({"scope": "market", "market": "CN_A"})
        record = wait_for(center, task_id)
        assert record["status"] == "SUCCESS", record["error"]
        assert (record["task_type"], record["executor"], record["handler"]) == (TASK_TYPE, EXECUTOR, HANDLER)
        assert (record["market"], record["source"], record["lock_key"]) == ("CN_A", "manual", "derived.rebuild:*")
        result = json.loads(record["result"])
        assert result["markets"] == ["CN_A"] and result["symbols"] == 2
        assert result["rows"] == {"D": 6, "W": 2, "M": 2, "Q": 2, "Y": 2}
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 14
        assert db.scalar("SELECT COUNT(*) FROM derived_state") == 10
        assert service.stale("CN_A", "600519.SH") is False
    finally:
        center.shutdown()
        db.close_all()


def test_rebuild_task_fails_when_market_has_no_bars(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        task_id = data.create_derived_rebuild({"scope": "market", "market": "CN_A"})
        record = wait_for(center, task_id)
        assert record["status"] == "FAILED"
        assert "0 行" in record["message"] and "0 行" in record["error"]
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 0
    finally:
        center.shutdown()
        db.close_all()


def test_rebuild_task_fails_and_writes_nothing_when_factor_is_missing(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        seed_symbol(db, "000001.SZ", closes=(20.0, 21.0, 22.0))  # 正常标的
        # 只写行情、不写因子：模拟全历史没有有效因子的异常标的
        bars = pd.DataFrame(
            {
                "symbol": ["600519.SH"] * 3, "trade_date": DATES, "open": [9.5] * 3, "high": [11.0] * 3,
                "low": [9.0] * 3, "close": [10.0] * 3, "pre_close": [9.0] * 3, "vol": [1.0] * 3, "amount": [1.0] * 3,
            }
        )
        Repository(db).upsert_bars("CN_A", bars, source="test")
        task_id = data.create_derived_rebuild({"scope": "market", "market": "CN_A"})
        record = wait_for(center, task_id)
        assert record["status"] == "FAILED"
        assert "600519.SH" in record["message"] and "复权因子" in record["message"]
        assert "000001.SZ" not in record["message"]
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 0, "失败时不得留下半成品"
    finally:
        center.shutdown()
        db.close_all()


def test_rebuild_all_scope_skips_markets_without_bars(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        seed_symbol(db)
        record = wait_for(center, data.create_derived_rebuild({}))
        assert record["status"] == "SUCCESS", record["error"]
        result = json.loads(record["result"])
        assert result["markets"] == ["CN_A"]
        assert result["skipped_markets"] == ["HK", "US"]
        assert record["market"] is None, "跨市场任务的 market 记为空"
        # 三个市场都没有行情时才报错
        db.execute("DELETE FROM bar_daily")
        record = wait_for(center, data.create_derived_rebuild({}))
        assert record["status"] == "FAILED" and "0 行" in record["message"]
    finally:
        center.shutdown()
        db.close_all()


def test_rebuild_with_symbols_only_touches_listed_symbols(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        seed_symbol(db, "600519.SH")
        seed_symbol(db, "000001.SZ", closes=(20.0, 21.0, 22.0))
        record = wait_for(center, data.create_derived_rebuild({"symbols": ["600519.sh"]}))
        assert record["status"] == "SUCCESS", record["error"]
        assert record["market"] == "CN_A", "未指定 market 时按标的后缀推断"
        assert db.scalar("SELECT COUNT(DISTINCT symbol) FROM derived_bar") == 1
        assert db.scalar("SELECT DISTINCT symbol FROM derived_bar") == "600519.SH"
    finally:
        center.shutdown()
        db.close_all()


def test_rebuild_is_idempotent(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        seed_symbol(db)
        assert wait_for(center, data.create_derived_rebuild({}))["status"] == "SUCCESS"
        first = [dict(row) for row in db.query("SELECT * FROM derived_bar ORDER BY period, bar_date")]
        time.sleep(1.1)  # built_at 是秒级时间戳
        assert wait_for(center, data.create_derived_rebuild({}))["status"] == "SUCCESS"
        second = [dict(row) for row in db.query("SELECT * FROM derived_bar ORDER BY period, bar_date")]
        assert [{k: v for k, v in row.items() if k != "built_at"} for row in second] == [
            {k: v for k, v in row.items() if k != "built_at"} for row in first
        ]
        assert first[0]["built_at"] != second[0]["built_at"]
    finally:
        center.shutdown()
        db.close_all()


class CancelAfter(FakeContext):
    def __init__(self, cancel_at: int):
        super().__init__()
        self.cancel_at = cancel_at
        self.checks = 0

    def checkpoint(self) -> None:
        self.checks += 1
        if self.checks >= self.cancel_at:
            raise TaskCancelled()


def test_rebuild_can_be_cancelled_during_compute(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db, "600519.SH")
        seed_symbol(db, "000001.SZ", closes=(20.0, 21.0, 22.0))
        ctx = CancelAfter(cancel_at=2)
        with pytest.raises(TaskCancelled):
            make_service(db).rebuild(ctx, {"scope": "market", "market": "CN_A"})
        assert ctx.checks == 2
        assert db.scalar("SELECT COUNT(*) FROM derived_bar") == 0
    finally:
        db.close_all()


def test_create_derived_rebuild_validates_params_before_queueing(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        bad = [
            ({"mode": "incremental"}, DerivedParamError),
            ({"scope": "market"}, DerivedParamError),
            ({"scope": "bogus"}, DerivedParamError),
            ({"symbols": "600519.SH"}, DerivedParamError),
            ({"symbols": ["600519.SH", "600519.SH"]}, DerivedParamError),
            ({"symbols": ["600519.SH"], "market": "HK"}, MarketError),
            ({"symbols": ["not-a-symbol"]}, MarketError),
            ({"scope": "market", "market": "MARS"}, MarketError),
        ]
        for params, error in bad:
            with pytest.raises(error):
                data.create_derived_rebuild(params)
        assert db.scalar("SELECT COUNT(*) FROM task") == 0, "参数不合法不得进入任务队列"
    finally:
        center.shutdown()
        db.close_all()


def test_only_one_rebuild_runs_at_a_time(tmp_path):
    db = make_db(tmp_path)
    center, _service, data = make_stack(db)
    try:
        db.execute(
            "INSERT INTO task(id, task_type, executor, market, source, lock_key, params, handler, status, progress, created_at)"
            " VALUES('running-task', ?, ?, NULL, 'manual', 'derived.rebuild:*', '{}', ?, 'RUNNING', 10, '2024-01-01T00:00:00')",
            (TASK_TYPE, EXECUTOR, HANDLER),
        )
        with pytest.raises(TaskConflict):
            data.create_derived_rebuild({})
    finally:
        center.shutdown()
        db.close_all()


def test_stale_detection(tmp_path):
    db = make_db(tmp_path)
    try:
        seed_symbol(db)
        repo = DerivedRepository(db)
        service = make_service(db)
        with pytest.raises(DerivedNotBuiltError):
            service.stale("CN_A", "600519.SH")
        repo.replace("CN_A", None, build_groups(repo, "CN_A", "600519.SH"), lock=lock())
        assert service.stale("CN_A", "600519.SH") is False
        db.execute("UPDATE bar_daily SET close=55 WHERE trade_date=?", (DATES[1],))
        assert service.stale("CN_A", "600519.SH") is True
    finally:
        db.close_all()
