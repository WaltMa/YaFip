"""漏斗判定（纯函数：无 IO、无时钟、无跨调用可变状态）。

逐层取交集：下一层的输入 = 上一层的存活集合，各层不独立对全市场筛选。
- VETO：剔出池，命中留痕；
- REVIEW：不剔除，只记原因，命中留痕；
- SCORE：不剔除、不留痕，只加分（只排序，不做准入）。

同一层内一条规则否决后，其余规则照样判定——同层多规则命中全部留痕，便于回答
「某标的为什么被剔除」。score 只对存活标的累加。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Iterable, Iterator

from yafip.strategy.metrics import MetricValue
from yafip.strategy.rules import (
    ALL_GROUP,
    DEFAULT_LLM_CONFIDENCE_MIN,
    LAYERS,
    Hit,
    Rule,
    evaluate,
    group_rules,
)

UNIVERSE = "universe"
PORTFOLIO = "portfolio"

# symbol → (metric_key → 值)。由 StrategyService.universe_metrics 构建，evaluator 只读。
Metrics = dict[str, dict[str, MetricValue]]


@dataclass
class PoolRow:
    """一个标的走到某层时的状态：累计得分与待复核原因。"""

    symbol: str
    score: float = 0.0
    reasons: list[str] = field(default_factory=list)

    @property
    def reason(self) -> str:
        """落库到 strategy_pool_snapshot.reason：中文分号分隔的原因列表。"""
        return "；".join(self.reasons)


@dataclass
class LayerResult:
    layer: str
    survivors: list[str]                 # 本层结束后的存活集合（有序）
    rows: dict[str, PoolRow]             # 存活标的在本层结束时的得分与原因（逐层快照）
    hits: list[Hit]                      # 本层产生的 VETO / REVIEW 命中（SCORE 不在其中）


@dataclass
class FunnelResult:
    layers: list[LayerResult]            # L0, L1, L2, L3, L4

    @property
    def final(self) -> LayerResult:
        return self.layers[-1]

    @property
    def funnel(self) -> list[dict]:
        return [{"layer": item.layer, "n": len(item.survivors)} for item in self.layers]

    @property
    def hits(self) -> list[Hit]:
        return [hit for item in self.layers for hit in item.hits]


def layer0(symbols: Iterable[str]) -> LayerResult:
    """L0：全集（有序、去重）。"""
    ordered = sorted(set(str(symbol) for symbol in symbols))
    return LayerResult("L0", ordered, {symbol: PoolRow(symbol) for symbol in ordered}, [])


def _applies(rule: Rule, metric: dict[str, MetricValue]) -> bool:
    """industry_group 为 ALL 时对所有标的生效；否则只对行业代码相同的标的生效。"""
    if rule.industry_group == ALL_GROUP:
        return True
    industry = metric.get("industry_code")
    return industry is not None and not industry.missing and str(industry.text or "") == rule.industry_group


def run_layer(
    layer: str,
    rules: Iterable[Rule],
    metrics: Metrics,
    symbols: Iterable[str],
    *,
    scope: str = UNIVERSE,
    state: dict[str, PoolRow] | None = None,
    llm_confidence_min: float = DEFAULT_LLM_CONFIDENCE_MIN,
) -> LayerResult:
    """对一个标的集合执行同层规则。state 跨层累计得分与原因（不传则从零开始）。"""
    state = state if state is not None else {}
    survivors: list[str] = []
    rows: dict[str, PoolRow] = {}
    hits: list[Hit] = []
    for symbol in symbols:
        row = state.setdefault(symbol, PoolRow(symbol))
        metric = metrics.get(symbol, {})
        vetoed = False
        for rule in rules:
            if not _applies(rule, metric):
                continue
            hit = evaluate(
                rule, metric.get(rule.metric_key), scope=scope, llm_confidence_min=llm_confidence_min
            )
            if hit is None:
                continue
            hit = replace(hit, symbol=symbol)
            if hit.outcome == "SCORE":
                if not vetoed:
                    row.score += hit.score
                continue
            hits.append(hit)
            if hit.outcome == "VETO":
                vetoed = True
            else:
                row.reasons.append(f"{hit.rule_id}：{hit.detail}")
        if not vetoed:
            survivors.append(symbol)
            rows[symbol] = PoolRow(symbol, row.score, list(row.reasons))
    return LayerResult(layer, survivors, rows, hits)


def iter_funnel(
    metrics: Metrics,
    rules: Iterable[Rule],
    *,
    symbols: Iterable[str] | None = None,
    llm_confidence_min: float = DEFAULT_LLM_CONFIDENCE_MIN,
) -> Iterator[LayerResult]:
    """逐层产出 L0 → L1 → … → L4；调用方可在层与层之间更新进度、响应取消。"""
    grouped = group_rules(rules)
    ordered = sorted(metrics) if symbols is None else sorted(set(symbols))
    first = layer0(ordered)
    state: dict[str, PoolRow] = dict(first.rows)
    pool = list(first.survivors)
    yield first
    for layer in LAYERS:
        result = run_layer(
            layer, grouped[layer], metrics, pool, state=state, llm_confidence_min=llm_confidence_min
        )
        yield result
        pool = result.survivors


def run_funnel(
    metrics: Metrics,
    rules: Iterable[Rule],
    *,
    symbols: Iterable[str] | None = None,
    llm_confidence_min: float = DEFAULT_LLM_CONFIDENCE_MIN,
) -> FunnelResult:
    return FunnelResult(list(iter_funnel(metrics, rules, symbols=symbols, llm_confidence_min=llm_confidence_min)))


def run_portfolio(
    metrics: Metrics,
    rules: Iterable[Rule],
    symbols: Iterable[str],
    *,
    llm_confidence_min: float = DEFAULT_LLM_CONFIDENCE_MIN,
) -> list[Hit]:
    """持仓复跑 L1 规则集（不论是否在候选池内）：只产出 scope='portfolio' 的命中，不改池、不改持仓。"""
    hard_rules = [rule for rule in rules if rule.layer == "L1"]
    result = run_layer(
        "L1", hard_rules, metrics, sorted(set(symbols)), scope=PORTFOLIO, llm_confidence_min=llm_confidence_min
    )
    return result.hits
