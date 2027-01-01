"""指标键字典：研究域规则可以引用的全部指标及其口径。

规则行引用的 metric_key 必须在 METRIC_SPECS 注册（rules.validate_rules 交叉校验）。
两类来源：
- 内置（internal）：由原始层推导——instrument / instrument_metric / bar_daily / whitelist_member /
  strategy_position，只读；
- 旁路：外部管道产出、经 strategy.ingest 或 /api/strategy/metrics/ingest 写入 strategy_metric。
  内核不调用财务接口、不读 PDF、不调 LLM（I-33）。

I-28：这里没有任何价格 / 涨跌幅 / 成交量类指标——选股是只读建议，不做价格阈值提醒与止损；
规则引擎因此没有入口表达「价格类规则」。新增指标键时不要引入价格字段。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass

# 内置字段的来源标记（strategy_metric.source 不使用它）
INTERNAL = "internal"

# 旁路产物允许的来源；数字越大优先级越高（同一指标多来源共存时取优先级最高的一行）
SOURCE_PRIORITY: dict[str, int] = {"llm": 1, "external": 2, "tushare": 3}
SOURCES: tuple[str, ...] = ("external", "tushare", "llm")

# 需要 calc_version 的指标及其当前口径版本；旧版本行保留不删，但取数只认当前版本
CALC_VERSIONS: dict[str, str] = {
    "pe_pct_5y": "pct-v1",
}


def source_rank(source: str | None) -> int:
    return SOURCE_PRIORITY.get(str(source or ""), 0)


@dataclass(frozen=True)
class MetricSpec:
    """一个指标键的契约。"""

    unit: str                         # 展示与口径说明用（万元 / 千元 / 比率 / 倍 / 年 …）
    value_type: str                   # num / enum / text
    internal: bool                    # True：内置字段（原始层推导）；False：旁路产物
    period_default: str = ""          # 旁路指标的规范 period（报告期 / 窗口）；'' = 无报告期
    free_period: bool = False         # True：period 为自由标识（多值指标用它区分每一行）
    multi: bool = False               # True：多值指标，视图值为去重列表；「无行」不算缺失
    on_missing_default: str = "VETO"  # 取不到值时的默认处置：VETO / REVIEW / SKIP（I-30）
    doc_ref_required: bool = False    # 接入时必须带原文坐标
    calc_version_required: bool = False
    sources: tuple[str, ...] = ()     # 内置字段读取的原始层列（I-28 检查用）
    note: str = ""
    label: str = ""                   # 中文名（界面展示用）


METRIC_SPECS: dict[str, MetricSpec] = {
    # -- 内置：L0 / L1 / L2 与参考列 -------------------------------------------------
    "is_st": MetricSpec("0/1", "num", True, note="名称以 ST / *ST 开头", sources=("instrument.name",), label="ST 标记"),
    "list_years": MetricSpec("年", "num", True, note="(筛选日 − 上市日) / 365.25；上市日缺失按缺失处理",
                             sources=("instrument.list_date",), label="上市年限"),
    "total_mv": MetricSpec("万元", "num", True, note="instrument_metric.total_mv 快照（覆盖写，无历史）",
                           sources=("instrument_metric.metric_value",), label="总市值"),
    "avg_amount_20d": MetricSpec("千元", "num", True, period_default="20D",
                                 note="bar_daily 最近 20 个交易日逐标的成交额均值；无日 K 数据即缺失",
                                 sources=("bar_daily.amount",), label="20 日日均成交额"),
    "in_whitelist": MetricSpec("0/1", "num", True, on_missing_default="SKIP",
                               note="仅参考列，不参与准入判定（I-31）", sources=("whitelist_member.symbol",), label="是否在白名单"),
    # -- 内置：仅持仓 scope 有意义 ---------------------------------------------------
    "weight": MetricSpec("比率", "num", True, on_missing_default="SKIP", note="人工填报的持仓占比 0~1",
                         sources=("strategy_position.weight",), label="持仓占比"),
    "position_layer": MetricSpec("枚举", "enum", True, on_missing_default="SKIP", note="core / watch",
                                 sources=("strategy_position.layer",), label="持仓层级"),
    # -- 旁路：财务与治理（未接入时一律转人工，不得把候选池压到 0，I-30）----------------
    "deduct_np_5y_min": MetricSpec("元", "num", False, period_default="5Y", on_missing_default="REVIEW",
                                   note="近 5 年扣非净利最小值", label="近 5 年扣非净利最小值"),
    "roe_5y_mean": MetricSpec("比率", "num", False, period_default="5Y", on_missing_default="REVIEW",
                              note="5 年 ROE 均值", label="5 年 ROE 均值"),
    "ocf_np_ratio_3y": MetricSpec("比率", "num", False, period_default="3Y", on_missing_default="REVIEW",
                                  note="经营现金流 / 净利，3 年均值", label="经营现金流 / 净利（3 年）"),
    "deduct_ratio": MetricSpec("比率", "num", False, period_default="3Y", on_missing_default="REVIEW",
                               note="扣非 / 净利", label="扣非 / 净利"),
    "debt_ratio": MetricSpec("比率", "num", False, on_missing_default="REVIEW", note="资产负债率", label="资产负债率"),
    "fcf_div_cover": MetricSpec("倍", "num", False, period_default="3Y", on_missing_default="REVIEW",
                                note="自由现金流覆盖分红的倍数", label="自由现金流覆盖分红"),
    "pledge_ratio": MetricSpec("比率", "num", False, on_missing_default="REVIEW", note="股权质押比例", label="股权质押比例"),
    "goodwill_ratio": MetricSpec("比率", "num", False, on_missing_default="REVIEW", note="商誉 / 净资产", label="商誉 / 净资产"),
    "audit_opinion": MetricSpec("枚举", "enum", False, on_missing_default="REVIEW", note="最近一期审计意见", label="审计意见"),
    # -- 旁路：事件、估值、分类 -------------------------------------------------------
    # 事件是「有则一行、无则无行」：没有事件不是缺数据，所以缺失时跳过而不是转人工
    "event_type": MetricSpec("枚举", "enum", False, free_period=True, multi=True, on_missing_default="SKIP",
                             note="公告事件；每条事件一行，period 为事件标识", label="公告事件"),
    "pe_pct_5y": MetricSpec("比率", "num", False, period_default="5Y", on_missing_default="SKIP",
                            calc_version_required=True, note="PE-TTM 近 5 年历史分位（0~1），只排序", label="PE 5 年分位"),
    "industry_code": MetricSpec("文本", "text", False, on_missing_default="SKIP", note="行业代码（旁路提供）", label="行业代码"),
}

MULTI_KEYS: frozenset[str] = frozenset(key for key, spec in METRIC_SPECS.items() if spec.multi)

# 枚举值白名单：旁路产物越界即拒绝接入（8003）
ENUM_VALUES: dict[str, tuple[str, ...]] = {
    "audit_opinion": ("标准无保留", "带强调事项段无保留", "保留意见", "否定意见", "无法表示意见"),
    "event_type": (
        "立案调查", "处罚事先告知书", "行政处罚", "重大违法认定", "资金占用", "违规担保",
        "主营业务重大不利变更", "业绩大幅下修", "扣非转亏",
    ),
    "position_layer": ("core", "watch"),
}


@dataclass(frozen=True)
class MetricValue:
    """指标视图里的一个值：数值或文本（多值指标为去重列表），连同来源与证据。

    evaluate 只认这个结构：取不到值（missing）时走 on_missing；LLM 来源且置信度不足时强制转人工。
    """

    metric_key: str
    value: float | None = None
    text: str | None = None
    values: tuple[str, ...] = ()
    # 多值指标里来自「置信度不足的 LLM 抽取」的那部分值：它们不足以否决，只能转人工
    untrusted: tuple[str, ...] = ()
    source: str | None = None
    confidence: float | None = None
    as_of_date: str | None = None
    metric_id: int | None = None
    doc_ref: str | None = None
    missing_reason: str | None = None   # 缺失原因（如「无日 K 数据」），进命中 detail

    @property
    def missing(self) -> bool:
        """多值指标永远视为「有值」（空列表 = 没有事件）；其余看是否有可判定的值。"""
        spec = METRIC_SPECS.get(self.metric_key)
        if spec is not None and spec.multi:
            return False
        if self.value is not None:
            return False
        if self.text is None:
            return True
        return not str(self.text).strip()

    def low_confidence(self, threshold: float) -> bool:
        """LLM 抽取且置信度不足（未给置信度或非有限数同样算不足）。

        LLM 只做提取与提示、不做判定：这类值不否决、不加分，一律转人工复核。
        """
        if self.source != "llm":
            return False
        return self.confidence is None or not math.isfinite(self.confidence) or self.confidence < threshold

    @property
    def evidence(self) -> str | None:
        """证据坐标 JSON（进 strategy_rule_hit.evidence_ref）：旁路行的 id 与/或原文坐标；内置字段为 None。"""
        if self.metric_id is None and not self.doc_ref:
            return None
        payload: dict[str, object] = {}
        if self.metric_id is not None:
            payload["metric_id"] = self.metric_id
        if self.doc_ref:
            try:
                payload["doc_ref"] = json.loads(self.doc_ref)
            except (TypeError, ValueError):
                payload["doc_ref"] = self.doc_ref
        return json.dumps(payload, ensure_ascii=False)
