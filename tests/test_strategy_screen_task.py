"""strategy.screen 任务：提交校验、进度与取消、落库与幂等、命中替换与已复核延续、调试运行、持仓告警。"""
from __future__ import annotations

import json
import time

import pytest
from conftest import (
    SCREEN_AS_OF,
    SCREEN_PASS_AMOUNT,
    SCREEN_PASS_MV,
    SCREEN_STOCK_A,
    SCREEN_STOCK_G,
    SCREEN_STOCKS,
    FakeContext,
    make_strategy_service as build,
    run_screen as run,
    seed_screen_data,
)

from yafip.core.cancel_token import TaskCancelled
from yafip.core.db import now_iso
from yafip.strategy import service as service_module
from yafip.strategy.errors import RuleError, StrategyError
from yafip.strategy.handlers import EXECUTOR_SCREEN, HANDLER_SCREEN, TASK_TYPE_SCREEN
from yafip.strategy.repository import DATASET_SCREEN, SCOPE_SCREEN
from yafip.strategy.rules import DEFAULT_RULES, MV_THRESHOLD_WAN
from yafip.strategy.service import ALERT_MODE

NEXT_DAY = "2025-01-07"
AMT_OK = SCREEN_PASS_AMOUNT
A, G = SCREEN_STOCK_A, SCREEN_STOCK_G


class CancellingContext(FakeContext):
    """第 N 次 checkpoint 时抛出取消。"""

    def __init__(self, cancel_at: int, task_id: str = "cancel-run"):
        super().__init__(task_id)
        self.cancel_at = cancel_at
        self.checkpoints = 0

    def checkpoint(self) -> None:
        self.checkpoints += 1
        if self.checkpoints >= self.cancel_at:
            self.cancelled = True
            raise TaskCancelled("任务已被取消")


def rows(db, sql, params=()):
    return [dict(row) for row in db.query(sql, params)]


def count(db, table, where="1=1", params=()):
    return int(db.scalar(f"SELECT COUNT(*) FROM {table} WHERE {where}", tuple(params), 0))


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def test_screen_persists_rules_pool_hits_and_watermark(tmp_path):
    db, service, _ = build(tmp_path)
    ctx, result = run(service)
    symbols = {layer: [row["symbol"] for row in rows(db, "SELECT symbol FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer=?", (layer,))]
               for layer in ("L0", "L1", "L2", "L3", "L4")}

    assert result["funnel"] == [
        {"layer": "L0", "n": 7}, {"layer": "L1", "n": 5}, {"layer": "L2", "n": 2},
        {"layer": "L3", "n": 2}, {"layer": "L4", "n": 2},
    ]
    assert symbols["L1"] == sorted(["600519.SH", "000002.SZ", "600000.SH", "600036.SH", "601318.SH"])
    assert symbols["L4"] == [A, G]
    assert result["pool_size"] == 2 and result["persisted"] is True
    # ST、上市年限、市值、成交额、无日 K：五条否决
    assert result["veto_count"] == 5
    # 旁路未接入：走到最终池的 2 只各有 9 条「字段缺失 → 待复核」
    assert result["review_count"] == 18 and result["review_symbols"] == 2
    assert result["portfolio_alerts"] == 0 and result["no_bars_vetoed"] == 1
    assert result["metric_as_of"] == SCREEN_AS_OF and result["bar_as_of"] == SCREEN_AS_OF
    assert result["run_id"] == "run-1" and result["rule_version"] == 1

    assert count(db, "strategy_rule") == len(DEFAULT_RULES)
    assert count(db, "strategy_pool_snapshot") == 7 + 5 + 2 + 2 + 2
    assert count(db, "strategy_rule_hit", "scope='universe'") == 23
    state = rows(db, "SELECT * FROM sync_state WHERE dataset=? AND scope=?", (DATASET_SCREEN, SCOPE_SCREEN))
    assert len(state) == 1 and state[0]["last_trade_date"] == SCREEN_AS_OF and state[0]["status"] == "ok"
    assert count(db, "audit_log", "action='strategy.screen'") == 1

    no_bars = rows(db, "SELECT detail, outcome FROM strategy_rule_hit WHERE symbol='600036.SH'")
    assert no_bars == [{"detail": "字段缺失：avg_amount_20d（无日 K 数据）", "outcome": "VETO"}]


