"""抓取编排：水位增量 + staging 三段式入库。

- 原子单元 = 一个交易日；网络 IO 在事务外，入库经 staging（CSV + manifest）；
- 增量水位 = sync_state.last_trade_date（整次无失败才推进；range/full/repair 不动水位）；
- 重跑复用：已 applied/validated 的 staging 文件直接跳过，不重复请求数据源；
- 失败明细留在 task.result.failed_units，下次增量从原水位重扫（幂等 upsert）。
"""
from __future__ import annotations

import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from yafip.config import ConfigService
from yafip.core.db import Database
from yafip.data import calendar
from yafip.data.base import (
    DataSource,
    FatalDataSourceError,
)
from yafip.data.market import MARKET_CN_A, MarketError, normalize_symbol, require_market
from yafip.data.repository import Repository
from yafip.data.staging import (
    DATASET_BARS,
    KIND_ADJ,
    KIND_BARS,
    StagingStore,
)
from yafip.data.tasks import market_units, resolve_adj_policy
from yafip.data.tasks.policy import market_closed, market_local_date
from yafip.data.whitelist import WhitelistError, WhitelistService

MODES = {"full", "incremental", "range", "repair"}
MAX_FAILED_DETAIL = 100
# symbol-centric 源（fetch_unit="symbol"）按标的分批取窗口数据：
# 每批标的数——批间 checkpoint 保证取消响应，批大小控制单次内存峰值。
SYMBOL_WINDOW_BATCH = 50
# 连续同因失败断路器：白名单含源不覆盖标的且无水位时，逐日失败会扫完整窗
# （CN_A 约 5600 次请求）才 FAILED；连续 N 天同一签名即提前终止。
FAIL_FAST_CONSECUTIVE = 3
# 分段提交阈值：fetcher 每累积这么多单元（约 500 交易日 × bars+adj）提交一段。
# 单批 manifest 规模被封顶 → 逐单元重写 manifest 的总成本从 O(N²) 降为 O(N)，
# 单次写事务时长也封顶在秒级；中断时已提交段已落库，重跑按 applied 跳过。
CHUNK_COMMIT_UNITS = 1000


class FetchParamError(ValueError):
    code = "4001"


