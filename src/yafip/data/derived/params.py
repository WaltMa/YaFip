"""derived.rebuild 的参数校验与执行计划（提交前校验，不合法直接 400，不进队列）。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from yafip.data.derived.errors import DerivedParamError
from yafip.data.market import MARKETS, market_of_symbol, require_market, validate_symbol


@dataclass(frozen=True)
class RebuildPlan:
    markets: tuple[str, ...]                 # 需要处理的市场
    symbols: tuple[str, ...] | None          # 指定标的；None 表示整个市场
    market: str | None                       # 落在 task.market 的值：单市场时有值，跨市场为 None
    scope: str
    by_market: dict[str, tuple[str, ...] | None]

    def symbols_for(self, market: str) -> tuple[str, ...] | None:
        return self.by_market.get(market)


def plan_rebuild(params: dict[str, Any] | None) -> RebuildPlan:
    payload = params or {}
    mode = payload.get("mode") or "full"
    if mode != "full":
        raise DerivedParamError("一期只支持全量重建（mode=full）")
    scope = payload.get("scope") or "all"
    if scope not in ("all", "market"):
        raise DerivedParamError("scope 只能是 all 或 market")
    market = payload.get("market")
    raw_symbols = payload.get("symbols") or []
    if not isinstance(raw_symbols, (list, tuple)):
        raise DerivedParamError("symbols 必须是标的列表")
    symbols = [str(item).strip() for item in raw_symbols if str(item).strip()]
    if symbols:
        # 指定标的优先生效、忽略 scope；未给 market 时按标的后缀推断市场
        if market is not None:
            market = require_market(str(market))
            by_market: dict[str, tuple[str, ...] | None] = {
                market: tuple(validate_symbol(market, item) for item in symbols)
            }
        else:
            groups: dict[str, list[str]] = {}
            for item in symbols:
                owner = market_of_symbol(item)
                groups.setdefault(owner, []).append(validate_symbol(owner, item))
            by_market = {owner: tuple(items) for owner, items in groups.items()}
            # 标的只属于一个市场时，任务记录按该市场归档；跨市场时留空
            market = next(iter(by_market)) if len(by_market) == 1 else None
        normalized = [item for items in by_market.values() for item in items or ()]
        if len(set(normalized)) != len(normalized):
            raise DerivedParamError("symbols 含重复标的")
        return RebuildPlan(tuple(sorted(by_market)), tuple(normalized), market, scope, by_market)
    if scope == "market":
        if not market:
            raise DerivedParamError("scope=market 时必须指定 market")
        market = require_market(str(market))
        return RebuildPlan((market,), None, market, scope, {market: None})
    return RebuildPlan(tuple(MARKETS), None, None, scope, {item: None for item in MARKETS})