def test_progress_is_monotonic_and_ends_with_summary_log(tmp_path):
    _, service, _ = build(tmp_path)
    ctx, _ = run(service)
    percents = [entry[0] for entry in ctx.progress_log]
    assert percents[0] == 5.0 and percents[-1] == 100.0
    assert percents == sorted(percents)
    stages = [entry[1] for entry in ctx.progress_log]
    assert stages[-1] == "完成"
    assert any(stage.startswith("执行 L") for stage in stages) and "持仓复跑" in stages and "落库" in stages
    assert any("选股筛选完成" in message for _, message in ctx.logs)


def test_layers_are_persisted_with_score_and_review_reasons(tmp_path):
    db, service, _ = build(tmp_path)
    run(service)
    final = rows(db, "SELECT symbol, score, reason FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer='L4' ORDER BY symbol")
    assert [row["symbol"] for row in final] == [A, G]
    assert all(row["score"] == 0.0 for row in final), "估值分位缺失不加分"
    # 待复核原因跨层累计：L1 的 4 条旁路缺失 + L3 的 5 条 = 9 条（层内按规则 ID 排序）
    reasons = final[0]["reason"].split("；")
    assert len(reasons) == 9 and reasons[0].startswith("R-GOV-01：字段缺失：audit_opinion")
    assert reasons[4].startswith("R-DIV-01：字段缺失：fcf_div_cover")
    assert reasons[-1].startswith("R-QUAL-04：字段缺失：debt_ratio")
    l1 = rows(db, "SELECT reason FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer='L1' AND symbol='000002.SZ'")
    assert len(l1[0]["reason"].split("；")) == 4, "L1 快照记录当时的待复核原因（该标的随后在 L2 被否决）"


def test_screen_runs_end_to_end_through_task_center(tmp_path):
    db, service, tasks = build(tmp_path)
    task_id = service.create_screen({})
    deadline = time.time() + 10
    while time.time() < deadline and tasks.get(task_id)["status"] not in ("SUCCESS", "FAILED", "KILLED"):
        time.sleep(0.02)
    record = tasks.get(task_id)
    assert record["status"] == "SUCCESS", record["error"]
    assert json.loads(record["result"])["pool_size"] == 2
    assert record["task_type"] == TASK_TYPE_SCREEN and record["executor"] == EXECUTOR_SCREEN
    assert record["handler"] == HANDLER_SCREEN and record["source"] == "manual" and record["market"] == "CN_A"
    assert record["lock_key"] == "strategy.screen:CN_A"


# ---------------------------------------------------------------------------
# 提交校验
# ---------------------------------------------------------------------------
def test_create_screen_validates_before_queueing(tmp_path):
    db, service, tasks = build(tmp_path)
    task_id = service.create_screen({"as_of_date": "", "rule_version": None, "symbols": []})
    deadline = time.time() + 10
    while time.time() < deadline and tasks.get(task_id)["status"] not in ("SUCCESS", "FAILED", "KILLED"):
        time.sleep(0.02)
    assert tasks.get(task_id)["status"] == "SUCCESS"
    params = json.loads(tasks.get(task_id)["params"])
    assert params["as_of_date"] == SCREEN_AS_OF and params["symbols"] == []
    assert params["task_type"] == TASK_TYPE_SCREEN and params["executor"] == EXECUTOR_SCREEN


@pytest.mark.parametrize(
    "params, error, fragment",
    [
        ({"as_of_date": "2025-1-6"}, StrategyError, "as_of_date"),
        ({"as_of_date": "2025-02-30"}, StrategyError, "as_of_date"),
        ({"as_of_date": NEXT_DAY}, StrategyError, "晚于最近已收盘交易日"),
        ({"as_of_date": "2024-12-31"}, StrategyError, "早于市值快照日"),
        ({"rule_version": "abc"}, StrategyError, "rule_version"),
        ({"rule_version": 0}, StrategyError, "rule_version"),
        ({"rule_version": 99}, RuleError, "不存在"),
        ({"symbols": "600519.SH"}, StrategyError, "symbols"),
        ({"symbols": ["bad"]}, StrategyError, "symbols"),
        ({"symbols": ["   "]}, StrategyError, "symbols"),
        ({"market": "HK"}, StrategyError, "CN_A"),
    ],
)
def test_invalid_params_are_rejected_without_creating_tasks(tmp_path, params, error, fragment):
    db, service, tasks = build(tmp_path)
    with pytest.raises(error, match=fragment):
        service.create_screen(params)
    items, total = tasks.list()
    assert items == [] and total == 0
    assert count(db, "strategy_rule") == 0 and count(db, "strategy_pool_snapshot") == 0


