from __future__ import annotations

import threading

import pytest

import pandas as pd

from conftest import make_db

from yafip.data.market import MARKET_CN_A
from yafip.data.repository import Repository
from yafip.data.staging import (
    DATASET_BARS,
    KIND_BARS,
    StagingStore,
)

MARKET = MARKET_CN_A


def test_concurrent_commits_serialize(tmp_path):
    """DB 提交单写队列：并发 commit 无 database is locked，数据完整。"""
    db = make_db(tmp_path)
    repo = Repository(db)
    store = StagingStore(tmp_path, db, repo)

    def make_unit(batch_id, symbol):
        return store.write_unit(
            batch_id=batch_id, task_id=batch_id, task_type="bars.range",
            executor="tushare.bars.range", source="tushare", market=MARKET,
            dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
            df=pd.DataFrame(
                [{"symbol": symbol, "trade_date": "2025-01-02", "open": 10.0, "high": 11.0,
                  "low": 9.0, "close": 10.5, "pre_close": 10.0, "vol": 1000.0, "amount": 10500.0}]
            ),
            params_snapshot={},
        )

    units = [(make_unit("b-" + str(i), "60051" + str(i) + ".SH"), KIND_BARS) for i in range(4)]
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def commit(unit):
        try:
            barrier.wait(5)
            store.commit_units(DATASET_BARS, MARKET, [unit],
                               source="tushare",
                               currency="CNY", vol_unit="手", amount_unit="千元")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=commit, args=(u,)) for u in units]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)

    assert not errors, errors
    assert repo.bar_count(MARKET) == 4
    # 批次状态全部 applied
    rows = db.query("SELECT status, COUNT(*) AS n FROM staging_batch GROUP BY status")
    counts = {str(r["status"]): int(r["n"]) for r in rows}
    assert counts == {"applied": 4}


def test_tx_commit_failure_rolls_back(tmp_path):
    """tx() 的 COMMIT 失败必须尽力回滚：否则连接悬挂在打开事务里，
    同线程后续写汇入幽灵事务、下一次 tx() 被误当嵌套复用。"""
    import sqlite3

    db = make_db(tmp_path)
    repo = Repository(db)

    class ExplodingConn:
        """包一层：首次 COMMIT 抛 OperationalError，其余调用透传。"""

        def __init__(self, conn):
            self._conn = conn
            self._commit_calls = 0

        def execute(self, sql, *args, **kwargs):
            if sql.strip().upper() == "COMMIT":
                self._commit_calls += 1
                if self._commit_calls == 1:
                    raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    original_connect = db.connect

    def patched_connect():
        return ExplodingConn(original_connect())

    db.connect = patched_connect  # type: ignore[method-assign]

    # 第一次 tx：COMMIT 抛错 → 异常向外传播
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO app_config(key, value, updated_at) VALUES('k1','v1','2025-01-01')"
            )

    db.connect = original_connect  # type: ignore[method-assign]

    # 幽灵事务已回滚：写 'k1' 的行不可见，且连接可正常开新事务并提交
    assert db.scalar("SELECT COUNT(*) FROM app_config WHERE key='k1'", default=0) == 0
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO app_config(key, value, updated_at) VALUES('k2','v2','2025-01-01')"
        )
    assert db.scalar("SELECT COUNT(*) FROM app_config WHERE key='k2'", default=0) == 1
