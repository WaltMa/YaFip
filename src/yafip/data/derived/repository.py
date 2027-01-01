"""派生层读写：只读快照取数、派生行查询、单事务替换写入、状态表读写。

写入约束：
- 由 `derived.rebuild` 任务调用，不属于 I-01 约束的原始行情表；
- 必须复用 staging 的提交单写队列（I-14），与 staging 提交串行；
- 按标的分批事务先删后写：单标的五周期原子，失败只回滚当前批，旧派生数据保留；
- 写事务内不更新进度、不写日志（未提交前对其他连接不可见，回滚时还会丢失）。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Sequence

import pandas as pd

from yafip.core.db import Database, now_iso
from yafip.data.derived import state
from yafip.data.derived.aggregate import DERIVED_COLUMNS

# 重建写入每批标的数：单事务过大会长时间持有 SQLite 写锁，
# 阻塞任务 kill/progress/log 等直写（busy_timeout 后 database is locked）。
# 每批按标的粒度提交，单个标的的五个周期仍保持原子替换。
REPLACE_BATCH_SYMBOLS = 5
BAR_SELECT = (
    "SELECT trade_date, open, high, low, close, pre_close, vol, amount, currency, vol_unit, amount_unit "
    "FROM bar_daily WHERE market=? AND symbol=? ORDER BY trade_date"
)
FACTOR_SELECT = (
    "SELECT trade_date, adj_factor FROM bar_adj_factor WHERE market=? AND symbol=? ORDER BY trade_date"
)
FINGERPRINT_BAR_SELECT = (
    "SELECT trade_date, open, high, low, close, pre_close, vol, amount, "
    "currency, vol_unit, amount_unit FROM bar_daily WHERE market=? AND symbol=?"
)
FINGERPRINT_FACTOR_SELECT = "SELECT trade_date, adj_factor FROM bar_adj_factor WHERE market=? AND symbol=?"
INSERT_BAR = (
    "INSERT INTO derived_bar(market, symbol, period, bar_date, first_date, last_date, is_partial, "
    "open_raw, high_raw, low_raw, close_raw, pre_close_raw, "
    "open_qfq, high_qfq, low_qfq, close_qfq, pre_close_qfq, change_qfq, pct_chg, "
    "vol, amount, currency, vol_unit, amount_unit, adj_factor, anchor_factor, data_version, built_at) "
    "VALUES(" + ",".join("?" * 28) + ")"
)
UPSERT_STATE = """
INSERT INTO derived_state(
    market, symbol, period, built_through, raw_fingerprint, anchor_factor, config_version,
    data_version, row_count, status, last_built_at, error
) VALUES(?,?,?,?,?,?,?,?,?,'success',?,NULL)
ON CONFLICT(market, symbol, period) DO UPDATE SET
    built_through=excluded.built_through, raw_fingerprint=excluded.raw_fingerprint,
    anchor_factor=excluded.anchor_factor, config_version=excluded.config_version,
    data_version=excluded.data_version, row_count=excluded.row_count,
    status='success', last_built_at=excluded.last_built_at, error=NULL