def test_as_of_may_be_after_last_bar_date_but_not_after_last_closed_day(tmp_path, monkeypatch):
    """收盘后还没跑增量：筛选日可以晚于行情日，窗口取 bar_daily 最近 20 个交易日（B19）。"""
    db, service, _ = build(tmp_path)
    seed_screen_data(db, [], days=[NEXT_DAY])
    monkeypatch.setattr(service_module, "market_local_date", lambda market: "2025-01-08")
    monkeypatch.setattr(service_module, "market_closed", lambda market: True)
    plan = service.plan_screen({"as_of_date": NEXT_DAY})
    assert plan.as_of_date == NEXT_DAY and plan.persisted
    _, result = run(service, {"as_of_date": NEXT_DAY})
    assert result["bar_as_of"] == SCREEN_AS_OF and result["pool_size"] == 2
    # 01-08 不在交易日历里：不是已收盘的交易日
    with pytest.raises(StrategyError, match="晚于最近已收盘交易日"):
        service.plan_screen({"as_of_date": "2025-01-08"})


def test_default_as_of_is_last_closed_trading_day(tmp_path, monkeypatch):
    """盘中截止到昨日：不能用 MAX(cal_date <= 今天)，日历里的今天尚未收盘。"""
    db, service, _ = build(tmp_path)
    seed_screen_data(db, [], days=[NEXT_DAY])
    monkeypatch.setattr(service_module, "market_local_date", lambda market: "2025-01-07")
    monkeypatch.setattr(service_module, "market_closed", lambda market: False)
    assert service.default_as_of() == SCREEN_AS_OF
    monkeypatch.setattr(service_module, "market_closed", lambda market: True)
    assert service.default_as_of() == NEXT_DAY


def test_missing_market_cap_data_is_rejected(tmp_path):
    db, service, _ = build(tmp_path, [{"symbol": "600519.SH", "mv": None, "amount": AMT_OK}])
    with pytest.raises(StrategyError, match="没有市值数据"):
        service.create_screen({})
    # 市值行存在但筛选日早于它：覆盖写无历史，直接拒绝而不是让全池被否决
    db, service, _ = build(tmp_path / "b")
    with pytest.raises(StrategyError, match="早于市值快照日"):
        service.plan_screen({"as_of_date": "2025-01-03"})


@pytest.mark.parametrize("kwargs, fragment", [({"mv_unit": "元"}, "市值单位"), ({"amount_unit": "元"}, "成交额单位")])
def test_unit_mismatch_fails_closed(tmp_path, kwargs, fragment):
    db, service, _ = build(tmp_path, seed=False)
    seed_screen_data(db, SCREEN_STOCKS, **kwargs)
    with pytest.raises(StrategyError, match=fragment):
        run(service)


# ---------------------------------------------------------------------------
# 幂等、命中替换与已复核延续
# ---------------------------------------------------------------------------
def test_rerun_same_day_keeps_a_snapshot_per_run_and_no_duplicate_hits(tmp_path):
    db, service, _ = build(tmp_path)
    _, first = run(service, task_id="run-1")
    _, second = run(service, task_id="run-2")
    assert count(db, "strategy_pool_snapshot") == 36
    assert count(db, "strategy_rule_hit") == 23, "同筛选日重跑不得产生重复命中"
    assert second["hits_written"]["universe"] == {"inserted": 0, "kept": 23, "updated": 0, "deleted": 0, "inherited": 0}
    assert first["hits_written"]["universe"]["inserted"] == 23
    assert service.runs()[0]["run_id"] == "run-2" and len(service.runs()) == 2


