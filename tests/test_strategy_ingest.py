"""旁路指标接入：校验流水线、整批成败、幂等写入、接入目录与任务、接入后筛选生效、覆盖诊断。

设计稿 §2.5；红线 I-27（只经仓储写入、单事务）、I-28（内核不取数）、I-30（低置信 LLM 行只转人工）。
"""
from __future__ import annotations

import csv
import io
import json
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from conftest import (
    SCREEN_AS_OF,
    SCREEN_STOCKS,
    FakeContext,
    make_strategy_service,
    run_ingest,
    run_screen,
)

from yafip.core.cancel_token import TaskCancelled
from yafip.strategy import ingest
from yafip.strategy.errors import IngestError, StrategyError
from yafip.strategy.ingest import validate_batch
from yafip.strategy.metrics import METRIC_SPECS

A, G = "600519.SH", "601318.SH"
TODAY = "2026-12-30"
DOC = {"doc_id": "ann-2026-001", "page": 3, "section": "二", "char_span": [120, 168], "quote": "因涉嫌信息披露违法违规被立案调查"}
WINDOW = {"window_start": "2020-01-06", "window_end": "2025-01-06", "excluded_ratio": 0.04}
GOOD = {"market": "CN_A", "symbol": A, "metric_key": "roe_5y_mean", "value": 0.2, "as_of_date": SCREEN_AS_OF}
LLM_AUDIT = {
    "market": "CN_A", "symbol": A, "metric_key": "audit_opinion", "text_value": "标准无保留",
    "as_of_date": SCREEN_AS_OF, "source": "llm", "confidence": 0.9, "doc_ref": dict(DOC),
}
PE = {
    "market": "CN_A", "symbol": A, "metric_key": "pe_pct_5y", "value": 0.3, "as_of_date": SCREEN_AS_OF,
    "calc_version": "pct-v1", "doc_ref": dict(WINDOW),
}
# 一只「质地合格」的股票需要的全部旁路指标：都不命中任何规则
SOUND = {
    "deduct_np_5y_min": {"value": 1.2e8}, "roe_5y_mean": {"value": 0.20}, "ocf_np_ratio_3y": {"value": 1.10},
    "deduct_ratio": {"value": 0.92}, "debt_ratio": {"value": 0.35}, "fcf_div_cover": {"value": 2.40},
    "pledge_ratio": {"value": 0.05}, "goodwill_ratio": {"value": 0.02},
    "audit_opinion": {"text_value": "标准无保留"},
}
# 每只没有旁路数据的股票会产生的「字段缺失 → 待复核」命中数（L1 四条 + L3 五条）
MISSING_REVIEW_RULES = 9
BYPASS_KEYS = sorted(key for key, spec in METRIC_SPECS.items() if not spec.internal)


def variant(base, **changes):
    row = dict(base)
    row.update(changes)
    return row


def without(base, name):
    row = dict(base)
    row.pop(name)
    return row


def rows_of(db, symbol=None):
    sql = "SELECT * FROM strategy_metric" + (" WHERE symbol=?" if symbol else "") + " ORDER BY id"
    return [dict(row) for row in db.query(sql, (symbol,) if symbol else ())]


def sound_rows(symbol=A, as_of=SCREEN_AS_OF):
    return [
        {"market": "CN_A", "symbol": symbol, "metric_key": key, "as_of_date": as_of, **fields}
        for key, fields in SOUND.items()
    ]


def write(path: Path, text: str, encoding="utf-8") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=encoding)
    return path


