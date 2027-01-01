"""数据质量校验：市场维度 + bar_*/instrument 新表。

缺失日判定以 instrument.list_date / delist_date 为界。
"""
from __future__ import annotations

import bisect
from datetime import date, timedelta
from typing import Any

from yafip.config import ConfigService
from yafip.core.db import Database
from yafip.data.market import MARKET_CN_A, require_market
from yafip.data.repository import Repository
from yafip.data.whitelist import WhitelistService

MAX_ISSUES_PER_CHECK = 2000
# 按标的、带具体交易日、可安全判定「未复现」的检查：参与子集标记与清除。
# missing_days 是段级问题（无日期），row_count_anomaly 是市场级问题，两者另行处理。
ROW_LEVEL_CHECKS = ("invalid_ohlc", "adj_missing", "preclose_mismatch")
# 前收与上一根收盘的相对容差：原始价是精确小数，正常应逐位相等；只排除浮点噪声
PRECLOSE_TOLERANCE = 0.000001


class QualityService:
    def __init__(
        self,
        db: Database,
        repo: Repository,
        config: ConfigService,
        whitelist: WhitelistService,
    ):
        self.db = db
        self.repo = repo
        self.config = config
        self.whitelist = whitelist

    def scan(self, ctx, params: dict[str, Any]) -> dict:
        market = require_market(str(params.get("market") or MARKET_CN_A))
        today = date.today().isoformat()
        start = str(params.get("start") or (date.today() - timedelta(days=365)).isoformat())[:10]
        end = str(params.get("end") or today)[:10]
        symbols = [str(s) for s in (params.get("symbols") or []) if str(s)]
        if not symbols:
            symbols = sorted(self.whitelist.state(market))

        ctx.progress(3, "标记本轮检查", market)
        # 标记/清除只针对「本轮确实重新检查且可安全判定未复现」的检查项：
        # - invalid_ohlc / adj_missing 按本轮 symbols 子集标记（子集扫描不清集合外问题）；
        # - missing_days 的问题是段级（trade_date 为空、无日期区间列），改日期范围重扫
        #   会把历史段问题误判为未复现——不参与标记/清除，未复现项保留、由页面人工解决；
        # - row_count_anomaly 是市场级检查（不看 symbols），保持全市场标记。
        for check_type in ROW_LEVEL_CHECKS:
            self.repo.mark_scan_start(check_type, market, start, end, symbols=symbols or None)
        self.repo.mark_scan_start("row_count_anomaly", market, start, end)

        collected: list[dict] = []
        summary: dict[str, int] = {}

        ctx.progress(10, "检查异常行情")
        invalid = self._invalid_rows(market, start, end, symbols)
        collected.extend(invalid)
        summary["invalid_ohlc"] = len(invalid)
        ctx.checkpoint()

        ctx.progress(24, "检查复权因子")
        adj_missing = self._adj_missing(market, start, end, symbols)
        collected.extend(adj_missing)
        summary["adj_missing"] = len(adj_missing)
        ctx.checkpoint()

        ctx.progress(38, "检查前收连续性")
        preclose = self._preclose_mismatch(market, start, end, symbols)
        collected.extend(preclose)
        summary["preclose_mismatch"] = len(preclose)
        ctx.checkpoint()

        ctx.progress(54, "检查缺失交易日")
        missing = self._missing_days(market, start, end, symbols)
        collected.extend(missing)
        summary["missing_days"] = len(missing)
        ctx.checkpoint()

        ctx.progress(74, "检查单日行数")
        anomalies = self._row_count_anomaly(market, start, end)
        collected.extend(anomalies)
        summary["row_count_anomaly"] = len(anomalies)
        ctx.checkpoint()

        ctx.progress(86, "写入结果")
        if len(collected) > MAX_ISSUES_PER_CHECK * 4:
            collected = collected[: MAX_ISSUES_PER_CHECK * 4]
        written = self.repo.insert_issues(collected)
        removed = 0
        for check_type in ROW_LEVEL_CHECKS:
            removed += self.repo.purge_stale_issues(check_type, market, start, end, symbols=symbols or None)
        removed += self.repo.purge_stale_issues("row_count_anomaly", market, start, end)
        ctx.progress(100, "完成", f"新增 {written} 条，清除未复现 {removed} 条")
        ctx.log("INFO", f"质量扫描完成：{market} {summary}")
        return {
            "market": market,
            "range": {"start": start, "end": end},
            "counts": summary,
            "written": written,
            "removed": removed,
        }

    # ----------------------------------------------------------------------
    def _invalid_rows(self, market: str, start: str, end: str, symbols: list[str]) -> list[dict]:
        where = [
            "market = ?",
            "trade_date BETWEEN ? AND ?",
            "(high < low OR close <= 0 OR open <= 0 OR low <= 0 OR vol < 0)",
        ]
        params: list[Any] = [market, start, end]
        if symbols:
            where.append(f"symbol IN ({','.join('?' for _ in symbols)})")
            params.extend(symbols)
        rows = self.db.query(
            f"""
            SELECT symbol, trade_date, open, high, low, close, vol
            FROM bar_daily
            WHERE {' AND '.join(where)}
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [*params, MAX_ISSUES_PER_CHECK],
        )
        return [
            {
                "check_type": "invalid_ohlc",
                "market": market,
                "symbol": r["symbol"],
                "trade_date": r["trade_date"],
                "detail": (
                    f"open={r['open']} high={r['high']} low={r['low']} "
                    f"close={r['close']} vol={r['vol']}"
                ),
            }
            for r in rows
        ]

    def _adj_missing(self, market: str, start: str, end: str, symbols: list[str]) -> list[dict]:
        where = [
            "d.market = ?",
            "d.trade_date BETWEEN ? AND ?",
            "(a.adj_factor IS NULL OR a.adj_factor <= 0)",
        ]
        params: list[Any] = [market, start, end]
        if symbols:
            where.append(f"d.symbol IN ({','.join('?' for _ in symbols)})")
            params.extend(symbols)
        rows = self.db.query(
            f"""
            SELECT d.symbol, d.trade_date, a.adj_factor
            FROM bar_daily d
            LEFT JOIN bar_adj_factor a
              ON a.market=d.market AND a.symbol=d.symbol AND a.trade_date=d.trade_date
            WHERE {' AND '.join(where)}
            ORDER BY d.trade_date DESC
            LIMIT ?
            """,
            [*params, MAX_ISSUES_PER_CHECK],
        )
        return [
            {
                "check_type": "adj_missing",
                "market": market,
                "symbol": r["symbol"],
                "trade_date": r["trade_date"],
                "detail": f"adj_factor={r['adj_factor']}",
            }
            for r in rows
        ]

    def _preclose_mismatch(self, market: str, start: str, end: str, symbols: list[str]) -> list[dict]:
        """前收不连续：复权因子与上一根 K 线相同，前收却不等于上一根收盘。

        正常情况下两者同步：除权日因子变化，前收取交易所的除权参考价。因子没变而前收变了，
        说明源侧的前收或因子有一方是错的（如 510900.SH 2021-07-26 前收错位），或是同一
        代码换了主体（如 600018.SH 由上港集箱换为上港集团）。

        因子按「每根 K 线的前向填充值」比较（与派生层 adjuster 同口径：缺失当 1.0），
        不能按因子表的自然日逐行比：停牌期间除权时因子会在没有 K 线的日子里变化，按自然日比
        会把复牌日全部误报；也不能要求行情日当天恰好有因子行——早期标的（如 600018.SH 的
        因子表只从 2006-10-26 新主体起）之前的 K 线没有因子行，会被漏掉。所以先按价格筛出
        少量候选行，再对每行取「最近一条 ≤ 该日 / ≤ 上一根 K 线日期」的因子（缺失当 1.0）。
        """
        where = ["market = ?"]
        cte_params: list[Any] = [market]
        if symbols:
            where.append(f"symbol IN ({','.join('?' for _ in symbols)})")
            cte_params.extend(symbols)
        rows = self.db.query(
            f"""
            WITH bars AS (
                SELECT symbol, trade_date, pre_close,
                       LAG(close) OVER (PARTITION BY symbol ORDER BY trade_date) AS prev_close,
                       LAG(trade_date) OVER (PARTITION BY symbol ORDER BY trade_date) AS prev_date
                FROM bar_daily
                WHERE {' AND '.join(where)}
            ),
            candidates AS (
                SELECT b.symbol, b.trade_date, b.pre_close, b.prev_close, b.prev_date,
                       COALESCE((
                           SELECT f.adj_factor FROM bar_adj_factor f
                           WHERE f.market = ? AND f.symbol = b.symbol AND f.trade_date <= b.trade_date
                           ORDER BY f.trade_date DESC LIMIT 1
                       ), 1.0) AS cur_factor
                FROM bars b
                WHERE b.prev_close > 0
                  AND b.pre_close IS NOT NULL
                  AND ABS(b.pre_close - b.prev_close) > ? * b.prev_close
                  AND b.trade_date BETWEEN ? AND ?
            ),
            judged AS (
                SELECT c.*,
                       COALESCE((
                           SELECT p.adj_factor FROM bar_adj_factor p
                           WHERE p.market = ? AND p.symbol = c.symbol AND p.trade_date <= c.prev_date
                           ORDER BY p.trade_date DESC LIMIT 1
                       ), 1.0) AS prev_factor
                FROM candidates c
            )
            SELECT symbol, trade_date, pre_close, prev_close, prev_date, cur_factor, prev_factor
            FROM judged
            WHERE prev_factor = cur_factor
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [*cte_params, market, PRECLOSE_TOLERANCE, start, end, market, MAX_ISSUES_PER_CHECK],
        )
        return [
            {
                "check_type": "preclose_mismatch",
                "market": market,
                "symbol": r["symbol"],
                "trade_date": r["trade_date"],
                "detail": (
                    f"前收 {r['pre_close']} ≠ 上一根收盘 {r['prev_close']}（{r['prev_date']}），"
                    f"复权因子未变（{r['prev_factor']} → {r['cur_factor']}）：源侧前收或因子有误，或同一代码更换了主体"
                ),
            }
            for r in rows
        ]

    def _missing_days(self, market: str, start: str, end: str, symbols: list[str]) -> list[dict]:
        open_dates = self.repo.open_dates(market, start, end)
        if not open_dates:
            return []

        where = ["i.market = ?"]
        # 注意占位符顺序：JOIN 的 d.trade_date BETWEEN ? AND ? 在前，WHERE i.market = ? 在后
        params: list[Any] = [start, end, market]
        if symbols:
            where.append(f"i.symbol IN ({','.join('?' for _ in symbols)})")
            params.extend(symbols)

        rows = self.db.query(
            f"""
            SELECT i.symbol, i.list_date, i.delist_date, COUNT(d.trade_date) AS actual
            FROM instrument i
            LEFT JOIN bar_daily d
              ON d.market=i.market AND d.symbol=i.symbol AND d.trade_date BETWEEN ? AND ?
            WHERE {' AND '.join(where)}
            GROUP BY i.symbol, i.list_date, i.delist_date
            """,
            params,
        )

        issues: list[dict] = []
        for row in rows:
            list_date = row["list_date"] or start
            delist_date = row["delist_date"] or end
            lo = max(str(list_date)[:10], start)
            hi = min(str(delist_date)[:10], end)
            if lo > hi:
                continue
            expected = bisect.bisect_right(open_dates, hi) - bisect.bisect_left(open_dates, lo)
            if expected <= 0:
                continue
            actual = int(row["actual"] or 0)
            if actual >= expected:
                continue
            issues.append(
                {
                    "check_type": "missing_days",
                    "market": market,
                    "symbol": row["symbol"],
                    "trade_date": "",
                    "detail": f"missing={expected - actual}/{expected}（{lo}~{hi}，可能含停牌）",
                }
            )
            if len(issues) >= MAX_ISSUES_PER_CHECK:
                break
        return issues

    def _row_count_anomaly(self, market: str, start: str, end: str) -> list[dict]:
        rows = self.db.query(
            """
            SELECT trade_date, COUNT(*) AS n
            FROM bar_daily
            WHERE market = ? AND trade_date BETWEEN ? AND ?
            GROUP BY trade_date
            ORDER BY trade_date
            """,
            (market, start, end),
        )
        counts = [int(r["n"]) for r in rows]
        if len(counts) < 5:
            return []
        ordered = sorted(counts)
        median = ordered[len(ordered) // 2]
        return [
            {
                "check_type": "row_count_anomaly",
                "market": market,
                "symbol": "",
                "trade_date": r["trade_date"],
                "detail": f"rows={r['n']} median={median}",
            }
            for r in rows
            if int(r["n"]) < median * 0.5
        ][:MAX_ISSUES_PER_CHECK]
