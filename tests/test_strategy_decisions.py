"""人工决策闭环：持仓填报、决策留痕、命中复核、月度统计（I-28）。

系统只留痕：填报持仓、记录决策、复核命中都不改候选池、不自动改持仓，也不做任何「是否合规」的判定。
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from conftest import SCREEN_AS_OF, SCREEN_STOCKS, make_strategy_service, run_screen

from yafip.data.tasks.policy import market_local_date
from yafip.strategy.errors import StrategyError, StrategyNotFound
from yafip.strategy.service import DECISION_STATS_NOTE, HUMAN_DECISIONS, HUMAN_DECISION_LABEL

A, G, ST, SMALL = "600519.SH", "601318.SH", "000001.SZ", "000002.SZ"
DOC = {"doc_id": "ann-1", "page": 3, "section": "二", "char_span": [1, 9], "quote": "……保留意见……"}
# 没有旁路数据时，最终池里每只标的的 9 条「字段缺失 → 待复核」命中。
# 顺序与接口一致：SQLite 按二进制序比较 rule_id，连字符小于字母，所以 R-QUA-01 排在 R-QUAL-01 前面
MISSING_REVIEW_RULES = [
    "R-DIV-01", "R-GOV-01", "R-GOV-02", "R-GOV-03", "R-QUA-01", "R-QUAL-01", "R-QUAL-02", "R-QUAL-03", "R-QUAL-04",
]
# 持仓标的在 L1 复跑里得到的 4 条「字段缺失 → 待复核」命中（scope=portfolio）
MISSING_PORTFOLIO_REVIEW_RULES = ["R-GOV-01", "R-GOV-02", "R-GOV-03", "R-QUA-01"]
AUDIT_SELECT = "SELECT action, target, detail FROM audit_log WHERE action=? ORDER BY id"


def hits(service, **filters):
    return service.hits(**filters)[0]


def one_hit(service, rule_id, symbol):
    (hit,) = hits(service, rule_id=rule_id, symbols=[symbol])
    return hit


def audit_rows(db, action):
    return [(row["target"], row["detail"]) for row in db.query(AUDIT_SELECT, (action,))]


def pool_rows(db):
    return [tuple(row) for row in db.query(
        "SELECT run_id, layer, symbol, score, reason FROM strategy_pool_snapshot ORDER BY run_id, layer, symbol")]


def low_confidence_audit(symbol):
    """一条置信度不足的审计意见抽取：最终池里的标的多出一条可回溯的待复核命中。"""
    return {"market": "CN_A", "symbol": symbol, "metric_key": "audit_opinion", "text_value": "保留意见",
            "as_of_date": SCREEN_AS_OF, "source": "llm", "confidence": 0.6, "doc_ref": dict(DOC)}


# ---------------------------------------------------------------------------
# 持仓
# ---------------------------------------------------------------------------
def test_put_position_validates_then_stores_and_audits(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    db.execute(
        "INSERT INTO instrument(market, symbol, name, asset_type, exchange, currency, list_date, status, source, updated_at) "
        "VALUES('CN_A', '513100.SH', '纳指ETF', 'ETF', 'SSE', 'CNY', '2013-05-15', 'L', 'test', '2025-01-06T15:30:00')"
    )
    with pytest.raises(StrategyNotFound, match="元数据里没有"):
        service.put_position("999999.SH", {"weight": 0.1})
    with pytest.raises(StrategyError, match="是 ETF 而不是股票"):
        service.put_position("513100.SH", {"weight": 0.1})
    with pytest.raises(StrategyError, match="标的不合法"):
        service.put_position("600519", {"weight": 0.1})
    for bad in (-0.1, 1.5, "abc", "", None, True, float("nan")):
        with pytest.raises(StrategyError, match="参数 weight 必须是 0~1"):
            service.put_position(A, {"weight": bad})
    with pytest.raises(StrategyError, match="参数 layer 应为 core/watch"):
        service.put_position(A, {"weight": 0.1, "layer": "satellite"})
    with pytest.raises(StrategyError, match="参数 note 不能超过 200 个字符"):
        service.put_position(A, {"weight": 0.1, "note": "长" * 201})
    with pytest.raises(StrategyError, match="参数 industry_code 必须是文本"):
        service.put_position(A, {"weight": 0.1, "industry_code": 27})
    with pytest.raises(StrategyError, match="参数 invalid_condition 必须是文本"):
        service.put_position(A, {"weight": 0.1, "invalid_condition": ["x"]})
    assert db.scalar("SELECT COUNT(*) FROM strategy_position") == 0
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action LIKE 'strategy.position%'") == 0, "校验不通过不留任何痕迹"

    stored = service.put_position("600519.sh", {"weight": "0.12", "layer": "watch", "invalid_condition": " 扣非转亏 ", "note": "观察仓"})
    assert stored == {
        "market": "CN_A", "symbol": A, "as_of_date": market_local_date("CN_A"), "weight": 0.12, "layer": "watch",
        "industry_code": None, "invalid_condition": "扣非转亏", "note": "观察仓", "updated_at": stored["updated_at"],
    }, "标的规范化、文本去空白；没有旁路行业数据时行业代码为空"
    assert audit_rows(db, "strategy.position.save") == [(A, "weight=0.12 layer=watch industry_code=")]

    again = service.put_position(A, {"weight": 0.2, "layer": "core", "industry_code": "C27"})
    assert (again["weight"], again["layer"], again["industry_code"]) == (0.2, "core", "C27")
    assert db.scalar("SELECT COUNT(*) FROM strategy_position") == 1, "同一标的覆盖而不是新增"
    assert len(audit_rows(db, "strategy.position.save")) == 2
    assert service.positions() == {"market": "CN_A", "items": [{**again, "name": "贵州茅台"}]}


def test_industry_code_defaults_to_the_bypass_metric_unless_filled(tmp_path):
    _, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([{"market": "CN_A", "symbol": G, "metric_key": "industry_code", "text_value": "C33",
                         "as_of_date": SCREEN_AS_OF}])
    assert service.put_position(G, {"weight": 0.05})["industry_code"] == "C33"
    assert service.put_position(G, {"weight": 0.05, "industry_code": "C99"})["industry_code"] == "C99", "填了就以填报为准"


def test_positions_only_take_effect_on_the_next_screen_run(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    pool_before = pool_rows(db)
    service.put_position(ST, {"weight": 0.3})
    service.put_position(A, {"weight": 0.1})
    assert hits(service, scope="portfolio") == [], "填报持仓本身不产生任何命中"
    assert pool_rows(db) == pool_before, "也不动已有的候选池快照"

    _, result = run_screen(service, task_id="run-2")
    alerts = {(hit["symbol"], hit["rule_id"]): (hit["outcome"], hit["detail"]) for hit in hits(service, scope="portfolio")}
    assert alerts[(ST, "R-ST-01")] == ("VETO", "is_st=1 == 1")
    assert all(hit["outcome"] == "REVIEW" for hit in hits(service, scope="portfolio", symbols=[A]))
    assert result["portfolio_alerts"] == 1
    assert [row[3] for row in pool_rows(db) if row[0] == "run-2"] == [row[3] for row in pool_before], "持仓不改变候选池"
    weights = {row["symbol"]: row["weight"] for row in service.positions()["items"]}
    assert weights == {A: 0.1, ST: 0.3}, "筛选不改持仓"

    service.delete_position(ST)
    with pytest.raises(StrategyNotFound, match="没有这只持仓"):
        service.delete_position(ST)
    assert audit_rows(db, "strategy.position.delete") == [(ST, "")]
    run_screen(service, task_id="run-3")
    assert {hit["symbol"] for hit in hits(service, scope="portfolio")} == {A}, "移除持仓后，它的告警随下次运行清空"


# ---------------------------------------------------------------------------
# 决策与关联命中
# ---------------------------------------------------------------------------
def test_record_decision_resolves_linked_hits_and_leaves_one_audit_row(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([low_confidence_audit(A), low_confidence_audit(G)])
    run_screen(service)
    linked_hit = one_hit(service, "R-GOV-01", A)
    assert linked_hit["resolved"] == 0 and "LLM 置信度 0.6" in linked_hit["detail"]

    result = service.record_decision({
        "symbol": "600519.sh", "scope": "candidate", "human_decision": "hold",
        "reason": "审计意见已人工核对，为带强调事项段的无保留意见", "invalid_condition": "扣非转亏即清仓",
        "checklist_ver": "checklist-v1", "hit_ids": [linked_hit["id"]],
    })
    assert result == {
        "id": 1, "review_date": market_local_date("CN_A"), "market": "CN_A", "symbol": A, "name": "贵州茅台",
        "scope": "candidate", "checklist_ver": "checklist-v1", "human_decision": "hold",
        "reason": "审计意见已人工核对，为带强调事项段的无保留意见", "invalid_condition": "扣非转亏即清仓",
        "actor": "ui", "created_at": result["created_at"], "decision_label": "继续持有", "hit_ids": [linked_hit["id"]],
    }
    stored = dict(db.query_one("SELECT * FROM strategy_decision WHERE id=1"))
    assert stored["hit_ids"] == f"[{linked_hit['id']}]" and stored["created_at"]
    reviewed = service.store.hit_by_id(linked_hit["id"])
    assert (reviewed["resolved"], reviewed["resolved_at"]) == (1, stored["created_at"]), "关联的命中在同一事务内置为已复核"
    assert [hit["rule_id"] for hit in hits(service, symbols=[A], resolved=0)] == [r for r in MISSING_REVIEW_RULES if r != "R-GOV-01"]
    assert one_hit(service, "R-GOV-01", G)["resolved"] == 0, "别的标的的命中不受影响"
    assert audit_rows(db, "strategy.decision") == [(
        A, f"decision=hold scope=candidate review_date={market_local_date('CN_A')} linked_hits=1 checklist_ver=checklist-v1",
    )]
    assert db.scalar("SELECT COUNT(*) FROM strategy_decision") == len(audit_rows(db, "strategy.decision"))
    assert service.positions()["items"] == [] and result["human_decision"] == "hold"


def test_invalid_decisions_are_rejected_without_any_trace(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([low_confidence_audit(A), low_confidence_audit(G)])
    run_screen(service)
    own = one_hit(service, "R-GOV-01", A)["id"]
    foreign = one_hit(service, "R-GOV-01", G)["id"]
    good = {"symbol": A, "scope": "candidate", "human_decision": "hold"}
    done = service.record_decision({**good, "hit_ids": [own]})
    open_count = len(hits(service, resolved=0))

    cases = [
        ({"scope": "candidate", "human_decision": "hold"}, "标的不合法"),
        ({**good, "symbol": "999999.SH"}, "元数据里没有"),
        ({**good, "symbol": "513100.SH"}, "元数据里没有"),
        ({**good, "scope": "universe"}, "参数 scope 应为 candidate/portfolio"),
        ({**good, "human_decision": "buy"}, "参数 human_decision 应为 hold/add/reduce/exit/reject/defer"),
        ({**good, "review_date": "2999-01-01"}, "晚于今天"),
        ({**good, "review_date": "2026-13-01"}, "YYYY-MM-DD"),
        ({**good, "reason": "长" * 501}, "参数 reason 不能超过 500 个字符"),
        ({**good, "hit_ids": "abc"}, "hit_ids 必须是命中 id 的列表"),
        ({**good, "hit_ids": [True]}, "只能是正整数 id"),
        ({**good, "hit_ids": [0]}, "只能是正整数 id"),
        ({**good, "hit_ids": [999999]}, "命中不存在"),
        ({**good, "hit_ids": [foreign]}, "只能关联同一标的"),
        ({**good, "hit_ids": [own]}, "已复核过"),
        ({**good, "hit_ids": list(range(1, 502))}, "最多关联 500 条"),
    ]
    for payload, fragment in cases:
        with pytest.raises(StrategyError, match=fragment):  # 元数据里没有标的时是 404（StrategyNotFound），同属 8001
            service.record_decision(payload)
    assert len(hits(service, resolved=0)) == open_count, "被拒绝的请求不改任何命中的复核状态"
    assert db.scalar("SELECT COUNT(*) FROM strategy_decision") == 1 and done["hit_ids"] == [own]
    assert len(audit_rows(db, "strategy.decision")) == 1
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule_hit WHERE resolved=1") == 1


def test_decisions_list_and_monthly_stats(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    quality = one_hit(service, "R-QUAL-01", A)["id"]
    first = service.record_decision({"symbol": A, "scope": "candidate", "human_decision": "hold",
                                     "review_date": "2025-01-06", "hit_ids": [quality]})
    second = service.record_decision({"symbol": A, "scope": "portfolio", "human_decision": "reduce",
                                      "review_date": "2025-01-15"})
    third = service.record_decision({"symbol": G, "scope": "candidate", "human_decision": "reject",
                                     "review_date": "2024-12-20"})
    fourth = service.record_decision({"symbol": G, "scope": "portfolio", "human_decision": "exit",
                                      "review_date": "2024-12-05", "reason": "触及失效条件"})

    items, total = service.decisions()
    assert total == 4 and [item["id"] for item in items] == [second["id"], first["id"], third["id"], fourth["id"]]
    assert [item["decision_label"] for item in items] == ["减仓", "继续持有", "不纳入", "清仓"]
    assert {item["name"] for item in items} == {"贵州茅台", "中国平安"}
    assert service.decisions(scope="candidate")[1] == 2
    assert [item["human_decision"] for item in service.decisions(symbol=G)[0]] == ["reject", "exit"]
    assert [item["human_decision"] for item in service.decisions(page=2, page_size=3)[0]] == ["exit"]
    for kwargs, fragment in (({"scope": "universe"}, "参数 scope"), ({"symbol": "600519"}, "参数 symbol 不合法")):
        with pytest.raises(StrategyError, match=fragment):
            service.decisions(**kwargs)

    stats = service.decision_stats()
    assert (stats["market"], stats["total"], stats["note"]) == ("CN_A", 4, DECISION_STATS_NOTE)
    assert stats["months"] == [
        {"month": "2025-01", "total": 2, "by_decision": {"hold": 1, "reduce": 1},
         "by_scope": {"candidate": 1, "portfolio": 1}, "linked": 1},
        {"month": "2024-12", "total": 2, "by_decision": {"reject": 1, "exit": 1},
         "by_scope": {"candidate": 1, "portfolio": 1}, "linked": 0},
    ], "按复核月份汇总；linked 是关联了命中的决策条数——纯展示统计，不做任何合规判定"
    assert stats["decision_labels"] == HUMAN_DECISION_LABEL and len(HUMAN_DECISIONS) == 6
    assert db.scalar("SELECT COUNT(*) FROM strategy_decision WHERE human_decision NOT IN (%s)"
                     % ",".join("?" * 6), tuple(HUMAN_DECISIONS)) == 0


# ---------------------------------------------------------------------------
# 命中复核
# ---------------------------------------------------------------------------
def test_resolve_hit_marks_it_once_and_a_veto_can_be_reviewed_too(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    quality = one_hit(service, "R-QUAL-01", A)
    open_before = service.summary()["unresolved_hits"]

    result = service.resolve_hit(quality["id"])
    assert (result["resolved"], result["changed"], result["rule_id"], result["symbol"]) == (1, True, "R-QUAL-01", A)
    assert result["resolved_at"]
    again = service.resolve_hit(quality["id"])
    assert (again["changed"], again["resolved_at"]) == (False, result["resolved_at"]), "幂等：已复核的不再改动"
    assert service.summary()["unresolved_hits"] == open_before - 1, "待复核队列只数未复核的"

    st = one_hit(service, "R-ST-01", ST)
    assert service.resolve_hit(st["id"])["changed"] is True, "否决命中也可以标记为人工核对过"
    assert audit_rows(db, "strategy.hit.resolve") == [
        (A, f"rule=R-QUAL-01 scope=universe outcome=REVIEW as_of={SCREEN_AS_OF}"),
        (ST, f"rule=R-ST-01 scope=universe outcome=VETO as_of={SCREEN_AS_OF}"),
    ]
    with pytest.raises(StrategyNotFound, match="命中不存在"):
        service.resolve_hit(999999)

    run_screen(service, task_id="run-2")
    assert service.store.hit_by_id(quality["id"])["resolved"] == 1, "原样重跑：结论没变，人工复核状态保留"


def test_batch_resolve_works_rule_by_rule_and_is_audited_once(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    with pytest.raises(StrategyError, match="必须指定 rule_id"):
        service.resolve_hits({})
    with pytest.raises(StrategyError, match="规则不存在"):
        service.resolve_hits({"rule_id": "R-NOPE"})
    for payload, fragment in (
        ({"rule_id": "R-QUAL-01", "scope": "x"}, "参数 scope"),
        ({"rule_id": "R-QUAL-01", "outcome": "SCORE"}, "参数 outcome"),
        ({"rule_id": "R-QUAL-01", "as_of_date": "2025-1-6"}, "YYYY-MM-DD"),
    ):
        with pytest.raises(StrategyError, match=fragment):
            service.resolve_hits(payload)

    result = service.resolve_hits({"rule_id": "R-QUA-01", "scope": "universe", "outcome": "REVIEW"})
    assert result == {"rule_id": "R-QUA-01", "scope": "universe", "outcome": "REVIEW", "as_of_date": None, "resolved": 2}
    assert {hit["resolved"] for hit in hits(service, rule_id="R-QUA-01")} == {1}
    assert {hit["resolved"] for hit in hits(service, rule_id="R-GOV-02")} == {0}, "别的规则不受影响"
    assert service.resolve_hits({"rule_id": "R-QUA-01"})["resolved"] == 0, "已复核的不再改动，也不重复留审计"
    assert service.resolve_hits({"rule_id": "R-DIV-01", "as_of_date": SCREEN_AS_OF})["resolved"] == 2
    assert service.resolve_hits({"rule_id": "R-QUAL-01", "as_of_date": "2020-01-01"})["resolved"] == 0
    assert audit_rows(db, "strategy.hit.resolve_batch") == [
        ("R-QUA-01", "scope=universe outcome=REVIEW as_of=all resolved=2"),
        ("R-DIV-01", f"scope=all outcome=all as_of={SCREEN_AS_OF} resolved=2"),
    ]

    run_screen(service, task_id="run-2")
    assert {hit["resolved"] for hit in hits(service, rule_id="R-QUAL-01")} == {0}
    assert {hit["resolved"] for hit in hits(service, rule_id="R-QUA-01")} == {1}, "原样重跑不丢人工复核状态"
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule_hit WHERE resolved=1") == 4


# ---------------------------------------------------------------------------
# I-28：只留痕
# ---------------------------------------------------------------------------
def test_manual_actions_never_change_the_pool_or_positions(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    service.put_position(G, {"weight": 0.2, "layer": "core"})
    pool = pool_rows(db)
    position = dict(db.query_one("SELECT * FROM strategy_position"))
    quality = one_hit(service, "R-QUAL-01", A)["id"]
    hit_count = db.scalar("SELECT COUNT(*) FROM strategy_rule_hit")

    # 决策说「清仓」「不纳入」：只是留痕，持仓与候选池都不动
    service.record_decision({"symbol": G, "scope": "portfolio", "human_decision": "exit"})
    service.record_decision({"symbol": A, "scope": "candidate", "human_decision": "reject", "hit_ids": [quality]})
    service.resolve_hits({"rule_id": "R-DIV-01"})
    assert pool_rows(db) == pool, "人工处置不改候选池快照"
    assert dict(db.query_one("SELECT * FROM strategy_position")) == position, "系统不自动改持仓"
    assert db.scalar("SELECT COUNT(*) FROM strategy_rule_hit") == hit_count, "人工处置不新增命中"


def test_manual_writes_happen_in_one_transaction_under_commit_lock(tmp_path, monkeypatch):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    quality = one_hit(service, "R-QUAL-01", A)["id"]
    calls: list[tuple[str, bool, bool]] = []
    lock_held = {"value": False}

    @contextmanager
    def fake_lock():
        lock_held["value"] = True
        try:
            yield
        finally:
            lock_held["value"] = False

    monkeypatch.setattr("yafip.strategy.service.commit_lock", fake_lock)
    store, audit = service.store, service.audit
    wrapped = {name: getattr(store, name) for name in ("upsert_position", "delete_position", "add_decision", "resolve_hits")}
    original_write = audit.write
    manual_actions = {"strategy.position.save", "strategy.position.delete", "strategy.decision"}

    def wrap_store(name):
        def inner(conn, *args, **kwargs):
            calls.append((name, db.connect().in_transaction, lock_held["value"]))
            return wrapped[name](conn, *args, **kwargs)
        return inner

    def audit_wrapper(action, target="", detail="", actor="ui"):
        if action in manual_actions:
            calls.append((action, db.connect().in_transaction, lock_held["value"]))
        return original_write(action, target, detail, actor)

    for name in wrapped:
        monkeypatch.setattr(store, name, wrap_store(name))
    monkeypatch.setattr(audit, "write", audit_wrapper)

    service.put_position(A, {"weight": 0.1})
    service.record_decision({"symbol": A, "scope": "portfolio", "human_decision": "hold", "hit_ids": [quality]})
    service.delete_position(A)
    assert [name for name, _, _ in calls] == [
        "upsert_position", "strategy.position.save", "add_decision", "resolve_hits", "strategy.decision",
        "delete_position", "strategy.position.delete",
    ]
    assert all(in_tx and locked for _, in_tx, locked in calls), calls
    assert not db.connect().in_transaction


# ---------------------------------------------------------------------------
# 复核页的标的上下文
# ---------------------------------------------------------------------------
def test_review_context_shows_position_pool_membership_and_open_hits(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    with pytest.raises(StrategyNotFound, match="元数据里没有"):
        service.review_context("999999.SH")
    service.put_position("600519.sh", {"weight": 0.1})
    run_screen(service)

    context = service.review_context(A)
    assert (context["symbol"], context["name"], context["in_pool"], context["as_of_date"], context["latest_run_id"]) == (
        A, "贵州茅台", True, SCREEN_AS_OF, "run-1",
    )
    assert context["position"]["weight"] == 0.1
    # 它也是持仓：持仓 L1 复跑的 4 条待复核在前，候选池的 9 条在后
    expected_open = [(scope, rule, "REVIEW", 0) for scope, rules in (
        ("portfolio", MISSING_PORTFOLIO_REVIEW_RULES), ("universe", MISSING_REVIEW_RULES)) for rule in rules]
    assert [(hit["scope"], hit["rule_id"], hit["outcome"], hit["resolved"]) for hit in context["open_hits"]] == expected_open
    small = service.review_context(SMALL)
    assert (small["in_pool"], small["position"]) == (False, None)
    assert [(hit["rule_id"], hit["outcome"]) for hit in small["open_hits"]] == [("R-SIZE-01", "VETO")]
    assert service.review_context("600519.sh")["symbol"] == A

    service.resolve_hit(context["open_hits"][0]["id"])
    assert len(service.review_context(A)["open_hits"]) == 12, "已复核的命中从待复核上下文里消失"

    service.put_position(ST, {"weight": 0.1})
    run_screen(service, task_id="run-2")
    holding = service.review_context(ST)
    assert holding["position"]["weight"] == 0.1 and holding["in_pool"] is False
    assert [(hit["scope"], hit["rule_id"]) for hit in holding["open_hits"]] == [
        ("portfolio", "R-GOV-01"), ("portfolio", "R-GOV-02"), ("portfolio", "R-GOV-03"), ("portfolio", "R-QUA-01"),
        ("portfolio", "R-ST-01"), ("universe", "R-ST-01"),
    ], "持仓标的：候选池与持仓两个范围的命中都列出来"