def csv_of(*rows) -> str:
    """把若干行写成与产物格式一致的 CSV 文本（列为 ingest.COLUMNS，缺的值留空）。"""
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(ingest.COLUMNS), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({key: ("" if row.get(key) is None else row[key]) for key in ingest.COLUMNS})
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# 校验流水线（纯函数）
# ---------------------------------------------------------------------------
def test_pipeline_normalizes_rows_and_collapses_batch_duplicates():
    rows = [
        variant(GOOD, symbol="600519.sh", value="0.28", unit="ratio"),
        variant(GOOD, value=0.30),  # 与上一行唯一键相同：后者覆盖
        variant(LLM_AUDIT, metric_key="event_type", text_value="立案调查", confidence=0.9),
        variant(LLM_AUDIT, metric_key="event_type", text_value="资金占用", confidence=0.5),
        variant(PE, doc_ref=json.dumps(WINDOW)),  # CSV 里的 doc_ref 是 JSON 文本
        variant(LLM_AUDIT, source="external", confidence=None, doc_ref=None),
    ]
    batch = validate_batch(rows, max_rows=100, today=TODAY)
    assert (batch.received, len(batch.rows), batch.duplicates) == (6, 5, 1)
    roe = next(row for row in batch.rows if row["metric_key"] == "roe_5y_mean")
    assert roe == {
        "market": "CN_A", "symbol": A, "metric_key": "roe_5y_mean", "period": "5Y", "value": 0.30,
        "text_value": None, "unit": None, "as_of_date": SCREEN_AS_OF, "source": "external",
        "doc_ref": None, "confidence": None, "calc_version": "",
    }
    # 同一天的两条事件没有给 period：缺省标识取「日期 + 事件类型」，互不覆盖
    events = sorted((row["period"], row["confidence"]) for row in batch.rows if row["metric_key"] == "event_type")
    assert events == [(f"{SCREEN_AS_OF}:立案调查", 0.9), (f"{SCREEN_AS_OF}:资金占用", 0.5)]
    percentile = next(row for row in batch.rows if row["metric_key"] == "pe_pct_5y")
    assert percentile["calc_version"] == "pct-v1" and json.loads(percentile["doc_ref"]) == WINDOW
    audit = next(row for row in batch.rows if row["metric_key"] == "audit_opinion")
    assert audit["period"] == "" and audit["source"] == "external" and audit["doc_ref"] is None


@pytest.mark.parametrize(
    "label, bad, fragment",
    [
        ("缺少 market", without(GOOD, "market"), "缺少 market"),
        ("本期只接 CN_A", variant(GOOD, market="HK"), "只接入 CN_A"),
        ("symbol 必须带交易所后缀", variant(GOOD, symbol="600519"), "symbol 不合法"),
        ("指标键必须注册", variant(GOOD, metric_key="foo"), "未在指标键字典注册"),
        ("内置指标不接受旁路接入", variant(GOOD, metric_key="total_mv"), "内置指标"),
        ("数值型指标的 value 不能为空", variant(GOOD, value=""), "value 不能为空"),
        ("数值型指标不接受 text_value", variant(GOOD, text_value="0.2"), "text_value 应为空"),
        ("value 必须是有限数值", variant(GOOD, value="很高"), "不是有限数值"),
        ("NaN 不是数值", variant(GOOD, value=float("nan")), "不是有限数值"),
        ("枚举不得越界", variant(GOOD, metric_key="audit_opinion", value=None, text_value="无保留"), "枚举白名单"),
        ("文本型指标的 text_value 不能为空", variant(GOOD, metric_key="industry_code", value=None, text_value=""), "text_value 不能为空"),
        ("文本型指标不接受 value", variant(GOOD, metric_key="industry_code", value=3, text_value="C27"), "value 应为空"),
        ("period 必须是规范报告期", variant(GOOD, period="3Y"), "period 应为「5Y」"),
        ("事件类之外的指标不接受自由 period", variant(LLM_AUDIT, period="2026Q3"), "period 应为「空」"),
        ("需要 calc_version 的键不能缺", without(PE, "calc_version"), "calc_version 为当前口径"),
        ("calc_version 只认当前口径", variant(PE, calc_version="pct-v0"), "当前口径「pct-v1」"),
        ("不使用 calc_version 的键不接受它", variant(GOOD, calc_version="x"), "不使用 calc_version"),
        ("估值分位是 0~1 的分位值", variant(PE, value=1.5), "0~1 的分位值"),
        ("估值分位必须申报口径", variant(PE, doc_ref={"doc_id": "x"}), "缺少：window_start"),
        ("排除比例超过上限不得入库", variant(PE, doc_ref={**WINDOW, "excluded_ratio": 0.35}), "排除比例为 35%"),
        ("窗口起止不能颠倒", variant(PE, doc_ref={**WINDOW, "window_start": "2026-01-01"}), "窗口起止颠倒"),
        ("LLM 行必须带原文坐标", without(LLM_AUDIT, "doc_ref"), "必须带 doc_ref"),
        ("原文坐标五字段齐全", variant(LLM_AUDIT, doc_ref={k: v for k, v in DOC.items() if k != "quote"}), "缺少原文坐标字段"),
        ("char_span 是两个递增的非负整数", variant(LLM_AUDIT, doc_ref={**DOC, "char_span": [10, 3]}), "char_span"),
        ("doc_ref 必须是 JSON 对象", variant(LLM_AUDIT, doc_ref="{not json"), "不是合法 JSON"),
        ("不接入未来数据", variant(GOOD, as_of_date="2999-01-01"), "不接入未来数据"),
        ("日期必须补零", variant(GOOD, as_of_date="2025-1-6"), "YYYY-MM-DD"),
        ("日期不能是紧凑格式", variant(GOOD, as_of_date="20250106"), "YYYY-MM-DD"),
        ("来源只能是三种之一", variant(GOOD, source="wiki"), "source 只能是"),
        ("置信度是 0~1", variant(LLM_AUDIT, confidence=1.5), "confidence 应是 0~1"),
        ("每一行必须是对象", "600519.SH,roe_5y_mean", "每一行必须是对象"),
    ],
)
def test_invalid_row_is_reported_with_its_row_number(label, bad, fragment):
    with pytest.raises(IngestError, match=fragment) as caught:
        validate_batch([GOOD, variant(GOOD, symbol=G), bad], max_rows=100, today=TODAY)
    assert caught.value.row == 3, label
    assert str(caught.value).startswith("第 3 行："), str(caught.value)


