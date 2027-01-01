"""meta.* 任务 handler：按市场全量 / 指定标的同步元数据与市值指标。

写入路径：staging（meta 批次）→ validate → commit（单事务）。
指数/ETF 无市值时不写 instrument_metric 行（不强制打平）。
市值口径日 = 市场本地最近**已收盘**交易日；有市值源（CN_A）返回空即失败（I-25）。
"""
from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from yafip.config import ConfigService
from yafip.data import calendar
from yafip.data.base import DataSource, DataSourceError, FatalDataSourceError
from yafip.data.market import (
    MARKET_CN_A,
    MARKET_HK,
    MARKET_US,
    MarketError,
    infer_asset_type,
    infer_exchange,
    normalize_symbol,
    require_market,
)
from yafip.data.repository import Repository
from yafip.data.staging import (
    DATASET_META,
    KIND_INSTRUMENT,
    KIND_METRIC,
    StagingStore,
)
from yafip.data.tasks.policy import market_closed, market_local_date, market_units

UNIT_KEY = "meta"
METRIC_KEY_TOTAL_MV = "total_mv"
# 有市值数据源的市场：meta 同步必须拿到该市场最新市值，拿不到即失败（I-25）
MARKETS_WITH_MARKET_CAP = {MARKET_CN_A}
# CN_A 元数据同步前补齐日历的回看窗口（自然日）
CALENDAR_LOOKBACK_DAYS = 60


def _ensure_latest_trade_date(ctx, market: str, source: DataSource, repo: Repository) -> str:
    """市值口径日：市场本地「最近已收盘」的交易日（与增量窗口同口径，I-21 / I-25）。

    - 未收盘时截止到市场本地昨日：tushare `daily_basic` 收盘后才发布，盘中取“今天”
      只会拿到空表（修复前会以 0 行市值报“同步完成”）；
    - CN_A 先补齐近 60 天日历缺窗：日历平时靠日K任务补，按
      「元数据 → 白名单 → 日K」顺序运行时 as_of 会停在上一次日K任务补日历的那天。
    """
    end = market_local_date(market)
    if not market_closed(market):
        end = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
    latest = repo.latest_open_date(market, end)
    if latest is not None and market not in MARKETS_WITH_MARKET_CAP:
        return str(latest)

    start = (date.fromisoformat(end) - timedelta(days=CALENDAR_LOOKBACK_DAYS)).isoformat()
    if market in MARKETS_WITH_MARKET_CAP:
        calendar.ensure(ctx, repo.db, repo, source, market, start, end)
    else:
        ctx.log("INFO", f"交易日历为空，拉取 {start} ~ {end}")
        df = source.get_calendar(market, start, end)
        repo.upsert_calendar(market, df.to_dict("records"))
    latest = repo.latest_open_date(market, end)
    if latest is None:
        raise DataSourceError("交易日历为空，无法确定最新交易日")
    return str(latest)


def _map_codes(df: pd.DataFrame, market: str) -> pd.DataFrame:
    """ts_code → symbol（executor 边界）。"""
    if df is None or df.empty:
        return df
    temp = df.copy()
    symbols = []
    for raw in temp["ts_code"]:
        try:
            symbols.append(normalize_symbol(market, str(raw)))
        except MarketError:
            symbols.append(None)
    temp["symbol"] = symbols
    return temp[temp["symbol"].notna()]


def _text(value: Any) -> str | None:
    """CSV 往返后的空值是 NaN（真值），统一归一为 None 再做兜底。"""
    if value is None or (isinstance(value, float) and math.isnan(value)) or value is pd.NA:
        return None
    text = str(value).strip()
    return text or None


def _build_instrument_records(df: pd.DataFrame, market: str) -> list[dict]:
    records = []
    # 币种与行情表单位同源（market_units）；交易所源未提供时按代码规则推断
    default_currency = market_units(market)[0]
    for r in df.to_dict("records"):
        symbol = r["symbol"]
        records.append({
            "symbol": symbol,
            "name": r.get("name"),
            # 源显式提供的 asset_type 优先；否则按市场代码规则推断（至少区分 STOCK/ETF/INDEX）
            "asset_type": str(r.get("asset_type") or infer_asset_type(market, symbol)).upper(),
            # 源显式提供优先；tushare stock_basic 不带这两列（修复前 A 股全库为 NULL）
            "exchange": _text(r.get("exchange")) or infer_exchange(market, symbol),
            "currency": _text(r.get("currency")) or default_currency,
            "list_date": r.get("list_date"),
            "delist_date": r.get("delist_date"),
            "status": r.get("list_status") or r.get("status"),
            # 源提供的扩展字段（如 ETF 的基金类型/业绩基准/管理人，JSON 字符串）；
            # CSV 往返后缺失值是 NaN，归一为 None 再落库
            "ext_json": _text(r.get("ext_json")),
        })
    return records


