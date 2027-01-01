"""派生层 API：K 线、指标定义、看盘模板、重建任务与构建状态、CSV 导出。"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from typing import Any

import pandas as pd
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from yafip.api.deps import get_ctx
from yafip.api.responses import ok, page
from yafip.data.derived import dsl
from yafip.data.derived import indicators as ind
from yafip.data.derived.aggregate import PERIODS
from yafip.data.derived.errors import DerivedParamError
from yafip.data.derived.service import EXPORT_MAX_ROWS
from yafip.data.market import price_digits

router = APIRouter(prefix="/api/derived", tags=["derived"])


# ---------------------------------------------------------------------------
# 参数处理
# ---------------------------------------------------------------------------
def _iso_date(value: Any, label: str, default: str) -> str:
    if value is None or value == "":
        return default
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise DerivedParamError(f"{label} 必须是 YYYY-MM-DD 格式的合法日期") from None


def date_range(start: Any, end: Any) -> tuple[str, str]:
    """默认近 1 年；返回 (start, end)。"""
    end_date = _iso_date(end, "end", date.today().isoformat())
    start_date = _iso_date(start, "start", (date.fromisoformat(end_date) - timedelta(days=365)).isoformat())
    if start_date > end_date:
        raise DerivedParamError("start 不能晚于 end")
    return start_date, end_date


def parse_indicators(text: Any) -> list[dict]:
    """`indicators` 是 URL 编码的 JSON 数组，每项形如 {"id":"ma5","kind":"MA","params":{"N":5}}。"""
    if text is None or text == "":
        return []
    if isinstance(text, list):
        value = text
    else:
        try:
            value = json.loads(str(text))
        except json.JSONDecodeError:
            raise DerivedParamError("indicators 必须是 JSON 数组") from None
    if not isinstance(value, list):
        raise DerivedParamError("indicators 必须是 JSON 数组")
    return value


# ---------------------------------------------------------------------------
# K 线
# ---------------------------------------------------------------------------
@router.get("/kline")
def kline(
    request: Request,
    market: str,
    symbol: str,
    period: str = "D",
    adj_mode: str = "qfq",
    start: str | None = None,
    end: str | None = None,
    indicators: str | None = None,
):
    ctx = get_ctx(request)
    start_date, end_date = date_range(start, end)
    payload = ctx.derived.kline(
        market, symbol, period, adj_mode, start_date, end_date, parse_indicators(indicators)
    )
    # 价格显示精度由后端统一给出（ETF 3 位小数）：数值本身不舍入，只决定前端显示几位
    asset_type = ctx.repo.asset_type_of(market, symbol)
    payload["asset_type"] = asset_type
    payload["price_digits"] = price_digits(asset_type)
    return ok(payload)


# ---------------------------------------------------------------------------
# 指标定义（内置指标来自代码常量，只读；自定义指标存 indicator_def）
# ---------------------------------------------------------------------------
class IndicatorBody(BaseModel):
    name: str
    expr: str
    panel: str = "sub"
    param_schema_json: dict = Field(default_factory=dict)
    default_params_json: dict = Field(default_factory=dict)


class IndicatorUpdate(BaseModel):
    name: str | None = None
    expr: str | None = None
    panel: str | None = None
    enabled: bool | None = None
    param_schema_json: dict | None = None
    default_params_json: dict | None = None


class DryRunBody(BaseModel):
    expr: str
    panel: str = "sub"


def _sample_frame(size: int = 120) -> pd.DataFrame:
    """dry-run 用的确定性样例序列（不依赖数据库）。"""
    closes = [100.0 + index * 0.3 + (index % 11) * 0.7 for index in range(size)]
    return pd.DataFrame(
        {
            "bar_date": ["2024-01-01"] * size,
            "open": [value - 0.2 for value in closes],
            "high": [value + 1.0 for value in closes],
            "low": [value - 1.0 for value in closes],
            "close": closes,
            "vol": [1000.0 + index * 3 for index in range(size)],
            "amount": [value * 1000.0 for value in closes],
        }
    )


@router.get("/indicators")
def list_indicators(request: Request, include_disabled: int = 0):
    ctx = get_ctx(request)
    return ok(
        {
            "items": ind.builtin_definitions()
            + ctx.derived.definitions.list_indicators(include_disabled=bool(include_disabled))
        }
    )


@router.post("/indicators")
def create_indicator(body: IndicatorBody, request: Request):
    ctx = get_ctx(request)
    return ok(ctx.derived.definitions.create_indicator(body.model_dump()))


@router.post("/indicators/dry-run")
def dry_run(body: DryRunBody):
    values = dsl.evaluate(body.expr, _sample_frame())
    sample = values.tail(ind.INDICATOR_SAMPLE_BARS).tolist()
    return ok(
        {
            "ok": True,
            "expr": body.expr,
            "panel": body.panel,
            # NaN 与 ±inf 都不能进 JSON（allow_nan=False 会 500），统一映射为 null
            "sample": [value if math.isfinite(value) else None for value in sample],
        }
    )


@router.put("/indicators/{identifier}")
def update_indicator(identifier: str, body: IndicatorUpdate, request: Request):
    ctx = get_ctx(request)
    return ok(ctx.derived.definitions.update_indicator(identifier, body.model_dump(exclude_unset=True)))


@router.delete("/indicators/{identifier}")
def delete_indicator(identifier: str, request: Request):
    ctx = get_ctx(request)
    ctx.derived.definitions.delete_indicator(identifier)
    return ok({"id": identifier})


# ---------------------------------------------------------------------------
# 看盘模板
# ---------------------------------------------------------------------------
class ProfileBody(BaseModel):
    name: str
    market: str | None = None
    period: str = "D"
    adj_mode: str = "qfq"
    main_json: list = Field(default_factory=list)
    sub_json: list = Field(default_factory=list)
    is_default: bool = False


class ProfileUpdate(BaseModel):
    name: str | None = None
    market: str | None = None
    period: str | None = None
    adj_mode: str | None = None
    main_json: list | None = None
    sub_json: list | None = None
    is_default: bool | None = None


@router.get("/profiles")
def list_profiles(request: Request, market: str | None = None):
    ctx = get_ctx(request)
    return ok({"items": ctx.derived.definitions.list_profiles(market)})


@router.post("/profiles")
def create_profile(body: ProfileBody, request: Request):
    ctx = get_ctx(request)
    return ok(ctx.derived.definitions.create_profile(body.model_dump()))


@router.put("/profiles/{identifier}")
def update_profile(identifier: str, body: ProfileUpdate, request: Request):
    ctx = get_ctx(request)
    return ok(ctx.derived.definitions.update_profile(identifier, body.model_dump(exclude_unset=True)))


@router.delete("/profiles/{identifier}")
def delete_profile(identifier: str, request: Request):
    ctx = get_ctx(request)
    ctx.derived.definitions.delete_profile(identifier)
    return ok({"id": identifier})


# ---------------------------------------------------------------------------
# 重建任务与构建状态
# ---------------------------------------------------------------------------
@router.post("/rebuild")
def rebuild(request: Request, body: dict[str, Any] | None = None):
    ctx = get_ctx(request)
    task_id = ctx.data.create_derived_rebuild(body)
    # derived.rebuild 整库重写派生层（DELETE+重写），属危险操作，必须留审计
    payload = body or {}
    ctx.audit.write(
        "derived.rebuild.submit",
        str(payload.get("market") or "all"),
        f"scope={payload.get('scope') or 'all'} symbols={len(payload.get('symbols') or [])}",
    )
    return ok({"task_id": task_id})


@router.get("/state")
def state(
    request: Request,
    market: str = "CN_A",
    detail: int = 0,
    period: str | None = None,
    page_number: int = 1,
    page_size: int = 50,
):
    ctx = get_ctx(request)
    if not detail:
        return ok(ctx.derived.state_summary(market))
    if period is not None and period not in PERIODS:
        raise DerivedParamError("period 只能是 D/W/M/Q/Y")
    items, total = ctx.derived.state_detail(market, period, page_number, page_size)
    return ok(page(items, total, page_number, page_size))


# ---------------------------------------------------------------------------
# CSV 导出
# ---------------------------------------------------------------------------
def parse_symbols(text: Any) -> list[str]:
    """`symbols` 为逗号分隔的标的列表；为空表示使用白名单。"""
    if text is None or text == "":
        return []
    if isinstance(text, str):
        return [item.strip() for item in text.split(",") if item.strip()]
    return [str(item).strip() for item in text if str(item).strip()]


@router.get("/export")
def export(
    request: Request,
    market: str = "CN_A",
    symbols: str | None = None,
    period: str = "D",
    adj_mode: str = "qfq",
    start: str | None = None,
    end: str | None = None,
    indicators: str | None = None,
    limit: int | None = None,
    forward_return: Any = None,
):
    ctx = get_ctx(request)
    if forward_return is not None:
        raise DerivedParamError("forward_return 为二期预留，一期不接受该参数")
    max_rows = EXPORT_MAX_ROWS if limit is None else limit
    if not isinstance(max_rows, int) or isinstance(max_rows, bool) or max_rows < 1:
        raise DerivedParamError("limit 必须是正整数")
    start_date, end_date = date_range(start, end)
    plan = ctx.derived.export_plan(
        market,
        parse_symbols(symbols),
        period,
        adj_mode,
        start_date,
        end_date,
        parse_indicators(indicators),
        min(max_rows, EXPORT_MAX_ROWS),
    )
    return StreamingResponse(
        (chunk.encode("utf-8") for chunk in ctx.derived.export_rows(plan)),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=yafip_derived.csv"},
    )
