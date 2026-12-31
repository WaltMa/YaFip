"""StrategyRepository：strategy_* 表的唯一写入点（I-27）+ 研究域的只读视图。

- 原始层只读：instrument / instrument_metric / bar_daily / whitelist_member / trade_calendar。
  本模块没有任何对原始层、派生层、白名单的写入（I-27 / I-31）。
- 写入方法都接收调用方传入的事务连接 conn：由 StrategyService 包在 db.tx() 里并与
  staging.commit_lock() 配合，保证一次筛选的命中 + 快照 + 水位在同一事务内落地。
- 人工处置（持仓 / 决策 / 命中复核）也只在这里写：决策只追加不改不删，
  命中的复核状态只由人工处置改写（筛选重跑只按「结论是否变化」保留或重新判定它）。
- 命中表是「当期判定」：同一 (rule_version, as_of_date, scope) 的命中集合被每次运行整体替换——
  本次未复现的旧行删除，复现的行保留（已复核状态不丢）。
"""
from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any, Iterable, Iterator, Mapping, Sequence

from yafip.core.db import Database
from yafip.strategy.errors import StrategyError
from yafip.strategy.metrics import CALC_VERSIONS, METRIC_SPECS, MULTI_KEYS, MetricValue
from yafip.strategy.rules import Hit, Rule, rule_from_row, rule_row

DATASET_SCREEN = "STRATEGY"
SCOPE_SCREEN = "SCREEN"

MV_METRIC = "total_mv"
MV_UNIT = "万元"
AMOUNT_UNIT = "千元"
AMOUNT_WINDOW_DAYS = 20
ASSET_STOCK = "STOCK"

# 漏斗各层（快照层）：L0 全集、L4 最终池
SNAPSHOT_LAYERS = ("L0", "L1", "L2", "L3", "L4")
# 「被剔除明细」：上一层（键）的存活者里、被本层（值）否决的标的
PREVIOUS_LAYER = {"L1": "L0", "L2": "L1", "L3": "L2", "L4": "L3"}

# SQLite 绑定变量上限以内
_CHUNK = 500

# strategy_metric 的唯一键列（不含自增 id）：接入去重与覆盖更新都按它判断
_METRIC_KEY_COLUMNS = (
    "market", "symbol", "metric_key", "period", "as_of_date", "source", "calc_version",
)
# 人工处置写入的列顺序（与各自的规范化行一致）
_POSITION_COLUMNS = (
    "market", "symbol", "as_of_date", "weight", "layer", "industry_code", "invalid_condition", "note", "updated_at",
)
_DECISION_COLUMNS = (
    "review_date", "market", "symbol", "scope", "checklist_ver", "human_decision",
    "reason", "invalid_condition", "hit_ids", "actor", "created_at",
)


def _chunks(items: Sequence[str], size: int = _CHUNK) -> Iterator[Sequence[str]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]


def _marks(items: Sequence[str]) -> str:
    return ",".join("?" for _ in items)


