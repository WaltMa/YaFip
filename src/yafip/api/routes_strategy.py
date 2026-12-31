"""研究域 API：选股策略的概览、运行、漏斗、池快照、命中队列、规则清单、旁路指标接入与人工处置。

只做参数解析与响应包装（ok / page），业务全部在 StrategyService；跨站写请求由
server.create_app 的 Host + Origin 中间件拦截。进度复用 /api/tasks/stream，不新增 SSE 通道。
人工处置端点（持仓 / 决策 / 命中复核）只留痕，系统不据此自动判定（I-28）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from yafip.api.deps import get_ctx
from yafip.api.responses import ok, page

router = APIRouter(prefix="/api/strategy", tags=["strategy"])


def _run_id(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _symbols(value: str | None) -> list[str]:
    """`symbols` 为逗号分隔的标的列表（池页下钻用）；为空表示不加标的过滤。"""
    if value is None or value == "":
        return []
    return [item.strip() for item in str(value).split(",") if item.strip()]


# ---------------------------------------------------------------------------
# 概览与规则
# ---------------------------------------------------------------------------
@router.get("/summary")
def summary(request: Request):
    return ok(get_ctx(request).strategy.summary())


@router.get("/rules")
def rules(request: Request, version: int | None = None):
    return ok(get_ctx(request).strategy.rules(version))


# ---------------------------------------------------------------------------
# 运行
# ---------------------------------------------------------------------------
@router.post("/run", status_code=202)
def run(request: Request, body: dict[str, Any] | None = None):
    """人工触发 strategy.screen。提交前全量校验（8001 / 8002），不合法不进队列。"""
    ctx = get_ctx(request)
    task_id = ctx.strategy.create_screen(body)
    payload = body or {}
    symbols = payload.get("symbols") or []
    ctx.audit.write(
        "strategy.screen.submit",
        str(payload.get("market") or "CN_A"),
        f"as_of={payload.get('as_of_date') or 'default'} rule_version={payload.get('rule_version') or 'latest'} "
        f"symbols={len(symbols) if isinstance(symbols, list) else 0}",
    )
    return ok({"task_id": task_id})


@router.get("/runs")
def runs(request: Request, limit: int = 50):
    return ok({"items": get_ctx(request).strategy.runs(limit)})


@router.get("/runs/{run_id}")
def run_detail(run_id: str, request: Request):
    return ok(get_ctx(request).strategy.run(run_id))


@router.get("/funnel")
def funnel(request: Request, run_id: str | None = None):
    return ok(get_ctx(request).strategy.funnel(_run_id(run_id)))


# ---------------------------------------------------------------------------
# 池快照
# ---------------------------------------------------------------------------
@router.get("/pool")
def pool(
    request: Request,
    run_id: str | None = None,
    layer: str = "L4",
    page_number: int = 1,
    page_size: int = 50,
    top_n: bool = False,
):
    """某层存活标的。top_n=1 时只看得分前 N 名（N 取 strategy.pool_top_n，仅影响这份列表）。"""
    strategy = get_ctx(request).strategy
    run, items, total = strategy.pool(
        _run_id(run_id), layer, page=page_number, page_size=page_size, top_n=top_n
    )
    return ok({
        "run_id": run["run_id"],
        "rule_version": run["rule_version"],
        "as_of_date": run["as_of_date"],
        "layer": layer,
        "top_n": top_n,
        "pool_top_n": strategy.pool_top_n,
        "funnel": run["funnel"],
        **page(items, total, page_number, page_size),
    })


@router.get("/pool/excluded")
def pool_excluded(request: Request, run_id: str | None = None, layer: str = "L1"):
    return ok(get_ctx(request).strategy.excluded(_run_id(run_id), layer))


@router.get("/pool/export")
def pool_export(request: Request, run_id: str | None = None, layer: str = "L4"):
    strategy = get_ctx(request).strategy
    target = strategy.export_target(_run_id(run_id), layer)  # 先校验，再开始流式输出
    return StreamingResponse(
        (chunk.encode("utf-8") for chunk in strategy.export_rows(target)),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=yafip_strategy_pool.csv"},
    )


# ---------------------------------------------------------------------------
# 命中队列
# ---------------------------------------------------------------------------
@router.get("/hits")
def hits(
    request: Request,
    scope: str | None = None,
    outcome: str | None = None,
    resolved: int | None = None,
    rule_id: str | None = None,
    as_of_date: str | None = None,
    symbols: str | None = None,
    page_number: int = 1,
    page_size: int = 50,
):
    items, total = get_ctx(request).strategy.hits(
        scope=scope,
        outcome=outcome,
        resolved=resolved,
        rule_id=(rule_id or "").strip() or None,
        as_of_date=as_of_date,
        symbols=_symbols(symbols) or None,
        page=page_number,
        page_size=page_size,
    )
    return ok(page(items, total, page_number, page_size))


# ---------------------------------------------------------------------------
# 旁路指标接入（整批成败；内核不取数，只做校验与入库）
# ---------------------------------------------------------------------------
@router.post("/metrics/ingest")
def metrics_ingest(request: Request, body: dict[str, Any] | None = None):
    """接入一批旁路指标：`{rows: [...]}` 直接提交，或 `{path: "x.csv"}` 指定接入目录里的文件。

    任一行不合法返回 8003（带首个出错的数据行号与原因），整批不写。
    """
    return ok(get_ctx(request).strategy.ingest_payload(body))


@router.post("/ingest", status_code=202)
def ingest(request: Request):
    """人工触发 strategy.ingest：扫描接入目录，逐文件整批入库（失败的文件一行不写）。"""
    ctx = get_ctx(request)
    task_id = ctx.strategy.create_ingest()
    ctx.audit.write("strategy.ingest.submit", ctx.strategy.market, f"dir={ctx.strategy.ingest_dir}")
    return ok({"task_id": task_id})


@router.get("/metrics/coverage")
def metrics_coverage(request: Request):
    """指标覆盖诊断：各旁路指标的行数 / 标的数 / 最新日期，以及最终池里的覆盖与缺失。"""
    return ok(get_ctx(request).strategy.coverage())


# ---------------------------------------------------------------------------
# 人工处置（I-28）：持仓、决策、命中复核——只留痕，系统不据此自动判定
# ---------------------------------------------------------------------------
@router.get("/positions")
def positions(request: Request):
    """人工填报的持仓。"""
    return ok(get_ctx(request).strategy.positions())


@router.put("/positions/{symbol}")
def put_position(symbol: str, request: Request, body: dict[str, Any] | None = None):
    """新增 / 覆盖一只持仓：`{weight: 0~1, layer: core|watch, industry_code?, invalid_condition?, note?}`。

    标的必须是元数据里的 CN_A 股票。填报不改候选池；下次运行筛选时才用 L1 规则复跑出告警。
    """
    return ok(get_ctx(request).strategy.put_position(symbol, body))


@router.delete("/positions/{symbol}")
def delete_position(symbol: str, request: Request):
    return ok({"symbol": get_ctx(request).strategy.delete_position(symbol)})


@router.get("/decisions")
def decisions(
    request: Request,
    scope: str | None = None,
    symbol: str | None = None,
    page_number: int = 1,
    page_size: int = 50,
):
    """人工决策日志（新的在前）。"""
    items, total = get_ctx(request).strategy.decisions(
        scope=scope, symbol=symbol, page=page_number, page_size=page_size
    )
    return ok(page(items, total, page_number, page_size))


@router.get("/decisions/stats")
def decision_stats(request: Request):
    """按复核月份汇总人工决策：仅统计人工填报，不代表实际成交。"""
    return ok(get_ctx(request).strategy.decision_stats())


@router.post("/decisions", status_code=201)
def record_decision(request: Request, body: dict[str, Any] | None = None):
    """追加一条人工决策：`{symbol, scope, human_decision, reason?, invalid_condition?,
    checklist_ver?, review_date?, hit_ids?}`。关联的命中在同一事务内置为已复核。"""
    return ok(get_ctx(request).strategy.record_decision(body))


@router.get("/review/{symbol}")
def review_context(symbol: str, request: Request):
    """复核页的标的上下文：持仓、是否在最近一次筛选的最终池里、当期尚未复核的命中。"""
    return ok(get_ctx(request).strategy.review_context(symbol))


@router.post("/hits/resolve")
def resolve_hits(request: Request, body: dict[str, Any] | None = None):
    """按规则批量复核：`{rule_id, scope?, outcome?, as_of_date?}`，只处理尚未复核的命中。"""
    return ok(get_ctx(request).strategy.resolve_hits(body))


@router.post("/hits/{hit_id}/resolve")
def resolve_hit(hit_id: int, request: Request):
    """把一条命标记为已复核（幂等：已复核的不再改动）。"""
    return ok(get_ctx(request).strategy.resolve_hit(hit_id))
