"""派生层业务编排：重建任务、过期检测、K 线与导出取数。

重建任务（doc §7）：
1. 校验（5%）；2. 逐标的计算（5%→85%，事务外，可取消、受 CPU 占空比节流）；
3. 失败判定；4. 写入（90%，复用 staging 的提交单写队列，按标的分批事务）；5. 返回结果。
计算在事务外完成，写事务尽量短：事务内不调用 checkpoint、不更新进度、不写日志。
"""
from __future__ import annotations

import threading
from collections import Counter
from typing import Any, Iterator

import csv
import io

import numpy as np
import pandas as pd

from yafip.core.db import Database, now_iso
from yafip.data.derived import indicators, state
from yafip.data.derived.adjuster import adjust
from yafip.data.derived.aggregate import PERIODS, build_periods
from yafip.data.derived.definitions import ADJ_MODES, DefinitionStore
from yafip.data.derived.errors import DerivedDataError, DerivedNotBuiltError, DerivedParamError
from yafip.data.derived.params import plan_rebuild
from yafip.data.derived.repository import BuiltGroup, DerivedRepository
from yafip.data.market import MARKET_CN_A, require_market, validate_symbol
from yafip.data.staging import commit_lock
from yafip.data.tasks.policy import market_local_date

PROGRESS_START = 5.0
PROGRESS_COMPUTED = 85.0
PROGRESS_WRITTEN = 90.0
LISTED_FAILURES = 10
LISTED_VERSIONS = 20