"""


@dataclass
class BuiltGroup:
    """一个 (标的, 周期) 的构建结果：列式行 + 指纹 + 数据版本。"""

    symbol: str
    period: str
    frame: pd.DataFrame
    fingerprint: str
    data_version: str
    built_at: str


class DerivedRepository:
    def __init__(self, db: Database):
        self.db = db

    # -- 只读快照 -----------------------------------------------------------
    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """只读事务：BEGIN DEFERRED（db.tx() 是 BEGIN IMMEDIATE，会抢写锁，不能复用）。"""
        with self.db.connection() as conn:  # 使用中标记：关闭服务时连接不会被从脚下收走
            if conn.in_transaction:
                yield conn
                return
            conn.execute("BEGIN DEFERRED")
            try:
                yield conn
            finally:
                if conn.in_transaction:
                    conn.execute("COMMIT")  # 只读事务：结束即释放快照

    def read_symbol(self, market: str, symbol: str) -> tuple[pd.DataFrame, pd.DataFrame, str]:
        """同一只读快照内读取完整行情、因子并计算原始层指纹。"""
        with self.read_snapshot() as conn:
            bars = pd.read_sql_query(BAR_SELECT, conn, params=(market, symbol))
            factors = pd.read_sql_query(FACTOR_SELECT, conn, params=(market, symbol))
            fingerprint = state.fingerprint_from_frame(bars, factors)
        return bars, factors, fingerprint

    def current_fingerprint(self, market: str, symbol: str) -> str:
        """原始层当前指纹（过期检测用；与重建使用同一个函数）。"""
        with self.db.connection() as conn:
            bars = conn.execute(FINGERPRINT_BAR_SELECT, (market, symbol)).fetchall()
            factors = conn.execute(FINGERPRINT_FACTOR_SELECT, (market, symbol)).fetchall()
        return state.fingerprint_from_rows([tuple(row) for row in bars], [tuple(row) for row in factors])

    def bar_count(self, market: str | None = None) -> int:
        if market:
            return int(self.db.scalar("SELECT COUNT(*) FROM bar_daily WHERE market=?", (market,), 0))
        return int(self.db.scalar("SELECT COUNT(*) FROM bar_daily", default=0))

    def symbols_with_bars(self, market: str) -> list[str]:
        return [str(row["symbol"]) for row in self.db.query(
            "SELECT DISTINCT symbol FROM bar_daily WHERE market=? ORDER BY symbol", (market,)
        )]

    def open_dates(self, market: str) -> list[str]:
        return [str(row["cal_date"]) for row in self.db.query(
            "SELECT cal_date FROM trade_calendar WHERE market=? AND is_open=1 ORDER BY cal_date", (market,)
        )]

    def whitelist_symbols(self, market: str) -> list[str]:
        return [str(row["symbol"]) for row in self.db.query(
            "SELECT symbol FROM whitelist_member WHERE market=? ORDER BY symbol", (market,)
        )]

    # -- 派生行读取 ---------------------------------------------------------
    def load_bars(
        self, market: str, symbol: str, period: str, start: str | None = None, end: str | None = None
    ) -> list[dict]:
        where = ["market=?", "symbol=?", "period=?"]
        params: list[Any] = [market, symbol, period]
        if start:
            where.append("bar_date>=?")
            params.append(start)
        if end:
            where.append("bar_date<=?")
            params.append(end)
        rows = self.db.query(
            f"SELECT * FROM derived_bar WHERE {' AND '.join(where)} ORDER BY bar_date", params
        )
        return [dict(row) for row in rows]

    def count_bars(
        self, market: str, period: str, start: str, end: str, symbols: Sequence[str] | None = None
    ) -> int:
        where = ["market=?", "period=?", "bar_date>=?", "bar_date<=?"]
        params: list[Any] = [market, period, start, end]
        if symbols:
            where.append(f"symbol IN ({','.join('?' for _ in symbols)})")
            params.extend(symbols)
        return int(self.db.scalar(f"SELECT COUNT(*) FROM derived_bar WHERE {' AND '.join(where)}", params, 0))

    # -- 状态表 -------------------------------------------------------------
    def get_state(self, market: str, symbol: str, period: str = "D") -> dict | None:
        row = self.db.query_one(
            "SELECT * FROM derived_state WHERE market=? AND symbol=? AND period=?", (market, symbol, period)
        )
        return dict(row) if row is not None else None

    def states(self, market: str | None = None) -> list[dict]:
        if market:
            rows = self.db.query("SELECT * FROM derived_state WHERE market=? ORDER BY symbol, period", (market,))
        else:
            rows = self.db.query("SELECT * FROM derived_state ORDER BY market, symbol, period")
        return [dict(row) for row in rows]

    def state_totals(self, market: str) -> dict[str, dict]:
        """按周期聚合已构建情况：标的数、行数、最后构建时间、最晚构建到的日期、数据版本、口径过期数。"""
        totals: dict[str, dict] = {}
        for row in self.states(market):
            period = str(row["period"])
            item = totals.setdefault(
                period,
                {
                    "symbols": 0, "rows": 0, "last_built_at": "", "first_built_at": "",
                    "built_through": "", "data_version": None, "config_stale": 0,
                },
            )
            item["symbols"] += 1
            if str(row["config_version"] or "") != state.CONFIG_VERSION:
                item["config_stale"] += 1
            item["rows"] += int(row["row_count"] or 0)
            built_at = str(row["last_built_at"] or "")
            if built_at > item["last_built_at"]:
                item["last_built_at"] = built_at
                item["data_version"] = row["data_version"]
            if not item["first_built_at"] or (built_at and built_at < item["first_built_at"]):
                item["first_built_at"] = built_at
            if str(row["built_through"] or "") > item["built_through"]:
                item["built_through"] = str(row["built_through"])
        return totals

    def raw_totals(self, market: str) -> dict:
        row = self.db.query_one("SELECT COUNT(*) AS n, MAX(trade_date) AS d FROM bar_daily WHERE market=?", (market,))
        return {"rows": int(row["n"] or 0), "max_date": row["d"] or ""}

    def latest_bars_task_finished(self, market: str) -> str:
        """该市场最近一次成功的日 K 任务完成时间。

        用任务表而不是 staging_batch：range 任务成功后其 applied 记录会被立即清理，
        而任务行会保留，能稳定地反映「构建之后原始层是否被日 K 任务改过」。
        """
        return str(
            self.db.scalar(
                "SELECT MAX(finished_at) FROM task WHERE market=? AND status='SUCCESS' "
                "AND task_type IN ('bars.incremental','bars.range')",
                (market,),
                "",
            )
            or ""
        )

    # -- 写入 ---------------------------------------------------------------
    def replace(
        self,
        market: str,
        symbols: Sequence[str] | None,
        groups: Sequence[BuiltGroup],
        *,
        lock,
    ) -> dict[str, int]:
        """分批替换派生行并写状态；`symbols=None` 表示整个市场。

        每次事务按标的粒度（REPLACE_BATCH_SYMBOLS）提交：单个标的的五个周期原子替换，
        不同标的之间允许部分完成；全市场重建会先清理已无原始行情的标的。
        调用方必须传入 staging 的提交单写队列（lock），且不要在本方法内做进度/日志写入。
        """
        written: dict[str, int] = {}
        by_symbol: dict[str, list[BuiltGroup]] = {}
        for group in groups:
            by_symbol.setdefault(group.symbol, []).append(group)
        targets = list(symbols) if symbols is not None else sorted(by_symbol)

        with lock:
            if symbols is None:
                # 全量重建语义：不在本次目标中的旧标的（原始行情已删除）一并清理
                existing = {
                    str(row["symbol"]) for row in self.db.query(
                        "SELECT symbol FROM derived_bar WHERE market=? "
                        "UNION SELECT symbol FROM derived_state WHERE market=?",
                        (market, market),
                    )
                }
                stale = sorted(existing - set(by_symbol))
                if stale:
                    with self.db.tx() as conn:
                        for symbol in stale:
                            conn.execute(
                                "DELETE FROM derived_bar WHERE market=? AND symbol=?", (market, symbol)
                            )
                            conn.execute(
                                "DELETE FROM derived_state WHERE market=? AND symbol=?", (market, symbol)
                            )

            for index in range(0, len(targets), REPLACE_BATCH_SYMBOLS):
                chunk = targets[index:index + REPLACE_BATCH_SYMBOLS]
                with self.db.tx() as conn:
                    for symbol in chunk:
                        conn.execute(
                            "DELETE FROM derived_bar WHERE market=? AND symbol=?", (market, symbol)
                        )
                        conn.execute(
                            "DELETE FROM derived_state WHERE market=? AND symbol=?", (market, symbol)
                        )
                        for group in by_symbol.get(symbol, ()):
                            conn.executemany(INSERT_BAR, self._rows(market, group))
                            conn.execute(UPSERT_STATE, self._state_row(market, group))
                            written[group.period] = written.get(group.period, 0) + len(group.frame)
        return written

    @staticmethod
    def _rows(market: str, group: BuiltGroup) -> Iterator[tuple]:
        """按批从列式缓冲生成行元组，不把整个市场的行元组放进内存。"""
        frame = group.frame
        columns = [frame[name].tolist() for name in DERIVED_COLUMNS]
        for values in zip(*columns):
            yield (market, group.symbol, group.period, *values, group.data_version, group.built_at)

    @staticmethod
    def _state_row(market: str, group: BuiltGroup) -> tuple:
        frame = group.frame
        return (
            market,
            group.symbol,
            group.period,
            str(frame["last_date"].iloc[-1]) if len(frame) else None,
            group.fingerprint,
            float(frame["anchor_factor"].iloc[0]) if len(frame) else None,
            state.CONFIG_VERSION,
            group.data_version,
            len(frame),
            group.built_at,
        )


def new_built_at() -> str:
    return now_iso()