def test_stale_hits_are_deleted_and_resolved_state_kept_on_rerun(tmp_path):
    db, service, _ = build(tmp_path)
    run(service)
    # 人工造一条「不会再复现」的命中，并把一条真实命中标为已复核
    db.execute(
        "INSERT INTO strategy_rule_hit(rule_id, rule_version, scope, market, symbol, as_of_date, outcome, detail, run_id, detected_at) "
        "VALUES('R-LAW-01', 1, 'universe', 'CN_A', ?, ?, 'VETO', '旧数据', 'old', ?)",
        (A, SCREEN_AS_OF, now_iso()),
    )
    kept_id = db.scalar("SELECT id FROM strategy_rule_hit WHERE rule_id='R-GOV-02' AND symbol=?", (A,))
    db.execute("UPDATE strategy_rule_hit SET resolved=1, resolved_at=? WHERE id=?", (now_iso(), kept_id))
    assert count(db, "strategy_rule_hit") == 24

    _, result = run(service, task_id="run-2")
    assert count(db, "strategy_rule_hit") == 23
    assert count(db, "strategy_rule_hit", "rule_id='R-LAW-01'") == 0, "未复现的旧命中应被删除"
    assert result["hits_written"]["universe"] == {"inserted": 0, "kept": 23, "updated": 0, "deleted": 1, "inherited": 0}
    assert db.scalar("SELECT resolved FROM strategy_rule_hit WHERE id=?", (kept_id,)) == 1, "复现的命中保留已复核"


AUDIT_DOC = {"doc_id": "ann-1", "page": 3, "section": "二", "char_span": [1, 9], "quote": "……保留意见……"}


def ingest_audit_opinions(service):
    """旁路接入后的审计意见：中国平安是非标（否决）；贵州茅台是置信度不足的抽取（转人工，原因变了）。"""
    service.ingest_rows([
        {"market": "CN_A", "symbol": G, "metric_key": "audit_opinion", "text_value": "保留意见", "as_of_date": SCREEN_AS_OF},
        {"market": "CN_A", "symbol": A, "metric_key": "audit_opinion", "text_value": "保留意见", "as_of_date": SCREEN_AS_OF,
         "source": "llm", "confidence": 0.6, "doc_ref": AUDIT_DOC},
    ])


def test_rerun_with_new_data_rewrites_hits_whose_outcome_or_reason_changed(tmp_path):
    """同一筛选日、数据变了：命中表的唯一键不含处置与依据，不能把「键相同」当成「同一条命中」。

    修复前只按键判断「已存在」：旁路数据接入后由「字段缺失 → 转人工」变成「否决」的命中，旧的待复核
    留在队列里、新的否决没有写入；原因变了的命中也还是旧文案。
    """
    db, service, _ = build(tmp_path)
    run(service)
    before = {(r["symbol"], r["rule_id"]): r for r in rows(db, "SELECT * FROM strategy_rule_hit")}
    assert before[(G, "R-GOV-01")]["outcome"] == "REVIEW" and before[(A, "R-QUAL-01")]["outcome"] == "REVIEW"
    ingest_audit_opinions(service)
    service.ingest_rows([
        {"market": "CN_A", "symbol": A, "metric_key": "roe_5y_mean", "value": 0.2, "as_of_date": SCREEN_AS_OF},
    ])

    _, result = run(service, task_id="run-2")
    after = {(r["symbol"], r["rule_id"]): r for r in rows(db, "SELECT * FROM strategy_rule_hit")}
    veto = after[(G, "R-GOV-01")]
    assert (veto["outcome"], veto["detail"], veto["id"], veto["run_id"]) == (
        "VETO", "audit_opinion=保留意见 NOT_IN [标准无保留]", before[(G, "R-GOV-01")]["id"], "run-2",
    ), "处置变了：同一行原地更新为新结论，行号不变"
    review = after[(A, "R-GOV-01")]
    assert (review["outcome"], review["id"]) == ("REVIEW", before[(A, "R-GOV-01")]["id"])
    assert review["detail"].startswith("LLM 置信度 0.6 不足"), "原因变了：更新为新原因"
    assert json.loads(review["evidence_ref"])["doc_ref"] == AUDIT_DOC, "证据随结论一起更新"
    assert (A, "R-QUAL-01") not in after, "有了 ROE 数据且达标：这条待复核不再成立"
    assert sum(1 for (symbol, _), hit in after.items() if symbol == G) == 1, "中国平安没走到最终池：只留下否决它的那一条"
    # 任务结果里的计数与表里的行一致（修复前结果里的否决数会多于表里的行数，表里还留着过时的待复核）
    assert result["veto_count"] == count(db, "strategy_rule_hit", "outcome='VETO'") == 6
    assert result["review_count"] == count(db, "strategy_rule_hit", "outcome='REVIEW'") == 8
    written = result["hits_written"]["universe"]
    assert written == {"inserted": 0, "kept": 12, "updated": 2, "deleted": 9, "inherited": 0}
    assert written["kept"] + written["updated"] + written["inserted"] == len(after) == 14


