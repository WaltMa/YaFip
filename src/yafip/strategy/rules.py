"""版本化规则与判定器（I-29）。

- 规则表达「命中即不良」：比较成立 → 按 severity 处置（VETO 剔除 / REVIEW 转人工 / SCORE 加分）。
  因此市值规则写成 total_mv < 2000000（小于阈值即否决），而不是「≥ 才通过」。
- 阈值与处置绑定在 (rule_id, version) 上：改阈值 = 升版本，不原地修改已生效规则。
  规则只随代码升级——改 DEFAULT_RULES 并升 RULE_VERSION，strategy.screen 首次运行自动写入新版本行；
  内核不提供改规则的端点。
- op 是受限枚举，判定不做任意表达式求值（无 eval / exec）。
- on_missing 只在「取不到值」时生效（I-30 三态），不参与正常比较。

本模块只依赖标准库与 metrics.py。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from yafip.strategy.errors import RuleError
from yafip.strategy.metrics import ENUM_VALUES, METRIC_SPECS, MetricValue

RULE_VERSION = 1
EFFECTIVE_FROM = "2026-12-28"

MV_THRESHOLD_WAN = 2_000_000.0        # 200 亿元（instrument_metric.total_mv 单位万元）
AMOUNT_THRESHOLD_QIAN = 300_000.0     # 3 亿元（bar_daily.amount 单位千元）

LAYERS = ("L1", "L2", "L3", "L4")     # 规则引擎执行的层；L0 为全集、L5 为人工复核，不设规则
HARD_LAYERS = ("L1", "L2")            # 硬排雷层：只允许 VETO / REVIEW，不设评分
SEVERITIES = ("VETO", "REVIEW", "SCORE")
SCOPES = ("universe", "candidate", "portfolio")
ON_MISSING = ("VETO", "REVIEW", "SKIP")
NUMERIC_OPS = (">", ">=", "<", "<=", "==", "!=")
ENUM_OPS = ("IN", "NOT_IN")
OPS = (*NUMERIC_OPS, *ENUM_OPS, "MISSING")
ALL_GROUP = "ALL"
DEFAULT_LLM_CONFIDENCE_MIN = 0.75

LAW_EVENTS = ("立案调查", "处罚事先告知书", "行政处罚", "重大违法认定", "资金占用", "违规担保")
CHANGE_EVENTS = ("主营业务重大不利变更", "业绩大幅下修", "扣非转亏")
STANDARD_AUDIT = ("标准无保留",)

# 受限算子表：rule.op 只能是这里的键，不存在表达式求值
_OPERATORS = {
    ">": lambda left, right: left > right,
    ">=": lambda left, right: left >= right,
    "<": lambda left, right: left < right,
    "<=": lambda left, right: left <= right,
    "==": lambda left, right: left == right,
    "!=": lambda left, right: left != right,
}


@dataclass(frozen=True)
class Rule:
    """一条版本化规则。rule_id 以 R- 开头为硬排雷/准入，S- 开头为评分。"""

    rule_id: str
    layer: str                      # L1 / L2 / L3 / L4
    severity: str                   # VETO / REVIEW / SCORE
    scope: str                      # universe / candidate / portfolio
    metric_key: str                 # 必须在 METRIC_SPECS 注册
    op: str                         # OPS 之一
    threshold: float | None = None
    enum_values: tuple[str, ...] = ()
    on_missing: str = "VETO"        # VETO / REVIEW / SKIP
    industry_group: str = ALL_GROUP  # ALL 或 industry_code
    note: str = ""
    version: int = RULE_VERSION
    effective_from: str = EFFECTIVE_FROM
    enabled: bool = True
    score_value: float = 0.0        # 仅 SCORE 规则使用，必须 > 0


@dataclass(frozen=True)
class Hit:
    """一次判定命中。outcome 为 VETO / REVIEW / SCORE；SCORE 只加分，不写命中表。"""

    rule_id: str
    rule_version: int
    layer: str
    scope: str
    outcome: str
    detail: str
    evidence_ref: str | None = None
    score: float = 0.0
    symbol: str | None = None      # 由 evaluator 在判定标的时回填；单条规则的 evaluate 不知道标的


# 公告事件与主营变更事件按性质分两组：前者是法务红线，后者是无条件清仓清单
DEFAULT_RULES: tuple[Rule, ...] = (
    # ---- L1 硬排雷：一票否决 ----
    Rule("R-ST-01", "L1", "VETO", "universe", "is_st", "==", 1.0,
         note="非 ST/*ST：名称以 ST / *ST 开头即否决"),
    Rule("R-LIST-01", "L1", "VETO", "universe", "list_years", "<", 5.0,
         note="上市满 5 年；上市日缺失保守不通过"),
    Rule("R-QUA-01", "L1", "VETO", "universe", "deduct_np_5y_min", "<=", 0.0, on_missing="REVIEW",
         note="近 5 年扣非净利年年为正；旁路未接入转人工"),
    Rule("R-LAW-01", "L1", "VETO", "universe", "event_type", "IN", enum_values=LAW_EVENTS,
         on_missing="SKIP", note="法务事件：公告抽取；无事件 = 无行，不是缺数据"),
    Rule("R-GOV-01", "L1", "VETO", "universe", "audit_opinion", "NOT_IN", enum_values=STANDARD_AUDIT,
         on_missing="REVIEW", note="审计意见非标即否决；旁路未接入转人工"),
    Rule("R-GOV-02", "L1", "VETO", "universe", "pledge_ratio", ">", 0.30, on_missing="REVIEW",
         note="股权质押比例 > 30%"),
    Rule("R-GOV-03", "L1", "VETO", "universe", "goodwill_ratio", ">", 0.10, on_missing="REVIEW",
         note="商誉 / 净资产 > 10%"),
    Rule("R-CHG-01", "L1", "VETO", "universe", "event_type", "IN", enum_values=CHANGE_EVENTS,
         on_missing="SKIP", note="主营重大不利变更 / 业绩大幅下修 / 扣非转亏：无条件清仓清单"),
    # ---- L2 规模与流动性：一票否决 ----
    Rule("R-SIZE-01", "L2", "VETO", "universe", "total_mv", "<", MV_THRESHOLD_WAN,
         note="总市值 ≥ 200 亿（instrument_metric 单位万元）"),
    Rule("R-LIQ-01", "L2", "VETO", "universe", "avg_amount_20d", "<", AMOUNT_THRESHOLD_QIAN,
         note="近 20 个交易日日均成交额 ≥ 3 亿（bar_daily.amount 单位千元）"),
    # ---- L3 质地与分红：否决 + 转人工 ----
    Rule("R-QUAL-01", "L3", "VETO", "universe", "roe_5y_mean", "<=", 0.12, on_missing="REVIEW",
         note="ROE 5 年均值 > 12%"),
    Rule("R-QUAL-02", "L3", "VETO", "universe", "ocf_np_ratio_3y", "<", 0.80, on_missing="REVIEW",
         note="经营现金流 / 净利 3 年均值 ≥ 0.8"),
    Rule("R-QUAL-03", "L3", "VETO", "universe", "deduct_ratio", "<", 0.80, on_missing="REVIEW",
         note="扣非 / 净利 ≥ 80%"),
    Rule("R-QUAL-04", "L3", "VETO", "universe", "debt_ratio", ">", 0.60, on_missing="REVIEW",
         note="资产负债率 < 60%；金融 / 地产差异以 industry_group 升版本处理，本期不做例外"),
    Rule("R-DIV-01", "L3", "REVIEW", "universe", "fcf_div_cover", "<", 1.50, on_missing="REVIEW",
         note="自由现金流覆盖分红 < 1.5 倍只转人工，不做否决"),
    # ---- L4 估值安全边际：只排序，不做准入 ----
    Rule("S-VAL-01", "L4", "SCORE", "universe", "pe_pct_5y", "<", 0.70, on_missing="SKIP",
         score_value=1.0, note="PE 5 年分位 < 70% 加 1 分"),
    Rule("S-VAL-02", "L4", "SCORE", "universe", "pe_pct_5y", "<", 0.40, on_missing="SKIP",
         score_value=1.0, note="PE 5 年分位 < 40% 再加 1 分"),
)


def _is_iso_date(text: str) -> bool:
    try:
        date.fromisoformat(text)
    except (TypeError, ValueError):
        return False
    return True


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def to_number(value: Any) -> float | None:
    """可判定的数值：排除 bool、非有限数（NaN / inf）与其它类型，统一按「取不到值」处理。"""
    if not _finite(value):
        return None
    return float(value)


def validate_rules(rules: Iterable[Rule]) -> None:
    """规则集校验：任一条不满足即抛 RuleError（中文原因）。DEFAULT_RULES 在测试里必须通过。"""
    seen: set[str] = set()
    rules = list(rules)
    for rule in rules:
        where = f"规则 {rule.rule_id or '(空)'}"
        if not rule.rule_id or not rule.rule_id.strip():
            raise RuleError("规则 ID 不能为空")
        if rule.rule_id in seen:
            raise RuleError(f"规则 ID 重复：{rule.rule_id}")
        seen.add(rule.rule_id)
        if rule.layer not in LAYERS:
            raise RuleError(f"{where}：layer 应为 {'/'.join(LAYERS)}，收到 {rule.layer}")
        if rule.severity not in SEVERITIES:
            raise RuleError(f"{where}：severity 应为 {'/'.join(SEVERITIES)}，收到 {rule.severity}")
        if rule.scope not in SCOPES:
            raise RuleError(f"{where}：scope 应为 {'/'.join(SCOPES)}，收到 {rule.scope}")
        if rule.op not in OPS:
            raise RuleError(f"{where}：op 应为 {'/'.join(OPS)}，收到 {rule.op}")
        if rule.on_missing not in ON_MISSING:
            raise RuleError(f"{where}：on_missing 应为 {'/'.join(ON_MISSING)}，收到 {rule.on_missing}")
        if not isinstance(rule.version, int) or isinstance(rule.version, bool) or rule.version < 1:
            raise RuleError(f"{where}：version 必须是 ≥ 1 的整数，收到 {rule.version}")
        if not _is_iso_date(rule.effective_from):
            raise RuleError(f"{where}：effective_from 必须是 YYYY-MM-DD，收到 {rule.effective_from}")

        spec = METRIC_SPECS.get(rule.metric_key)
        if spec is None:
            raise RuleError(f"{where}：metric_key 未在指标键字典注册：{rule.metric_key}")
        if rule.op in NUMERIC_OPS:
            if spec.value_type != "num":
                raise RuleError(f"{where}：数值比较只能用于数值型指标，{rule.metric_key} 是 {spec.value_type}")
            if not _finite(rule.threshold):
                raise RuleError(f"{where}：数值比较必须带有限数值 threshold")
        elif rule.op in ENUM_OPS:
            if spec.value_type == "num":
                raise RuleError(f"{where}：IN / NOT_IN 只能用于枚举或文本型指标，{rule.metric_key} 是数值型")
            if not rule.enum_values:
                raise RuleError(f"{where}：IN / NOT_IN 必须提供 enum_values")
            whitelist = ENUM_VALUES.get(rule.metric_key)
            if whitelist is not None:
                outside = [item for item in rule.enum_values if item not in whitelist]
                if outside:
                    raise RuleError(f"{where}：enum_values 超出 {rule.metric_key} 的枚举白名单：{'、'.join(outside)}")
        elif rule.threshold is not None:
            raise RuleError(f"{where}：MISSING 不带 threshold")

        if rule.severity == "SCORE":
            if rule.layer in HARD_LAYERS:
                raise RuleError(f"{where}：硬排雷层 {'/'.join(HARD_LAYERS)} 只允许 VETO / REVIEW，不设评分")
            if not _finite(rule.score_value) or rule.score_value <= 0:
                raise RuleError(f"{where}：SCORE 规则必须带大于 0 的 score_value")
        elif rule.score_value:
            raise RuleError(f"{where}：非 SCORE 规则的 score_value 必须为 0")
    # 层内不得重复引用同一指标的同一比较（两条规则完全等价说明其中一条写错）
    signatures: set[tuple] = set()
    for rule in rules:
        signature = (rule.layer, rule.metric_key, rule.op, rule.threshold, rule.enum_values)
        if signature in signatures:
            raise RuleError(f"规则 {rule.rule_id} 与同层另一条规则的判定条件完全相同")
        signatures.add(signature)


def _fmt(value: float) -> str:
    """detail 里的数字：整数部分带千分位，小数最多保留 4 位；非有限数原样输出。"""
    value = float(value)
    if not math.isfinite(value):
        return str(value)
    text = str(int(value)) if value.is_integer() else f"{value:.4f}".rstrip("0").rstrip(".")
    whole, _, fraction = text.partition(".")
    whole = f"{int(whole):,}"
    return f"{whole}.{fraction}" if fraction else whole


def _missing_detail(rule: Rule, mv: MetricValue | None) -> str:
    reason = mv.missing_reason if mv is not None else None
    return f"字段缺失：{rule.metric_key}" + (f"（{reason}）" if reason else "")


def evaluate(
    rule: Rule,
    mv: MetricValue | None,
    *,
    scope: str | None = None,
    llm_confidence_min: float = DEFAULT_LLM_CONFIDENCE_MIN,
) -> Hit | None:
    """判定一条规则。未命中返回 None；命中返回带 outcome 的 Hit。

    - 取不到值：op=MISSING 按 severity 命中；否则按 on_missing（SKIP = 不命中）。
    - LLM 来源且置信度不足：强制 REVIEW（不否决、不加分）。
    - 数值比较走受限算子表；IN / NOT_IN 对多值指标取「任一命中」。
    """
    if rule.op not in OPS:
        raise RuleError(f"规则 {rule.rule_id}：不支持的 op {rule.op}")
    hit_scope = scope or rule.scope
    base = (rule.rule_id, rule.version, rule.layer, hit_scope)

    if mv is None or mv.missing:
        if rule.op == "MISSING":
            return Hit(*base, rule.severity, _missing_detail(rule, mv))
        if rule.on_missing == "SKIP":
            return None
        return Hit(*base, rule.on_missing, _missing_detail(rule, mv))
    if rule.op == "MISSING":
        return None  # 字段有值：缺失类规则不命中

    evidence = mv.evidence
    # 单值指标：LLM 置信度不足即整体转人工。多值指标逐行区分可信与否，在枚举分支里处理
    if not METRIC_SPECS[rule.metric_key].multi and mv.low_confidence(llm_confidence_min):
        confidence = "未给" if mv.confidence is None else _fmt(mv.confidence)
        detail = f"LLM 置信度 {confidence} 不足（阈值 {_fmt(llm_confidence_min)}），转人工复核：{_describe(rule, mv) or '未命中'}"
        return Hit(*base, "REVIEW", detail, evidence)

    if rule.op in ENUM_OPS:
        trusted, untrusted = _enum_hit(rule, mv, llm_confidence_min)
        if not trusted and not untrusted:
            return None
        detail = _describe(rule, mv)
        if trusted:
            return Hit(*base, rule.severity, detail, evidence, rule.score_value)
        # 多值指标里只有置信度不足的 LLM 抽取结果命中：不否决，转人工复核
        confidence = "未给" if mv.confidence is None else _fmt(mv.confidence)
        low = f"LLM 置信度 {confidence} 不足（阈值 {_fmt(llm_confidence_min)}），转人工复核：{detail}"
        return Hit(*base, "REVIEW", low, evidence)

    number = to_number(mv.value)
    if number is None:
        # 指标存在但不是可判定的数值：与取不到值同样处理，不猜
        if rule.on_missing == "SKIP":
            return None
        return Hit(*base, rule.on_missing, f"字段缺失：{rule.metric_key}（不是可判定的数值）")

    if not _finite(rule.threshold):
        raise RuleError(f"规则 {rule.rule_id}：数值比较缺少 threshold")
    if not _OPERATORS[rule.op](number, float(rule.threshold)):
        return None
    return Hit(*base, rule.severity, _describe(rule, mv), evidence, rule.score_value)


def _enum_hit(rule: Rule, mv: MetricValue, llm_confidence_min: float) -> tuple[bool, bool]:
    """枚举判定 → (可信部分是否命中, 仅低置信度 LLM 部分是否命中)。多值指标取「任一命中」。

    多值指标的可信与否由指标视图逐行标注（untrusted）；没有标注而整体置信度不足时，全部值视为不可信。
    """
    untrusted = set(mv.untrusted)
    if not untrusted and mv.low_confidence(llm_confidence_min):
        untrusted = set(mv.values) | ({mv.text} if mv.text is not None else set())
    if mv.values:
        trusted_items = [item for item in mv.values if item not in untrusted]
        untrusted_items = [item for item in mv.values if item in untrusted]
    else:
        trusted_items = [] if mv.text in untrusted else [mv.text]
        untrusted_items = [mv.text] if mv.text in untrusted else []
    allowed = set(rule.enum_values)

    def matches(items: list[str]) -> bool:
        if rule.op == "IN":
            return any(item in allowed for item in items)
        return any(item not in allowed for item in items)

    return matches(trusted_items), matches(untrusted_items)


def _describe(rule: Rule, mv: MetricValue) -> str | None:
    """判定依据，如 pledge_ratio=0.35 > 0.3；取不到值时返回 None。"""
    if mv is None or mv.missing:
        return None
    if rule.op in ENUM_OPS:
        shown = "/".join(mv.values) if mv.values else str(mv.text)
        return f"{rule.metric_key}={shown} {rule.op} [{'/'.join(rule.enum_values)}]"
    number = to_number(mv.value)
    if number is None or not _finite(rule.threshold):
        return None
    return f"{rule.metric_key}={_fmt(number)} {rule.op} {_fmt(float(rule.threshold))}"


def group_rules(rules: Iterable[Rule]) -> dict[str, list[Rule]]:
    """按层分组，层内按 rule_id 排序——判定顺序确定，结果可复现。"""
    grouped: dict[str, list[Rule]] = {layer: [] for layer in LAYERS}
    for rule in sorted(rules, key=lambda item: item.rule_id):
        if rule.layer in grouped:
            grouped[rule.layer].append(rule)
    return grouped


def rule_from_row(row: Any) -> Rule:
    """strategy_rule 行 → Rule（enum_values 列是 JSON 数组）。"""
    raw = row["enum_values"]
    try:
        enum_values = tuple(str(item) for item in json.loads(raw)) if raw else ()
    except (TypeError, ValueError):
        enum_values = ()
    return Rule(
        rule_id=str(row["rule_id"]),
        layer=str(row["layer"]),
        severity=str(row["severity"]),
        scope=str(row["scope"]),
        metric_key=str(row["metric_key"]),
        op=str(row["op"]),
        threshold=row["threshold"],
        enum_values=enum_values,
        on_missing=str(row["on_missing"]),
        industry_group=str(row["industry_group"] or ALL_GROUP),
        note=str(row["note"] or ""),
        version=int(row["version"]),
        effective_from=str(row["effective_from"]),
        enabled=bool(row["enabled"]),
        score_value=float(row["score_value"] or 0.0),
    )


def rule_row(rule: Rule) -> tuple:
    """Rule → strategy_rule 的列值（seed_rules 用 INSERT OR IGNORE，只插入不更新）。"""
    return (
        rule.rule_id, rule.version, rule.layer, rule.severity, rule.scope, rule.metric_key, rule.op,
        rule.threshold, json.dumps(list(rule.enum_values), ensure_ascii=False) if rule.enum_values else None,
        rule.on_missing, rule.score_value, rule.industry_group, rule.effective_from,
        1 if rule.enabled else 0, rule.note or None,
    )