class Fetcher:
    def __init__(
        self,
        db: Database,
        repo: Repository,
        config: ConfigService,
        source: DataSource,
        whitelist: WhitelistService,
        staging: StagingStore,
    ):
        self.db = db
        self.repo = repo
        self.config = config
        self.source = source
        self.whitelist = whitelist
        self.staging = staging

    # ======================================================================
    # 入口
    # ======================================================================
    def run(self, ctx, params: dict[str, Any]) -> dict:
        started = time.monotonic()
        market = require_market(str(params.get("market") or MARKET_CN_A))
        mode = str(params.get("mode") or "incremental").lower()
        if mode not in MODES:
            raise FetchParamError(f"未知抓取模式：{mode}")

        today = date.today().isoformat()
        explicit = {normalize_symbol(market, str(c)) for c in (params.get("symbols") or []) if str(c).strip()}

        if explicit:
            codes = explicit
            if mode == "incremental":
                ctx.log("WARN", "增量任务带指定 symbols：仅抓取这些标的，且不推进整市场水位（其余白名单成员这段历史仍需覆盖）")
        else:
            codes = self.whitelist.state(market)
            if not codes:
                raise WhitelistError(
                    f"{market} 白名单为空：请先在「白名单管理」添加标的或运行白名单任务"
                )

        start, end, dates = self._plan(ctx, market, mode, params, today, codes)

        # 任务上下文（单元 manifest 记录真实 task_type/executor，复用按此隔离）
        task_type = "bars.incremental" if mode == "incremental" else "bars.range"
        executor_name = str(params.get("executor") or f"{self.source.name}.{task_type}")

        # 重跑复用（仅 incremental）：三分支——
        #   两 kind 均 applied → 跳过（已落库）；
        #   两 kind 在（含 validated）→ 不重抓，validated 单元文件加入提交批次；
        #   覆盖不全 → 重抓。range/full/repair 是显式覆盖，一律重新抓取。
        reused_days = 0
        reuse_commit: list[tuple[Any, str]] = []
        fetch_dates = dates
        if mode == "incremental":
            units = self.staging.reusable_units(
                DATASET_BARS, market,
                kinds=(KIND_BARS, KIND_ADJ),
                task_type=task_type, executor=executor_name, symbols=codes,
            )
            by_date: dict[str, dict[str, dict]] = {}
            for u in units:
                # 同一 (日期, kind) 可能有多个批次：优先用已落库的 applied 单元，
                # 避免随机按 batch_id 选到旧的 validated 半成品。
                current = by_date.setdefault(u["unit_key"], {}).get(u["kind"])
                if current is None or (current["status"] != "applied" and u["status"] == "applied"):
                    by_date[u["unit_key"]][u["kind"]] = u
            fetch_dates = []
            for d in dates:
                covered = by_date.get(d, {})
                if len(covered) >= 2 and all(u["status"] == "applied" for u in covered.values()):
                    reused_days += 1
                    continue
                if len(covered) >= 2:
                    # 复用文件（validated → 提交；applied → 已落库不用动）
                    for u in covered.values():
                        if u["status"] == "validated":
                            reuse_commit.append((Path(u["path"]), u["kind"]))
                    continue
                fetch_dates.append(d)

        ctx.log(
            "INFO",
            f"抓取开始：{market} {mode}，{len(fetch_dates)} 个交易日（复用跳过 {reused_days}，复用提交 {len(reuse_commit)}），标的 {len(codes)}",
        )
        if not fetch_dates and not reuse_commit:
            # 全复用（整窗口已 applied）：增量水位仍应推进到窗口最后开市日；
            # 但指定标的的部分抓取不推进整市场水位（其余白名单成员这段历史仍需覆盖）
            watermark_advanced = False
            density_ok = True
            if mode == "incremental" and not explicit and dates:
                density_ok = self._watermark_density_ok(ctx, market, start, end, dates)
                if density_ok:
                    self.repo.set_sync_state(market, dates[-1], status="ok")
                    watermark_advanced = True
            ctx.progress(100, "完成", f"无需抓取（复用 {reused_days} 天）")
            return self._result(
                start, end, market, mode, 0, 0, 0, 0, 0, 0, reused_days, [], [],
                watermark_advanced, started,
                message=None if density_ok else "日历疑似空洞，水位未推进，请检查交易日历后重跑",
            )

        chunk_no = 1
        batch_id = f"{ctx.task_id}-c{chunk_no:02d}"  # 分段提交：每段独立 batch（见 CHUNK_COMMIT_UNITS）
        committed = 0
        pending_units: list[tuple[Any, str]] = []
        done = failed = 0
        rows_daily = rows_adj = filtered = 0
        failed_units: list[dict] = []
        total_symbol_failed: dict[str, str] = {}  # symbol → 最近一次失败原因
        total = len(fetch_dates)

        def _flush_if_full() -> None:
            """累积单元达到阈值即提交一段，并轮换下一段的 batch_id。"""
            nonlocal chunk_no, batch_id, committed
            if len(pending_units) + len(reuse_commit) < CHUNK_COMMIT_UNITS:
                return
            committed += self._flush_chunk(ctx, market, pending_units, reuse_commit, chunk_no)
            chunk_no += 1
            batch_id = f"{ctx.task_id}-c{chunk_no:02d}"

        symbol_centric = getattr(self.source, "fetch_unit", "date") == "symbol"
        # ETF 历史回填：date 源（tushare）在 range + 显式指定且全为 ETF 时也走按标的取数
        etf_backfill = (
            mode == "range" and bool(explicit) and not symbol_centric
            and self._use_etf_backfill(ctx, market, codes)
        )
        if symbol_centric or etf_backfill:
            # 按标的取数（symbol-centric 源恒走；tushare 的 ETF 回填按上面条件走）：
            # 按标的分批拉窗口数据一次，内存中按日切分后走与 date 源相同的写单元/校验路径。
            # 请求数从「窗口天数 × 标的数」降为「标的数」。
            any_window_rows = False
            # 各标的批回填范围的起点（ETF 回填按上市日收窄；全部落空的分支按它计失败日）
            scope_starts: list[str] = []
            # fetch_dates 为空（全部日期待复用提交）时不发窗口请求：复用提交不需要新数据
            code_chunks = range(0, len(sorted(codes)), SYMBOL_WINDOW_BATCH) if fetch_dates else range(0)
            for offset in code_chunks:
                ctx.checkpoint()
                chunk = sorted(codes)[offset : offset + SYMBOL_WINDOW_BATCH]
                if etf_backfill:
                    window_daily, adj_by_date, chunk_failed, chunk_start = self._etf_window(
                        ctx, market, chunk, start, end
                    )
                    scope_starts.append(chunk_start)
                else:
                    window_daily = self.source.get_daily_window(market, chunk, start, end)
                    adj_by_date, chunk_start = None, start
                    scope_starts.append(chunk_start)
                    chunk_failed = list((window_daily.attrs or {}).get("failed_symbols") or [])
                for f in chunk_failed:
                    total_symbol_failed[f["symbol"]] = f["error"]
                if chunk_failed:
                    ctx.log(
                        "ERROR",
                        "部分标的失败（已跳过，不阻断整窗）："
                        + "; ".join(f"{f['symbol']}（{f['error']}）" for f in chunk_failed),
                    )
                if window_daily is None or window_daily.empty:
                    continue
                any_window_rows = True
                by_date: dict[str, pd.DataFrame] = {}
                for day, group in window_daily.groupby("trade_date"):
                    by_date[str(day)] = group
                # ETF 回填只处理上市以后的交易日：上市前的日子不属于本次回填范围，不计失败
                for trade_date in (day for day in fetch_dates if day >= chunk_start):
                    daily = by_date.get(trade_date)
                    if daily is None or daily.empty:
                        # 该日批内无任何数据：与 date 源的空结果一致按失败处理
                        failed += 1
                        if len(failed_units) < MAX_FAILED_DETAIL:
                            failed_units.append(
                                {"trade_date": trade_date, "error": "窗口数据中无该交易日（未发布或源缺失）"}
                            )
                        continue
                    # 单元文件路径 = batch 目录/日期/kind。目录名 = 当前提交段的 batch_id + 标的批序号：
                    # - 每个单元都重新取 batch_id，跟着 _flush_if_full 轮换，单批 manifest 规模才会被封顶
                    #   （在批开头算一次的话，上万单元会堆进同一目录，每写一个单元都重写整份 manifest）；
                    # - 带标的批序号，多个标的批才不会覆盖彼此同日的单元文件（窗口不足一个提交段时
                    #   batch 不轮换，否则前几批标的的数据会静默丢失而任务照常成功）。
                    chunk_batch_id = f"{batch_id}-w{offset // SYMBOL_WINDOW_BATCH:02d}"
                    outcome, unit_list, n_daily, n_adj, n_filtered, error, _ = self._write_and_validate_unit(
                        ctx, market, trade_date, codes, chunk_batch_id, task_type, executor_name,
                        daily, None, chunk_failed, adj_by_date=adj_by_date,
                    )
                    if outcome == "done":
                        done += 1
                        rows_daily += n_daily
                        rows_adj += n_adj
                        filtered += n_filtered
                        pending_units.extend(unit_list)
                    else:
                        failed += 1
                        if len(failed_units) < MAX_FAILED_DETAIL:
                            failed_units.append({"trade_date": trade_date, "error": error})
                        ctx.log("ERROR", f"{trade_date} 写入失败：{error}")
                    _flush_if_full()
                    if (done + failed) % 20 == 0 or done + failed == total:
                        ctx.progress(
                            20 + 65 * (done + failed) / total,
                            f"入库 {trade_date}",
                            f"完成 {done} / 失败 {failed}",
                        )
            if not any_window_rows and fetch_dates:
                # 全部标的失败/源不可用：与 date 源语义对齐——回填范围内的每天判失败，
                # 不推水位（否则空窗口成功会越过未抓取区间）
                for trade_date in (
                    day for day in fetch_dates
                    if any(day >= scope for scope in scope_starts)
                ):
                    failed += 1
                    if len(failed_units) < MAX_FAILED_DETAIL:
                        failed_units.append(
                            {"trade_date": trade_date, "error": "窗口数据为空（全部标的失败或源不可用）"}
                        )
                ctx.log("ERROR", f"窗口 {start}~{end} 无任何数据（{len(total_symbol_failed)} 个标的失败）")
        else:
            consecutive_fail_sig: str | None = None
            consecutive_fail_count = 0
            for index, trade_date in enumerate(fetch_dates):
                ctx.checkpoint()
                outcome, unit_list, n_daily, n_adj, n_filtered, error, symbol_failed = self._process_unit(
                    ctx, market, trade_date, codes, batch_id, task_type, executor_name
                )
                if symbol_failed:
                    # akshare 单标的失败：不阻断整日，但必须写进任务日志与结果（否则缺失静默永久化）
                    ctx.log(
                        "ERROR",
                        f"{trade_date} 部分失败 {len(symbol_failed)} 个标的："
                        + "; ".join(f"{f['symbol']}（{f['error']}）" for f in symbol_failed),
                    )
                    for f in symbol_failed:
                        total_symbol_failed[f["symbol"]] = f["error"]
                if outcome == "done":
                    done += 1
                    rows_daily += n_daily
                    rows_adj += n_adj
                    filtered += n_filtered
                    pending_units.extend(unit_list)
                    consecutive_fail_sig = None
                    consecutive_fail_count = 0
                else:
                    failed += 1
                    # 失败路径不带可提交单元：adj 失败已把 bars 标 failed（整日回退），
                    # 本次零入库、不推水位；下次增量从原水位重扫重抓整日
                    if len(failed_units) < MAX_FAILED_DETAIL:
                        failed_units.append({"trade_date": trade_date, "error": error})
                    ctx.log("ERROR", f"{trade_date} 抓取失败：{error}")
                    # 断路器：白名单含源不覆盖标的 + 无水位时，逐日失败会扫完整窗才 FAILED
                    signature = "zero-hit" if "0 命中目标集合" in (error or "") else (error or "")[:40]
                    if signature == consecutive_fail_sig:
                        consecutive_fail_count += 1
                    else:
                        consecutive_fail_sig = signature
                        consecutive_fail_count = 1
                    if consecutive_fail_count >= FAIL_FAST_CONSECUTIVE:
                        raise FetchParamError(
                            f"连续 {consecutive_fail_count} 个交易日因同一原因失败，已提前终止（最后错误：{error}）。"
                            "请检查白名单与数据源覆盖：缺元数据请先运行 meta.sync_all；"
                            "源不覆盖的标的请从白名单移除后重跑"
                        )
                _flush_if_full()

                if index % 20 == 0 or index == total - 1:
                    ctx.progress(
                        20 + 65 * (index + 1) / total,
                        f"抓取 {trade_date}",
                        f"完成 {done} / 失败 {failed}",
                    )
                    ctx.log("INFO", f"进度 {index + 1}/{total}：{trade_date}，完成 {done}，失败 {failed}")

        # 收尾提交：不足一段的剩余单元（新抓 + 复用 validated，跨 batch）
        all_units = pending_units + reuse_commit
        ctx.progress(90, "提交入库", f"{len(all_units)} 个单元")
        committed += self._flush_chunk(ctx, market, pending_units, reuse_commit, chunk_no)

        watermark_advanced = False
        density_ok = True
        if mode == "incremental" and not explicit and not failed_units and dates:
            # 推进到规划窗口最后一个开市日（含重跑复用的日期）；
            # 指定标的的部分抓取不推进整市场水位。
            # 密度守卫兜底：日历有洞时清单本身不完整，数据照常提交但水位不推进。
            density_ok = self._watermark_density_ok(ctx, market, start, end, dates)
            if density_ok:
                self.repo.set_sync_state(market, dates[-1], status="ok")
                watermark_advanced = True

        ctx.progress(100, "完成", f"完成 {done}，失败 {failed}，提交 {committed} 个单元")
        failed_symbols = (
            [{"symbol": symbol, "error": err} for symbol, err in total_symbol_failed.items()]
            if total_symbol_failed else []
        )
        return self._result(
            start, end, market, mode, done, failed, rows_daily, rows_adj, filtered,
            committed, reused_days, failed_units, failed_symbols, watermark_advanced, started,
            message=None if density_ok else "日历疑似空洞，水位未推进，请检查交易日历后重跑",
        )

    def _flush_chunk(
        self,
        ctx,
        market: str,
        pending_units: list[tuple[Any, str]],
        reuse_commit: list[tuple[Any, str]],
        chunk_no: int,
    ) -> int:
        """提交当前累积段（新抓单元 + 复用 validated 单元，跨 batch），并清空待提交列表。

        分段提交把单批 manifest 规模封顶在 CHUNK_COMMIT_UNITS（总成本 O(N²)→O(N)），
        同时把单次写事务时长封顶在秒级；每段 COMMIT 成功后才标 applied（I-18），
        中断时已提交段已落库，重跑按 applied 跳过、未提交段按 validated 复用。
        """
        units = pending_units + reuse_commit
        if not units:
            return 0
        ctx.checkpoint()
        adj_type, _fallback = resolve_adj_policy(market)
        currency, vol_unit, amount_unit = market_units(market)
        count = self.staging.commit_units(
            DATASET_BARS, market, units,
            source=self.source.name,
            adj_policy=(adj_type, None),
            currency=currency, vol_unit=vol_unit, amount_unit=amount_unit,
        )
        ctx.log("INFO", f"分段提交入库：{count} 个单元（第 {chunk_no} 段）")
        pending_units.clear()
        reuse_commit.clear()
        return count

    def _watermark_density_ok(self, ctx, market: str, start: str, end: str, dates: list[str]) -> bool:
        """清单密度 sanity：跨年窗口内交易日数不应低于 150/年。

        用 dates 自身首尾（实际清单跨度）而非规划 start/end：增量的规划起点会回退到
        data.start_date（2003-12-01），用它算跨度会把正常短清单误判成空洞。
        span < 1 年（日常增量）直接放行；三大市场常年 200+/年，150 为保守下限。
        """
        if len(dates) < 2:
            return True
        span_days = (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days
        span_years = span_days / 365.25
        if span_years < 1:
            return True
        lower = span_years * 150
        if len(dates) >= lower:
            return True
        ctx.log(
            "ERROR",
            f"日历疑似空洞：{market} {dates[0]}~{dates[-1]} 跨度 {span_years:.1f} 年"
            f"仅 {len(dates)} 个交易日（下限 {lower:.0f}），水位不推进",
        )
        return False

    def _result(
        self, start, end, market, mode, done, failed, rows_daily, rows_adj, filtered,
        committed, reused_days, failed_units, failed_symbols, watermark_advanced, started,
        message: str | None = None,
    ) -> dict:
        result = {
            "market": market,
            "mode": mode,
            "start": start,
            "end": end,
            "dates_total": done + failed + reused_days,
            "dates_done": done,
            "dates_failed": failed,
            "dates_reused": reused_days,
            "rows_daily": rows_daily,
            "rows_adj": rows_adj,
            "filtered_rows": filtered,
            "units_committed": committed,
            "failed_units": failed_units,
            "watermark_advanced": watermark_advanced,
            "elapsed_sec": round(time.monotonic() - started, 1),
        }
        if failed_symbols:
            # 部分标的失败（如 akshare 单标的接口异常）：任务详情可见，缺失需 range/repair 补缺
            result["failed_symbols"] = failed_symbols
        if message is not None:
            result["message"] = message
        elif not failed_units:
            result["message"] = "抓取完成"
        return result

    # ======================================================================
    # 规划
    # ======================================================================
    def _plan(
        self,
        ctx,
        market: str,
        mode: str,
        params: dict,
        today: str,
        codes: set[str],
    ) -> tuple[str, str, list[str]]:
        start_date = self.config.get_str("data.start_date", "2003-12-01")

        if mode == "incremental":
            watermark = self.repo.sync_state_watermark(market)
            start = watermark or start_date
            if watermark:
                start = (date.fromisoformat(start) + timedelta(days=1)).isoformat()
            else:
                # 无水位即尝试按上市日期收窄起点（不要求原始层为空：先 range 补过
                # 部分历史再跑增量的场景同样适用）。否则 2003 年起上市前的每个交易日
                # 都会“源有数据但 0 命中”，既拖慢首次抓取也会被误判失败。
                list_dates = self.repo.instrument_list_dates(market, codes)
                if codes and all(list_dates.get(code) for code in codes):
                    earliest = min(str(list_dates[code]) for code in codes)
                    if earliest > start:
                        ctx.log("INFO", f"按上市日期收窄增量起点：{start} → {earliest}")
                        start = earliest
            # 增量上限 = 市场本地“今天”：US 交易日相对服务器日期有偏移，不能用服务器 today-1
            # 推导（会把正在交易的美股日期当作已收盘）。已收盘纳入今天；未收盘截止到市场本地
            # 昨日，最终由 latest_open_date 收敛到最近一个已收盘的开市日。
            end = market_local_date(market)
            if not market_closed(market):
                end = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
                ctx.log("INFO", "市场尚未收盘，增量截止到市场本地昨日（避免盘中快照入库）")
        elif mode == "range":
            if not params.get("start") or not params.get("end"):
                raise FetchParamError("range 模式必须提供 start 与 end")
            start = str(params["start"])[:10]
            end = str(params["end"])[:10]
        elif mode == "repair":
            end = str(params.get("end") or today)[:10]
            default_start = (date.fromisoformat(today) - timedelta(days=90)).isoformat()
            start = str(params.get("start") or default_start)[:10]
        else:  # full
            start = str(params.get("start") or start_date)[:10]
            end = str(params.get("end") or today)[:10]

        if start > end:
            if mode == "incremental":
                ctx.log("INFO", f"增量水位已是最新（{start} > {end}），无新交易日")
                return start, end, []
            raise FetchParamError(f"开始日期晚于结束日期：{start} > {end}")

        self._ensure_calendar(ctx, market, min(start, start_date), max(end, today))

        if mode == "repair" and params.get("dates"):
            return start, end, sorted({str(d)[:10] for d in params["dates"] if str(d).strip()})

        latest = self.repo.latest_open_date(market, end)
        if latest is None or start > latest:
            # 空窗口留痕：区分「休市/周末无交易日」与「日历未覆盖该区间」，不要只留一句“完成”
            ctx.log(
                "INFO",
                f"计划窗口 {start} ~ {end} 内无开市日，本次无可抓取交易日"
                f"（最新已知开市日：{latest or '无'}）",
            )
            return start, end, []
        return start, end, self.repo.open_dates(market, start, latest)

    # ======================================================================
    # ETF 历史回填（range + 显式指定且全为 ETF）
    # ======================================================================
    def _use_etf_backfill(self, ctx, market: str, codes: set[str]) -> bool:
        """指定标的是否全为元数据里的 ETF（I-26：只认 instrument.asset_type，不看代码前缀）。

        不满足就走逐日请求：13 年历史要六千多次，按标的取只要一百多次。
        """
        types = self.repo.asset_types(market, codes)
        unknown = sorted(code for code in codes if code not in types)
        if unknown:
            listed = "、".join(unknown[:5])
            more = "…" if len(unknown) > 5 else ""
            ctx.log(
                "WARN",
                f"{len(unknown)} 个指定标的不在元数据中（{listed}{more}）："
                "不会取到它们的行情，请先运行「元数据全量同步」",
            )
        return bool(codes) and not unknown and all(value == "ETF" for value in types.values())

    def _etf_window(
        self, ctx, market: str, chunk: list[str], start: str, end: str
    ) -> tuple[Any, dict[str, pd.DataFrame] | None, list[dict], str]:
        """ETF 回填的一个标的批：行情与因子都按标的取窗口，不回落到逐日全市场请求。

        - 请求起点收窄到批内最早上市日，上市前的交易日不属于本次回填范围；
        - 行情或因子任一失败的标的整体剔除：不落半截历史，也不落没有因子的行情
          （经 failed_symbols 进任务结果，对该标的重跑即可补齐）；
        - 有效起点按成功标的再收窄一次：失败标的的上市日之前/之后的空日不算失败。
        """
        list_dates = self.repo.instrument_list_dates(market, chunk)

        def earliest(symbols: list[str]) -> str:
            starts = [list_dates.get(code) or start for code in symbols]
            return max(start, min(starts)) if starts else start

        window_start = earliest(chunk)
        if window_start > start:
            ctx.log("INFO", f"按上市日期收窄回填起点：{start} → {window_start}（{len(chunk)} 只 ETF）")
        window_daily = self.source.get_daily_window(market, chunk, window_start, end)
        failed = list((window_daily.attrs or {}).get("failed_symbols") or [])
        adj_by_date: dict[str, pd.DataFrame] | None = None
        adj_type, _fallback = resolve_adj_policy(market)
        if adj_type != "NONE":
            pending = sorted(set(chunk) - {f["symbol"] for f in failed})
            window_adj = None
            if pending:
                window_adj = self.source.get_adj_window(market, pending, window_start, end)
                failed += list((window_adj.attrs or {}).get("failed_symbols") or [])
            bad = {f["symbol"] for f in failed}
            if bad:
                # 因子取失败的标的，行情也不能入库：没有因子的日 K 前复权会出错
                window_daily = window_daily[~window_daily["ts_code"].isin(bad)]
                if window_adj is not None and not window_adj.empty:
                    window_adj = window_adj[~window_adj["ts_code"].isin(bad)]
            if window_adj is not None and not window_adj.empty:
                adj_by_date = {str(day): group for day, group in window_adj.groupby("trade_date")}
        good = sorted(set(chunk) - {f["symbol"] for f in failed})
        chunk_start = earliest(good) if good else window_start
        return window_daily, adj_by_date, failed, chunk_start

    # ======================================================================
    # 单元
    # ======================================================================
    def _process_unit(
        self,
        ctx,
        market: str,
        trade_date: str,
        codes: set[str],
        batch_id: str,
        task_type: str,
        executor_name: str,
    ) -> tuple[str, list[tuple[Any, str]], int, int, int, str | None, list[dict]]:
        """date 源的日单元：取数（网络 IO）→ 写单元 + 校验。"""
        ctx.checkpoint()
        try:
            daily = self.source.get_daily(market, trade_date, symbols=sorted(codes))
        except FatalDataSourceError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单元失败不阻断整体
            return "failed", [], 0, 0, 0, f"{type(exc).__name__}: {exc}", []
        return self._write_and_validate_unit(
            ctx, market, trade_date, codes, batch_id, task_type, executor_name, daily
        )

    def _write_and_validate_unit(
        self,
        ctx,
        market: str,
        trade_date: str,
        codes: set[str],
        batch_id: str,
        task_type: str,
        executor_name: str,
        daily: Any,
        pre_mapped: list | None = None,
        pre_failed: list[dict] | None = None,
        adj_by_date: dict[str, pd.DataFrame] | None = None,
    ) -> tuple[str, list[tuple[Any, str]], int, int, int, str | None, list[dict]]:
        """写单元 + 校验 + adj（纯本地，无网络 IO）；date/symbol 两条抓取路径共用。

        pre_mapped/pre_failed：symbol-centric 路径预先映射过滤/收集的失败清单；
        date 路径传空，由本方法内部完成映射与失败读取。
        adj_by_date：按标的路径里随行情一起取回、已按日切分的因子（交易日 → 帧）。
        传了它就不再发按日全市场请求——窗口里没有该日的因子即整日回退。
        """
        # akshare 等源把单标的失败挂在结果 attrs 上（部分成功）；读取后透传到任务结果
        symbol_failed = pre_failed if pre_failed is not None else list(
            (daily.attrs or {}).get("failed_symbols") or []
        )

        if daily is None or daily.empty:
            # 全部标的失败 → 空结果：按“当日失败”处理，不产生 failed_symbols（日级语义已覆盖）
            return "failed", [], 0, 0, 0, "daily 返回空结果（当日数据未发布或接口不可用）", []

        if pre_mapped is not None:
            daily_mapped, n_filtered = pre_mapped, 0
        else:
            daily_mapped, n_filtered = self._map_filter(daily, market, codes)
        if daily_mapped is None or daily_mapped.empty:
            # 源有数据但 0 命中目标集合：分两种情况——
            # 1) 目标标的均已知（instrument 存在或历史落过行情）：上市前/停牌/退市等
            #    合法无成交，按“当日无数据”跳过，水位可正常推进；
            # 2) 存在源不覆盖的标的（如 symbol 格式错误）：报错，避免静默永久跳过。
            unknown = sorted(set(codes) - self.repo.known_symbols(market, codes))
            if not unknown:
                ctx.log(
                    "WARN",
                    f"{trade_date} 源返回 {len(daily)} 行但目标标的均无成交"
                    "（上市前/停牌/退市等），按无数据处理",
                )
                return "done", [], 0, 0, n_filtered, None, symbol_failed
            listed = "、".join(unknown[:5])
            more = "…" if len(unknown) > 5 else ""
            return (
                "failed", [], 0, 0, n_filtered,
                f"源返回 {len(daily)} 行但 0 命中目标集合（{len(codes)} 个标的），"
                f"以下 {len(unknown)} 个标的源侧无记录：{listed}{more}。"
                "请检查 symbol 格式与源覆盖（白名单含源不覆盖标的时增量会持续失败，移除后恢复）",
                [],
            )

        units: list[tuple[Any, str]] = []
        rows_daily = rows_adj = 0
        adj_type, adj_fallback = resolve_adj_policy(market)

        # bars 单元
        bars_csv = self.staging.write_unit(
            batch_id=batch_id, task_id=ctx.task_id, task_type=task_type,
            executor=executor_name, source=self.source.name,
            market=market, dataset=DATASET_BARS, unit_key=trade_date, kind=KIND_BARS,
            df=daily_mapped, params_snapshot={"mode": "bars"}, target_symbols=codes,
            failed_symbols=symbol_failed,
        )
        errors = self.staging.validate_unit(
            bars_csv, market=market, kind=KIND_BARS,
            start=trade_date, end=trade_date,
        )
        if errors:
            self.staging.mark_unit_status(
                DATASET_BARS, market, batch_id, bars_csv.name, "failed", error="; ".join(errors)[:500],
            )
            return "failed", [], 0, 0, n_filtered, f"bars 校验失败：{'；'.join(errors)}", []
        # 校验通过立即标 VALIDATED——kill 于 commit 前时，重跑可复用文件
        self.staging.mark_unit_status(DATASET_BARS, market, batch_id, bars_csv.name, "validated")
        units.append((bars_csv, KIND_BARS))
        rows_daily = int(len(daily_mapped))
        ctx.checkpoint()

        # adj 单元
        def _rollback_bars(reason: str) -> None:
            """adj 失败 → 整日回退：已写 bars 单元标 failed（不提交），避免半截数据。"""
            self.staging.mark_unit_status(
                DATASET_BARS, market, batch_id, bars_csv.name, "failed",
                error=f"adj 失败导致整日回退：{reason}"[:500],
            )

        if adj_type == "NONE":
            # 无因子市场（HK/US）：写 NONE/1.0 占位行，不依赖数据源因子接口
            adj_df = daily_mapped[["symbol"]].copy()
            adj_df["trade_date"] = trade_date
            adj_df["adj_factor"] = adj_fallback
            adj_present = True
        else:
            if adj_by_date is not None:
                adj_df = adj_by_date.get(trade_date)
                if adj_df is None or adj_df.empty:
                    _rollback_bars("窗口内无该交易日的复权因子")
                    return "failed", [], 0, 0, n_filtered, (
                        f"窗口内无 {trade_date} 的复权因子（行情与因子必须成对入库），整日已回退"
                    ), []
            else:
                try:
                    adj_df = self.source.get_adj_factor(market, trade_date, symbols=sorted(codes))
                except FatalDataSourceError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    _rollback_bars(f"{type(exc).__name__}: {exc}")
                    return "failed", [], 0, 0, n_filtered, f"{type(exc).__name__}: {exc}", []
            adj_mapped, _ = self._map_filter(adj_df, market, codes)
            if adj_df is None or adj_df.empty or adj_mapped is None or adj_mapped.empty:
                _rollback_bars("adj_factor 返回空结果")
                return "failed", [], 0, 0, n_filtered, (
                    "adj_factor 返回空结果（因子未发布或积分/权限不足），整日已回退待重扫"
                ), []
            adj_df = adj_mapped
            adj_present = True

        adj_csv = self.staging.write_unit(
            batch_id=batch_id, task_id=ctx.task_id, task_type=task_type,
            executor=executor_name, source=self.source.name,
            market=market, dataset=DATASET_BARS, unit_key=trade_date, kind=KIND_ADJ,
            df=adj_df, params_snapshot={"mode": "bars"}, target_symbols=codes,
            failed_symbols=symbol_failed,
        )
        errors = self.staging.validate_unit(
            adj_csv, market=market, kind=KIND_ADJ,
            start=trade_date, end=trade_date, adj_policy=(adj_type, adj_fallback),
        )
        if errors:
            self.staging.mark_unit_status(
                DATASET_BARS, market, batch_id, adj_csv.name, "failed", error="; ".join(errors)[:500],
            )
            _rollback_bars("adj 校验失败")
            return "failed", [], 0, 0, n_filtered, f"adj 校验失败：{'；'.join(errors)}", []
        self.staging.mark_unit_status(DATASET_BARS, market, batch_id, adj_csv.name, "validated")
        units.append((adj_csv, KIND_ADJ))
        rows_adj = int(len(adj_df))
        ctx.checkpoint()
        return "done", units, rows_daily, rows_adj, n_filtered, None, symbol_failed

    @staticmethod
    def _map_filter(
        df: pd.DataFrame, market: str, codes: set[str]
    ) -> tuple[pd.DataFrame, int]:
        """executor 边界：ts_code → (market, symbol)，并过滤目标集合。"""
        if df is None or df.empty:
            return df, 0
        temp = df.copy()
        symbols: list[str | None] = []
        filtered = 0
        for raw in temp["ts_code"]:
            try:
                symbol = normalize_symbol(market, raw)
            except MarketError:
                symbol = None
            if symbol is None or symbol not in codes:
                filtered += 1
            symbols.append(symbol)
        temp["symbol"] = symbols
        temp = temp[temp["symbol"].notna() & temp["symbol"].isin(codes)]
        return temp, filtered

    # ======================================================================
    # 准备
    # ======================================================================
    # 日历补齐的实现在 src/yafip/data/calendar.py（meta 同步复用同一套逻辑）；
    # 以下方法保留为薄委托，口径以 docs/INVARIANTS.md I-22 / I-25 为准。
    def _calendar_missing_windows(self, market: str, start: str, end: str) -> list[tuple[str, str]]:
        """请求窗口内日历的缺失区间（极大连续段）。"""
        return calendar.missing_windows(self.db, self.repo, self.source, market, start, end)

    @staticmethod
    def _calendar_chunks(start: str, end: str, years: int) -> list[tuple[str, str]]:
        """按自然年切窗，与 tushare.get_calendar 的分段口径一致。"""
        return calendar.chunks(start, end, years)

    def _ensure_calendar(self, ctx, market: str, start: str, end: str) -> None:
        """统一按缺失区间补拉日历：已覆盖段永不重复请求，任何分支都无检测绕过。"""
        calendar.ensure(ctx, self.db, self.repo, self.source, market, start, end)

    def _fetch_calendar(self, ctx, market: str, fetch_start: str, fetch_end: str) -> int:
        return calendar.fetch(ctx, self.db, self.repo, self.source, market, fetch_start, fetch_end)
