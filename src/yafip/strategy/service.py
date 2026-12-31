"""StrategyService：研究域的唯一编排点。

- 任务：strategy.screen（筛选）与 strategy.ingest（旁路指标接入）——辅助任务，直连 TaskCenter.submit，人工触发；
- 旁路接入：校验流水线在 strategy/ingest.py，这里负责解析路径、落库、写 .done 标记与审计；
- 人工处置（I-28）：持仓与决策只由人工填报，命中复核只由人工触发；系统不据此自动判定、不自动改持仓。
- 查询：概览 / 运行历史 / 漏斗 / 池快照 / 命中队列 / 规则清单 / 指标覆盖诊断；
- 写入只经 StrategyRepository，且只在一次事务内完成（筛选：命中 + 快照 + 水位；接入：指标 + 审计）。

L1 只读建议（I-28）：这里没有任何下单、改持仓、价格阈值逻辑；持仓与决策只由人工处置端点填报
（这里只做校验与留痕，不做任何自动判定）。候选池只存快照，绝不写白名单（I-31）。
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterator, Sequence

from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.core.db import Database, now_iso
from yafip.core.task_center import TaskCenter, TaskNotFound, TaskSpec
from yafip.data.market import MARKET_CN_A, MarketError, validate_symbol
from yafip.data.repository import Repository
from yafip.data.staging import commit_lock
from yafip.data.tasks.policy import market_closed, market_local_date
from yafip.strategy.errors import IngestError, RuleError, StrategyError, StrategyNotFound
from yafip.strategy.evaluator import PORTFOLIO, UNIVERSE, iter_funnel, run_portfolio
from yafip.strategy.handlers import (
    EXECUTOR_INGEST,
    EXECUTOR_SCREEN,
    HANDLER_INGEST,
    HANDLER_SCREEN,
    TASK_TYPE_INGEST,
    TASK_TYPE_SCREEN,
)
from yafip.strategy.ingest import (
    FILE_SUFFIXES,
    file_checksum,
    is_processed,
    product_files,
    read_product,
    validate_batch,
    write_done_marker,
)
from yafip.strategy.metrics import ENUM_VALUES, METRIC_SPECS, MetricValue
from yafip.strategy.repository import (
    DATASET_SCREEN,
    SCOPE_SCREEN,
    ASSET_STOCK,
    SNAPSHOT_LAYERS,
    StrategyRepository,
)
from yafip.strategy.rules import (
    DEFAULT_LLM_CONFIDENCE_MIN,
    DEFAULT_RULES,
    MV_THRESHOLD_WAN,
    RULE_VERSION,
    SCOPES,
    Hit,
    Rule,
    rule_row,
    validate_rules,
)

DEFAULT_EVENT_VALID_DAYS = 730
HIT_OUTCOMES = ("VETO", "REVIEW")
ALERT_MODE = "人工运行级：只在你运行筛选时检测，没有定时任务与推送"

# 进度：校验 → 指标视图 → 逐层 → 持仓复跑 → 落库 → 完成
PROGRESS_START = 5.0
PROGRESS_VIEW = 15.0
LAYER_PERCENTS = {"L1": 30.0, "L2": 45.0, "L3": 60.0, "L4": 75.0}
PROGRESS_PORTFOLIO = 85.0
PROGRESS_SAVE = 92.0
# 调试运行（带 symbols）不落库，剔除样例只放进任务结果
DEBUG_SAMPLE_ROWS = 200
DEFAULT_INGEST_MAX_ROWS = 200000
DEFAULT_INGEST_DIR = "data/research/ingest"
DEFAULT_POOL_TOP_N = 50
# strategy.ingest 的任务结果里最多列出多少个文件的明细（其余只计数）
INGEST_RESULT_FILES = 200
# 接入进度：5% 扫描 → 5%~95% 逐文件 → 100% 完成
PROGRESS_INGEST_END = 95.0

# 人工处置（I-28）：系统只留痕，不做自动判定
DECISION_SCOPES = ("candidate", "portfolio")
HUMAN_DECISIONS = ("hold", "add", "reduce", "exit", "reject", "defer")
HUMAN_DECISION_LABEL = {
    "hold": "继续持有", "add": "加仓", "reduce": "减仓", "exit": "清仓", "reject": "不纳入", "defer": "暂缓",
}
POSITION_LAYERS = ENUM_VALUES["position_layer"]
POSITION_LAYER_DEFAULT = "core"
MAX_LINKED_HITS = 500
# 文本字段的长度上限（字符）
TEXT_LIMITS = {"reason": 500, "invalid_condition": 200, "note": 200, "industry_code": 32, "checklist_ver": 32}
DECISION_STATS_NOTE = "仅统计人工填报的决策，不代表实际成交"

_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ST_PREFIXES = ("ST", "*ST")
_RULE_COLUMNS = (
    "rule_id version layer severity scope metric_key op threshold enum_values on_missing score_value "
    "industry_group effective_from enabled note"
).split()


def _iso_date(value: Any, label: str) -> str:
    text = str(value).strip()
    if not _ISO_RE.match(text):
        raise StrategyError(f"{label} 必须是 YYYY-MM-DD（补零），收到：{value}")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise StrategyError(f"{label} 必须是合法日期 YYYY-MM-DD，收到：{value}") from None
    return text


def _positive_int(value: Any, label: str) -> int:
    text = str(value).strip()
    if not text.isdigit() or int(text) < 1:
        raise StrategyError(f"{label} 必须是正整数，收到：{value}")
    return int(text)


def _flag(value: Any, label: str) -> int:
    """查询串里的布尔参数：0/1、true/false、yes/no 都认，其余报错。"""
    text = str(value).strip().lower()
    if text in ("0", "false", "no", "off"):
        return 0
    if text in ("1", "true", "yes", "on"):
        return 1
    raise StrategyError(f"{label} 只能是 0/1，收到：{value}")


def _has_value(value: MetricValue | None, multi: bool) -> bool:
    """覆盖诊断里「这个标的有没有该指标的值」：多值指标要有至少一个值（没有事件不算覆盖）。"""
    if value is None or value.missing:
        return False
    return bool(value.values) if multi else True


def _optional_text(value: Any, label: str, limit: int) -> str | None:
    """可选文本：None / 空串按「没填」；必须是文本，去首尾空白，不超过上限字符。"""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise StrategyError(f"{label} 必须是文本，收到：{value!r}")
    text = value.strip()
    if not text:
        return None
    if len(text) > limit:
        raise StrategyError(f"{label} 不能超过 {limit} 个字符，收到 {len(text)} 个")
    return text


def _ratio(value: Any, label: str) -> float:
    """0~1 的比例：bool、非有限数、越界都不接受。"""
    if value is None or isinstance(value, bool):
        raise StrategyError(f"{label} 必须是 0~1 的数值，收到：{value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise StrategyError(f"{label} 必须是 0~1 的数值，收到：{value!r}") from None
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise StrategyError(f"{label} 必须是 0~1 的数值，收到：{value!r}")
    return number


@dataclass(frozen=True)
class ScreenPlan:
    """一次筛选的已校验参数。symbols 非空 = 调试运行：不写命中、快照与水位。"""

    market: str
    as_of_date: str
    rule_version: int | None
    symbols: tuple[str, ...] | None = None

    @property
    def persisted(self) -> bool:
        return not self.symbols


class StrategyService:
    def __init__(
        self,
        root: Path,
        db: Database,
        repo: Repository,
        config: ConfigService,
        audit: AuditService,
        tasks: TaskCenter,
    ):
        self.root = Path(root)
        self.db = db
        self.repo = repo
        self.config = config
        self.audit = audit
        self.tasks = tasks
        self.store = StrategyRepository(db)

    # -- 基础口径 -----------------------------------------------------------
    @property
    def market(self) -> str:
        return MARKET_CN_A  # 本期只做 CN_A

    def default_as_of(self) -> str:
        """筛选日默认值：市场本地最近**已收盘**的交易日（与增量窗口、市值口径日同口径，I-21 / I-25）。

        盘中截止到市场本地昨日——不能用 MAX(cal_date <= 今天)：交易日历里可能有当天，
        而当天尚未收盘。日历缺失时回落到最新行情日。
        """
        market = self.market
        end = market_local_date(market)
        if not market_closed(market):
            end = (date.fromisoformat(end) - timedelta(days=1)).isoformat()
        latest = self.repo.latest_open_date(market, end)
        if latest:
            return str(latest)
        fallback = self.repo.latest_bar_date(market)
        if not fallback:
            raise StrategyError("交易日历与行情均为空，无法确定筛选日：请先运行元数据全量同步与日K同步")
        return str(fallback)

    def _confidence_min(self) -> float:
        return self.config.get_float("strategy.llm_confidence_min", DEFAULT_LLM_CONFIDENCE_MIN)

    def _event_valid_days(self) -> int:
        return max(0, self.config.get_int("strategy.event_valid_days", DEFAULT_EVENT_VALID_DAYS))

    def _ingest_max_rows(self) -> int:
        return self.config.get_int("strategy.ingest_max_rows", DEFAULT_INGEST_MAX_ROWS)

    def _pool_top_n(self) -> int:
        return self.config.get_int("strategy.pool_top_n", DEFAULT_POOL_TOP_N)

    @property
    def pool_top_n(self) -> int:
        """候选池 L4「只看估值前 N 名」的 N（strategy.pool_top_n）：只影响列表展示，不改变池与判定。"""
        return self._pool_top_n()

    def _ingest_dir_setting(self) -> str:
        return self.config.get_str("strategy.ingest_dir", DEFAULT_INGEST_DIR)

    # -- 任务：提交前校验 -----------------------------------------------------
    def plan_screen(self, params: dict[str, Any] | None) -> ScreenPlan:
        """提交前全量校验（对齐 create_quality_scan / plan_rebuild）：不合法直接抛错，不进队列。"""
        payload = dict(params or {})
        market = str(payload.get("market") or MARKET_CN_A)
        if market != MARKET_CN_A:
            raise StrategyError(f"选股筛选本期只支持 CN_A，收到：{market}")

        latest = self.default_as_of()
        raw_as_of = payload.get("as_of_date")
        if raw_as_of in (None, ""):
            as_of = latest
        else:
            as_of = _iso_date(raw_as_of, "参数 as_of_date")
            if as_of > latest:
                raise StrategyError(f"筛选日 {as_of} 晚于最近已收盘交易日 {latest}：未收盘的数据不能用于判定")
        snapshot = self.store.market_cap_date(market)
        if snapshot is None:
            raise StrategyError("没有市值数据，无法筛选：请先运行「元数据全量同步」")
        if as_of < snapshot:
            raise StrategyError(
                f"筛选日 {as_of} 早于市值快照日 {snapshot}：市值是覆盖写、没有历史，"
                "无法按该日期复现（请使用不早于快照日的筛选日）"
            )

        versions = self.store.rule_versions()
        raw_version = payload.get("rule_version")
        if raw_version in (None, ""):
            rule_version = max(versions) if versions else RULE_VERSION
        else:
            rule_version = _positive_int(raw_version, "参数 rule_version")
            if rule_version != RULE_VERSION and rule_version not in versions:
                raise RuleError(
                    f"规则版本 {rule_version} 不存在（已有：{'、'.join(map(str, versions)) or '无'}）"
                )

        raw_symbols = payload.get("symbols")
        if raw_symbols in (None, "", []):
            symbols = None
        else:
            if isinstance(raw_symbols, str) or not isinstance(raw_symbols, (list, tuple)):
                raise StrategyError("参数 symbols 必须是标的列表")
            cleaned: list[str] = []
            for item in raw_symbols:
                try:
                    symbol = validate_symbol(market, str(item).strip())
                except MarketError as exc:
                    raise StrategyError(f"参数 symbols 含非法 symbol：{item}（{exc}）") from exc
                if symbol not in cleaned:
                    cleaned.append(symbol)
            if not cleaned:
                raise StrategyError("参数 symbols 不能为空列表")
            symbols = tuple(cleaned)
        return ScreenPlan(market, as_of, rule_version, symbols)

    def create_screen(self, params: dict[str, Any] | None = None) -> str:
        """人工触发 strategy.screen（source=manual）。"""
        plan = self.plan_screen(params)
        spec = TaskSpec(
            task_type=TASK_TYPE_SCREEN,
            executor=EXECUTOR_SCREEN,
            market=plan.market,
            source="manual",
            params={
                "task_type": TASK_TYPE_SCREEN,
                "executor": EXECUTOR_SCREEN,
                "market": plan.market,
                "as_of_date": plan.as_of_date,
                "rule_version": plan.rule_version,
                "symbols": list(plan.symbols or []),
            },
            handler=HANDLER_SCREEN,
            lock_key=f"{TASK_TYPE_SCREEN}:{plan.market}",
        )
        return self.tasks.submit(spec)

    # -- 任务：执行 ---------------------------------------------------------
    def _resolve_rules(self, requested: int | None) -> tuple[list[Rule], int]:
        """取启用规则 → (规则列表, 版本号)。

        库里已有该版本的规则行就用库里的（历史版本可复现）；还没有任何规则行（首次运行）
        则用代码里的默认规则。规则种子随后在同一落库事务内写入，被取消的运行不留下任何行。
        """
        versions = self.store.rule_versions()
        version = requested if requested is not None else (max(versions) if versions else RULE_VERSION)
        if version in versions:
            active = self.store.active_rules(version)
        elif version == RULE_VERSION:
            active = [rule for rule in DEFAULT_RULES if rule.enabled]
        else:
            raise RuleError(
                f"规则版本 {version} 不存在（已有：{'、'.join(map(str, versions)) or '无'}）"
            )
        if not active:
            raise RuleError(f"规则版本 {version} 没有启用中的规则")
        validate_rules(active)  # 库里的规则行必须仍然满足契约
        return active, version

    def screen(self, ctx, params: dict[str, Any]) -> dict:
        """strategy.screen 的 handler 主体。

        计算全部在内存里完成（读取在同一只读快照内），最后在一个事务内落库；被取消则零写入。
        """
        ctx.progress(PROGRESS_START, "校验", "检查参数与规则")
        plan = self.plan_screen(params)
        active, version = self._resolve_rules(plan.rule_version)
        confidence_min = self._confidence_min()
        ctx.checkpoint()

        ctx.progress(PROGRESS_VIEW, "构建指标视图", f"筛选日 {plan.as_of_date}")
        with self.store.read_snapshot():
            metrics, meta = self.universe_metrics(plan.as_of_date, plan.symbols)
            positions = self.store.positions(plan.market)
            # 持仓可能不在本次候选全集里（调试运行、或标的不再是上市股票）：单独补一份指标
            missing = [str(row["symbol"]) for row in positions if str(row["symbol"]) not in metrics]
            if missing:
                metrics.update(self.universe_metrics(plan.as_of_date, missing)[0])
            position_views = self.overlay_positions(metrics, positions)
        if not metrics:
            raise StrategyError("CN_A 没有可筛选的股票元数据：请先运行「元数据全量同步」")
        ctx.checkpoint()

        layers = []
        for layer in iter_funnel(metrics, active, llm_confidence_min=confidence_min):
            layers.append(layer)
            percent = LAYER_PERCENTS.get(layer.layer)
            if percent is not None:
                ctx.progress(
                    percent, f"执行 {layer.layer} 规则", f"{layer.layer} 结束后存活 {len(layer.survivors)} 只"
                )
                ctx.checkpoint()

        ctx.progress(PROGRESS_PORTFOLIO, "持仓复跑", f"持仓 {len(position_views)} 只")
        portfolio_hits = run_portfolio(
            position_views, active, sorted(position_views), llm_confidence_min=confidence_min
        )
        ctx.checkpoint()

        final = set(layers[-1].survivors)
        veto_rows: list[tuple[str, Hit]] = []
        review_rows: list[tuple[str, Hit]] = []
        for layer in layers:
            for hit in layer.hits:
                if hit.outcome == "VETO":
                    veto_rows.append((str(hit.symbol), hit))
                elif hit.outcome == "REVIEW" and hit.symbol in final:
                    # 待复核只为走到最终池的标的留痕：被后续层否决的标的无需人工复核
                    review_rows.append((str(hit.symbol), hit))
        portfolio_rows = [(str(hit.symbol), hit) for hit in portfolio_hits]
        liquidity_rules = {rule.rule_id for rule in active if rule.metric_key == "avg_amount_20d"}
        veto_rules: dict[str, set[str]] = {}
        for symbol, hit in veto_rows:
            veto_rules.setdefault(symbol, set()).add(hit.rule_id)
        # 「因无日 K 被否决」只数仅因缺数据落选的标的：同层其它规则（如市值）也否决的不算——
        # 它们本来就会落选，缺数据并没有改变结果。同层多规则命中全部留痕，所以不能按命中行数数。
        no_bars_vetoed = sum(
            1 for symbol, hit_rules in veto_rules.items()
            if hit_rules <= liquidity_rules and symbol in meta["symbols_without_bars"]
        )

        run_id = ctx.task_id
        detected_at = now_iso()
        written: dict[str, Any] = {}
        if plan.persisted:
            ctx.progress(PROGRESS_SAVE, "落库", f"否决 {len(veto_rows)} 条，待复核 {len(review_rows)} 条")
            # 事务内不 checkpoint、不写进度与日志（I-24 同款纪律）；与派生层重建共用提交单写队列
            with commit_lock(), self.db.tx() as conn:
                # 规则种子随首次落库运行写入（启动装配期不产生业务数据；只插入，不更新，I-29）
                self.store.seed_rules(DEFAULT_RULES)
                common = {
                    "market": plan.market, "rule_version": version, "as_of": plan.as_of_date,
                    "run_id": run_id, "detected_at": detected_at,
                }
                written["universe"] = self.store.replace_hits(
                    conn, scope=UNIVERSE, hits=[*veto_rows, *review_rows], **common
                )
                written["portfolio"] = self.store.replace_hits(
                    conn, scope=PORTFOLIO, hits=portfolio_rows, **common
                )
                self.store.save_pool(
                    conn, run_id=run_id, rule_version=version, as_of=plan.as_of_date,
                    market=plan.market, layers=layers, created_at=detected_at,
                )
                # 运行水位只在整次成功落库时推进
                self.repo.set_sync_state(
                    plan.market, plan.as_of_date, dataset=DATASET_SCREEN, scope=SCOPE_SCREEN, status="ok"
                )
            portfolio_alerts = sum(1 for _, hit in portfolio_rows if hit.outcome == "VETO")
            self.audit.write(
                "strategy.screen",
                run_id,
                f"as_of={plan.as_of_date} rule_version={version} pool={len(final)} "
                f"veto={len(veto_rows)} review={len(review_rows)} portfolio_alerts={portfolio_alerts}",
            )

        funnel = [{"layer": layer.layer, "n": len(layer.survivors)} for layer in layers]
        result: dict[str, Any] = {
            "run_id": run_id,
            "market": plan.market,
            "as_of_date": plan.as_of_date,
            "rule_version": version,
            "persisted": plan.persisted,
            "funnel": funnel,
            "pool_size": len(final),
            "veto_count": len(veto_rows),
            "veto_symbols": len({symbol for symbol, _ in veto_rows}),  # 同层多规则全部留痕：条数 ≥ 标的数
            "review_count": len(review_rows),
            "review_symbols": len({symbol for symbol, _ in review_rows}),
            "portfolio_alerts": sum(1 for _, hit in portfolio_rows if hit.outcome == "VETO"),
            "metric_as_of": meta["metric_as_of"],
            "bar_as_of": meta["bar_as_of"],
            "no_bars_vetoed": no_bars_vetoed,
            "hits_written": written,
        }
        if not plan.persisted:
            # 调试运行：不落库，把剔除样例放进任务结果供人工核对
            result["sample"] = [
                {"symbol": hit.symbol, "layer": hit.layer, "rule_id": hit.rule_id,
                 "outcome": hit.outcome, "detail": hit.detail}
                for layer in layers for hit in layer.hits
            ][:DEBUG_SAMPLE_ROWS]
        summary = "，".join(f"{item['layer']}={item['n']}" for item in funnel)
        ctx.log(
            "INFO",
            f"选股筛选完成：筛选日 {plan.as_of_date}，规则版本 {version}，{summary}；"
            f"否决 {len(veto_rows)}，待复核 {len(review_rows)}"
            + ("" if plan.persisted else "（调试运行，未落库）"),
        )
        ctx.progress(100.0, "完成", f"最终池 {len(final)} 只，否决 {len(veto_rows)}，待复核 {len(review_rows)}")
        return result

    # -- 指标视图 -----------------------------------------------------------
    def universe_metrics(
        self, as_of: str, symbols: Sequence[str] | None = None
    ) -> tuple[dict[str, dict[str, MetricValue]], dict[str, Any]]:
        """内置字段 + 旁路字段的只读合并 → (指标视图, 元信息)。调用方负责包在 read_snapshot 里。

        全部读取都带 `<= as_of`：不取未来数据。内置字段取不到值时带缺失原因（进命中 detail）。
        """
        market = self.market
        stocks = self.store.stocks(market, symbols)
        meta: dict[str, Any] = {
            "market": market, "as_of_date": as_of, "symbols": 0, "metric_as_of": None,
            "bar_as_of": None, "window_days": 0, "symbols_without_bars": set(),
        }
        if not stocks:
            return {}, meta
        codes = [str(row["symbol"]) for row in stocks]
        caps = self.store.market_cap(market, as_of, codes)
        window = self.store.amount_window(market, as_of)
        amounts = self.store.average_amounts(market, window, codes)
        without_amount = [code for code in codes if code not in amounts]
        with_bars = self.store.symbols_with_bars(market, without_amount) if without_amount else set()
        whitelist = self.store.whitelist_symbols(market)
        bypass = self.store.latest_metrics(
            market, as_of,
            llm_confidence_min=self._confidence_min(),
            event_valid_days=self._event_valid_days(),
            symbols=codes,
        )
        cap_dates = [value[1] for value in caps.values() if value[1]]
        meta.update(
            symbols=len(codes),
            metric_as_of=max(cap_dates) if cap_dates else None,
            bar_as_of=window[-1] if window else None,
            window_days=len(window),
            symbols_without_bars={code for code in without_amount if code not in with_bars},
        )

        as_of_day = date.fromisoformat(as_of)
        views: dict[str, dict[str, MetricValue]] = {}
        for row in stocks:
            symbol = str(row["symbol"])
            view: dict[str, MetricValue] = {}
            name = str(row["name"] or "").strip().upper()
            if name:
                view["is_st"] = MetricValue("is_st", value=1.0 if name.startswith(_ST_PREFIXES) else 0.0)
            else:
                view["is_st"] = MetricValue("is_st", missing_reason="名称缺失")
            try:
                years = (as_of_day - date.fromisoformat(str(row["list_date"])[:10])).days / 365.25
            except ValueError:
                years = None
            if years is not None:
                view["list_years"] = MetricValue("list_years", value=years)
            else:
                view["list_years"] = MetricValue("list_years", missing_reason="上市日缺失")
            cap = caps.get(symbol)
            if cap is not None:
                view["total_mv"] = MetricValue("total_mv", value=cap[0], as_of_date=cap[1])
            else:
                view["total_mv"] = MetricValue("total_mv", missing_reason="无市值数据")
            if symbol in amounts:
                view["avg_amount_20d"] = MetricValue(
                    "avg_amount_20d", value=amounts[symbol], as_of_date=window[-1] if window else None
                )
            elif symbol in with_bars:
                view["avg_amount_20d"] = MetricValue("avg_amount_20d", missing_reason="窗口内无行情")
            else:
                view["avg_amount_20d"] = MetricValue("avg_amount_20d", missing_reason="无日 K 数据")
            # 仅参考列，不参与准入判定（I-31）
            view["in_whitelist"] = MetricValue("in_whitelist", value=1.0 if symbol in whitelist else 0.0)
            for key, value in bypass.get(symbol, {}).items():
                view.setdefault(key, value)
            # 没有事件行 = 没有事件，不是缺数据
            view.setdefault("event_type", MetricValue("event_type", values=()))
            views[symbol] = view
        return views, meta

    @staticmethod
    def overlay_positions(
        metrics: dict[str, dict[str, MetricValue]], positions: Sequence[dict]
    ) -> dict[str, dict[str, MetricValue]]:
        """持仓标的的指标视图 = 原指标 + 人工填报的 weight / position_layer。"""
        views: dict[str, dict[str, MetricValue]] = {}
        for row in positions:
            symbol = str(row["symbol"])
            view = dict(metrics.get(symbol, {}))
            view["weight"] = MetricValue("weight", value=row["weight"])
            view["position_layer"] = MetricValue("position_layer", text=str(row["layer"] or "core"))
            views[symbol] = view
        return views

    # -- 旁路接入 -----------------------------------------------------------
    @property
    def ingest_dir(self) -> Path:
        """旁路产物目录：strategy.ingest_dir（相对项目根；配置校验保证它是无 `..` 的相对路径）。"""
        return (self.root / self._ingest_dir_setting()).resolve()

    def resolve_ingest_path(self, name: str) -> Path:
        """把接口传入的文件名解析成接入目录里的路径。

        只接受目录内的文件：绝对路径、`..`、经符号链接指到目录外的路径一律拒绝（8001）——
        接口不能变成读任意文件的入口。
        """
        directory = self.ingest_dir
        text = str(name or "").strip().replace("\\", "/")
        if not text:
            raise StrategyError("参数 path 不能为空")
        candidate = (directory / text).resolve()
        if candidate == directory or not candidate.is_relative_to(directory):
            raise StrategyError(f"参数 path 必须是接入目录（{self._ingest_dir_setting()}）里的文件：{name}")
        return candidate

    def ingest_payload(self, payload: dict[str, Any] | None) -> dict:
        """POST /api/strategy/metrics/ingest 的请求体：{rows: [...]} 直接提交一批，
        或 {path: "文件名"} 接入目录里的一个文件（二选一）。"""
        body = dict(payload or {})
        has_rows, has_path = "rows" in body, "path" in body
        if has_rows == has_path:
            raise StrategyError('请求体须二选一：{"rows": [...]} 或 {"path": "接入目录里的文件名"}')
        if has_path:
            return self.ingest_file(self.resolve_ingest_path(str(body["path"])))
        return self.ingest_rows(body["rows"])

    def ingest_rows(self, raw_rows: Any, *, target: str = "JSON") -> dict:
        """接入一批旁路指标（整批成败）：校验不通过抛 IngestError（8003），不写任何行、不留审计。

        低置信度的 LLM 行照常入库，由判定器强制转人工（I-30）。
        """
        batch = validate_batch(raw_rows, max_rows=self._ingest_max_rows(), today=market_local_date(self.market))
        result: dict[str, Any] = {
            "target": target, "received": batch.received, "rows": len(batch.rows),
            "duplicates": batch.duplicates, "inserted": 0, "updated": 0,
        }
        if not batch.rows:
            return result
        # 与筛选落库同款纪律：提交单写队列 + 单事务；审计写在事务内，数据没提交就不会留下「已接入」的记录
        with commit_lock(), self.db.tx() as conn:
            result.update(self.store.ingest_metrics(conn, batch.rows, created_at=now_iso()))
            self.audit.write(
                "strategy.ingest", target,
                f"rows={result['rows']} inserted={result['inserted']} "
                f"updated={result['updated']} duplicates={result['duplicates']}",
            )
        return result

    def ingest_file(self, path: Path) -> dict:
        """接入一个产物文件：读取 → 校验 → 整批入库 → 写 .done 标记（含 checksum，重复扫描时跳过）。"""
        if path.suffix.lower() not in FILE_SUFFIXES:
            raise StrategyError(f"只支持 {' / '.join(FILE_SUFFIXES)} 文件：{path.name}")
        if not path.is_file():
            raise StrategyError(f"接入目录里没有这个文件：{path.name}")
        raw_rows, checksum = read_product(path)
        result = self.ingest_rows(raw_rows, target=path.name)
        # 标记写在数据提交之后：中途崩溃只会让下次扫描把同一份产物再接入一遍（幂等）
        write_done_marker(path, {
            "checksum": checksum, "received": result["received"], "rows": result["rows"],
            "inserted": result["inserted"], "updated": result["updated"],
            "duplicates": result["duplicates"], "ingested_at": now_iso(),
        })
        return {**result, "checksum": checksum}

    def pending_products(self) -> list[Path]:
        """接入目录里尚未处理的产物：没有 .done 标记，或文件在接入之后被替换过。"""
        directory = self.ingest_dir
        if not directory.is_dir():
            return []
        return [path for path in product_files(directory) if not is_processed(path)]

    def create_ingest(self) -> str:
        """人工触发 strategy.ingest（source=manual）。目录不存在也可以提交：任务以空操作成功并写 WARN。"""
        return self.tasks.submit(
            TaskSpec(
                task_type=TASK_TYPE_INGEST,
                executor=EXECUTOR_INGEST,
                market=self.market,
                source="manual",
                params={
                    "task_type": TASK_TYPE_INGEST,
                    "executor": EXECUTOR_INGEST,
                    "market": self.market,
                    "ingest_dir": self._ingest_dir_setting(),
                },
                handler=HANDLER_INGEST,
                lock_key=f"{TASK_TYPE_INGEST}:{self.market}",
            )
        )

    def ingest(self, ctx, params: dict) -> dict:
        """strategy.ingest 的 handler 主体：扫描接入目录，逐文件整批入库。

        目录不存在或没有产物：成功空操作并写 WARN（旁路管道还没产出过数据是正常状态）。
        任一文件校验失败即任务失败：该文件一行不写，此前已处理的文件保留。
        """
        setting = self._ingest_dir_setting()
        result: dict[str, Any] = {
            "market": self.market, "ingest_dir": setting, "directory_exists": False,
            "files": 0, "skipped": 0, "rows": 0, "inserted": 0, "updated": 0, "duplicates": 0, "items": [],
        }
        ctx.progress(PROGRESS_START, "扫描", f"接入目录 {setting}")
        directory = self.ingest_dir
        result["directory_exists"] = directory.is_dir()
        if not result["directory_exists"]:
            ctx.log("WARN", f"接入目录不存在：{setting}（还没有旁路产物，本次未接入数据）")
            ctx.progress(100.0, "完成", "接入目录不存在，未接入数据")
            return result
        files = product_files(directory)
        pending = [path for path in files if not is_processed(path)]
        result.update(files=len(pending), skipped=len(files) - len(pending))
        if not pending:
            note = f"接入目录里没有待接入的文件（{len(files)} 个文件此前已接入）" if files else "接入目录里没有产物文件"
            ctx.log("WARN", note)
            ctx.progress(100.0, "完成", "没有待接入的文件")
            return result

        for index, path in enumerate(pending, 1):
            ctx.checkpoint()
            ctx.progress(
                PROGRESS_START + (PROGRESS_INGEST_END - PROGRESS_START) * (index - 1) / len(pending), "接入", path.name
            )
            try:
                item = self.ingest_file(path)
            except IngestError as exc:
                raise IngestError(
                    f"文件 {path.name}：{exc}。该文件一行都没有写入；此前已接入 {index - 1} 个文件，"
                    f"其后的 {len(pending) - index} 个文件未处理。修正产物后重新运行即可（已接入的文件会自动跳过）",
                    row=exc.row,
                ) from exc
            result["items"].append({"file": path.name, **item})
            for name in ("rows", "inserted", "updated", "duplicates"):
                result[name] += item[name]
            ctx.log(
                "INFO",
                f"已接入 {path.name}：{item['rows']} 行（新增 {item['inserted']}，更新 {item['updated']}，"
                f"批内重复 {item['duplicates']}）",
            )
        if len(result["items"]) > INGEST_RESULT_FILES:
            result["items_truncated"] = len(result["items"]) - INGEST_RESULT_FILES
            result["items"] = result["items"][:INGEST_RESULT_FILES]
        ctx.log(
            "INFO",
            f"旁路指标接入完成：{len(pending)} 个文件，{result['rows']} 行（新增 {result['inserted']}，"
            f"更新 {result['updated']}）。重新运行筛选后才会影响候选池",
        )
        ctx.progress(100.0, "完成", f"{len(pending)} 个文件，{result['rows']} 行")
        return result

    def coverage(self) -> dict:
        """旁路指标覆盖诊断。

        每个旁路指标给出：行数 / 标的数 / 最新指标日期 / 各来源行数 / LLM 低置信行数，以及按最近一次
        筛选的口径日、在最终池里的覆盖情况（缺失数 = 这些标的会因「取不到值」走 on_missing）。
        stale 表示指标在上次筛选之后有过更新：重新运行筛选才会影响候选池。
        """
        market = self.market
        confidence_min = self._confidence_min()
        latest = self.store.latest_run()
        as_of = latest["as_of_date"] if latest else None
        with self.store.read_snapshot():
            stats = self.store.metric_stats(market, llm_confidence_min=confidence_min)
            total_rows = self.store.metric_rows(market)
            pool = self.store.snapshot_symbols(latest["run_id"], "L4") if latest else []
            views = (
                self.store.latest_metrics(
                    market, as_of, llm_confidence_min=confidence_min,
                    event_valid_days=self._event_valid_days(), symbols=pool,
                )
                if pool else {}
            )
        pending = self.pending_products()
        items = []
        for key, spec in METRIC_SPECS.items():
            if spec.internal:
                continue
            covered = [symbol for symbol in pool if _has_value(views.get(symbol, {}).get(key), spec.multi)]
            stat = stats.get(key, {})
            items.append({
                "metric_key": key, "label": spec.label or key, "unit": spec.unit, "value_type": spec.value_type,
                "multi": spec.multi, "on_missing_default": spec.on_missing_default,
                "rows": stat.get("rows", 0), "symbols": stat.get("symbols", 0),
                "latest_as_of": stat.get("latest_as_of"), "latest_created_at": stat.get("latest_created_at"),
                "sources": stat.get("sources", {}), "low_confidence": stat.get("low_confidence", 0),
                "stale_rows": stat.get("stale", 0),
                "pool_covered": len(covered) if pool else None,
                "pool_missing": len(pool) - len(covered) if pool else None,
                "pool_untrusted": (
                    sum(1 for symbol in covered if views[symbol][key].low_confidence(confidence_min)) if pool else None
                ),
            })
        updated_at = max((item["latest_created_at"] for item in items if item["latest_created_at"]), default=None)
        last_run_at = latest["created_at"] if latest else None
        return {
            "market": market,
            "ingest_dir": self._ingest_dir_setting(),
            "ingest_dir_exists": self.ingest_dir.is_dir(),
            "pending_files": len(pending),
            "pending_names": [path.name for path in pending[:10]],
            "metric_rows": total_rows,
            "as_of_date": as_of,
            "pool_size": len(pool) if latest else None,
            "metrics_updated_at": updated_at,
            "last_run_at": last_run_at,
            "stale": bool(updated_at and last_run_at and updated_at >= last_run_at),
            "items": items,
        }

    # -- 人工处置：持仓（只由人工填报） ---------------------------------------
    def _require_stock(self, raw: Any) -> dict:
        """标的必须是元数据里的 CN_A 股票（本期不支持 ETF 等其它品种）。"""
        try:
            symbol = validate_symbol(self.market, str(raw or "").strip())
        except MarketError as exc:
            raise StrategyError(f"标的不合法：{raw}（{exc}）") from None
        row = self.store.instrument(self.market, symbol)
        if row is None:
            raise StrategyNotFound(f"元数据里没有这只标的：{symbol}")
        if row["asset_type"] != ASSET_STOCK:
            raise StrategyError(f"{symbol}（{row['name'] or ''}）是 {row['asset_type']} 而不是股票：本期只支持股票")
        return row

    def _bypass_industry(self, symbol: str) -> str | None:
        """旁路指标里的行业代码（取不晚于今天的最新一行）；没有就返回 None。"""
        with self.store.read_snapshot():
            views = self.store.latest_metrics(
                self.market, market_local_date(self.market), llm_confidence_min=self._confidence_min(),
                event_valid_days=self._event_valid_days(), symbols=[symbol],
            )
        value = views.get(symbol, {}).get("industry_code")
        return None if value is None or value.missing else str(value.text)

    def put_position(self, symbol: str, payload: dict[str, Any] | None = None) -> dict:
        """人工填报一只持仓（新增或覆盖）。

        只写 strategy_position：不改候选池、不触发任何动作（I-28）。下次运行筛选时，
        持仓标的会用 L1 规则复跑并产生告警。
        """
        body = dict(payload or {})
        stock = self._require_stock(symbol)
        code = str(stock["symbol"])
        weight = _ratio(body.get("weight"), "参数 weight")
        layer = body.get("layer")
        layer = POSITION_LAYER_DEFAULT if layer is None or layer == "" else layer
        if layer not in POSITION_LAYERS:
            raise StrategyError(f"参数 layer 应为 {'/'.join(POSITION_LAYERS)}，收到：{layer}")
        industry = _optional_text(body.get("industry_code"), "参数 industry_code", TEXT_LIMITS["industry_code"])
        if industry is None:
            industry = self._bypass_industry(code)
        position = {
            "market": self.market, "symbol": code, "as_of_date": market_local_date(self.market),
            "weight": weight, "layer": layer, "industry_code": industry,
            "invalid_condition": _optional_text(
                body.get("invalid_condition"), "参数 invalid_condition", TEXT_LIMITS["invalid_condition"]
            ),
            "note": _optional_text(body.get("note"), "参数 note", TEXT_LIMITS["note"]),
            "updated_at": now_iso(),
        }
        with commit_lock(), self.db.tx() as conn:
            stored = self.store.upsert_position(conn, position)
            self.audit.write(
                "strategy.position.save", code,
                f"weight={weight} layer={layer} industry_code={industry or ''}",
            )
        return stored

    def delete_position(self, symbol: str) -> str:
        """人工删除一只持仓。下次运行筛选后，它的持仓告警随之清空。"""
        try:
            code = validate_symbol(self.market, str(symbol or "").strip())
        except MarketError as exc:
            raise StrategyError(f"标的不合法：{symbol}（{exc}）") from None
        with commit_lock(), self.db.tx() as conn:
            deleted = self.store.delete_position(conn, self.market, code)
            if not deleted:
                raise StrategyNotFound(f"没有这只持仓：{code}")
            self.audit.write("strategy.position.delete", code, "")
        return code

    def positions(self) -> dict:
        return {"market": self.market, "items": self.store.positions(self.market)}

    # -- 人工处置：决策 ------------------------------------------------------
    @staticmethod
    def _hit_ids(value: Any) -> list[int]:
        if value is None or value == "":
            return []
        if not isinstance(value, (list, tuple)):
            raise StrategyError("参数 hit_ids 必须是命中 id 的列表")
        ids: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise StrategyError(f"参数 hit_ids 只能是正整数 id，收到：{item!r}")
            if item not in ids:
                ids.append(item)
        if len(ids) > MAX_LINKED_HITS:
            raise StrategyError(f"一条决策最多关联 {MAX_LINKED_HITS} 条命中，收到 {len(ids)} 条")
        return ids

    @staticmethod
    def _check_linked(linked: Sequence[dict], hit_ids: Sequence[int], symbol: str) -> None:
        found = {int(row["id"]) for row in linked}
        missing = [item for item in hit_ids if item not in found]
        if missing:
            raise StrategyError(f"关联的命中不存在或不属于本市场：{missing[:5]}")
        others = sorted({str(row["symbol"]) for row in linked if row["symbol"] != symbol})
        if others:
            raise StrategyError(f"只能关联同一标的（{symbol}）的命中，这些命中属于：{'、'.join(others[:3])}")
        done = [int(row["id"]) for row in linked if row["resolved"]]
        if done:
            raise StrategyError(f"命中 {done[:5]} 已复核过，不能再关联到新的决策")

    def record_decision(self, payload: dict[str, Any] | None = None) -> dict:
        """记录一条人工决策；关联的命中在同一事务内置为已复核。

        系统只留痕（I-28）：不据此改持仓、不改候选池，也不对决策做任何「是否合规」的判定。
        """
        body = dict(payload or {})
        stock = self._require_stock(body.get("symbol"))
        code = str(stock["symbol"])
        scope = body.get("scope")
        if scope not in DECISION_SCOPES:
            raise StrategyError(f"参数 scope 应为 {'/'.join(DECISION_SCOPES)}，收到：{scope}")
        decision = body.get("human_decision")
        if decision not in HUMAN_DECISIONS:
            raise StrategyError(f"参数 human_decision 应为 {'/'.join(HUMAN_DECISIONS)} 之一，收到：{decision}")
        today = market_local_date(self.market)
        review_date = body.get("review_date")
        review_date = today if review_date is None or review_date == "" else _iso_date(review_date, "参数 review_date")
        if review_date > today:
            raise StrategyError(f"复核日期 {review_date} 晚于今天 {today}")
        hit_ids = self._hit_ids(body.get("hit_ids"))
        if hit_ids:
            with self.store.read_snapshot():
                self._check_linked(self.store.hits_by_ids(self.market, hit_ids), hit_ids, code)
        stamp = now_iso()  # 决策与关联命中的复核时间取同一时刻
        record = {
            "review_date": review_date, "market": self.market, "symbol": code, "scope": scope,
            "checklist_ver": _optional_text(body.get("checklist_ver"), "参数 checklist_ver", TEXT_LIMITS["checklist_ver"]),
            "human_decision": decision,
            "reason": _optional_text(body.get("reason"), "参数 reason", TEXT_LIMITS["reason"]),
            "invalid_condition": _optional_text(
                body.get("invalid_condition"), "参数 invalid_condition", TEXT_LIMITS["invalid_condition"]
            ),
            "hit_ids": json.dumps(hit_ids),
            "actor": "ui",
            "created_at": stamp,
        }
        with commit_lock(), self.db.tx() as conn:
            decision_id = self.store.add_decision(conn, record)
            self.store.resolve_hits(conn, hit_ids, resolved_at=stamp)
            self.audit.write(
                "strategy.decision", code,
                f"decision={decision} scope={scope} review_date={review_date} "
                f"linked_hits={len(hit_ids)} checklist_ver={record['checklist_ver'] or ''}",
            )
        return self._decision_item({**record, "id": decision_id, "name": stock["name"]})

    @staticmethod
    def _decision_item(row: dict) -> dict:
        try:
            linked = json.loads(row["hit_ids"] or "[]")
        except ValueError:
            linked = []
        return {
            **{key: row[key] for key in ("id", "review_date", "market", "symbol", "name", "scope", "checklist_ver",
                                         "human_decision", "reason", "invalid_condition", "actor", "created_at")},
            "decision_label": HUMAN_DECISION_LABEL.get(str(row["human_decision"]), str(row["human_decision"])),
            "hit_ids": [int(item) for item in linked] if isinstance(linked, list) else [],
        }

    def decisions(
        self, *, scope: str | None = None, symbol: str | None = None, page: int = 1, page_size: int = 50
    ) -> tuple[list[dict], int]:
        """人工决策日志（新的在前）。"""
        if scope is not None and scope not in DECISION_SCOPES:
            raise StrategyError(f"参数 scope 应为 {'/'.join(DECISION_SCOPES)}，收到：{scope}")
        if symbol:
            try:
                symbol = validate_symbol(self.market, str(symbol).strip())
            except MarketError as exc:
                raise StrategyError(f"参数 symbol 不合法：{symbol}（{exc}）") from None
        rows, total = self.store.decisions(
            market=self.market, scope=scope, symbol=symbol, page=page, page_size=page_size
        )
        return [self._decision_item(row) for row in rows], total

    def decision_stats(self) -> dict:
        """按复核月份汇总人工决策——纯展示统计（I-28），不是自动计数，更不是合规判定。"""
        stats = self.store.decision_stats(self.market)
        months = [{"month": month, **stats[month]} for month in sorted(stats, reverse=True)]
        return {
            "market": self.market,
            "total": sum(month["total"] for month in months),
            "months": months,
            "decision_labels": HUMAN_DECISION_LABEL,
            "note": DECISION_STATS_NOTE,
        }

    # -- 人工处置：命中复核 --------------------------------------------------
    def resolve_hit(self, hit_id: int) -> dict:
        """把一条命标记为已复核（幂等：已复核的不再改动、不留第二行审计）。"""
        hit = self.store.hit_by_id(int(hit_id))
        if hit is None or hit["market"] != self.market:
            raise StrategyNotFound(f"命中不存在：{hit_id}")
        with commit_lock(), self.db.tx() as conn:
            changed = self.store.resolve_hits(conn, [int(hit_id)], resolved_at=now_iso())
            if changed:
                self.audit.write(
                    "strategy.hit.resolve", str(hit["symbol"]),
                    f"rule={hit['rule_id']} scope={hit['scope']} outcome={hit['outcome']} as_of={hit['as_of_date']}",
                )
        return {**self.store.hit_by_id(int(hit_id)), "changed": bool(changed)}

    def resolve_hits(self, payload: dict[str, Any] | None = None) -> dict:
        """按规则批量复核：把某条规则尚未复核的命中（可按范围 / 处置 / 筛选日收窄）一次处理掉。

        必须指定 rule_id：批量操作只按规则逐条进行，避免一次误清空整个队列。
        """
        body = dict(payload or {})
        rule_id = str(body.get("rule_id") or "").strip()
        if not rule_id:
            raise StrategyError("批量复核必须指定 rule_id（按规则逐条处理，不能一次清空整个队列）")
        if not self.store.rule_exists(rule_id):
            raise StrategyError(f"规则不存在：{rule_id}")
        scope, outcome = body.get("scope"), body.get("outcome")
        if scope is not None and scope not in SCOPES:
            raise StrategyError(f"参数 scope 应为 {'/'.join(SCOPES)}，收到：{scope}")
        if outcome is not None and outcome not in HIT_OUTCOMES:
            raise StrategyError(f"参数 outcome 应为 {'/'.join(HIT_OUTCOMES)}，收到：{outcome}")
        as_of = None if body.get("as_of_date") in (None, "") else _iso_date(body["as_of_date"], "参数 as_of_date")
        ids = self.store.open_hit_ids(market=self.market, scope=scope, outcome=outcome, rule_id=rule_id, as_of_date=as_of)
        with commit_lock(), self.db.tx() as conn:
            changed = self.store.resolve_hits(conn, ids, resolved_at=now_iso())
            if changed:
                self.audit.write(
                    "strategy.hit.resolve_batch", rule_id,
                    f"scope={scope or 'all'} outcome={outcome or 'all'} as_of={as_of or 'all'} resolved={changed}",
                )
        return {"rule_id": rule_id, "scope": scope, "outcome": outcome, "as_of_date": as_of, "resolved": changed}

    def review_context(self, symbol: str) -> dict:
        """复核页的标的上下文（只读）：持仓、是否在最近一次筛选的最终池里、当期尚未复核的命中。"""
        stock = self._require_stock(symbol)
        code = str(stock["symbol"])
        latest = self.store.latest_run()
        with self.store.read_snapshot():
            position = next((row for row in self.store.positions(self.market) if row["symbol"] == code), None)
            in_pool = code in set(self.store.snapshot_symbols(latest["run_id"], "L4")) if latest else None
            hits = (
                self.store.hits(market=self.market, resolved=0, symbols=[code], page=1, page_size=200)[0]
                if latest else []
            )
        return {
            "market": self.market, "symbol": code, "name": stock["name"], "position": position,
            "latest_run_id": latest["run_id"] if latest else None,
            "as_of_date": latest["as_of_date"] if latest else None,
            "in_pool": in_pool, "open_hits": hits,
        }

    # -- 查询 ---------------------------------------------------------------
    def _require_run(self, run_id: str | None) -> dict:
        if run_id in (None, ""):
            run = self.store.latest_run()
            if run is None:
                raise StrategyNotFound("还没有完成过选股筛选：请先运行一次「选股策略筛选」")
        else:
            run = self.store.run_of(str(run_id))
            if run is None:
                raise StrategyNotFound(f"运行不存在：{run_id}")
        return run

    @staticmethod
    def _require_layer(layer: str) -> str:
        if layer not in SNAPSHOT_LAYERS:
            raise StrategyError(f"参数 layer 应为 {'/'.join(SNAPSHOT_LAYERS)}，收到：{layer}")
        return layer

    def summary(self) -> dict:
        """概览：规则版本、最近运行、漏斗、未解决命中、指标与持仓数、告警模式、白名单对照诊断。"""
        market = self.market
        latest = self.store.latest_run()
        state = self.store.run_state(market)
        hit_counts = self.store.hit_counts(market, latest["as_of_date"]) if latest else {}
        # 待复核队列只数 REVIEW：VETO 是剔除结论，不占人工复核预算
        unresolved = sum(
            count for key, count in hit_counts.items() if key.endswith("REVIEW/open")
        )
        return {
            "market": market,
            "default_as_of": self.default_as_of(),
            "latest_run_id": latest["run_id"] if latest else None,
            "as_of_date": latest["as_of_date"] if latest else None,
            "rule_version": latest["rule_version"] if latest else None,
            "last_success_at": state["last_success_at"] if state else None,
            "funnel": latest["funnel"] if latest else [],
            "pool_size": latest["pool_size"] if latest else 0,
            "runs": len(self.store.runs(500)),
            "rule_versions": self.store.rule_versions(),
            "rules": len(self.store.active_rules(latest["rule_version"])) if latest else 0,
            "metric_rows": self.store.metric_rows(market),
            "pool_top_n": self._pool_top_n(),
            "positions": len(self.store.positions(market)),
            "decisions": self.store.decision_count(market),
            "hit_counts": hit_counts,
            "unresolved_hits": unresolved,
            "alert_mode": ALERT_MODE,
            "diagnostics": self.store.whitelist_diagnostics(market, MV_THRESHOLD_WAN),
        }

    def runs(self, limit: int = 50) -> list[dict]:
        return self.store.runs(limit)

    def prune_snapshots(self, cutoff: str) -> int:
        """供「清理历史记录」调用：删除早于 cutoff 的运行快照；最近一次运行始终保留（概览页依赖它）。"""
        return self.store.prune_snapshots(cutoff)

    def run(self, run_id: str) -> dict:
        """单次运行：快照推导的漏斗 + 任务状态与结果（任务行仍在时；任务被清理后只剩快照）。"""
        run = self._require_run(run_id)
        task = None
        try:
            record = self.tasks.get(run["run_id"])
            task = {key: record.get(key) for key in (
                "status", "progress", "stage", "message", "error", "result",
                "created_at", "started_at", "finished_at",
            )}
            if isinstance(task["result"], str) and task["result"]:
                try:
                    task["result"] = json.loads(task["result"])
                except ValueError:
                    pass
        except TaskNotFound:
            task = None
        return {**run, "task": task}

    def funnel(self, run_id: str | None = None) -> dict:
        """漏斗计数；不指定 run_id 时取最近一次运行（响应里带回实际的 run_id）。"""
        run = self._require_run(run_id)
        return {
            "run_id": run["run_id"],
            "rule_version": run["rule_version"],
            "as_of_date": run["as_of_date"],
            "funnel": run["funnel"],
        }

    def pool(
        self,
        run_id: str | None = None,
        layer: str = "L4",
        page: int = 1,
        page_size: int = 50,
        *,
        top_n: bool = False,
    ) -> tuple[dict, list[dict], int]:
        """某层池快照 → (运行信息, 当前页标的, 总数)。

        top_n=True 时只看得分前 N 名（N 取 strategy.pool_top_n）；它只影响这份列表，不改变池与判定。
        """
        run = self._require_run(run_id)
        self._require_layer(layer)
        items, total = self.store.pool(
            run["run_id"], layer, page=page, page_size=page_size, top_n=self._pool_top_n() if top_n else None
        )
        return run, items, total

    def excluded(self, run_id: str | None = None, layer: str = "L1") -> dict:
        """被剔除明细：被该层否决的标的及其否决原因（L0 是全集，不剔除任何标的）。"""
        run = self._require_run(run_id)
        self._require_layer(layer)
        return {
            "run_id": run["run_id"],
            "as_of_date": run["as_of_date"],
            "layer": layer,
            "items": self.store.excluded(run["run_id"], layer, self.market),
        }

    def export_target(self, run_id: str | None = None, layer: str = "L4") -> dict:
        """导出前校验（必须在开始流式输出前完成，否则错误只能以截断的 CSV 形式出现）。"""
        run = self._require_run(run_id)
        self._require_layer(layer)
        return {"run_id": run["run_id"], "rule_version": run["rule_version"], "as_of_date": run["as_of_date"], "layer": layer}

    def export_rows(self, target: dict) -> Iterator[str]:
        """逐页生成 CSV 文本块；带 run_id / rule_version / as_of_date 列，不在内存里拼完整文件。"""
        buffer = io.StringIO()
        writer = csv.writer(buffer)

        def render(row: list) -> str:
            buffer.seek(0)
            buffer.truncate(0)
            writer.writerow(row)
            return buffer.getvalue()

        layer = target["layer"]
        yield "\ufeff" + render([  # UTF-8 BOM：便于 Excel 直接识别中文
            "run_id", "rule_version", "as_of_date", "layer", "market", "symbol", "name",
            "score", "reason", "in_whitelist",
        ])
        page, size = 1, 500
        while True:
            items, total = self.store.pool(target["run_id"], layer, page=page, page_size=size)
            for item in items:
                yield render([
                    target["run_id"], target["rule_version"], target["as_of_date"], layer, self.market,
                    item["symbol"], item["name"] or "", item["score"] if item["score"] is not None else 0,
                    item["reason"] or "", item["in_whitelist"],
                ])
            if not items or page * size >= total:
                return
            page += 1

    def hits(
        self,
        *,
        scope: str | None = None,
        outcome: str | None = None,
        resolved: int | None = None,
        rule_id: str | None = None,
        as_of_date: str | None = None,
        symbols: Sequence[str] | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict], int]:
        """命中队列。不指定 as_of_date 时看最近一次运行的筛选日（历史筛选日的命中仍在表里）。"""
        if scope is not None and scope not in SCOPES:
            raise StrategyError(f"参数 scope 应为 {'/'.join(SCOPES)}，收到：{scope}")
        if outcome is not None and outcome not in HIT_OUTCOMES:
            raise StrategyError(f"参数 outcome 应为 {'/'.join(HIT_OUTCOMES)}，收到：{outcome}")
        if resolved is not None:
            resolved = _flag(resolved, "参数 resolved")
        if as_of_date in (None, ""):
            latest = self.store.latest_run()
            as_of_date = latest["as_of_date"] if latest else None
        else:
            as_of_date = _iso_date(as_of_date, "参数 as_of_date")
        return self.store.hits(
            market=self.market, scope=scope, outcome=outcome, resolved=resolved, rule_id=rule_id,
            as_of_date=as_of_date, symbols=symbols, page=page, page_size=page_size,
        )

    def rules(self, version: int | None = None) -> dict:
        """规则清单（只读展示）。尚未运行过筛选时给出代码里的默认规则，并标注未写入。"""
        versions = self.store.rule_versions()
        seeded = bool(versions)
        if version is None:
            version = max(versions) if versions else RULE_VERSION
        elif version not in (versions or [RULE_VERSION]):  # 首次运行前只有代码里的版本
            raise RuleError(f"规则版本 {version} 不存在（已有：{'、'.join(map(str, versions)) or '无'}）")
        rows = self.store.rules(version) if seeded else [
            dict(zip(_RULE_COLUMNS, rule_row(rule))) for rule in DEFAULT_RULES
        ]
        items = []
        for row in sorted(rows, key=lambda item: (item["layer"], item["rule_id"])):
            spec = METRIC_SPECS.get(str(row["metric_key"]))
            raw_enum = row["enum_values"]
            try:
                enum_values = json.loads(raw_enum) if isinstance(raw_enum, str) and raw_enum else list(raw_enum or [])
            except ValueError:
                enum_values = []
            items.append({
                **{key: row[key] for key in _RULE_COLUMNS if key != "enum_values"},
                "enabled": int(row["enabled"] or 0),
                "enum_values": enum_values,
                "metric_unit": spec.unit if spec else None,
                "metric_label": spec.label if spec else None,
            })
        return {"version": version, "versions": versions, "seeded": seeded, "items": items}
