from __future__ import annotations

import json

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from yafip.api.deps import get_ctx
from yafip.api.responses import ApiError, ok, page
from yafip.data.executors import TASK_TYPE_LABELS

router = APIRouter(prefix="/api/tasks", tags=["task"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _decode(record: dict) -> dict:
    item = dict(record)
    for field in ("params", "result"):
        value = item.get(field)
        if isinstance(value, str) and value:
            try:
                item[field] = json.loads(value)
            except json.JSONDecodeError:
                pass
    # 展示用中文名：与「任务提交」下拉同一张表（TASK_TYPE_LABELS）；未知/已下线类型回退为代码
    item["task_type_label"] = TASK_TYPE_LABELS.get(item.get("task_type"), item.get("task_type"))
    return item


def _keyword_task_types(keyword: str | None) -> list[str]:
    """关键词命中中文名的任务类型（如「区间」→ bars.range）：列表显示的是中文名，搜索也要能按中文名命中。"""
    text = (keyword or "").strip()
    if not text:
        return []
    return [task_type for task_type, label in TASK_TYPE_LABELS.items() if text in label]


# 注意：/stream 必须声明在 /{task_id} 之前
@router.get("/stream")
async def stream_all(request: Request):
    ctx = get_ctx(request)
    # 兜底下限：历史库若已写入 0（旧版本无校验），heartbeat=0 会让 wait_for 立即超时、无限空转
    heartbeat = max(1, ctx.config.get_int("sse.heartbeat_sec", 15))

    async def generator():
        async for event in ctx.sse.stream(None, heartbeat):
            if event.get("type") == "heartbeat":
                yield ": ping\n\n"
            else:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/{task_id}/stream")
async def stream_task(task_id: str, request: Request):
    ctx = get_ctx(request)
    heartbeat = max(1, ctx.config.get_int("sse.heartbeat_sec", 15))

    async def generator():
        async for event in ctx.sse.stream(task_id, heartbeat):
            if event.get("type") == "heartbeat":
                yield ": ping\n\n"
            else:
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(generator(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("")
def list_tasks(
    request: Request,
    status: str | None = None,
    source: str | None = None,
    task_type: str | None = None,
    executor: str | None = None,
    market: str | None = None,
    keyword: str | None = None,
    start: str | None = None,
    end: str | None = None,
    page_number: int = 1,
    page_size: int = 20,
):
    ctx = get_ctx(request)
    items, total = ctx.tasks.list(
        status=status,
        source=source,
        task_type=task_type,
        executor=executor,
        market=market,
        keyword=keyword,
        keyword_task_types=_keyword_task_types(keyword),
        start=start,
        end=end,
        page=page_number,
        page_size=page_size,
    )
    return ok(page([_decode(i) for i in items], total, page_number, page_size))


@router.get("/{task_id}")
def get_task(task_id: str, request: Request):
    ctx = get_ctx(request)
    item = _decode(ctx.tasks.get(task_id))
    # staging 批次登记（_sync_batch_table 维护）：任务详情展示抓取/校验/提交痕迹
    item["staging_batches"] = [
        dict(row)
        for row in ctx.db.query(
            "SELECT batch_id, market, dataset, rows, status, error, created_at, validated_at, applied_at "
            "FROM staging_batch WHERE task_id=? ORDER BY created_at DESC LIMIT 20",
            (task_id,),
        )
    ]
    return ok(item)


@router.get("/{task_id}/logs")
def get_logs(task_id: str, request: Request, since_id: int = 0, limit: int = 500):
    ctx = get_ctx(request)
    ctx.tasks.get(task_id)
    return ok({"items": ctx.tasks.logs(task_id, since_id=since_id, limit=limit)})


@router.post("/{task_id}/kill")
def kill_task(task_id: str, request: Request):
    ctx = get_ctx(request)
    ctx.tasks.kill(task_id)
    ctx.audit.write("task.kill", task_id)
    # RUNNING 任务经协作式取消会进入 STOPPING，PENDING 任务则直接是 KILLED；
    # 回读真实状态，避免前端拿到与后续 SSE/详情不一致的硬编码值。
    return ok({"task_id": task_id, "status": ctx.tasks.get(task_id)["status"]})


@router.post("/{task_id}/retry", status_code=202)
def retry_task(task_id: str, request: Request):
    ctx = get_ctx(request)
    new_id = ctx.tasks.retry(task_id)
    ctx.audit.write("task.retry", task_id, f"new={new_id}")
    return ok({"task_id": new_id, "retry_of": task_id})


@router.delete("/{task_id}")
def delete_task(task_id: str, request: Request):
    ctx = get_ctx(request)
    ctx.tasks.delete(task_id)
    ctx.audit.write("task.delete", task_id)
    return ok({"deleted": task_id})