def test_row_limit_and_payload_shape_are_checked_before_rows():
    with pytest.raises(IngestError, match="超过单批上限 2") as caught:
        validate_batch([GOOD, GOOD, GOOD], max_rows=2, today=TODAY)
    assert caught.value.row is None  # 文件级错误没有行号
    for payload in (None, "rows", {"rows": "x"}, {"rows": {"a": 1}}):
        with pytest.raises(IngestError, match="必须是行数组"):
            validate_batch(payload, max_rows=10, today=TODAY)
    assert validate_batch({"rows": [GOOD]}, max_rows=10, today=TODAY).rows[0]["symbol"] == A
    assert validate_batch([], max_rows=10, today=TODAY).rows == []


# ---------------------------------------------------------------------------
# 写入：整批成败、单事务、幂等
# ---------------------------------------------------------------------------
def test_invalid_batch_writes_nothing_and_leaves_no_audit(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    with pytest.raises(IngestError, match="第 2 行") as caught:
        service.ingest_rows([GOOD, variant(GOOD, symbol=G, metric_key="foo")])
    assert (caught.value.code, caught.value.http_status, caught.value.row) == ("8003", 400, 2)
    assert rows_of(db) == []
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='strategy.ingest'") == 0


def test_ingest_writes_rows_and_audit_inside_one_transaction_under_commit_lock(tmp_path, monkeypatch):
    db, service, _ = make_strategy_service(tmp_path)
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
    original_metric, original_write = store.ingest_metrics, audit.write

    def metric_wrapper(conn, rows, **kwargs):
        calls.append(("ingest_metrics", db.connect().in_transaction, lock_held["value"]))
        return original_metric(conn, rows, **kwargs)

    def audit_wrapper(action, target="", detail="", actor="ui"):
        calls.append((action, db.connect().in_transaction, lock_held["value"]))
        return original_write(action, target, detail, actor)

    monkeypatch.setattr(store, "ingest_metrics", metric_wrapper)
    monkeypatch.setattr(audit, "write", audit_wrapper)

    result = service.ingest_rows(sound_rows() + [variant(PE, symbol=G)], target="roe.csv")
    assert result == {
        "target": "roe.csv", "received": 10, "rows": 10, "duplicates": 0, "inserted": 10, "updated": 0,
    }
    assert [name for name, _, _ in calls] == ["ingest_metrics", "strategy.ingest"]
    assert all(in_tx and locked for _, in_tx, locked in calls), calls
    assert not db.connect().in_transaction, "接入后事务已提交"
    stored = {(row["symbol"], row["metric_key"]): row for row in rows_of(db)}
    roe = stored[(A, "roe_5y_mean")]
    assert (roe["period"], roe["value"], roe["source"]) == ("5Y", 0.20, "external")
    assert roe["created_at"]
    assert stored[(A, "audit_opinion")]["text_value"] == "标准无保留"
    assert stored[(G, "pe_pct_5y")]["calc_version"] == "pct-v1"
    detail = db.scalar("SELECT detail FROM audit_log WHERE action='strategy.ingest' AND target='roe.csv'")
    assert detail == "rows=10 inserted=10 updated=0 duplicates=0"


def test_reingesting_the_same_product_is_idempotent_and_keeps_row_ids(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    first = service.ingest_rows(sound_rows())
    ids = [row["id"] for row in rows_of(db)]
    second = service.ingest_rows(sound_rows())
    assert (first["inserted"], second["inserted"], second["updated"]) == (len(SOUND), 0, len(SOUND))
    assert [row["id"] for row in rows_of(db)] == ids, "已有命中的证据指向这些行号，重复接入不能改变它们"
    # 取值更新也保留行号
    roe_id = next(row["id"] for row in rows_of(db, A) if row["metric_key"] == "roe_5y_mean")
    service.ingest_rows([variant(GOOD, value=0.31)])
    roe = next(row for row in rows_of(db) if row["metric_key"] == "roe_5y_mean")
    assert (roe["id"], roe["value"]) == (roe_id, 0.31)
    assert db.scalar("SELECT COUNT(*) FROM strategy_metric") == len(SOUND)


def test_rows_from_different_sources_coexist_and_tushare_wins_on_read(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    service.ingest_rows([variant(GOOD, value=0.20), variant(GOOD, value=0.25, source="tushare")])
    assert sorted(row["source"] for row in rows_of(db)) == ["external", "tushare"]
    view = service.store.latest_metrics("CN_A", SCREEN_AS_OF, llm_confidence_min=0.75, event_valid_days=730)
    assert (view[A]["roe_5y_mean"].value, view[A]["roe_5y_mean"].source) == (0.25, "tushare")


def test_empty_batch_is_a_no_op(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    assert service.ingest_rows([])["rows"] == 0
    assert rows_of(db) == [] and db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='strategy.ingest'") == 0


def test_ingest_never_touches_raw_tables_whitelist_rules_pool_or_hits(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    tables = ("instrument", "instrument_metric", "bar_daily", "whitelist_member", "strategy_rule",
              "strategy_pool_snapshot", "strategy_rule_hit")

    def snapshot():
        return {table: [tuple(row) for row in db.query(f"SELECT * FROM {table} ORDER BY 1, 2")] for table in tables}

    before = snapshot()
    service.ingest_rows(sound_rows())
    assert snapshot() == before, "接入只写 strategy_metric：不改原始层、白名单、规则，也不改已有的候选池与命中"


# ---------------------------------------------------------------------------
# 接入之后：判定器用上旁路指标
# ---------------------------------------------------------------------------
def final_pool(db, run_id="run-1"):
    return [row["symbol"] for row in db.query(
        "SELECT symbol FROM strategy_pool_snapshot WHERE run_id=? AND layer='L4' ORDER BY symbol", (run_id,))]


def test_screen_uses_ingested_metrics_for_veto_and_score(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows(sound_rows() + [PE, variant(GOOD, symbol=G, value=0.05)])
    ctx, result = run_screen(service)

    assert result["funnel"] == [
        {"layer": "L0", "n": 7}, {"layer": "L1", "n": 5}, {"layer": "L2", "n": 2}, {"layer": "L3", "n": 1}, {"layer": "L4", "n": 1},
    ], "中国平安的 ROE 不达标，在 L3 被否决"
    assert (result["pool_size"], result["veto_count"], result["veto_symbols"]) == (1, 6, 6)
    assert result["review_count"] == 0, "贵州茅台的旁路指标齐全：不再有「字段缺失」的待复核"
    # L4 只排序不准入：PE 分位 0.3 同时满足两条加分规则
    final = db.query("SELECT symbol, score, reason FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer='L4'")
    assert [dict(row) for row in final] == [{"symbol": A, "score": 2.0, "reason": None}]
    assert service.excluded(run_id="run-1", layer="L3")["items"] == [
        {"symbol": G, "name": "中国平安", "reasons": "R-QUAL-01：roe_5y_mean=0.05 <= 0.12"}
    ]
    hit = db.query_one(
        "SELECT outcome, detail, evidence_ref FROM strategy_rule_hit WHERE symbol=? AND rule_id='R-QUAL-01'", (G,)
    )
    assert (hit["outcome"], hit["detail"]) == ("VETO", "roe_5y_mean=0.05 <= 0.12")
    assert json.loads(hit["evidence_ref"]) == {"metric_id": rows_of(db, G)[0]["id"]}, "否决命中的证据指向旁路行"
    assert "L4=1；否决 6，待复核 0" in ctx.logs[-1][1]


def test_low_confidence_llm_value_is_kept_but_can_only_lead_to_review(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    service.ingest_rows([variant(LLM_AUDIT, text_value="保留意见", confidence=0.5)])
    _, result = run_screen(service)
    assert A in final_pool(db), "置信度不足的抽取不足以否决"
    hit = db.query_one(
        "SELECT outcome, detail, evidence_ref FROM strategy_rule_hit WHERE symbol=? AND rule_id='R-GOV-01'", (A,)
    )
    assert hit["outcome"] == "REVIEW" and "LLM 置信度 0.5" in hit["detail"]
    assert json.loads(hit["evidence_ref"])["doc_ref"] == DOC, "转人工的命中带上原文坐标，便于人工回溯"
    assert result["review_count"] == 2 * MISSING_REVIEW_RULES, "这一条待复核替代了原来的「字段缺失」，总数不变"


def test_trusted_llm_value_can_veto(tmp_path):
    db, service, _ = make_strategy_service(tmp_path / "trusted", SCREEN_STOCKS)
    service.ingest_rows([variant(LLM_AUDIT, text_value="保留意见", confidence=0.9)])
    _, result = run_screen(service)
    assert A not in final_pool(db) and result["funnel"][1]["n"] == 4


# ---------------------------------------------------------------------------
# 产物文件与接入目录
# ---------------------------------------------------------------------------
def test_read_product_handles_csv_with_bom_and_quoted_json_and_json_files(tmp_path):
    directory = tmp_path / "products"
    csv_text = csv_of(
        {"market": "CN_A", "symbol": "600519.sh", "metric_key": "roe_5y_mean", "value": "0.28", "unit": "ratio",
         "as_of_date": SCREEN_AS_OF},
        {"market": "CN_A", "symbol": A, "metric_key": "event_type", "text_value": "立案调查",
         "as_of_date": SCREEN_AS_OF, "source": "llm", "doc_ref": json.dumps(DOC, ensure_ascii=False), "confidence": "0.9"},
    )
    rows, checksum = ingest.read_product(write(directory / "a.csv", "\ufeff" + csv_text))
    assert len(rows) == 2 and len(checksum) == 64
    event = next(row for row in validate_batch(rows, max_rows=10, today=TODAY).rows if row["metric_key"] == "event_type")
    assert json.loads(event["doc_ref"]) == DOC and event["confidence"] == 0.9

    rows, _ = ingest.read_product(write(directory / "b.json", json.dumps([GOOD, variant(
        GOOD, symbol=G, metric_key="industry_code", value=None, text_value="C27")])))
    assert [row["metric_key"] for row in validate_batch(rows, max_rows=10, today=TODAY).rows] == ["roe_5y_mean", "industry_code"]
    rows, _ = ingest.read_product(write(directory / "c.json", json.dumps({"rows": [GOOD]})))
    assert validate_batch(rows, max_rows=10, today=TODAY).rows[0]["symbol"] == A, "{\"rows\": [...]} 形式的 JSON 也能读"
    # 说明文件与 .done 标记都不是产物
    write(directory / "README.md", "说明")
    write(directory / "a.csv.done", "{}")
    assert [path.name for path in ingest.product_files(directory)] == ["a.csv", "b.json", "c.json"]


@pytest.mark.parametrize(
    "name, text, encoding, fragment",
    [
        ("gbk.csv", "市场,代码\nCN_A,600519.SH\n", "gbk", "不是 UTF-8 编码"),
        ("broken.json", "{not json", "utf-8", "不是合法 JSON"),
        ("scalar.json", "42", "utf-8", "应为 JSON 数组"),
        ("noheader.csv", "", "utf-8", "没有表头"),
        ("missing.csv", "market,symbol,value\nCN_A,600519.SH,1\n", "utf-8", "缺少必填列：metric_key、as_of_date"),
    ],
)
def test_unreadable_products_are_rejected_before_any_row_is_written(tmp_path, name, text, encoding, fragment):
    path = write(tmp_path / "products" / name, text, encoding)
    with pytest.raises(IngestError, match=fragment) as caught:
        ingest.read_product(path)
    assert caught.value.row is None


def test_ingest_file_writes_a_done_marker_and_skips_processed_files(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    directory = service.ingest_dir
    assert directory == (tmp_path / "data" / "research" / "ingest").resolve()
    assert service.pending_products() == []
    header = "market,symbol,metric_key,value,as_of_date\n"
    path = write(directory / "roe.csv", header + f"CN_A,{A},roe_5y_mean,0.2,{SCREEN_AS_OF}\n")
    result = service.ingest_file(path)
    assert (result["rows"], result["checksum"]) == (1, ingest.file_checksum(path))
    marker = ingest.read_done_marker(path)
    assert (marker["checksum"], marker["rows"]) == (result["checksum"], 1) and marker["ingested_at"]
    assert service.pending_products() == []
    assert [item.name for item in directory.iterdir() if item.name.endswith(".tmp")] == [], "标记用临时文件替换，不留残余"

    # 文件内容变了才算待接入
    write(directory / "roe.csv", header + f"CN_A,{A},roe_5y_mean,0.21,{SCREEN_AS_OF}\nCN_A,{G},roe_5y_mean,0.1,{SCREEN_AS_OF}\n")
    assert [item.name for item in service.pending_products()] == ["roe.csv"]
    again = service.ingest_file(path)
    assert (again["rows"], again["inserted"], again["updated"]) == (2, 1, 1)
    assert ingest.read_done_marker(path)["checksum"] == again["checksum"]


def test_ingest_path_is_confined_to_the_ingest_directory(tmp_path):
    _, service, _ = make_strategy_service(tmp_path)
    outside = write(tmp_path / "secret.csv", "x")
    for name in ("../roe.csv", str(outside), "data/../../secret.csv"):
        with pytest.raises(StrategyError, match="必须是接入目录"):
            service.resolve_ingest_path(name)
    for name in ("", "   "):
        with pytest.raises(StrategyError, match="不能为空"):
            service.resolve_ingest_path(name)
    assert service.resolve_ingest_path("sub\\roe.csv") == (service.ingest_dir / "sub" / "roe.csv").resolve()
    service.ingest_dir.mkdir(parents=True)
    with pytest.raises(StrategyError, match="只支持 .csv / .json"):
        service.ingest_file(service.ingest_dir / "notes.txt")
    with pytest.raises(StrategyError, match="没有这个文件"):
        service.ingest_file(service.ingest_dir / "missing.csv")


def test_ingest_payload_accepts_rows_or_a_path_but_not_both(tmp_path):
    _, service, _ = make_strategy_service(tmp_path)
    for payload in (None, {}, {"rows": [GOOD], "path": "roe.csv"}):
        with pytest.raises(StrategyError, match="二选一"):
            service.ingest_payload(payload)
    assert service.ingest_payload({"rows": [GOOD]})["rows"] == 1
    write(service.ingest_dir / "roe.json", json.dumps([variant(GOOD, symbol=G)]))
    assert service.ingest_payload({"path": "roe.json"})["target"] == "roe.json"
    with pytest.raises(StrategyError, match="必须是接入目录"):
        service.ingest_payload({"path": "../secret.csv"})


# ---------------------------------------------------------------------------
# strategy.ingest 任务
# ---------------------------------------------------------------------------
def test_ingest_task_with_missing_or_empty_directory_is_a_successful_no_op(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    ctx, result = run_ingest(service)
    assert (result["directory_exists"], result["rows"], result["files"], result["ingest_dir"]) == (
        False, 0, 0, "data/research/ingest",
    )
    assert ("WARN", "接入目录不存在：data/research/ingest（还没有旁路产物，本次未接入数据）") in ctx.logs
    assert [(percent, stage) for percent, stage, _ in ctx.progress_log] == [(5.0, "扫描"), (100.0, "完成")]

    service.ingest_dir.mkdir(parents=True)
    write(service.ingest_dir / "README.txt", "说明")
    ctx, result = run_ingest(service, "ingest-2")
    assert (result["directory_exists"], result["files"]) == (True, 0)
    assert ctx.logs[-1] == ("WARN", "接入目录里没有产物文件")


def test_ingest_task_processes_files_in_name_order_and_skips_processed_ones(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    directory = service.ingest_dir
    write(directory / "b.json", json.dumps([variant(GOOD, symbol=G)]))
    write(directory / "a.csv", csv_of(*sound_rows()))
    write(directory / "notes.txt", "不是产物")
    ctx, result = run_ingest(service)
    assert [item["file"] for item in result["items"]] == ["a.csv", "b.json"], "按文件名顺序处理，顺序确定"
    assert (result["files"], result["rows"], result["inserted"], result["updated"], result["duplicates"], result["skipped"]) == (
        2, len(SOUND) + 1, len(SOUND) + 1, 0, 0, 0,
    )
    assert result["items"][0]["checksum"] == ingest.file_checksum(directory / "a.csv")
    assert all(ingest.read_done_marker(directory / name) for name in ("a.csv", "b.json"))
    assert [level for level, _ in ctx.logs] == ["INFO", "INFO", "INFO"]
    assert ctx.logs[0][1] == f"已接入 a.csv：{len(SOUND)} 行（新增 {len(SOUND)}，更新 0，批内重复 0）"
    assert "重新运行筛选后才会影响候选池" in ctx.logs[-1][1]
    percents = [percent for percent, _, _ in ctx.progress_log]
    assert percents == sorted(percents) and (percents[0], percents[-1]) == (5.0, 100.0)

    ctx, again = run_ingest(service, "ingest-2")
    assert (again["files"], again["skipped"], again["rows"]) == (0, 2, 0)
    assert len(rows_of(db)) == len(SOUND) + 1

    # 新增一个文件：只处理它
    write(directory / "c.json", json.dumps([variant(GOOD, symbol="000002.SZ")]))
    ctx, third = run_ingest(service, "ingest-3")
    assert (third["files"], third["skipped"], third["rows"]) == (1, 2, 1)
    assert [item["file"] for item in third["items"]] == ["c.json"]


def test_a_failing_file_fails_the_task_and_keeps_earlier_files(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    directory = service.ingest_dir
    write(directory / "a.csv", csv_of(*sound_rows()))
    write(directory / "b.csv", csv_of(
        variant(GOOD, symbol=G),
        variant(GOOD, symbol="600000.SH", metric_key="audit_opinion", value=None, text_value="看不清"),
    ))
    write(directory / "c.csv", csv_of(variant(GOOD, symbol="600000.SH")))
    with pytest.raises(IngestError, match="文件 b.csv：第 2 行") as caught:
        run_ingest(service)
    assert caught.value.row == 2
    assert "该文件一行都没有写入；此前已接入 1 个文件，其后的 1 个文件未处理" in str(caught.value)
    assert "已接入的文件会自动跳过" in str(caught.value)
    assert {row["symbol"] for row in rows_of(db)} == {A}, "只有排在它前面的文件入了库"
    assert ingest.read_done_marker(directory / "a.csv")
    assert not ingest.done_marker_path(directory / "b.csv").exists()
    assert not ingest.done_marker_path(directory / "c.csv").exists()


def test_empty_product_is_marked_done_with_zero_rows(tmp_path):
    _, service, _ = make_strategy_service(tmp_path)
    write(service.ingest_dir / "empty.json", "[]")
    ctx, result = run_ingest(service)
    assert (result["files"], result["rows"], result["items"][0]["file"]) == (1, 0, "empty.json")
    assert ingest.read_done_marker(service.ingest_dir / "empty.json")["rows"] == 0


def test_cancelled_ingest_writes_nothing(tmp_path):
    db, service, _ = make_strategy_service(tmp_path)
    write(service.ingest_dir / "a.csv", csv_of(*sound_rows()))

    class Cancelled(FakeContext):
        def checkpoint(self):
            raise TaskCancelled()

    with pytest.raises(TaskCancelled):
        service.ingest(Cancelled("ingest-x"), {})
    assert rows_of(db) == [] and not ingest.done_marker_path(service.ingest_dir / "a.csv").exists()


def test_ingest_runs_through_the_task_center(tmp_path):
    db, service, tasks = make_strategy_service(tmp_path)
    write(service.ingest_dir / "roe.json", json.dumps(sound_rows()))
    task_id = service.create_ingest()
    deadline = time.time() + 10
    while time.time() < deadline and tasks.get(task_id)["status"] not in ("SUCCESS", "FAILED", "KILLED"):
        time.sleep(0.02)
    record = tasks.get(task_id)
    assert record["status"] == "SUCCESS", record["error"]
    assert (record["task_type"], record["executor"], record["source"], record["lock_key"]) == (
        "strategy.ingest", "local.strategy.ingest", "manual", "strategy.ingest:CN_A",
    )
    params = json.loads(record["params"])
    assert params["executor"] == "local.strategy.ingest" and params["ingest_dir"] == "data/research/ingest"
    result = json.loads(record["result"])
    assert (result["files"], result["rows"], result["directory_exists"]) == (1, len(SOUND), True)
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='strategy.ingest'") == 1


# ---------------------------------------------------------------------------
# 覆盖诊断
# ---------------------------------------------------------------------------
def test_coverage_reports_pool_coverage_and_whether_a_rerun_is_needed(tmp_path, monkeypatch):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    clock = {"tick": 0}

    def fake_now():
        clock["tick"] += 1  # 每次取时间前进一秒：筛选与接入的先后可以用时间戳分辨
        base = time.mktime(time.strptime("2026-12-30 09:00:00", "%Y-%m-%d %H:%M:%S"))
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(base + clock["tick"]))

    monkeypatch.setattr("yafip.strategy.service.now_iso", fake_now)
    before = service.coverage()
    assert (before["metric_rows"], before["ingest_dir_exists"], before["pending_files"]) == (0, False, 0)
    assert (before["as_of_date"], before["pool_size"], before["stale"]) == (None, None, False)
    assert sorted(item["metric_key"] for item in before["items"]) == BYPASS_KEYS
    assert all(item["rows"] == 0 and item["pool_covered"] is None for item in before["items"])

    run_screen(service)
    after_run = service.coverage()
    assert (after_run["pool_size"], after_run["stale"]) == (2, False)
    assert all((item["pool_covered"], item["pool_missing"]) == (0, 2) for item in after_run["items"])

    write(service.ingest_dir / "roe.csv", csv_of(*sound_rows(), variant(GOOD, symbol=G, value=0.05)))
    pending = service.coverage()
    assert (pending["pending_files"], pending["pending_names"], pending["stale"]) == (1, ["roe.csv"], False)
    assert pending["ingest_dir_exists"] is True
    run_ingest(service)
    ingested = service.coverage()
    assert (ingested["metric_rows"], ingested["pending_files"], ingested["stale"]) == (len(SOUND) + 1, 0, True), \
        "指标在最近一次筛选之后入库：需要重新筛选才会生效"
    by_key = {item["metric_key"]: item for item in ingested["items"]}
    roe = by_key["roe_5y_mean"]
    assert (roe["rows"], roe["symbols"], roe["latest_as_of"], roe["sources"]) == (2, 2, SCREEN_AS_OF, {"external": 2})
    assert (roe["pool_covered"], roe["pool_missing"], roe["label"], roe["unit"]) == (2, 0, "5 年 ROE 均值", "比率")
    assert (by_key["debt_ratio"]["pool_covered"], by_key["debt_ratio"]["pool_missing"]) == (1, 1)
    assert (by_key["pe_pct_5y"]["rows"], by_key["pe_pct_5y"]["on_missing_default"]) == (0, "SKIP")

    run_screen(service, task_id="run-2")
    assert service.coverage()["stale"] is False


def test_coverage_counts_events_and_low_confidence_rows(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    # 两条置信度不足的事件只会转人工，贵州茅台仍留在最终池里
    service.ingest_rows([
        variant(LLM_AUDIT, metric_key="event_type", text_value="立案调查", confidence=0.4),
        variant(LLM_AUDIT, metric_key="event_type", text_value="资金占用", confidence=0.4, doc_ref={**DOC, "page": 7}),
        variant(LLM_AUDIT, text_value="保留意见", confidence=0.4),
    ])
    run_screen(service)
    assert A in final_pool(db), "置信度不足的事件只能转人工，不能否决"
    items = {item["metric_key"]: item for item in service.coverage()["items"]}
    assert (items["event_type"]["rows"], items["event_type"]["symbols"], items["event_type"]["low_confidence"]) == (2, 1, 2)
    assert items["event_type"]["pool_covered"] == 1, "「有事件」才算覆盖：没有事件不是缺数据"
    assert (items["audit_opinion"]["pool_covered"], items["audit_opinion"]["pool_untrusted"]) == (1, 1), \
        "低置信的抽取算覆盖，但只会转人工"


def test_pool_top_n_only_limits_the_listing(tmp_path):
    db, service, _ = make_strategy_service(tmp_path, SCREEN_STOCKS)
    run_screen(service)
    assert service.summary()["pool_top_n"] == 50
    _, items, total = service.pool(layer="L0", top_n=True)
    assert (total, len(items)) == (7, 7), "不足 N 名时就是全部"
    service.config.set_many({"strategy.pool_top_n": "3"})
    l0 = sorted(row["symbol"] for row in db.query(
        "SELECT symbol FROM strategy_pool_snapshot WHERE run_id='run-1' AND layer='L0'"))
    _, items, total = service.pool(layer="L0", top_n=True)
    assert total == 3 and [item["symbol"] for item in items] == l0[:3]
    _, items, total = service.pool(layer="L0", page=2, page_size=2, top_n=True)
    assert (total, len(items)) == (3, 1), "前 N 名按分页取：第 2 页只剩 1 条"
    _, items, total = service.pool(layer="L0", page=5, page_size=50, top_n=True)
    assert (items, total) == ([], 3)
    _, items, total = service.pool(layer="L0")
    assert (total, len(items)) == (7, 7), "不带 top_n 时是完整的层"
    assert db.scalar("SELECT COUNT(*) FROM strategy_pool_snapshot WHERE layer='L0'") == 7, "池快照本身不变"
