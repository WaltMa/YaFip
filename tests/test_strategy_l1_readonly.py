"""I-28 L1 只读建议：系统只给建议与告警，不产生订单、不自动改持仓、没有价格类规则。

设计稿的检查命令 `grep -rni "order\\|止损"` 会命中 `ORDER BY`、`LAYER_ORDER` 与注释，
永远不为空；这里改为标识符级扫描 + 行为断言（持仓不被筛选改动见 test_strategy_screen_task）。
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

from yafip.strategy.metrics import METRIC_SPECS
from yafip.strategy.rules import DEFAULT_RULES

ROOT = Path(__file__).resolve().parents[1]
STRATEGY_DIR = ROOT / "src" / "yafip" / "strategy"
SCHEMA = ROOT / "src" / "yafip" / "core" / "schema.sql"

# 下单 / 止损 / 价格提醒相关的标识符（大小写不敏感）
FORBIDDEN_IDENTIFIERS = re.compile(
    r"\b(order_\w+|\w+_order|place_order|submit_order|stop_?loss|take_profit|price_?alert|target_price)\b",
    re.IGNORECASE,
)
# 自动化判定相关标识符：「三态判定」「单票上限」「行业暴露」都由人工判断（前端清单 + 人工填写），
# 系统不自动算「是否超限」、不自动聚合暴露、不算合规率（I-28）
FORBIDDEN_AUTOMATION = re.compile(
    r"\b(auto_\w+|\w+_auto\b|position_limit\w*|exposure_limit\w*|limit_breach\w*|over_weight\w*|"
    r"compliance_rate\w*|is_compliant\w*)\b",
    re.IGNORECASE,
)
# 内核不联网、不调数据源：旁路管道负责取数，内核只做校验与入库
FORBIDDEN_IMPORTS = {"tushare", "akshare", "requests", "httpx", "aiohttp", "urllib", "socket", "openai", "anthropic"}
# 价格类字段：规则引擎没有入口表达「价格止损」（ close/open/high/low/pre_close/涨跌幅/复权因子）
PRICE_COLUMNS = {"open", "high", "low", "close", "pre_close", "price", "pct_chg", "change", "adj_factor"}


def strategy_sources():
    return sorted(STRATEGY_DIR.glob("*.py"))


def test_strategy_package_has_no_order_or_stop_loss_identifiers():
    offenders = []
    for path in strategy_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FORBIDDEN_IDENTIFIERS.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, "选股内核不应出现下单/止损/价格提醒标识符：\n" + "\n".join(offenders)


def test_strategy_package_has_no_automatic_decision_logic():
    offenders = []
    for path in strategy_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if FORBIDDEN_AUTOMATION.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, "持仓 / 决策只由人工填写，内核不做自动判定：\n" + "\n".join(offenders)


def test_strategy_package_imports_no_network_or_datasource_modules():
    offenders = []
    for path in strategy_sources():
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [alias.name.split(".")[0] for alias in node.names] if isinstance(node, ast.Import) else (
                [(node.module or "").split(".")[0]] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            )
            for name in names:
                if name in FORBIDDEN_IMPORTS:
                    offenders.append(f"{path.name}: import {name}")
    assert not offenders, "选股内核不联网、不调数据源（旁路管道负责取数）：\n" + "\n".join(offenders)


def test_builtin_metrics_do_not_read_price_columns():
    for key, spec in METRIC_SPECS.items():
        if not spec.internal:
            continue
        for source in spec.sources:
            column = source.rsplit(".", 1)[-1]
            assert column not in PRICE_COLUMNS, f"{key} 读取了价格类字段 {source}"
    # 成交额是流动性口径（L2），不是价格信号
    assert METRIC_SPECS["avg_amount_20d"].sources == ("bar_daily.amount",)


def test_no_rule_references_a_price_metric():
    for rule in DEFAULT_RULES:
        assert rule.metric_key in METRIC_SPECS
        assert METRIC_SPECS[rule.metric_key].value_type in ("num", "enum", "text")
    for key in METRIC_SPECS:
        assert not any(token in key for token in ("close", "open", "high", "low", "price", "pct_chg", "adj"))


def test_strategy_tables_have_no_price_columns():
    text = SCHEMA.read_text(encoding="utf-8")
    blocks = re.findall(r"CREATE TABLE IF NOT EXISTS (strategy_\w+) \((.*?)\n\);", text, re.DOTALL)
    assert len(blocks) == 6, "研究域应有 6 张 strategy_ 表（规则/命中/快照/持仓/指标/决策）"
    for table, body in blocks:
        columns = {line.split()[0] for line in body.splitlines() if line.strip() and not line.strip().startswith("--")}
        columns -= {"PRIMARY", "UNIQUE", "CREATE"}
        leaked = {column for column in columns if column in PRICE_COLUMNS or "stop" in column or "target" in column}
        assert not leaked, f"{table} 不应有价格/止损类字段：{leaked}"
