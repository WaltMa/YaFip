"""DataService：业务层入口，把业务意图翻译成 TaskSpec 并提交。

统一 `submit()` 经执行器注册中心校验后提交（POST /api/tasks 主路径）；
`quality.scan` 为辅助任务，不占 5 类主任务，保留直连提交。
"""
from __future__ import annotations

from typing import Any

from yafip.config import ConfigService
from yafip.core.task_center import TaskCenter, TaskSpec
from yafip.data.derived.params import plan_rebuild
from yafip.data.executors import ExecutorRegistry, ensure_iso_date
from yafip.data.market import MARKET_CN_A, require_market, validate_symbol
from yafip.data.tasks.derived import (
    EXECUTOR as EXECUTOR_DERIVED,
    HANDLER as HANDLER_DERIVED,
    TASK_TYPE as TASK_TYPE_DERIVED,
    make_rebuild_handler,
)

HANDLER_QUALITY = "data.quality"


def _lock(task_type: str, market: str | None) -> str:
    return f"{task_type}:{market or '*'}"


class DataService:
    def __init__(
        self,
        tasks: TaskCenter,
        registry: ExecutorRegistry,
        config: ConfigService,
    ):
        self.tasks = tasks
        self.registry = registry
        self.config = config

    # -- 统一提交入口（注册中心校验，POST /api/tasks 主路径） ---------------
    def submit(
        self,
        task_type: str,
        executor: str,
        market: str,
        params: dict[str, Any],
        source: str = "manual",
    ) -> str:
        spec = self.registry.validate_submission(task_type, executor, market, params)
        payload = dict(params or {})
        payload["task_type"] = task_type
        payload["market"] = market
        payload["executor"] = executor  # executor 进入任务上下文，单元 manifest 记录真实执行器
        task_spec = TaskSpec(
            task_type=task_type,
            executor=executor,
            market=market,
            source=source,
            params=payload,
            handler=spec.handler,
            lock_key=_lock(task_type, market),
        )
        return self.tasks.submit(task_spec)

    # -- 质量扫描（辅助任务，直连提交） -------------------------------------
    def create_quality_scan(self, params: dict[str, Any]) -> str:
        """提交前全量校验（对齐 derived.rebuild 的 plan_rebuild）：不合法 400 不进队列。

        market/symbols 尤其重要：symbols 是 P1-2 之后的清除范围依据，串市场/非法
        标的进队列后只会在 handler 里 FAILED，且可能静默扫描到空集合。
        """
        payload = dict(params or {})
        market = str(payload.get("market") or MARKET_CN_A)
        require_market(market)  # MarketError（6001）→ 400
        payload["market"] = market
        for key in ("start", "end"):
            if payload.get(key) is not None:
                payload[key] = ensure_iso_date(payload[key], key)
        raw_symbols = payload.get("symbols") or []
        if not isinstance(raw_symbols, list):
            from yafip.data.executors import ExecutorError

            raise ExecutorError("参数 symbols 必须是标的列表")
        payload["symbols"] = [validate_symbol(market, str(s).strip()) for s in raw_symbols if str(s).strip()]
        spec = TaskSpec(
            task_type="quality.scan",
            executor="tushare.quality.scan",
            market=market,
            source="manual",
            params=payload,
            handler=HANDLER_QUALITY,
            lock_key=_lock("quality.scan", market),
        )
        return self.tasks.submit(spec)

    # -- 派生层重建（辅助任务，直连提交；不进执行器注册表，避免出现在抓取表单） ------
    def create_derived_rebuild(self, params: dict[str, Any] | None = None) -> str:
        plan = plan_rebuild(params)  # 参数不合法直接 400，不进队列
        payload = dict(params or {})
        payload.setdefault("mode", "full")
        spec = TaskSpec(
            task_type=TASK_TYPE_DERIVED,
            executor=EXECUTOR_DERIVED,
            market=plan.market,
            source="manual",
            params=payload,
            handler=HANDLER_DERIVED,
            lock_key=_lock(TASK_TYPE_DERIVED, None),  # 全局唯一：同一时刻只允许一个重建
        )
        return self.tasks.submit(spec)


def register_handlers(tasks: TaskCenter, fetcher, whitelist, quality, derived=None) -> None:
    # 历史任务（handler=data.fetch / data.whitelist）retry 兼容；新任务走 tasks.*
    tasks.register("data.fetch", fetcher.run)
    tasks.register("data.whitelist", whitelist.recompute_handler)
    tasks.register(HANDLER_QUALITY, quality.scan)
    if derived is not None:
        tasks.register(HANDLER_DERIVED, make_rebuild_handler(derived))

