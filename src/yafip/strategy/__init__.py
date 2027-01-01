"""研究域：选股策略子系统（L1 只读建议）。

分层（依赖只向下）：metrics（指标键字典）→ rules（版本化规则与判定器）
→ evaluator（漏斗，纯函数）→ repository（strategy_* 唯一写入点）
→ service（编排）→ handlers（任务适配）。

本包只读原始层（instrument / instrument_metric / bar_daily / trade_calendar /
whitelist_member / sync_state），不写回（I-27）；候选池只存快照，不写白名单（I-31）；
不产生订单、不自动改持仓、没有价格类规则（I-28）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅引用错误类/常量的模块不必加载整个服务层
    from yafip.strategy.service import StrategyService

__all__ = ["StrategyService"]


def __getattr__(name: str):
    if name == "StrategyService":
        from yafip.strategy.service import StrategyService

        return StrategyService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