def test_resolved_state_is_reset_when_the_hit_changes_on_rerun(tmp_path):
    """已复核只对原来的那条结论有意义：同一筛选日重跑后处置或原因变了，复核状态重新判定。"""
    db, service, _ = build(tmp_path)
    run(service)
    db.execute("UPDATE strategy_rule_hit SET resolved=1, resolved_at=? WHERE rule_id='R-GOV-01'", (now_iso(),))
    run(service, task_id="run-2")
    assert {r["resolved"] for r in rows(db, "SELECT resolved FROM strategy_rule_hit WHERE rule_id='R-GOV-01'")} == {1}, \
        "原样复现：保留已复核"

    ingest_audit_opinions(service)
    run(service, task_id="run-3")
    assert {r["resolved"] for r in rows(db, "SELECT resolved FROM strategy_rule_hit WHERE rule_id='R-GOV-01'")} == {0}, \
        "结论变了（一条变成否决、一条换了转人工原因）：重新打开"


def test_resolved_state_carries_over_to_next_period_only_when_reason_unchanged(tmp_path):
    db, service, _ = build(tmp_path)
    # 给 A 一条旁路指标：分红覆盖 1.0 倍 → R-DIV-01 待复核（原因会随数值变化）
    db.execute(
        "INSERT INTO strategy_metric(market, symbol, metric_key, period, value, as_of_date, source, created_at) "
        "VALUES('CN_A', ?, 'fcf_div_cover', '3Y', 1.0, ?, 'external', ?)",
        (A, SCREEN_AS_OF, now_iso()),
    )
    run(service, task_id="day-1")
    div = "(rule_id='R-DIV-01' AND symbol=? AND as_of_date=?)"
    assert db.scalar(f"SELECT detail FROM strategy_rule_hit WHERE {div}", (A, SCREEN_AS_OF)) == "fcf_div_cover=1 < 1.5"
    db.execute(
        "UPDATE strategy_rule_hit SET resolved=1, resolved_at=? WHERE symbol=? AND as_of_date=? AND rule_id IN ('R-GOV-02', 'R-DIV-01')",
        (now_iso(), A, SCREEN_AS_OF),
    )

    # 下一期：交易日历与市值快照前进一天，分红覆盖降到 0.5（原因变了）
    seed_screen_data(db, [], days=[NEXT_DAY])
    db.execute("UPDATE instrument_metric SET as_of_date=? WHERE market='CN_A'", (NEXT_DAY,))
    db.execute("UPDATE strategy_metric SET value=0.5, as_of_date=? WHERE symbol=? AND metric_key='fcf_div_cover'", (NEXT_DAY, A))

    _, result = run(service, {"as_of_date": NEXT_DAY}, task_id="day-2")
    inherited = rows(
        db, "SELECT rule_id, resolved FROM strategy_rule_hit WHERE symbol=? AND as_of_date=? AND rule_id IN ('R-GOV-02', 'R-DIV-01') ORDER BY rule_id",
        (A, NEXT_DAY),
    )
    assert inherited == [
        {"rule_id": "R-DIV-01", "resolved": 0},   # 原因变化：重新打开
        {"rule_id": "R-GOV-02", "resolved": 1},   # 仍是字段缺失：延续已复核
    ]
    assert result["hits_written"]["universe"]["inherited"] == 1
    # 上一期的命中留作历史，不被删除
    assert count(db, "strategy_rule_hit", "as_of_date=?", (SCREEN_AS_OF,)) == 23
    assert service.summary()["as_of_date"] == NEXT_DAY


def test_prune_snapshots_keeps_the_latest_run(tmp_path):
    db, service, _ = build(tmp_path)
    run(service, task_id="old")
    db.execute("UPDATE strategy_pool_snapshot SET created_at='2020-01-01T00:00:00' WHERE run_id='old'")
    run(service, task_id="new")
    assert service.prune_snapshots("2024-01-01T00:00:00") == 18
    assert count(db, "strategy_pool_snapshot") == 18
    assert service.prune_snapshots("2024-01-01T00:00:00") == 0, "最近一次运行始终保留"