def _confidence(value: Any) -> float | None:
    """置信度：有限数值才有效；NaN / inf / 缺失一律按「未给」处理。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _event_value(key: str, rows: list[dict], llm_confidence_min: float) -> MetricValue:
    """把一个标的的全部事件行聚合成一个多值指标。

    值 = 去重后的事件类型列表；其中来自「置信度不足的 LLM 抽取」的事件记为 untrusted——
    它们不足以否决，只能在没有任何可信事件命中时转人工（见 rules._enum_hit）。
    doc_ref 存每一行证据的 JSON 数组（行 id、原文坐标、日期、来源、置信度）。
    """
    texts: list[str] = []
    untrusted: list[str] = []
    sources: set[str] = set()
    confidences: list[float] = []
    latest: str | None = None
    evidence: list[dict] = []
    for row in rows:
        text = str(row["text_value"] or "").strip()
        if not text:
            continue
        if text not in texts:
            texts.append(text)
        source = str(row["source"] or "")
        sources.add(source)
        confidence = _confidence(row["confidence"])
        if confidence is not None:
            confidences.append(confidence)
        as_of = str(row["as_of_date"]) if row["as_of_date"] else ""
        latest = max(latest or "", as_of) or None
        if source == "llm" and (confidence is None or confidence < llm_confidence_min):
            if text not in untrusted:
                untrusted.append(text)
        item: dict[str, Any] = {"metric_id": int(row["id"]), "text": text, "as_of_date": as_of, "source": source}
        if confidence is not None:
            item["confidence"] = confidence
        if row["doc_ref"]:
            try:
                item["doc_ref"] = json.loads(row["doc_ref"])
            except (TypeError, ValueError):
                item["doc_ref"] = row["doc_ref"]
        evidence.append(item)
    source = next(iter(sources)) if len(sources) == 1 else ("mixed" if sources else None)
    return MetricValue(
        key,
        values=tuple(texts),
        untrusted=tuple(untrusted),
        source=source,
        confidence=min(confidences) if confidences else None,
        as_of_date=latest,
        doc_ref=json.dumps(evidence, ensure_ascii=False) if evidence else None,
    )


class StrategyRepository:
    def __init__(self, db: Database):
        self.db = db

    # ======================================================================
    # 只读快照
    # ======================================================================
    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """只读事务：BEGIN DEFERRED（db.tx() 是 BEGIN IMMEDIATE，会抢写锁，不能复用）。

        一次筛选的全部读取在同一快照内完成，不会读到中途提交的旁路接入或行情更新。
        """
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

    # ======================================================================
    # 规则（只插入，不更新）
    # ======================================================================
    def seed_rules(self, rules: Iterable[Rule]) -> int:
        """写入规则版本行。只用 INSERT OR IGNORE：已存在的 (rule_id, version) 绝不被改写（I-29）。"""
        rows = [rule_row(rule) for rule in rules]
        if not rows:
            return 0
        return self.db.executemany(
            """
            INSERT OR IGNORE INTO strategy_rule(
                rule_id, version, layer, severity, scope, metric_key, op, threshold, enum_values,
                on_missing, score_value, industry_group, effective_from, enabled, note
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )

    def rule_versions(self) -> list[int]:
        return [int(row["version"]) for row in self.db.query("SELECT DISTINCT version FROM strategy_rule")]

    def rule_exists(self, rule_id: str) -> bool:
        """规则 id 是否登记过（任意版本）。"""
        return self.db.query_one("SELECT 1 FROM strategy_rule WHERE rule_id=? LIMIT 1", (rule_id,)) is not None

    def latest_version(self) -> int | None:
        return self.db.scalar("SELECT MAX(version) FROM strategy_rule", default=None)

    def rules(self, version: int | None = None) -> list[dict]:
        where, params = ("", []) if version is None else ("WHERE version=?", [version])
        rows = self.db.query(
            f"SELECT * FROM strategy_rule {where} ORDER BY version, layer, rule_id", tuple(params)
        )
        return [dict(row) for row in rows]

    def active_rules(self, version: int) -> list[Rule]:
        rows = self.db.query(
            "SELECT * FROM strategy_rule WHERE version=? AND enabled=1 ORDER BY layer, rule_id", (version,)
        )
        return [rule_from_row(row) for row in rows]

    # ======================================================================
    # 内置指标（原始层只读）
    # ======================================================================
    def stocks(self, market: str, symbols: Sequence[str] | None = None) -> list[dict]:
        """L0 候选全集：当前上市的股票元数据（symbol / name / list_date），按 symbol 排序。"""
        base = (
            "SELECT symbol, name, list_date FROM instrument "
            "WHERE market=? AND asset_type=? AND (status IS NULL OR status='L')"
        )
        if not symbols:
            return [dict(row) for row in self.db.query(base + " ORDER BY symbol", (market, ASSET_STOCK))]
        found: dict[str, dict] = {}
        for chunk in _chunks(sorted(set(symbols))):
            rows = self.db.query(base + f" AND symbol IN ({_marks(chunk)})", (market, ASSET_STOCK, *chunk))
            found.update({str(row["symbol"]): dict(row) for row in rows})
        return [found[key] for key in sorted(found)]

    def market_cap_date(self, market: str) -> str | None:
        """市值快照日：instrument_metric 是覆盖写、没有历史，筛选日早于它就无法复现。"""
        return self.db.scalar(
            "SELECT MAX(as_of_date) FROM instrument_metric WHERE market=? AND metric_key=?",
            (market, MV_METRIC),
            default=None,
        )

    def market_cap(
        self, market: str, as_of: str, symbols: Sequence[str] | None = None
    ) -> dict[str, tuple[float, str | None]]:
        """不取未来数据：只认 as_of_date <= 筛选日的市值快照 → {symbol: (万元, 快照日)}。

        单位必须是万元：规则阈值按万元写，单位不符会让整个漏斗失真，所以直接失败而不是继续。
        """
        where = "market=? AND metric_key=? AND (as_of_date IS NULL OR as_of_date<=?)"
        params: list[Any] = [market, MV_METRIC, as_of]
        columns = "symbol, metric_value, as_of_date, unit"
        if symbols is None:
            rows = self.db.query(f"SELECT {columns} FROM instrument_metric WHERE {where}", tuple(params))
        else:
            rows = []
            for chunk in _chunks(sorted(set(symbols))):
                rows.extend(
                    self.db.query(
                        f"SELECT {columns} FROM instrument_metric WHERE {where} AND symbol IN ({_marks(chunk)})",
                        (*params, *chunk),
                    )
                )
        units = {str(row["unit"]).strip() for row in rows if row["unit"] not in (None, "")}
        if units - {MV_UNIT}:
            raise StrategyError(f"市值单位应为{MV_UNIT}，发现 {'、'.join(sorted(units))}：请先核对元数据同步口径")
        return {
            str(row["symbol"]): (float(row["metric_value"]), row["as_of_date"])
            for row in rows
            if row["metric_value"] is not None
        }

    def amount_window(self, market: str, as_of: str, days: int = AMOUNT_WINDOW_DAYS) -> list[str]:
        """流动性窗口：bar_daily 该市场最近 N 个交易日（升序）。

        不用交易日历——日历领先于行情时（收盘后尚未跑增量），日历窗口里会有没有行情的日期。
        """
        rows = self.db.query(
            "SELECT DISTINCT trade_date FROM bar_daily WHERE market=? AND trade_date<=? ORDER BY trade_date DESC LIMIT ?",
            (market, as_of, days),
        )
        return sorted(str(row["trade_date"]) for row in rows)

    def average_amounts(
        self, market: str, window: Sequence[str], symbols: Sequence[str] | None = None
    ) -> dict[str, float]:
        """窗口内逐标的成交额均值（千元）→ {symbol: AVG(amount)}；窗口内没有行情的标的不在结果里。

        单位必须是千元，理由同 market_cap。
        """
        if not window:
            return {}
        marks = _marks(window)
        # 单位按市场检查（不按标的）：行情单位由数据源决定，同一市场必须一致
        unit_rows = self.db.query(
            f"SELECT DISTINCT amount_unit FROM bar_daily WHERE market=? AND trade_date IN ({marks})",
            (market, *window),
        )
        units = {str(row["amount_unit"]).strip() for row in unit_rows if row["amount_unit"] not in (None, "")}
        if units - {AMOUNT_UNIT}:
            raise StrategyError(f"成交额单位应为{AMOUNT_UNIT}，发现 {'、'.join(sorted(units))}：请先核对行情单位")
        base = f"SELECT symbol, AVG(amount) AS avg_amount FROM bar_daily WHERE market=? AND trade_date IN ({marks}) AND amount IS NOT NULL"
        if symbols is None:
            rows = self.db.query(base + " GROUP BY symbol", (market, *window))
        else:
            rows = []
            for chunk in _chunks(sorted(set(symbols))):
                rows.extend(self.db.query(
                    base + f" AND symbol IN ({_marks(chunk)}) GROUP BY symbol", (market, *window, *chunk)
                ))
        return {str(row["symbol"]): float(row["avg_amount"]) for row in rows}

    def symbols_with_bars(self, market: str, symbols: Sequence[str]) -> set[str]:
        """给定集合里「有任何日 K 数据」的标的——用来区分「无日 K 数据」与「窗口内无行情」。"""
        found: set[str] = set()
        for chunk in _chunks(sorted(set(symbols))):
            rows = self.db.query(
                f"SELECT DISTINCT symbol FROM bar_daily WHERE market=? AND symbol IN ({_marks(chunk)})",
                (market, *chunk),
            )
            found.update(str(row["symbol"]) for row in rows)
        return found

    def latest_bar_date(self, market: str) -> str | None:
        return self.db.scalar("SELECT MAX(trade_date) FROM bar_daily WHERE market=?", (market,), default=None)

    def whitelist_symbols(self, market: str) -> set[str]:
        rows = self.db.query("SELECT symbol FROM whitelist_member WHERE market=?", (market,))
        return {str(row["symbol"]) for row in rows}

    def whitelist_diagnostics(self, market: str, threshold: float) -> dict:
        """只读诊断（I-31）：当前市值 ≥ 门槛的股票里，多少在白名单、多少有日 K。

        白名单是日 K 的抓取范围；不在白名单的大盘股没有行情，会被流动性规则当作「无日 K 数据」否决。
        这里只给数字，不提供补写白名单的入口。
        """
        rows = self.db.query(
            """
            SELECT m.symbol,
                   EXISTS(SELECT 1 FROM whitelist_member w WHERE w.market=m.market AND w.symbol=m.symbol) AS in_whitelist,
                   EXISTS(SELECT 1 FROM bar_daily b WHERE b.market=m.market AND b.symbol=m.symbol) AS has_bars
            FROM instrument_metric m
            WHERE m.market=? AND m.metric_key=? AND m.metric_value >= ?
            """,
            (market, MV_METRIC, threshold),
        )
        return {
            "threshold_wan": threshold,
            "large_cap_total": len(rows),
            "large_cap_in_whitelist": sum(1 for row in rows if row["in_whitelist"]),
            "large_cap_without_bars": sum(1 for row in rows if not row["has_bars"]),
            "metric_as_of": self.market_cap_date(market),
            "bar_as_of": self.latest_bar_date(market),
        }

    # ======================================================================
    # 旁路指标（strategy_metric：接入写入 + 读取）
    # ======================================================================
    # 接入写入的列顺序（与 ingest.validate_batch 的规范化行一致）
    _METRIC_COLUMNS = (
        "market", "symbol", "metric_key", "period", "value", "text_value", "unit", "as_of_date",
        "source", "doc_ref", "confidence", "calc_version",
    )

    def metric_rows(self, market: str | None = None) -> int:
        if market:
            return int(self.db.scalar("SELECT COUNT(*) FROM strategy_metric WHERE market=?", (market,), 0))
        return int(self.db.scalar("SELECT COUNT(*) FROM strategy_metric", default=0))

    def ingest_metrics(
        self, conn: sqlite3.Connection, rows: Sequence[Mapping[str, Any]], *, created_at: str
    ) -> dict:
        """批量写入旁路指标（strategy.ingest 任务与 POST /api/strategy/metrics/ingest 的唯一落库点）。

        rows 是 ingest.validate_batch 的规范化结果。唯一键相同的行更新取值与证据字段并**保留 id**：
        同一份产物重复接入是幂等的，已有命中里 evidence_ref 指向的行号也不会变。
        不同来源的行唯一键不同、互不覆盖（tushare > external > llm 的优先级在读取时体现）。
        """
        if not rows:
            return {"inserted": 0, "updated": 0}

        def key_of(row: Mapping[str, Any]) -> tuple:
            return tuple(row[name] for name in _METRIC_KEY_COLUMNS)

        existing: set[tuple] = set()
        for market in sorted({str(row["market"]) for row in rows}):
            symbols = sorted({str(row["symbol"]) for row in rows if row["market"] == market})
            for chunk in _chunks(symbols):
                existing.update(
                    tuple(row) for row in conn.execute(
                        "SELECT market, symbol, metric_key, period, as_of_date, source, calc_version "
                        f"FROM strategy_metric WHERE market=? AND symbol IN ({_marks(chunk)})",
                        (market, *chunk),
                    )
                )
        conn.executemany(
            """
            INSERT INTO strategy_metric(
                market, symbol, metric_key, period, value, text_value, unit, as_of_date, source,
                doc_ref, confidence, calc_version, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(market, symbol, metric_key, period, as_of_date, source, calc_version) DO UPDATE SET
                value=excluded.value, text_value=excluded.text_value, unit=excluded.unit,
                doc_ref=excluded.doc_ref, confidence=excluded.confidence, created_at=excluded.created_at
            """,
            [tuple(row[name] for name in self._METRIC_COLUMNS) + (created_at,) for row in rows],
        )
        updated = sum(1 for row in rows if key_of(row) in existing)
        return {"inserted": len(rows) - updated, "updated": updated}

    def metric_stats(self, market: str, *, llm_confidence_min: float) -> dict[str, dict]:
        """按指标键汇总旁路表（覆盖诊断用）。

        每个键给出：行数、标的数、最新指标日期、最近写入时间、各来源行数、LLM 低置信行数
        （不丢弃，但只会转人工）、口径过期的行数（旧 calc_version，读取时不认）。
        """
        stale_case = " ".join(
            f"WHEN metric_key='{key}' AND calc_version<>'{version}' THEN 1" for key, version in CALC_VERSIONS.items()
        )
        stale_expr = f"CASE {stale_case} ELSE 0 END" if stale_case else "0"
        stats: dict[str, dict] = {}
        for row in self.db.query(
            f"""
            SELECT metric_key, COUNT(*) AS n, MAX(as_of_date) AS latest_as_of,
                   MAX(created_at) AS latest_created_at,
                   SUM(source='llm' AND (confidence IS NULL OR confidence < ?)) AS low_confidence,
                   SUM({stale_expr}) AS stale
            FROM strategy_metric WHERE market=? GROUP BY metric_key
            """,
            (llm_confidence_min, market),
        ):
            stats[str(row["metric_key"])] = {
                "rows": int(row["n"]), "latest_as_of": row["latest_as_of"],
                "latest_created_at": row["latest_created_at"], "low_confidence": int(row["low_confidence"] or 0),
                "stale": int(row["stale"] or 0), "symbols": 0, "sources": {},
            }
        for row in self.db.query(
            "SELECT metric_key, COUNT(DISTINCT symbol) AS n FROM strategy_metric WHERE market=? GROUP BY metric_key",
            (market,),
        ):
            stats[str(row["metric_key"])]["symbols"] = int(row["n"])
        for row in self.db.query(
            "SELECT metric_key, source, COUNT(*) AS n FROM strategy_metric WHERE market=? GROUP BY metric_key, source",
            (market,),
        ):
            stats[str(row["metric_key"])]["sources"][str(row["source"])] = int(row["n"])
        return stats

    def decision_count(self, market: str) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM strategy_decision WHERE market=?", (market,), 0))

    def latest_metrics(
        self,
        market: str,
        as_of: str,
        *,
        llm_confidence_min: float,
        event_valid_days: int,
        symbols: Sequence[str] | None = None,
    ) -> dict[str, dict[str, MetricValue]]:
        """每个 (symbol, metric_key) 取 as_of_date <= 筛选日的最新报告期一行；多值指标取全部有效行。

        同一期多来源共存时按来源优先级（tushare > external > llm）取一行；需要 calc_version 的键只认当前版本。
        表为空时直接返回（旁路尚未接入）。
        """
        result: dict[str, dict[str, MetricValue]] = {}
        if self.metric_rows(market) == 0:
            return result
        self._load_single_valued(result, market, as_of, symbols)
        self._load_events(result, market, as_of, llm_confidence_min, event_valid_days, symbols)
        return result

    def _load_single_valued(
        self, result: dict[str, dict[str, MetricValue]], market: str, as_of: str, symbols: Sequence[str] | None
    ) -> None:
        """单值指标：每个 (symbol, metric_key) 只留一行——筛选日之前最新报告期的值。

        排序：as_of_date 倒序 → period 倒序（最新报告期）→ 来源优先级 → id 倒序。
        """
        multi_marks = _marks(sorted(MULTI_KEYS))
        version_clause = " AND ".join(f"(metric_key <> ? OR calc_version = ?)" for _ in CALC_VERSIONS)
        version_params = [item for key, version in CALC_VERSIONS.items() for item in (key, version)]
        guard = f" AND ({version_clause})" if version_clause else ""
        sql = f"""
            WITH ranked AS (
                SELECT id, symbol, metric_key, value, text_value, as_of_date, source, doc_ref, confidence,
                       ROW_NUMBER() OVER (
                           PARTITION BY symbol, metric_key
                           ORDER BY as_of_date DESC, period DESC,
                                    CASE source WHEN 'tushare' THEN 3 WHEN 'external' THEN 2 WHEN 'llm' THEN 1 ELSE 0 END DESC,
                                    id DESC
                       ) AS rn
                FROM strategy_metric
                WHERE market=? AND as_of_date<=? AND metric_key NOT IN ({multi_marks}){guard}
        """
        tail = ") SELECT * FROM ranked WHERE rn=1"
        if symbols is None:
            rows = self.db.query(sql + tail, (market, as_of, *sorted(MULTI_KEYS), *version_params))
        else:
            rows = []
            for chunk in _chunks(sorted(set(symbols))):
                rows.extend(self.db.query(
                    sql + f" AND symbol IN ({_marks(chunk)})" + tail,
                    (market, as_of, *sorted(MULTI_KEYS), *version_params, *chunk),
                ))
        for row in rows:
            key = str(row["metric_key"])
            if key not in METRIC_SPECS:
                continue  # 指标键字典演进后遗留的未注册键：不参与判定
            if METRIC_SPECS[key].value_type == "num":
                value = None if row["value"] is None else float(row["value"])
                text = None
            else:
                value = None
                text = None if row["text_value"] in (None, "") else str(row["text_value"])
            result.setdefault(str(row["symbol"]), {})[key] = MetricValue(
                key,
                value=value,
                text=text,
                source=str(row["source"]) if row["source"] else None,
                confidence=_confidence(row["confidence"]),
                as_of_date=str(row["as_of_date"]) if row["as_of_date"] else None,
                metric_id=int(row["id"]),
                doc_ref=row["doc_ref"] or None,
            )

    def _load_events(
        self,
        result: dict[str, dict[str, MetricValue]],
        market: str,
        as_of: str,
        llm_confidence_min: float,
        event_valid_days: int,
        symbols: Sequence[str] | None,
    ) -> None:
        """多值指标（公告事件）：每条事件一行；筛选日之前、有效期之内的全部行聚合成一个列表。

        「没有事件 = 没有行」，不是缺数据——所以每个标的数据集里的标的都会有一个（可能为空的）事件指标。
        """
        where = f"market=? AND metric_key IN ({_marks(sorted(MULTI_KEYS))}) AND as_of_date<=?"
        params: list[Any] = [market, *sorted(MULTI_KEYS), as_of]
        # 有效期在 Python 里筛：只剩过期事件的标的仍应得到一个（空的）事件指标，而不是从视图里消失
        since = None
        if event_valid_days > 0:
            since = (date.fromisoformat(as_of) - timedelta(days=event_valid_days)).isoformat()
        sql = f"SELECT id, symbol, metric_key, text_value, as_of_date, source, doc_ref, confidence FROM strategy_metric WHERE {where}"
        if symbols is None:
            rows = self.db.query(sql + " ORDER BY symbol, as_of_date, id", tuple(params))
        else:
            rows = []
            for chunk in _chunks(sorted(set(symbols))):
                rows.extend(self.db.query(
                    sql + f" AND symbol IN ({_marks(chunk)}) ORDER BY symbol, as_of_date, id", (*params, *chunk)
                ))
        grouped: dict[str, dict[str, list[dict]]] = {}
        for row in rows:
            bucket = grouped.setdefault(str(row["symbol"]), {}).setdefault(str(row["metric_key"]), [])
            if since is not None and str(row["as_of_date"]) < since:
                continue  # 超出有效期的事件不再构成判定依据（历史行保留在表里），标的仍有（空的）事件指标
            bucket.append(dict(row))
        targets = sorted(grouped) if symbols is None else sorted(set(symbols))
        for symbol in targets:
            view = result.setdefault(symbol, {})
            for key in sorted(MULTI_KEYS):
                view.setdefault(key, _event_value(key, grouped.get(symbol, {}).get(key, []), llm_confidence_min))

    # ======================================================================
    # 持仓（仅人工填报，I-28）
    # ======================================================================
    def positions(self, market: str | None = None) -> list[dict]:
        """人工填报的持仓（附标的名称）。"""
        if market:
            rows = self.db.query(
                "SELECT p.*, i.name FROM strategy_position p "
                "LEFT JOIN instrument i ON i.market=p.market AND i.symbol=p.symbol WHERE p.market=? ORDER BY p.symbol",
                (market,),
            )
        else:
            rows = self.db.query(
                "SELECT p.*, i.name FROM strategy_position p "
                "LEFT JOIN instrument i ON i.market=p.market AND i.symbol=p.symbol ORDER BY p.market, p.symbol"
            )
        return [dict(row) for row in rows]

    def position_symbols(self, market: str) -> list[str]:
        rows = self.db.query("SELECT symbol FROM strategy_position WHERE market=? ORDER BY symbol", (market,))
        return [str(row["symbol"]) for row in rows]

    def instrument(self, market: str, symbol: str) -> dict | None:
        """标的一行元数据（持仓 / 决策的标的必须是元数据里的股票）。"""
        row = self.db.query_one(
            "SELECT market, symbol, name, asset_type FROM instrument WHERE market=? AND symbol=?", (market, symbol)
        )
        return dict(row) if row is not None else None

    def upsert_position(self, conn: sqlite3.Connection, position: Mapping[str, Any]) -> dict:
        """新增或覆盖一只持仓（人工填报端点的唯一写入口）。position 已由服务层校验与规范化。"""
        conn.execute(
            """
            INSERT INTO strategy_position(
                market, symbol, as_of_date, weight, layer, industry_code, invalid_condition, note, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(market, symbol) DO UPDATE SET
                as_of_date=excluded.as_of_date, weight=excluded.weight, layer=excluded.layer,
                industry_code=excluded.industry_code, invalid_condition=excluded.invalid_condition,
                note=excluded.note, updated_at=excluded.updated_at
            """,
            tuple(position[name] for name in _POSITION_COLUMNS),
        )
        return dict(conn.execute(
            "SELECT * FROM strategy_position WHERE market=? AND symbol=?", (position["market"], position["symbol"])
        ).fetchone())

    def delete_position(self, conn: sqlite3.Connection, market: str, symbol: str) -> int:
        return conn.execute(
            "DELETE FROM strategy_position WHERE market=? AND symbol=?", (market, symbol)
        ).rowcount

    def add_decision(self, conn: sqlite3.Connection, decision: Mapping[str, Any]) -> int:
        """追加一条人工决策留痕，返回自增 id。决策日志只插入：不更新、不删除。"""
        cursor = conn.execute(
            """
            INSERT INTO strategy_decision(
                review_date, market, symbol, scope, checklist_ver, human_decision,
                reason, invalid_condition, hit_ids, actor, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """,
            tuple(decision[name] for name in _DECISION_COLUMNS),
        )
        return int(cursor.lastrowid)

    def decisions(
        self, *, market: str, scope: str | None = None, symbol: str | None = None,
        page: int = 1, page_size: int = 50,
    ) -> tuple[list[dict], int]:
        """人工决策日志（新的在前）。"""
        where, params = ["d.market=?"], [market]
        for column, value in (("d.scope", scope), ("d.symbol", symbol)):
            if value:
                where.append(f"{column}=?")
                params.append(value)
        base = (
            "FROM strategy_decision d "
            "LEFT JOIN instrument i ON i.market=d.market AND i.symbol=d.symbol WHERE " + " AND ".join(where)
        )
        total = int(self.db.scalar(f"SELECT COUNT(*) {base}", tuple(params), 0))
        page = max(1, int(page))
        page_size = max(1, min(500, int(page_size)))
        rows = self.db.query(
            f"SELECT d.*, i.name {base} ORDER BY d.review_date DESC, d.id DESC LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        )
        return [dict(row) for row in rows], total

    def decision_stats(self, market: str) -> dict[str, dict]:
        """按复核月份汇总人工决策（纯展示统计，I-28）：每月的总数、各决策态、各范围、关联了命中的条数。"""
        stats: dict[str, dict] = {}
        for row in self.db.query(
            """
            SELECT substr(review_date, 1, 7) AS month, scope, human_decision, COUNT(*) AS n,
                   SUM(CASE WHEN hit_ids IS NULL OR hit_ids = '[]' THEN 0 ELSE 1 END) AS linked
            FROM strategy_decision WHERE market=? GROUP BY month, scope, human_decision
            """,
            (market,),
        ):
            month = stats.setdefault(
                str(row["month"]), {"total": 0, "by_decision": {}, "by_scope": {}, "linked": 0}
            )
            month["total"] += int(row["n"])
            month["by_decision"][str(row["human_decision"])] = int(row["n"])
            month["by_scope"][str(row["scope"])] = month["by_scope"].get(str(row["scope"]), 0) + int(row["n"])
            month["linked"] += int(row["linked"] or 0)
        return stats

    # ======================================================================
    # 命中（当期判定）
    # ======================================================================
    def replace_hits(
        self,
        conn: sqlite3.Connection,
        *,
        market: str,
        rule_version: int,
        as_of: str,
        scope: str,
        run_id: str,
        detected_at: str,
        hits: Sequence[tuple[str, Hit]],
    ) -> dict:
        """把 (rule_version, as_of_date, scope) 的命中集合替换为本次结果，返回增删统计。

        同一筛选日带着更新的数据重跑时，同一条命中可能变：旁路数据接入后，「字段缺失 → 转人工」
        会变成「否决」，或者变成另一种转人工原因。命中表的唯一键不含处置与依据，所以逐行比对：
        - 本次未复现的旧行删除（数据更新后不再成立的命中不该留在复核队列里）；
        - 已存在且「处置与判定依据都没变」的行不动，已复核状态保留；
        - 已存在但处置或依据变了的行原地更新为新结果；已复核只对原来的那条结论有意义，
          所以重新按继承规则判定（原因变了的待复核项要重新打开）；
        - 新行若在更早一期有「已复核且处置、依据都相同」的同键命中，继承已复核——
          原因没变的待复核项不该每期重新打开。
        调用方负责事务与单写队列。
        """
        existing: dict[tuple[str, str], sqlite3.Row] = {}
        for row in conn.execute(
            "SELECT id, rule_id, symbol, outcome, detail FROM strategy_rule_hit "
            "WHERE rule_version=? AND as_of_date=? AND scope=? AND market=?",
            (rule_version, as_of, scope, market),
        ):
            existing[(str(row["rule_id"]), str(row["symbol"]))] = row
        wanted = {(hit.rule_id, symbol) for symbol, hit in hits}
        stale = [int(row["id"]) for key, row in existing.items() if key not in wanted]
        for index in range(0, len(stale), _CHUNK):
            batch = stale[index : index + _CHUNK]
            conn.execute(f"DELETE FROM strategy_rule_hit WHERE id IN ({_marks(batch)})", tuple(batch))

        def review_state(symbol: str, hit: Hit) -> int:
            """一条「新写入或依据变了」的命中的复核状态：更早一期有已复核且结论完全相同的同键命中则继承。"""
            previous = conn.execute(
                "SELECT 1 FROM strategy_rule_hit "
                "WHERE rule_id=? AND rule_version=? AND scope=? AND market=? AND symbol=? AND as_of_date<? "
                "AND outcome=? AND detail=? AND resolved=1 "
                "ORDER BY as_of_date DESC LIMIT 1",
                (hit.rule_id, rule_version, scope, market, symbol, as_of, hit.outcome, hit.detail),
            ).fetchone()
            return 1 if previous is not None else 0

        inserted = kept = updated = inherited = 0
        for symbol, hit in hits:
            if hit.scope != scope or hit.outcome not in ("VETO", "REVIEW"):
                raise StrategyError(f"命中与落库范围不一致：{hit.rule_id} {hit.scope}/{hit.outcome} → {scope}")
            row = existing.get((hit.rule_id, symbol))
            if row is not None and row["outcome"] == hit.outcome and row["detail"] == hit.detail:
                kept += 1
                continue
            resolved = review_state(symbol, hit)
            inherited += resolved
            values = (
                hit.outcome, hit.evidence_ref, hit.detail, run_id, detected_at, resolved, detected_at if resolved else None,
            )
            if row is not None:
                conn.execute(
                    "UPDATE strategy_rule_hit SET outcome=?, evidence_ref=?, detail=?, run_id=?, detected_at=?, "
                    "resolved=?, resolved_at=? WHERE id=?",
                    (*values, int(row["id"])),
                )
                updated += 1
            else:
                conn.execute(
                    """
                    INSERT INTO strategy_rule_hit(
                        rule_id, rule_version, scope, market, symbol, as_of_date, outcome,
                        evidence_ref, detail, run_id, detected_at, resolved, resolved_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (hit.rule_id, rule_version, scope, market, symbol, as_of, *values),
                )
                inserted += 1
        return {
            "inserted": inserted, "kept": kept, "updated": updated, "deleted": len(stale), "inherited": inherited,
        }

    _HIT_COLUMNS = (
        "h.id, h.rule_id, h.rule_version, r.layer, r.note AS rule_note, h.scope, h.market, h.symbol, "
        "i.name, h.as_of_date, h.outcome, h.evidence_ref, h.detail, h.run_id, h.detected_at, "
        "h.resolved, h.resolved_at"
    )

    def hits(
        self,
        *,
        market: str,
        scope: str | None = None,
        outcome: str | None = None,
        resolved: int | None = None,
        rule_id: str | None = None,
        as_of_date: str | None = None,
        symbols: Sequence[str] | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict], int]:
        """命中队列 / 历史。默认按筛选日倒序；symbols 一次最多 500 个（供池页下钻）。"""
        where, params = ["h.market=?"], [market]
        for column, value in (("h.scope", scope), ("h.outcome", outcome), ("h.resolved", resolved),
                              ("h.rule_id", rule_id), ("h.as_of_date", as_of_date)):
            if value is not None:
                where.append(f"{column}=?")
                params.append(value)
        if symbols:
            wanted = sorted(set(symbols))
            if len(wanted) > _CHUNK:
                raise StrategyError(f"symbols 一次最多 {_CHUNK} 个，收到 {len(wanted)} 个")
            where.append(f"h.symbol IN ({_marks(wanted)})")
            params.extend(wanted)
        base = (
            "FROM strategy_rule_hit h "
            "LEFT JOIN strategy_rule r ON r.rule_id=h.rule_id AND r.version=h.rule_version "
            "LEFT JOIN instrument i ON i.market=h.market AND i.symbol=h.symbol "
            "WHERE " + " AND ".join(where)
        )
        total = int(self.db.scalar(f"SELECT COUNT(*) {base}", tuple(params), 0))
        page = max(1, int(page))
        page_size = max(1, min(500, int(page_size)))
        rows = self.db.query(
            f"SELECT {self._HIT_COLUMNS} {base} ORDER BY h.as_of_date DESC, h.scope, h.symbol, h.rule_id LIMIT ? OFFSET ?",
            (*params, page_size, (page - 1) * page_size),
        )
        return [dict(row) for row in rows], total

    def hit_counts(self, market: str, as_of: str) -> dict[str, int]:
        """某筛选日的命中计数：按 scope / outcome / 是否已复核。"""
        rows = self.db.query(
            "SELECT scope, outcome, resolved, COUNT(*) AS n FROM strategy_rule_hit "
            "WHERE market=? AND as_of_date=? GROUP BY scope, outcome, resolved",
            (market, as_of),
        )
        return {f"{row['scope']}/{row['outcome']}/{'resolved' if row['resolved'] else 'open'}": int(row["n"]) for row in rows}

    # -- 命中复核（只由人工处置改写） ----------------------------------------
    _HIT_FROM = (
        "FROM strategy_rule_hit h "
        "LEFT JOIN strategy_rule r ON r.rule_id=h.rule_id AND r.version=h.rule_version "
        "LEFT JOIN instrument i ON i.market=h.market AND i.symbol=h.symbol "
    )

    def _hit_rows(self, where: str, params: Sequence[Any]) -> list[dict]:
        rows = self.db.query(
            f"SELECT {self._HIT_COLUMNS} {self._HIT_FROM}WHERE {where} "
            "ORDER BY h.as_of_date DESC, h.scope, h.symbol, h.rule_id",
            tuple(params),
        )
        return [dict(row) for row in rows]

    def hit_by_id(self, hit_id: int) -> dict | None:
        rows = self._hit_rows("h.id=?", (hit_id,))
        return rows[0] if rows else None

    def hits_by_ids(self, market: str, ids: Iterable[int]) -> list[dict]:
        """按 id 取命中行；不存在或属于其它市场的 id 直接不出现在结果里（由调用方比对数量后报错）。"""
        wanted = sorted({int(item) for item in ids})
        rows: list[dict] = []
        for chunk in _chunks(wanted):
            rows += self._hit_rows(f"h.market=? AND h.id IN ({_marks(chunk)})", (market, *chunk))
        return rows

    def open_hit_ids(
        self, *, market: str, scope: str | None = None, outcome: str | None = None,
        rule_id: str | None = None, as_of_date: str | None = None,
    ) -> list[int]:
        """符合条件、尚未复核的命中 id（批量复核用）。"""
        where, params = ["market=?", "resolved=0"], [market]
        for column, value in (("scope", scope), ("outcome", outcome), ("rule_id", rule_id), ("as_of_date", as_of_date)):
            if value is not None:
                where.append(f"{column}=?")
                params.append(value)
        rows = self.db.query(f"SELECT id FROM strategy_rule_hit WHERE {' AND '.join(where)} ORDER BY id", tuple(params))
        return [int(row["id"]) for row in rows]

    def resolve_hits(self, conn: sqlite3.Connection, ids: Sequence[int], *, resolved_at: str) -> int:
        """把给定命中标记为已复核；只动尚未复核的行，返回实际改动的行数。"""
        changed = 0
        wanted = sorted({int(item) for item in ids})
        for chunk in _chunks(wanted):
            changed += conn.execute(
                f"UPDATE strategy_rule_hit SET resolved=1, resolved_at=? "
                f"WHERE resolved=0 AND id IN ({_marks(chunk)})",
                (resolved_at, *chunk),
            ).rowcount
        return changed

    # ======================================================================
    # 池快照（逐层，每次运行一份）
    # ======================================================================
    def save_pool(
        self, conn: sqlite3.Connection, *, run_id: str, rule_version: int, as_of: str, market: str,
        layers: Sequence[Any], created_at: str,
    ) -> int:
        """逐层写入存活标的（含累计得分与待复核原因）。layers 为 evaluator 的 LayerResult 序列（L0…L4）。"""
        rows = [
            (run_id, rule_version, as_of, layer.layer, market, symbol,
             layer.rows[symbol].score, layer.rows[symbol].reason or None, created_at)
            for layer in layers
            for symbol in layer.survivors
        ]
        conn.executemany(
            """
            INSERT INTO strategy_pool_snapshot(
                run_id, rule_version, as_of_date, layer, market, symbol, score, reason, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )
        return len(rows)

    def funnel(self, run_id: str) -> list[dict]:
        counts = {
            str(row["layer"]): int(row["n"])
            for row in self.db.query(
                "SELECT layer, COUNT(*) AS n FROM strategy_pool_snapshot WHERE run_id=? GROUP BY layer", (run_id,)
            )
        }
        return [{"layer": layer, "n": counts.get(layer, 0)} for layer in SNAPSHOT_LAYERS]

    # 运行历史从快照表自身推导（不依赖 task 表：任务被删除或按保留期清理后运行仍然可查）
    _RUNS_SQL = """
        SELECT run_id, rule_version, as_of_date, MIN(created_at) AS created_at,
               SUM(layer='L0') AS l0, SUM(layer='L1') AS l1, SUM(layer='L2') AS l2,
               SUM(layer='L3') AS l3, SUM(layer='L4') AS l4
        FROM strategy_pool_snapshot
        GROUP BY run_id, rule_version, as_of_date
    """

    @staticmethod
    def _run_item(row: Any) -> dict:
        funnel = [{"layer": layer, "n": int(row[f"l{index}"] or 0)} for index, layer in enumerate(SNAPSHOT_LAYERS)]
        return {
            "run_id": str(row["run_id"]),
            "rule_version": int(row["rule_version"]),
            "as_of_date": str(row["as_of_date"]),
            "created_at": row["created_at"],
            "funnel": funnel,
            "pool_size": funnel[-1]["n"],
        }

    def runs(self, limit: int = 50) -> list[dict]:
        rows = self.db.query(self._RUNS_SQL + " ORDER BY created_at DESC, run_id DESC LIMIT ?", (max(1, min(500, limit)),))
        return [self._run_item(row) for row in rows]

    def latest_run(self) -> dict | None:
        row = self.db.query_one(self._RUNS_SQL + " ORDER BY created_at DESC, run_id DESC LIMIT 1")
        return self._run_item(row) if row is not None else None

    def run_of(self, run_id: str) -> dict | None:
        row = self.db.query_one(self._RUNS_SQL + " HAVING run_id=?", (run_id,))
        return self._run_item(row) if row is not None else None

    def pool(
        self, run_id: str, layer: str, *, page: int = 1, page_size: int = 50, top_n: int | None = None
    ) -> tuple[list[dict], int]:
        """某层存活标的（按得分倒序、代码升序）。in_whitelist 取当前白名单，仅作参考列（I-31）。

        top_n 不为空时只看得分前 N 名（`strategy.pool_top_n`，仅影响展示，不改变池与判定）。
        """
        total = int(
            self.db.scalar(
                "SELECT COUNT(*) FROM strategy_pool_snapshot WHERE run_id=? AND layer=?", (run_id, layer), 0
            )
        )
        if top_n is not None:
            total = min(total, max(0, int(top_n)))
        page = max(1, int(page))
        page_size = max(1, min(500, int(page_size)))
        offset = (page - 1) * page_size
        if offset >= total:
            return [], total
        rows = self.db.query(
            """
            SELECT s.symbol, i.name, s.score, s.reason,
                   EXISTS(SELECT 1 FROM whitelist_member w WHERE w.market=s.market AND w.symbol=s.symbol) AS in_whitelist
            FROM strategy_pool_snapshot s
            LEFT JOIN instrument i ON i.market=s.market AND i.symbol=s.symbol
            WHERE s.run_id=? AND s.layer=?
            ORDER BY s.score DESC, s.symbol LIMIT ? OFFSET ?
            """,
            (run_id, layer, min(page_size, total - offset), offset),
        )
        items = [dict(row) for row in rows]
        for item in items:
            item["in_whitelist"] = int(item["in_whitelist"] or 0)
        return items, total

    def snapshot_symbols(self, run_id: str, layer: str) -> list[str]:
        """某层快照的全部标的（得分倒序、代码升序），不受分页上限限制。"""
        rows = self.db.query(
            "SELECT symbol FROM strategy_pool_snapshot WHERE run_id=? AND layer=? ORDER BY score DESC, symbol",
            (run_id, layer),
        )
        return [str(row["symbol"]) for row in rows]

    def excluded(self, run_id: str, layer: str, market: str) -> list[dict]:
        """「被剔除明细」：上一层的存活者里、被本层否决的标的及其否决原因（取当期命中表）。

        原因只取规则层等于本层的否决命中——回答「L1 剔掉了谁、为什么」。L0 是全集，不剔除任何标的。
        """
        previous = PREVIOUS_LAYER.get(layer)
        if not previous:
            return []
        rows = self.db.query(
            """
            SELECT symbol, name, GROUP_CONCAT(reason, '；') AS reasons FROM (
                SELECT a.symbol, i.name, h.rule_id || '：' || COALESCE(h.detail, '') AS reason
                FROM strategy_pool_snapshot a
                LEFT JOIN instrument i ON i.market=a.market AND i.symbol=a.symbol
                JOIN strategy_rule_hit h
                  ON h.market=a.market AND h.symbol=a.symbol AND h.rule_version=a.rule_version
                 AND h.as_of_date=a.as_of_date AND h.scope='universe' AND h.outcome='VETO'
                JOIN strategy_rule r
                  ON r.rule_id=h.rule_id AND r.version=h.rule_version AND r.layer=?
                WHERE a.run_id=? AND a.layer=? AND a.market=?
                  AND NOT EXISTS (
                      SELECT 1 FROM strategy_pool_snapshot b
                      WHERE b.run_id=a.run_id AND b.layer=? AND b.market=a.market AND b.symbol=a.symbol
                  )
                ORDER BY a.symbol, h.rule_id
            ) GROUP BY symbol ORDER BY symbol
            """,
            (layer, run_id, previous, market, layer),
        )
        return [dict(row) for row in rows]

    def prune_snapshots(self, cutoff: str) -> int:
        """清理早于 cutoff 的运行快照；最近一次运行始终保留（概览页依赖它）。"""
        latest = self.latest_run()
        if latest is None:
            return 0
        return self.db.execute(
            "DELETE FROM strategy_pool_snapshot WHERE created_at < ? AND run_id <> ?",
            (cutoff, latest["run_id"]),
        )

    def run_state(self, market: str) -> dict | None:
        """最近一次成功落库运行的筛选日与时间（sync_state 的 STRATEGY/SCREEN 行）。"""
        row = self.db.query_one(
            "SELECT last_trade_date, last_success_at, status FROM sync_state WHERE market=? AND dataset=? AND scope=?",
            (market, DATASET_SCREEN, SCOPE_SCREEN),
        )
        return dict(row) if row is not None else None