class DerivedService:
    def __init__(self, db: Database, repo: DerivedRepository, audit=None, *, base_date: str | None = None):
        self.db = db
        self.repo = repo
        self.audit = audit
        self.base_date = base_date  # 重建基准日覆盖（测试用）；None 表示市场本地日期
        self.definitions = DefinitionStore(db, audit)
        # 全市场原始层指纹缓存：market → (签名, {symbol: 指纹})。
        # 逐标的算指纹约 20–40ms/只，全市场一次扫描要数十秒；签名不变时直接复用。
        self._fp_lock = threading.Lock()
        self._fp_cache: dict[str, tuple[tuple, dict[str, str]]] = {}

    # -- 指纹缓存 -----------------------------------------------------------
    def _market_fingerprints(self, market: str, signature: tuple) -> dict[str, str]:
        """全市场原始层指纹（带缓存）：签名不变直接复用上次扫描结果。

        签名 = (bar 行数, 最大交易日, 最近成功日 K 任务完成时间, CONFIG_VERSION)。
        生产环境写原始层必经 bars 任务提交，任务完成时间变化即签名变化；等行数的
        原地修正同样由「任务完成时间变化、行数不变」覆盖。签名由调用方在本次请求
        内算一次传入，避免缓存命中路径还要反复 COUNT 全表。
        """
        with self._fp_lock:
            cached = self._fp_cache.get(market)
            if cached is not None and cached[0] == signature:
                return cached[1]
        symbols = sorted({str(row["symbol"]) for row in self.repo.states(market)})
        fingerprints = {symbol: self.repo.current_fingerprint(market, symbol) for symbol in symbols}
        with self._fp_lock:
            self._fp_cache[market] = (signature, fingerprints)
        return fingerprints

    # -- 重建任务 -----------------------------------------------------------
    def rebuild(self, ctx, params: dict[str, Any]) -> dict:
        plan = plan_rebuild(params)
        ctx.progress(PROGRESS_START, "校验", "检查原始层与参数")
        targets = [
            (
                market,
                list(plan.symbols_for(market) or ())
                if plan.symbols is not None
                else self.repo.symbols_with_bars(market),
            )
            for market in plan.markets
        ]
        total = sum(len(symbols) for _, symbols in targets)
        # 显式指定了市场或标的时，原始行情为空属于错误；scope=all 时没有数据的市场直接跳过
        explicit = plan.scope == "market" or plan.symbols is not None
        done = 0
        floor = PROGRESS_START
        processed: list[str] = []
        skipped: list[str] = []
        rows: Counter[str] = Counter()
        versions: set[str] = set()

        for market, symbols in targets:
            if self.repo.bar_count(market) == 0:
                if explicit:
                    self._fail(ctx, floor, f"{market} 的原始行情为 0 行，请先完成日 K 抓取")
                skipped.append(market)
                continue
            calendar = self.repo.open_dates(market)
            today = self.base_date or market_local_date(market)
            built_at = now_iso()
            groups: list[BuiltGroup] = []
            failures: list[tuple[str, str]] = []
            for symbol in symbols:
                ctx.checkpoint()
                bars, factors, fingerprint = self.repo.read_symbol(market, symbol)
                try:
                    if bars.empty:
                        raise DerivedDataError("没有原始行情")
                    daily = adjust(bars, factors, market=market)
                except DerivedDataError as exc:
                    failures.append((symbol, str(exc)))
                else:
                    for period, frame in build_periods(daily, calendar=calendar, today=today).items():
                        anchor = float(frame["anchor_factor"].iloc[0])
                        version = state.data_version(fingerprint, anchor)
                        versions.add(version)
                        groups.append(BuiltGroup(symbol, period, frame, fingerprint, version, built_at))
                done += 1
                floor = max(floor, self._progress(done, total))
                ctx.progress(floor, "计算派生数据", f"{market} {done}/{total}")
            if failures:
                names = "、".join(symbol for symbol, _ in failures[:LISTED_FAILURES])
                more = "…" if len(failures) > LISTED_FAILURES else ""
                self._fail(ctx, floor, f"{market} 有 {len(failures)} 个标的无法构建（{names}{more}）：{failures[0][1]}")
            # 写入前先把进度落库；写事务内不再更新进度或写日志
            ctx.progress(PROGRESS_WRITTEN, "写入派生数据", f"{market} 写入 {len(groups)} 组")
            written = self.repo.replace(
                market, symbols if plan.symbols is not None else None, groups, lock=commit_lock()
            )
            rows.update(written)
            processed.append(market)
            floor = PROGRESS_WRITTEN

        if not processed:
            self._fail(ctx, floor, "目标范围没有原始行情（bar_daily 为 0 行），请先完成日 K 抓取")
        ctx.progress(100.0, "完成", f"已重建 {done} 个标的")
        return {
            "markets": processed,
            "skipped_markets": skipped,
            "symbols": done,
            "rows": dict(rows),
            "data_version_count": len(versions),
            "data_versions": sorted(versions)[:LISTED_VERSIONS],
        }

    @staticmethod
    def _progress(done: int, total: int) -> float:
        if total <= 0:
            return PROGRESS_COMPUTED
        return PROGRESS_START + (PROGRESS_COMPUTED - PROGRESS_START) * done / total

    @staticmethod
    def _fail(ctx, percent: float, message: str) -> None:
        """先把中文原因写进任务 message，再以异常结束任务（TaskCenter 据此落 FAILED）。"""
        ctx.progress(percent, "失败", message)
        raise DerivedDataError(message)

    # -- 过期检测 -----------------------------------------------------------
    def stale(self, market: str, symbol: str) -> bool:
        """派生数据是否过期：原始层指纹变化，或构建口径（config_version）已升级。"""
        row = self.repo.get_state(market, symbol, "D")
        if row is None:
            raise DerivedNotBuiltError(f"{market} {symbol} 的派生数据尚未构建，请先执行「重建派生数据」")
        return self._is_stale(row, self.repo.current_fingerprint(market, symbol))

    @staticmethod
    def _is_stale(row: dict, current_fingerprint: str) -> bool:
        """单个 (标的, 周期) 的过期判定：指纹不一致或口径版本不一致。"""
        return (
            current_fingerprint != row["raw_fingerprint"]
            or str(row["config_version"] or "") != state.CONFIG_VERSION
        )

    # -- K 线查询 -----------------------------------------------------------
    def kline(
        self,
        market: str,
        symbol: str,
        period: str = "D",
        adj_mode: str = "qfq",
        start: str | None = None,
        end: str | None = None,
        instances: list[dict] | None = None,
        with_stale: bool = True,
    ) -> dict:
        """单标的单周期的派生行情 + 同口径实时指标。指标按当前展示口径的价格序列计算。"""
        market = require_market(str(market))
        symbol = validate_symbol(market, str(symbol))
        if period not in PERIODS:
            raise DerivedParamError("period 只能是 D/W/M/Q/Y")
        if adj_mode not in ADJ_MODES:
            raise DerivedParamError("adj_mode 只能是 raw/qfq/hfq")
        if market != MARKET_CN_A and adj_mode != "raw":
            raise DerivedParamError(f"{market} 没有复权因子，只支持 adj_mode=raw")
        if instances:
            # 结构错误（元素不是对象）先于「是否已构建」返回；单实例语义错误由
            # compute_each 隔离进 indicator_errors，不再让坏实例拖垮整张图
            for instance in instances:
                if not isinstance(instance, dict):
                    raise DerivedParamError("指标实例必须是对象")
        built = self.repo.get_state(market, symbol, "D")
        if built is None:
            raise DerivedNotBuiltError(f"{market} {symbol} 的派生数据尚未构建，请先执行「重建派生数据」")
        # 指标在「截至 end 的完整历史」上算完再按展示区间切片（doc §6.3）：
        # 只加载请求区间会让 MA250 / BOLL / EMA 在区间开头因 warm-up 不足出现成片 null，
        # 导出走同一路径，训练数据的指标列也会缺失。无指标请求则不额外加载预热行。
        warmup = bool(instances)
        rows = self.repo.load_bars(market, symbol, period, None if warmup else start, end)  # 区间内可以没有行
        columns = ("bar_date", "open", "high", "low", "close", "vol", "amount")
        all_items = [self._item(row, adj_mode) for row in rows]
        offset = sum(1 for row in rows if start and row["bar_date"] < start) if warmup else 0
        items = all_items[offset:]
        series: dict[str, Any] = {}
        indicator_errors: list[dict[str, Any]] = []
        if instances:
            exprs = self.definitions.custom_exprs(
                {str(item.get("def_id")) for item in instances if item.get("def_id")}
            )
            frame = pd.DataFrame(
                [{name: item[name] for name in columns} for item in all_items], columns=columns
            )
            series, indicator_errors = indicators.compute_each(instances, frame, exprs=exprs)
            series = self._slice_series(series, offset, len(items))
        return {
            "market": market,
            "symbol": symbol,
            "period": period,
            "adj_mode": adj_mode,
            "data_version": built["data_version"],
            "built_at": built["last_built_at"],
            "stale": with_stale and self._is_stale(built, self.repo.current_fingerprint(market, symbol)),
            "indicator_start": indicators.INDICATOR_START,
            "items": items,
            "indicator_series": series,
            "indicator_errors": indicator_errors,
        }

    @staticmethod
    def _slice_series(series: dict[str, Any], offset: int, length: int) -> dict[str, Any]:
        """把完整历史上算出的指标序列切回展示区间；单输出为 list，多输出为 dict-of-lists。"""
        if offset == 0:
            return series
        return {
            key: value[offset : offset + length]
            if isinstance(value, list)
            else {name: values[offset : offset + length] for name, values in value.items()}
            for key, value in series.items()
        }

    @staticmethod
    def _item(row: dict, adj_mode: str) -> dict:
        names = ("open", "high", "low", "close", "pre_close")
        if adj_mode == "raw":
            prices = [row[f"{name}_raw"] for name in names]
        else:
            # hfq = qfq × 锚点（全周期通用，见 doc §6.1）
            scale = row["anchor_factor"] if adj_mode == "hfq" else 1.0
            prices = [None if row[f"{name}_qfq"] is None else row[f"{name}_qfq"] * scale for name in names]
        open_, high, low, close, pre_close = prices
        change = None if close is None or pre_close is None else close - pre_close
        item = {"bar_date": row["bar_date"]}
        for name, value in zip(("open", "high", "low", "close", "pre_close"), prices):
            item[name] = _num(value)
        item.update(
            change=_num(change),
            pct_chg=_num(row["pct_chg"]),
            vol=_num(row["vol"]),
            amount=_num(row["amount"]),
            is_partial=int(row["is_partial"] or 0),
            adj_factor=_num(row["adj_factor"]),
        )
        return item

    # -- 构建状态 -----------------------------------------------------------
    def state_summary(self, market: str) -> dict:
        """按周期聚合的构建摘要。过期统计先用市场级信号快速判断，必要时再逐标的计算指纹。"""
        market = require_market(str(market))
        totals = self.repo.state_totals(market)
        raw = self.repo.raw_totals(market)
        daily = totals.get("D")
        # 口径过期：构建时的 config_version 与当前代码不一致（指纹组成或公式升级）。
        # 此时新旧指纹不可比，无需逐标的扫描即可判定过期，避免全市场指纹计算。
        stale_by_config = any(int(item["config_stale"]) > 0 for item in totals.values())
        stale_symbols: set[str] = set()
        unbuilt = 0
        if stale_by_config:
            rows = [row for row in self.repo.states(market) if row["period"] == "D"]
            unbuilt = len(set(self.repo.symbols_with_bars(market)) - {str(row["symbol"]) for row in rows})
        elif daily:
            # 快速路径：行数与最大日期同构建时一致，且构建之后没有成功的日 K 任务。
            # 不满足时逐标的对比指纹（能识别等行数的覆盖修正），扫描结果按签名缓存。
            latest_task = self.repo.latest_bars_task_finished(market)
            fresh = (
                daily["rows"] == raw["rows"]
                and daily["built_through"] == raw["max_date"]
                and bool(daily["first_built_at"])
                and (not latest_task or latest_task < daily["first_built_at"])
            )
            if not fresh:
                rows = [row for row in self.repo.states(market) if row["period"] == "D"]
                fingerprints = self._market_fingerprints(
                    market, (raw["rows"], raw["max_date"], latest_task, state.CONFIG_VERSION)
                )
                stale_symbols = {
                    str(row["symbol"])
                    for row in rows
                    if fingerprints.get(str(row["symbol"])) != row["raw_fingerprint"]
                }
                unbuilt = len(set(self.repo.symbols_with_bars(market)) - {str(row["symbol"]) for row in rows})
        periods = {}
        for period in PERIODS:
            item = totals.get(period)
            if stale_by_config:
                stale_count = int(item["config_stale"]) if item else 0
            else:
                stale_count = len(stale_symbols) if item else 0
            periods[period] = {
                "symbols": item["symbols"] if item else 0,
                "rows": item["rows"] if item else 0,
                "stale": stale_count,
                "unbuilt": unbuilt,
                "last_built_at": item["last_built_at"] if item else "",
                "built_through": item["built_through"] if item else "",
                "data_version": item["data_version"] if item else None,
            }
        return {
            "market": market,
            "raw_rows": raw["rows"],
            "raw_max_date": raw["max_date"],
            "built": bool(daily),
            "stale": stale_by_config or bool(stale_symbols),
            "unbuilt": unbuilt,
            "periods": periods,
        }

    def state_detail(self, market: str, period: str | None = None, page: int = 1, page_size: int = 50) -> tuple[list[dict], int]:
        """逐标的逐周期的构建明细（分页），每行带过期标记。"""
        market = require_market(str(market))
        rows = [row for row in self.repo.states(market) if not period or row["period"] == period]
        page = max(1, page)
        page_size = max(1, min(200, page_size))
        fingerprints: dict[str, str] = {}
        items = []
        for row in rows[(page - 1) * page_size : page * page_size]:
            symbol = str(row["symbol"])
            if symbol not in fingerprints:
                fingerprints[symbol] = self.repo.current_fingerprint(market, symbol)
            item = {
                key: row[key]
                for key in ("market", "symbol", "period", "built_through", "row_count", "status", "last_built_at", "data_version", "error")
            }
            item["stale"] = self._is_stale(row, fingerprints[symbol])
            items.append(item)
        return items, len(rows)

    # -- CSV 导出 -----------------------------------------------------------
    def export_plan(
        self,
        market: str,
        symbols: list[str] | None,
        period: str,
        adj_mode: str,
        start: str,
        end: str,
        instances: list[dict],
        max_rows: int,
    ) -> dict:
        """导出前校验（标的池、是否已构建、行数上限）。必须在开始流式输出前完成。"""
        market = require_market(str(market))
        if period not in PERIODS:
            raise DerivedParamError("period 只能是 D/W/M/Q/Y")
        if adj_mode not in ADJ_MODES:
            raise DerivedParamError("adj_mode 只能是 raw/qfq/hfq")
        if market != MARKET_CN_A and adj_mode != "raw":
            raise DerivedParamError(f"{market} 没有复权因子，只支持 adj_mode=raw")
        pool = [validate_symbol(market, item) for item in symbols] if symbols else self.repo.whitelist_symbols(market)
        if not pool:
            raise DerivedParamError(f"{market} 的白名单为空，请先维护白名单或指定 symbols")
        missing = [symbol for symbol in pool if self.repo.get_state(market, symbol, "D") is None]
        if missing:
            names = "、".join(missing[:LISTED_FAILURES])
            raise DerivedNotBuiltError(f"{market} 有 {len(missing)} 个标的尚未构建派生数据（{names}），请先执行「重建派生数据」")
        total = 0
        for index in range(0, len(pool), EXPORT_CHUNK):
            total += self.repo.count_bars(market, period, start, end, pool[index : index + EXPORT_CHUNK])
        if total > max_rows:
            raise DerivedParamError(f"导出行数 {total} 超过上限 {max_rows}，请缩小标的范围或时间区间")
        columns = indicators.instance_columns(instances)
        indicators.validate_semantics(instances)  # MACD fast<slow 等参数间约束，流式开始前拦截
        # 自定义定义必须在开始流式响应前解析完：否则 StreamingResponse 已发出
        # 200 和表头后才抛错，客户端只能拿到截断的 CSV。
        custom_ids: set[str] = set()
        for item in instances:
            if str(item.get("kind") or "").upper() == "CUSTOM":
                def_id = str(item.get("def_id") or "").strip()
                if not def_id:
                    raise DerivedParamError("自定义指标实例缺少 def_id")
                custom_ids.add(def_id)
        if custom_ids:
            missing = sorted(custom_ids - set(self.definitions.custom_exprs(custom_ids)))
            if missing:
                raise DerivedParamError(f"自定义指标不存在或已停用：{'、'.join(missing)}")
        return {
            "market": market, "pool": pool, "period": period, "adj_mode": adj_mode,
            "start": start, "end": end, "instances": instances, "columns": columns,
        }

    def export_rows(self, plan: dict) -> Iterator[str]:
        """逐标的生成 CSV 文本块；先给表头，再按标的流式输出，不在内存里拼完整文件。"""
        market, period, adj_mode = plan["market"], plan["period"], plan["adj_mode"]
        columns = plan["columns"]
        header = [*EXPORT_COLUMNS, *(key if sub is None else f"{key}.{sub}" for key, sub in columns)]

        def render(row: list) -> str:
            buffer = io.StringIO()
            csv.writer(buffer).writerow(row)
            return buffer.getvalue()

        yield "\ufeff" + render(header)  # UTF-8 BOM：便于 Excel 直接识别中文
        for symbol in plan["pool"]:
            payload = self.kline(
                market, symbol, period, adj_mode, plan["start"], plan["end"], plan["instances"], with_stale=False
            )
            if payload["indicator_errors"]:
                # 防御：export_plan 已严格预检，正常不会走到；一旦发生宁可不输出脏 CSV
                raise DerivedParamError(f"{symbol} 的指标在导出时计算失败，请检查指标参数")
            series = payload["indicator_series"]
            anchor = self.repo.get_state(market, symbol, "D")["anchor_factor"]
            for index, item in enumerate(payload["items"]):
                row = [
                    market, symbol, period, adj_mode, item["bar_date"],
                    item["open"], item["high"], item["low"], item["close"], item["pre_close"],
                    item["vol"], item["amount"], item["pct_chg"], payload["data_version"], anchor,
                ]
                for key, sub in columns:
                    values = series[key] if sub is None else series[key][sub]
                    row.append(values[index])
                yield render(row)


EXPORT_COLUMNS: tuple[str, ...] = (
    "market", "symbol", "period", "adj_mode", "bar_date", "open", "high", "low", "close",
    "pre_close", "vol", "amount", "pct_chg", "data_version", "anchor_factor",
)
EXPORT_CHUNK = 500  # 标的池分块查询，避免超出 SQLite 的绑定变量上限
EXPORT_MAX_ROWS = 2_000_000


def _num(value) -> float | None:
    """SQLite 行里的空值与 NaN 统一成 null（NaN 不进 JSON）。"""
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    return float(value)