def _build_metric_records(df: pd.DataFrame, as_of_date: str) -> list[dict]:
    records = []
    for r in df.to_dict("records"):
        value = r.get("total_mv")
        if value is None or pd.isna(value):
            continue  # 指数/ETF 无市值不写 metric 行
        records.append({
            "symbol": r["symbol"],
            "metric_key": METRIC_KEY_TOTAL_MV,
            "metric_value": float(value),
            "unit": "万元",
            "as_of_date": as_of_date,
        })
    return records


def _sync(
    ctx,
    *,
    config: ConfigService,
    repo: Repository,
    source: DataSource,
    staging: StagingStore,
    params: dict[str, Any],
    symbols: set[str] | None,
) -> dict:
    market = require_market(str(params.get("market") or MARKET_CN_A))
    batch_id = ctx.task_id
    task_type = str(params.get("task_type") or "meta.sync_all")
    executor_name = str(params.get("executor") or f"{source.name}.{task_type}")

    # kill 后重跑复用：同 task_type/executor 遗留的 validated 单元直接提交，不再请求数据源。
    # 只复用 validated（applied 表示已完成，重跑必须全量刷新避免陈旧）；
    # CN_A 需 instrument+metric 齐备才复用，HK/US 仅 instrument。
    # symbols 过滤（I-11）：meta.sync_symbols 按标的集合全等隔离，防止复用他人标的的单元。
    reuse = [
        u for u in staging.reusable_units(
            DATASET_META, market,
            kinds=(KIND_INSTRUMENT, KIND_METRIC),
            task_type=task_type, executor=executor_name, symbols=symbols,
        )
        if u["status"] == "validated"
    ]
    if reuse:
        by_kind = {u["kind"]: u for u in reuse}
        inst = by_kind.get(KIND_INSTRUMENT)
        metric = by_kind.get(KIND_METRIC)
        if market in (MARKET_HK, MARKET_US):
            can_reuse = inst is not None
        else:
            can_reuse = inst is not None and metric is not None
        if can_reuse:
            units = [(Path(inst["path"]), KIND_INSTRUMENT)]
            if metric is not None:
                units.append((Path(metric["path"]), KIND_METRIC))
            ctx.progress(95, "提交入库", f"复用 {len(units)} 个 validated 单元（kill 遗留）")
            committed = staging.commit_units(DATASET_META, market, units, source=source.name)
            ctx.progress(100, "完成", "复用上次中断的元数据单元")
            return {
                "market": market,
                "as_of_date": None,
                "instrument_rows": 0,
                "etf_rows": 0,
                "metric_rows": 0,
                "reused_units": committed,
                "batches": [],
                "message": "复用上次中断的元数据单元（未重新请求数据源）",
            }

    ctx.progress(5, "准备交易日历", market)
    as_of = _ensure_latest_trade_date(ctx, market, source, repo)
    ctx.checkpoint()

    ctx.progress(20, "获取标的基本信息", market)
    try:
        df_stocks = source.get_stock_list(market)
        # 场内 ETF 名单（源的 正向名单）；None = 该源不提供，只同步股票
        df_funds = source.get_fund_list(market)
    except FatalDataSourceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DataSourceError(f"标的列表获取失败：{exc}") from exc
    if df_stocks is None or df_stocks.empty:
        raise DataSourceError("标的列表为空：请检查数据源 token 与积分")
    mapped = _map_codes(df_stocks, market)
    mapped_funds = _map_codes(df_funds, market) if df_funds is not None and not df_funds.empty else None
    if symbols:
        mapped = mapped[mapped["symbol"].isin(symbols)]
        if mapped_funds is not None:
            mapped_funds = mapped_funds[mapped_funds["symbol"].isin(symbols)]
    if mapped.empty and (mapped_funds is None or mapped_funds.empty):
        raise DataSourceError("指定标的未在标的列表中找到，请检查 symbol 与市场")
    ctx.checkpoint()

    ctx.progress(45, "获取市值指标", f"{as_of}")
    try:
        df_mv = source.get_daily_basic(market, as_of)
    except FatalDataSourceError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DataSourceError(f"市值指标获取失败：{exc}") from exc
    if market in MARKETS_WITH_MARKET_CAP and (df_mv is None or df_mv.empty):
        # 有市值源返回空 = 当日数据未发布或接口异常：不得以 0 行市值报“同步完成”
        # （白名单会继续用旧的 instrument_metric，缺失被静默固化，I-25）
        raise DataSourceError(
            f"市值指标为空：{as_of} 的市值接口未返回数据（当日数据未发布或接口异常）。"
            "本次未写入任何元数据，请稍后重跑"
        )
    mv = _map_codes(df_mv, market) if df_mv is not None else df_mv
    if symbols and mv is not None and not mv.empty:
        mv = mv[mv["symbol"].isin(symbols)]
    ctx.checkpoint()

    instrument_records = _build_instrument_records(mapped, market)
    etf_rows = 0
    if mapped_funds is not None and not mapped_funds.empty:
        # ETF 与股票写进同一个 instrument 单元（单事务、复用语义不变）。
        # 正常不会撞代码；真撞上时以股票记录为准，保证结果确定。
        if not mapped.empty:
            mapped_funds = mapped_funds[~mapped_funds["symbol"].isin(set(mapped["symbol"]))]
        fund_records = _build_instrument_records(mapped_funds, market)
        etf_rows = len(fund_records)
        instrument_records += fund_records
    metric_records = _build_metric_records(mv, as_of) if mv is not None else []

    ctx.progress(70, "写入 staging", f"instrument={len(instrument_records)} metric={len(metric_records)}")
    inst_csv = staging.write_unit(
        batch_id=batch_id, task_id=ctx.task_id, task_type=task_type,
        executor=executor_name, source=source.name, market=market,
        dataset=DATASET_META, unit_key=UNIT_KEY, kind=KIND_INSTRUMENT,
        df=pd.DataFrame(instrument_records) if instrument_records else pd.DataFrame(columns=["symbol"]),
        params_snapshot=dict(params),
    )
    units = [(inst_csv, KIND_INSTRUMENT)]
    if metric_records:
        metric_csv = staging.write_unit(
            batch_id=batch_id, task_id=ctx.task_id, task_type=task_type,
            executor=executor_name, source=source.name, market=market,
            dataset=DATASET_META, unit_key=UNIT_KEY, kind=KIND_METRIC,
            df=pd.DataFrame(metric_records),
            params_snapshot=dict(params),
        )
        units.append((metric_csv, KIND_METRIC))

    ctx.progress(85, "校验 staging")
    for csv, kind in units:
        errors = staging.validate_unit(csv, market=market, kind=kind)
        if errors:
            staging.mark_unit_status(DATASET_META, market, batch_id, csv.name, "failed", error="; ".join(errors)[:500])
            raise DataSourceError(f"staging 校验失败：{'；'.join(errors)}")
        # 校验通过标 VALIDATED，kill 后重跑可复用
        staging.mark_unit_status(DATASET_META, market, batch_id, csv.name, "validated")

    ctx.progress(95, "提交入库")
    staging.commit_units(DATASET_META, market, units, source=source.name)

    ctx.progress(100, "完成", f"instrument={len(instrument_records)} metric={len(metric_records)}")
    return {
        "market": market,
        "as_of_date": as_of,
        "instrument_rows": len(instrument_records),
        "etf_rows": etf_rows,
        "metric_rows": len(metric_records),
        "batches": [batch_id],
        "message": "元数据同步完成",
    }


def make_meta_handlers(*, config, repo, source, staging, prefix: str = "tasks"):
    def meta_sync_all(ctx, params: dict) -> dict:
        return _sync(ctx, config=config, repo=repo, source=source, staging=staging,
                     params=params, symbols=None)

    def meta_sync_symbols(ctx, params: dict) -> dict:
        symbols = {str(s).strip().upper() for s in (params.get("symbols") or []) if str(s).strip()}
        if not symbols:
            from yafip.data.executors import ExecutorError

            raise ExecutorError("缺少必填参数：symbols")
        return _sync(ctx, config=config, repo=repo, source=source, staging=staging,
                     params=params, symbols=symbols)

    return {
        f"{prefix}.meta_sync_all": meta_sync_all,
        f"{prefix}.meta_sync_symbols": meta_sync_symbols,
    }