# ---------------------------------------------------------------------------
# 取消与调试运行
# ---------------------------------------------------------------------------
def test_cancelled_run_writes_nothing(tmp_path):
    db, service, _ = build(tmp_path)
    ctx = CancellingContext(cancel_at=3)   # 第 3 次 checkpoint：L1 之后
    with pytest.raises(TaskCancelled):
        service.screen(ctx, {})
    for table in ("strategy_rule", "strategy_pool_snapshot", "strategy_rule_hit"):
        assert count(db, table) == 0, table
    assert count(db, "sync_state", "dataset=?", (DATASET_SCREEN,)) == 0
    assert count(db, "audit_log", "action='strategy.screen'") == 0


def test_debug_run_with_symbols_writes_nothing_but_returns_sample(tmp_path):
    db, service, _ = build(tmp_path)
    _, result = run(service, {"symbols": ["000001.SZ", A]}, task_id="debug")
    assert result["persisted"] is False
    assert result["funnel"][0] == {"layer": "L0", "n": 2} and result["pool_size"] == 1
    sample = {(item["symbol"], item["rule_id"]) for item in result["sample"]}
    assert ("000001.SZ", "R-ST-01") in sample and ("600519.SH", "R-GOV-01") in sample
    for table in ("strategy_rule", "strategy_pool_snapshot", "strategy_rule_hit"):
        assert count(db, table) == 0, table
    assert count(db, "sync_state", "dataset=?", (DATASET_SCREEN,)) == 0
    # 调试运行不改变最近运行
    assert service.runs() == []


# ---------------------------------------------------------------------------
# 持仓告警
# ---------------------------------------------------------------------------
def test_positions_get_alerts_but_are_never_modified(tmp_path):
    db, service, _ = build(tmp_path)
    stamp = now_iso()
    db.execute(
        "INSERT INTO strategy_position(market, symbol, as_of_date, weight, layer, note, updated_at) "
        "VALUES('CN_A', '000001.SZ', ?, 0.1, 'core', '人工填报', ?)",
        (SCREEN_AS_OF, stamp),
    )
    before = rows(db, "SELECT * FROM strategy_position")
    _, result = run(service)
    assert result["portfolio_alerts"] == 1
    portfolio = rows(db, "SELECT symbol, rule_id, outcome, scope FROM strategy_rule_hit WHERE scope='portfolio' ORDER BY rule_id")
    assert ("R-ST-01", "VETO", "portfolio") in {(r["rule_id"], r["outcome"], r["scope"]) for r in portfolio}
    assert all(row["symbol"] == "000001.SZ" for row in portfolio)
    assert rows(db, "SELECT * FROM strategy_position") == before, "筛选不得改动持仓（I-28）"
    # 历史命中里不会混入持仓告警
    assert count(db, "strategy_rule_hit", "scope='universe'") == 23


def test_position_alerts_are_replaced_when_position_is_removed(tmp_path):
    db, service, _ = build(tmp_path)
    stamp = now_iso()
    db.execute(
        "INSERT INTO strategy_position(market, symbol, as_of_date, weight, layer, updated_at) VALUES('CN_A', '000001.SZ', ?, 0.1, 'core', ?)",
        (SCREEN_AS_OF, stamp),
    )
    run(service, task_id="with-position")
    assert count(db, "strategy_rule_hit", "scope='portfolio'") > 0
    db.execute("DELETE FROM strategy_position")
    run(service, task_id="no-position")
    assert count(db, "strategy_rule_hit", "scope='portfolio'") == 0


def test_summary_reports_alert_mode_and_counts(tmp_path):
    _, service, _ = build(tmp_path)
    empty = service.summary()
    assert empty["latest_run_id"] is None and empty["unresolved_hits"] == 0
    assert empty["alert_mode"] == ALERT_MODE and "人工运行级" in ALERT_MODE
    assert empty["diagnostics"]["large_cap_total"] == 6 and empty["diagnostics"]["large_cap_without_bars"] == 1
    run(service)
    summary = service.summary()
    assert summary["latest_run_id"] == "run-1" and summary["pool_size"] == 2
    assert summary["unresolved_hits"] == 18 and summary["rules"] == len(DEFAULT_RULES)
    assert summary["diagnostics"]["threshold_wan"] == MV_THRESHOLD_WAN
    assert summary["positions"] == 0 and summary["metric_rows"] == 0
