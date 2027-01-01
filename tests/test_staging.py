from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pandas as pd
import pytest

from conftest import make_db

from yafip.core.audit import AuditService
from yafip.data.market import MARKET_CN_A
from yafip.data.repository import Repository
from yafip.data.staging import (
    APPLIED,
    DATASET_BARS,
    DATASET_META,
    FAILED,
    KIND_ADJ,
    KIND_BARS,
    KIND_INSTRUMENT,
    KIND_METRIC,
    VALIDATED,
    StagingError,
    StagingStore,
)

MARKET = MARKET_CN_A


def make_store(tmp_path):
    db = make_db(tmp_path)
    repo = Repository(db)
    store = StagingStore(tmp_path, db, repo)
    return db, repo, store


def _bars_df(day="2025-01-02", symbol="600519.SH"):
    return pd.DataFrame(
        [
            {"symbol": symbol, "trade_date": day, "open": 10.0, "high": 11.0, "low": 9.0,
             "close": 10.5, "pre_close": 10.0, "vol": 1000.0, "amount": 10500.0},
        ]
    )


def test_write_unit_creates_manifest_and_batch_row(tmp_path):
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b1", task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={"start": "2025-01-01", "end": "2025-01-31"},
    )
    assert csv.exists()
    manifest = json.loads((csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["batch_id"] == "b1"
    unit = manifest["units"][csv.name]
    assert unit["status"] == "created"
    assert unit["rows"] == 1
    row = db.query_one("SELECT * FROM staging_batch WHERE batch_id='b1'")
    assert row["status"] == "created"


def test_batch_target_symbols_hash_drives_reuse(tmp_path):
    """复用按批次目标标的集合比对，而不是当日实际有数据的标的子集。"""
    db, repo, store = make_store(tmp_path)
    targets = {"600519.SH", "000001.SZ"}
    csv = store.write_unit(
        batch_id="b-target", task_id="t1", task_type="bars.incremental",
        executor="tushare.bars.incremental", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={}, target_symbols=targets,
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-target", csv.name, VALIDATED)
    manifest = json.loads((csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["target_symbols_hash"] == store._symbols_fingerprint(targets)

    kwargs = dict(
        kinds=(KIND_BARS,), task_type="bars.incremental",
        executor="tushare.bars.incremental",
    )
    assert len(store.reusable_units(DATASET_BARS, MARKET, symbols=targets, **kwargs)) == 1
    assert store.reusable_units(DATASET_BARS, MARKET, symbols={"600519.SH"}, **kwargs) == []


def test_reusable_units_skips_units_with_failed_symbols(tmp_path):
    """含失败标的的 validated 单元不完整，重跑必须重抓而不是复用。"""
    db, repo, store = make_store(tmp_path)
    targets = {"600519.SH", "000001.SZ"}
    csv = store.write_unit(
        batch_id="b-partial", task_id="t1", task_type="bars.incremental",
        executor="tushare.bars.incremental", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={}, target_symbols=targets,
        failed_symbols=[{"symbol": "000001.SZ", "error": "RuntimeError: 接口异常"}],
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-partial", csv.name, VALIDATED)
    manifest = json.loads((csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["units"][csv.name]["failed_symbols"] == ["000001.SZ"]

    assert store.reusable_units(
        DATASET_BARS, MARKET, kinds=(KIND_BARS,),
        task_type="bars.incremental", executor="tushare.bars.incremental",
        symbols=targets,
    ) == []


def test_cleanup_keeps_fresh_manifestless_batch_dir(tmp_path):
    """无 manifest 的目录可能是另一任务正在 write_unit，未过保留期不得删除。"""
    db, repo, store = make_store(tmp_path)
    batch_dir = store.root / DATASET_BARS / MARKET / "in-progress"
    batch_dir.mkdir(parents=True)
    (batch_dir / "unit_2025-01-02_bars.csv").write_text(
        "symbol,trade_date\n600519.SH,2025-01-02\n", encoding="utf-8"
    )

    assert store.cleanup(30, {}) == 0
    assert batch_dir.exists()

    # 超过保留期的孤儿目录仍会清理
    os.utime(batch_dir, (0, 0))
    assert store.cleanup(30, {}) == 1
    assert not batch_dir.exists()


def test_commit_result_not_rewritten_when_applied_marking_fails(tmp_path, monkeypatch):
    """COMMIT 成功后标记 applied 失败只告警：不得反报“已回滚”或失败单元。"""
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-mark-fail", task_id="t1", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-mark-fail", csv.name, VALIDATED)
    # 提交后按批次一次性标记（_mark_units_status）；在该接缝上注入写失败
    real = store._mark_units_status

    def flaky(dataset, market, batch_id, file_names, status, **kwargs):
        if status == APPLIED:
            raise PermissionError("manifest 正被并发读者占用")
        return real(dataset, market, batch_id, file_names, status, **kwargs)

    monkeypatch.setattr(store, "_mark_units_status", flaky)
    committed = store.commit_units(
        DATASET_BARS, MARKET, [(csv, KIND_BARS)],
        source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )
    assert committed == 1
    assert repo.bar_count() == 1, "标记失败不得回滚已提交数据"
    manifest = json.loads((csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["units"][csv.name]["status"] == VALIDATED
    # 批次表不得被误记为 applied（标记未落盘）
    assert db.query_one("SELECT status FROM staging_batch WHERE batch_id='b-mark-fail'")["status"] == "validated"


def test_commit_marks_applied_in_bulk_per_batch(tmp_path, monkeypatch):
    """回归：提交阶段同批次 manifest 只读一次、标 applied 只重写一次。

    修复前每个单元都重新解析并在标 applied 时重写整份 manifest（O(N²)），
    1.1 万单元的批次光标记就要 20+ 分钟，且事务内多出的解析时间持有 SQLite 写锁。
    """
    db, repo, store = make_store(tmp_path)
    units = []
    for index in range(5):
        csv = store.write_unit(
            batch_id="b-bulk", task_id="t1", task_type="bars.range",
            executor="tushare.bars.range", source="tushare", market=MARKET,
            dataset=DATASET_BARS, unit_key=f"2025-01-0{index + 1}", kind=KIND_BARS,
            df=_bars_df(day=f"2025-01-0{index + 1}"), params_snapshot={},
        )
        store.mark_unit_status(DATASET_BARS, MARKET, "b-bulk", csv.name, VALIDATED)
        units.append((csv, KIND_BARS))
    real_load, real_save = store._load_manifest, store._save_manifest
    loads: list[str] = []
    saves: list[str] = []
    monkeypatch.setattr(
        store, "_load_manifest",
        lambda dataset, market, batch_id: (loads.append(batch_id), real_load(dataset, market, batch_id))[1],
    )
    monkeypatch.setattr(
        store, "_save_manifest",
        lambda dataset, market, batch_id, manifest: (saves.append(batch_id), real_save(dataset, market, batch_id, manifest))[1],
    )

    committed = store.commit_units(
        DATASET_BARS, MARKET, units, source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )
    assert committed == 5 and repo.bar_count() == 5
    # 事务内存在性检查读 1 次 + 提交后标记读 1 次；写只在标记时发生 1 次
    assert loads == ["b-bulk", "b-bulk"]
    assert saves == ["b-bulk"]
    manifest = json.loads((units[0][0].parent / "manifest.json").read_text(encoding="utf-8"))
    assert all(unit["status"] == APPLIED and unit["applied_at"] for unit in manifest["units"].values())
    assert db.query_one("SELECT status FROM staging_batch WHERE batch_id='b-bulk'")["status"] == "applied"


def test_commit_bulk_mark_reports_missing_unit_without_failing_commit(tmp_path):
    """单元名不在 manifest 中：数据照常提交，仅该单元计入告警，其余单元正常标 applied。"""
    db, repo, store = make_store(tmp_path)
    first = store.write_unit(
        batch_id="b-missing", task_id="t1", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    second = store.write_unit(
        batch_id="b-missing", task_id="t1", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-03", kind=KIND_BARS,
        df=_bars_df(day="2025-01-03"), params_snapshot={},
    )
    for csv in (first, second):
        store.mark_unit_status(DATASET_BARS, MARKET, "b-missing", csv.name, VALIDATED)
    # 人为把 second 的登记从 manifest 里摘掉（模拟外部改坏 manifest）
    manifest = json.loads((second.parent / "manifest.json").read_text(encoding="utf-8"))
    del manifest["units"][second.name]
    (second.parent / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    store.audit = AuditService(db)
    committed = store.commit_units(
        DATASET_BARS, MARKET, [(first, KIND_BARS), (second, KIND_BARS)],
        source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )
    assert committed == 2
    assert repo.bar_count() == 2, "数据已提交，不因单个单元登记缺失而回滚"
    statuses = {name: unit["status"] for name, unit in json.loads(
        (first.parent / "manifest.json").read_text(encoding="utf-8"))["units"].items()}
    assert statuses == {first.name: APPLIED}
    warning = db.query_one("SELECT * FROM audit_log WHERE action='staging.mark_applied_failed'")
    assert warning is not None and second.name in warning["detail"]
    assert warning["target"] == "b-missing"


def test_validate_bars_rules(tmp_path):
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b2", task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    errors = store.validate_unit(
        csv, market=MARKET, kind=KIND_BARS, start="2025-01-01", end="2025-01-31",
        whitelist_codes={"600519.SH"}, enforce_whitelist=True,
    )
    assert errors == []

    # OHLC 不成立
    bad = csv.parent / "bad_ohlc.csv"
    bad.write_text(
        "symbol,trade_date,open,high,low,close,pre_close,vol,amount\n"
        "600519.SH,2025-01-02,10,9,11,10.5,10,1000,10500\n",
        encoding="utf-8",
    )
    errors = store.validate_unit(
        bad, market=MARKET, kind=KIND_BARS, start="2025-01-01", end="2025-01-31",
        whitelist_codes={"600519.SH"}, enforce_whitelist=True,
    )
    assert any("OHLC" in e for e in errors)

    # 非白名单
    other = csv.parent / "outside.csv"
    other.write_text(
        "symbol,trade_date,open,high,low,close,pre_close,vol,amount\n"
        "000001.SZ,2025-01-02,10,11,9,10.5,10,1000,10500\n",
        encoding="utf-8",
    )
    errors = store.validate_unit(
        other, market=MARKET, kind=KIND_BARS, start="2025-01-01", end="2025-01-31",
        whitelist_codes={"600519.SH"}, enforce_whitelist=True,
    )
    assert any("白名单" in e for e in errors)
    # range 显式 symbols 豁免
    errors = store.validate_unit(
        other, market=MARKET, kind=KIND_BARS, start="2025-01-01", end="2025-01-31",
        whitelist_codes={"600519.SH"}, enforce_whitelist=False,
    )
    assert errors == []

    # 日期越界
    oob = csv.parent / "oob.csv"
    oob.write_text(
        "symbol,trade_date,open,high,low,close,pre_close,vol,amount\n"
        "600519.SH,2025-02-01,10,11,9,10.5,10,1000,10500\n",
        encoding="utf-8",
    )
    errors = store.validate_unit(
        oob, market=MARKET, kind=KIND_BARS, start="2025-01-01", end="2025-01-31",
    )
    assert any("区间" in e for e in errors)


def test_commit_applies_atomically(tmp_path):
    db, repo, store = make_store(tmp_path)
    batch_id = "b3"
    bars_csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    adj_df = pd.DataFrame([{"symbol": "600519.SH", "trade_date": "2025-01-02", "adj_factor": 1.0}])
    adj_csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_ADJ, df=adj_df, params_snapshot={},
    )
    store.commit_units(
        DATASET_BARS, MARKET,
        [(bars_csv, KIND_BARS), (adj_csv, KIND_ADJ)],
        source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )
    assert repo.bar_count() == 1
    assert repo.adj_count() == 1
    row = db.query_one("SELECT * FROM staging_batch WHERE batch_id=?", (batch_id,))
    assert row["status"] == "applied"
    manifest = json.loads((bars_csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert all(u["status"] == APPLIED for u in manifest["units"].values())


def test_commit_failure_rolls_back(tmp_path):
    db, repo, store = make_store(tmp_path)
    batch_id = "b4"
    bars_csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    adj_csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_ADJ, df=pd.DataFrame([{"symbol": "600519.SH", "trade_date": "2025-01-02", "adj_factor": 1.0}]),
        params_snapshot={},
    )
    # 删除 adj 文件：commit 读取失败 → 整体回滚，bar_daily 零行（原子性）
    adj_csv.unlink()
    try:
        store.commit_units(
            DATASET_BARS, MARKET,
            [(bars_csv, KIND_BARS), (adj_csv, KIND_ADJ)],
            source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
        )
        raise AssertionError("应抛出 StagingError")
    except StagingError:
        pass
    assert repo.bar_count() == 0
    manifest = json.loads((bars_csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["units"][bars_csv.name]["status"] == "failed"
    assert manifest["units"][adj_csv.name]["status"] == "failed"


def test_meta_units_commit(tmp_path):
    db, repo, store = make_store(tmp_path)
    batch_id = "b5"
    inst_csv = store.write_unit(
        batch_id=batch_id, task_id="t2", task_type="meta.sync_all", executor="tushare.meta.sync_all",
        source="tushare", market=MARKET, dataset=DATASET_META, unit_key="meta",
        kind=KIND_INSTRUMENT,
        df=pd.DataFrame([
            {"symbol": "600519.SH", "name": "贵州茅台", "asset_type": "STOCK",
             "exchange": "SSE", "currency": "CNY", "list_date": "2001-08-27",
             "delist_date": None, "status": "L", "ext_json": None},
        ]),
        params_snapshot={},
    )
    metric_csv = store.write_unit(
        batch_id=batch_id, task_id="t2", task_type="meta.sync_all", executor="tushare.meta.sync_all",
        source="tushare", market=MARKET, dataset=DATASET_META, unit_key="meta",
        kind=KIND_METRIC,
        df=pd.DataFrame([
            {"symbol": "600519.SH", "metric_key": "total_mv", "metric_value": 2000000.0,
             "unit": "万元", "as_of_date": "2026-11-13"},
        ]),
        params_snapshot={},
    )
    store.commit_units(
        DATASET_META, MARKET,
        [(inst_csv, KIND_INSTRUMENT), (metric_csv, KIND_METRIC)],
        source="tushare",
    )
    assert repo.get_instrument(MARKET, "600519.SH")["name"] == "贵州茅台"
    metric = db.query_one("SELECT * FROM instrument_metric WHERE market=? AND symbol=?", (MARKET, "600519.SH"))
    assert metric["metric_value"] == 2000000.0
    assert metric["unit"] == "万元"


def test_reusable_and_cleanup(tmp_path):
    db, repo, store = make_store(tmp_path)
    # bars incremental batch：applied，无水位 → 保留（水位保护不是"有水位才保护"）
    batch_id = "b6"
    csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.incremental", executor="tushare.bars.incremental",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    store.commit_units(DATASET_BARS, MARKET, [(csv, KIND_BARS)],
                       source="tushare", currency="CNY", vol_unit="手", amount_unit="千元")
    # 重跑复用：applied 文件可被找到（按任务类型/执行器/标的过滤）
    reusable = store.reusable_units(
        DATASET_BARS, MARKET, kinds=(KIND_BARS,),
        task_type="bars.incremental", executor="tushare.bars.incremental",
        symbols={"600519.SH"},
    )
    assert any(u["unit_key"] == "2025-01-02" for u in reusable)
    # 不同执行器 / 不同标的集合 → 不复用
    assert store.reusable_units(DATASET_BARS, MARKET, kinds=(KIND_BARS,),
                                task_type="bars.incremental", executor="akshare.bars.incremental",
                                symbols={"600519.SH"}) == []
    assert store.reusable_units(DATASET_BARS, MARKET, kinds=(KIND_BARS,),
                                task_type="bars.incremental", executor="tushare.bars.incremental",
                                symbols={"000001.SZ"}) == []

    # 无水位（sync_state 0 行）→ cleanup 保留（核心修复）
    removed = store.cleanup(30, {})
    assert removed == 0
    assert csv.exists()
    # 水位未覆盖 → 保留
    removed = store.cleanup(30, {MARKET: "2025-01-01"})
    assert removed == 0
    assert csv.exists()

    # 水位覆盖 → 可清理
    removed = store.cleanup(30, {MARKET: "2025-01-03"})
    assert removed == 1
    assert not csv.exists()


def test_range_applied_cleaned_even_without_watermark(tmp_path):
    """range applied 即清（不依赖水位）；incremental 未覆盖才保留。"""
    db, repo, store = make_store(tmp_path)
    range_csv = store.write_unit(
        batch_id="r1", task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    store.commit_units(DATASET_BARS, MARKET, [(range_csv, KIND_BARS)],
                       source="tushare", currency="CNY", vol_unit="手", amount_unit="千元")
    removed = store.cleanup(30, {})  # 无水位
    assert removed == 1
    assert not range_csv.exists()


def test_validated_unit_lifecycle_and_cross_batch_commit(tmp_path):
    """校验通过标 VALIDATED → 可复用；被 kill 的旧 batch validated 文件可跨 batch 提交。"""
    db, repo, store = make_store(tmp_path)
    # 模拟旧任务（被 kill）：写单元 → 校验 → 标 VALIDATED，未提交
    old_batch = "old-killed"
    bars_csv = store.write_unit(
        batch_id=old_batch, task_id="t-old", task_type="bars.incremental",
        executor="tushare.bars.incremental",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    assert store.validate_unit(bars_csv, market=MARKET, kind=KIND_BARS) == []
    store.mark_unit_status(DATASET_BARS, MARKET, old_batch, bars_csv.name, "validated")

    # 可复用（与 fetcher 相同过滤条件）
    reusable = store.reusable_units(
        DATASET_BARS, MARKET, kinds=(KIND_BARS,),
        task_type="bars.incremental", executor="tushare.bars.incremental",
        symbols={"600519.SH"},
    )
    assert len(reusable) == 1 and reusable[0]["status"] == "validated"

    # 新任务提交时把旧 batch 的 validated 文件一起提交（跨 batch，单事务）
    store.commit_units(DATASET_BARS, MARKET, [(bars_csv, KIND_BARS)],
                       source="tushare", currency="CNY", vol_unit="手", amount_unit="千元")
    assert repo.bar_count() == 1
    manifest = json.loads((bars_csv.parent / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["units"][bars_csv.name]["status"] == "applied"
    # 提交后 cleanup：incremental 无水位 → 仍保留
    assert store.cleanup(30, {}) == 0


def test_batch_checksum_is_manifest_fingerprint(tmp_path):
    """checksum 是 manifest 指纹，随状态变化，不再写死空串。"""
    db, repo, store = make_store(tmp_path)
    batch_id = "b-checksum"
    csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    row = db.query_one("SELECT checksum FROM staging_batch WHERE batch_id=?", (batch_id,))
    checksum = row["checksum"]
    # 只断言契约：非空、稳定、随 manifest 状态变化，不复刻生产哈希算法
    assert checksum and len(checksum) >= 8
    again = db.query_one("SELECT checksum FROM staging_batch WHERE batch_id=?", (batch_id,))
    assert again["checksum"] == checksum

    store.mark_unit_status(DATASET_BARS, MARKET, batch_id, csv.name, VALIDATED)
    updated = db.query_one("SELECT checksum FROM staging_batch WHERE batch_id=?", (batch_id,))
    assert updated["checksum"] != row["checksum"]


def test_cleanup_succeeded_uses_watermark(tmp_path):
    """成功后清理读 sync_state 水位：未覆盖的 applied 保留，覆盖后可清。"""
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-inc", task_id="t1", task_type="bars.incremental",
        executor="tushare.bars.incremental", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={}, target_symbols={"600519.SH"},
    )
    store.commit_units(DATASET_BARS, MARKET, [(csv, KIND_BARS)],
                       source="tushare", currency="CNY", vol_unit="手", amount_unit="千元")

    # 无水位 → 保留
    assert store.cleanup_succeeded() == 0
    assert csv.exists()
    # 水位覆盖 → 清理
    repo.set_sync_state(MARKET, "2025-01-03", status="ok")
    assert store.cleanup_succeeded() == 1
    assert not csv.exists()


def test_cleanup_deletes_staging_batch_row(tmp_path):
    """cleanup 删目录时同步删除登记行，避免 staging_batch 只增不减。"""
    db, repo, store = make_store(tmp_path)
    batch_id = "b-cleanup"
    csv = store.write_unit(
        batch_id=batch_id, task_id="t1", task_type="bars.range", executor="tushare.bars.range",
        source="tushare", market=MARKET, dataset=DATASET_BARS, unit_key="2025-01-02",
        kind=KIND_BARS, df=_bars_df(), params_snapshot={},
    )
    store.commit_units(DATASET_BARS, MARKET, [(csv, KIND_BARS)],
                       source="tushare", currency="CNY", vol_unit="手", amount_unit="千元")
    before = db.scalar("SELECT COUNT(*) FROM staging_batch")
    assert db.scalar("SELECT COUNT(*) FROM staging_batch WHERE batch_id=?", (batch_id,)) == 1

    assert store.cleanup(30, {}) == 1
    assert not csv.exists()
    after = db.scalar("SELECT COUNT(*) FROM staging_batch")
    assert after == before - 1
    assert db.scalar("SELECT COUNT(*) FROM staging_batch WHERE batch_id=?", (batch_id,)) == 0


def test_save_manifest_is_atomic_on_write_failure(tmp_path, monkeypatch):
    """写临时文件失败时旧 manifest 必须完整可读，不能留下半截 JSON。"""
    db, repo, store = make_store(tmp_path)
    original = {"batch_id": "b1", "units": {"u1": {"status": "created", "rows": 1}}}
    store._save_manifest(DATASET_BARS, MARKET, "b1", original)
    path = store._manifest_path(DATASET_BARS, MARKET, "b1")
    before = path.read_text(encoding="utf-8")

    def boom(self, *args, **kwargs):
        raise OSError("simulated write failure")

    monkeypatch.setattr(Path, "write_text", boom)
    with pytest.raises(OSError, match="simulated write failure"):
        store._save_manifest(DATASET_BARS, MARKET, "b1", {"batch_id": "b1", "units": {"u2": {}}})

    assert path.read_text(encoding="utf-8") == before
    assert store._load_manifest(DATASET_BARS, MARKET, "b1") == original


def test_commit_requires_units_for_bars(tmp_path):
    """I-15：bars 提交必须显式提供单位三元组，缺参直接拒绝（不碰 DB）。"""
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-units", task_id="t-units", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-units", csv.name, VALIDATED)
    with pytest.raises(StagingError, match="currency/vol_unit/amount_unit"):
        store.commit_units(DATASET_BARS, MARKET, [(csv, KIND_BARS)], source="tushare")
    # 缺一个也不行
    with pytest.raises(StagingError):
        store.commit_units(DATASET_BARS, MARKET, [(csv, KIND_BARS)], source="tushare",
                           currency="CNY", vol_unit="手")
    # 校验失败不应污染：单元仍是 validated
    row = db.query_one("SELECT status FROM staging_batch WHERE batch_id='b-units'")
    assert row["status"] == VALIDATED
    # 补齐后可提交
    committed = store.commit_units(DATASET_BARS, MARKET, [(csv, KIND_BARS)], source="tushare",
                                   currency="CNY", vol_unit="手", amount_unit="千元")
    assert committed == 1


def test_batch_table_writes_timestamps_and_error(tmp_path):
    """staging_batch 消费方所需三列（validated_at/applied_at/error）随状态写入；
    混合 {applied, validated} 归类为最保守的 validated。"""
    db, repo, store = make_store(tmp_path)
    bars = store.write_unit(
        batch_id="b-mix", task_id="t-mix", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    adj_df = pd.DataFrame(
        [{"symbol": "600519.SH", "trade_date": "2025-01-02", "adj_factor": 1.0}]
    )
    adj = store.write_unit(
        batch_id="b-mix", task_id="t-mix", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_ADJ,
        df=adj_df, params_snapshot={},
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-mix", bars.name, VALIDATED)
    store.mark_unit_status(DATASET_BARS, MARKET, "b-mix", adj.name, VALIDATED)
    row = db.query_one("SELECT * FROM staging_batch WHERE batch_id='b-mix'")
    assert row["status"] == VALIDATED
    assert row["validated_at"] is not None

    # adj 单元标 failed（校验失败路径）：error 落表，批次仍 validated（bars 已验证）
    store.mark_unit_status(DATASET_BARS, MARKET, "b-mix", adj.name, FAILED, error="因子缺失")
    row = db.query_one("SELECT * FROM staging_batch WHERE batch_id='b-mix'")
    assert row["status"] == FAILED
    assert row["error"] == "因子缺失"

    # 恢复 adj → 提交 → 批次 applied + applied_at 写入
    store.mark_unit_status(DATASET_BARS, MARKET, "b-mix", adj.name, VALIDATED)
    store.commit_units(DATASET_BARS, MARKET, [(bars, KIND_BARS), (adj, KIND_ADJ)],
                       source="tushare", currency="CNY", vol_unit="手", amount_unit="千元")
    row = db.query_one("SELECT * FROM staging_batch WHERE batch_id='b-mix'")
    assert row["status"] == APPLIED
    assert row["applied_at"] is not None
    assert row["validated_at"] is not None
    assert row["error"] is None


def test_mixed_applied_validated_classified_as_validated(tmp_path):
    """applied + validated 混合批次（commit 后标 applied 中途失败）归类为 validated，
    不再落 created 与单元实态矛盾。"""
    db, repo, store = make_store(tmp_path)
    bars = store.write_unit(
        batch_id="b-half", task_id="t-half", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    adj_df = pd.DataFrame(
        [{"symbol": "600519.SH", "trade_date": "2025-01-02", "adj_factor": 1.0}]
    )
    adj = store.write_unit(
        batch_id="b-half", task_id="t-half", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_ADJ,
        df=adj_df, params_snapshot={},
    )
    for name in (bars.name, adj.name):
        store.mark_unit_status(DATASET_BARS, MARKET, "b-half", name, VALIDATED)
    # 只提交 bars 单元（模拟跨批次复用提交场景后，adj 仍 validated）
    store.commit_units(DATASET_BARS, MARKET, [(bars, KIND_BARS)], source="tushare",
                       currency="CNY", vol_unit="手", amount_unit="千元")
    # 手工把 bars 标 applied（正常由 commit 做，这里直接重标触发批次表同步）
    store.mark_unit_status(DATASET_BARS, MARKET, "b-half", bars.name, APPLIED)
    row = db.query_one("SELECT * FROM staging_batch WHERE batch_id='b-half'")
    assert row["status"] == VALIDATED


def test_validated_incremental_cleaned_after_watermark(tmp_path):
    """bars validated 孤儿清理：unit_key ≤ 水位的 incremental validated 可清
    （复用窗口从水位+1 起，不会再被复用）；> 水位的保留；无水位一律保留。"""
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-orphan", task_id="t-orphan", task_type="bars.incremental",
        executor="tushare.bars.incremental", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-orphan", csv.name, VALIDATED)

    # 无水位：保留（重跑可能复用）
    removed = store.cleanup(30, {MARKET: None})
    assert removed == 0
    assert csv.exists()

    # 水位已覆盖该交易日：可清（未来增量窗口从水位+1 起，复用不到它）
    removed = store.cleanup(30, {MARKET: "2025-01-05"})
    assert removed == 1
    assert not csv.exists()
    assert db.query_one("SELECT * FROM staging_batch WHERE batch_id='b-orphan'") is None


def test_validated_range_cleaned_after_retention(tmp_path):
    """range validated 从不参与复用（复用仅 incremental 分支）：超保留期即清，
    未过保留期保留。"""
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-range-v", task_id="t-range-v", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-range-v", csv.name, VALIDATED)
    # 有水位且已覆盖：range validated 不看水位，未过保留期仍保留
    assert store.cleanup(30, {MARKET: "2025-01-05"}) == 0
    # 把批次 created_at 拨回 40 天前（manifest 与登记行）
    manifest = store._load_manifest(DATASET_BARS, MARKET, "b-range-v")
    manifest["created_at"] = "2025-01-01T00:00:00"
    store._save_manifest(DATASET_BARS, MARKET, "b-range-v", manifest)
    db.execute("UPDATE staging_batch SET created_at='2025-01-01T00:00:00' WHERE batch_id='b-range-v'")
    removed = store.cleanup(30, {MARKET: "2025-01-05"})
    assert removed == 1


def test_reusable_units_prefers_newest_batch(tmp_path):
    """同 (unit_key, kind) 多个遗留批次：按 created_at 新者优先，不再依赖 uuid 字典序。"""
    db, repo, store = make_store(tmp_path)
    symbols = {"600519.SH"}

    def make_batch(batch_id, created_at):
        csv = store.write_unit(
            batch_id=batch_id, task_id=batch_id, task_type="bars.incremental",
            executor="tushare.bars.incremental", source="tushare", market=MARKET,
            dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
            df=_bars_df(), params_snapshot={}, target_symbols=symbols,
        )
        manifest = store._load_manifest(DATASET_BARS, MARKET, batch_id)
        manifest["created_at"] = created_at
        store._save_manifest(DATASET_BARS, MARKET, batch_id, manifest)
        store.mark_unit_status(DATASET_BARS, MARKET, batch_id, csv.name, VALIDATED)
        return csv

    make_batch("b-old", "2025-01-01T00:00:00")
    make_batch("b-new", "2025-01-02T00:00:00")
    units = store.reusable_units(
        DATASET_BARS, MARKET, kinds=(KIND_BARS,),
        task_type="bars.incremental", executor="tushare.bars.incremental", symbols=symbols,
    )
    # reusable_units 返回全部候选；fetcher 按「新者优先」的顺序消费，
    # 因此首个结果必须是新批次（旧实现按 uuid 字典序，选择不确定）
    assert [u["batch_id"] for u in units] == ["b-new", "b-old"]


def test_cleanup_watermark_filtered_by_dataset(tmp_path):
    """cleanup_succeeded 只读 bars/WHITELIST 水位：其它 dataset 的水位不参与删除判定。"""
    db, repo, store = make_store(tmp_path)
    # 写一个假水位（dataset=meta，未来不应影响 bars 清理）
    db.execute(
        "INSERT INTO sync_state(market, dataset, scope, last_trade_date) VALUES(?, 'meta', 'WHITELIST', ?)",
        (MARKET, "2025-01-05"),
    )
    csv = store.write_unit(
        batch_id="b-wm", task_id="t-wm", task_type="bars.incremental",
        executor="tushare.bars.incremental", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )
    store.mark_unit_status(DATASET_BARS, MARKET, "b-wm", csv.name, APPLIED)
    # meta 水位存在但 bars 水位为空 → incremental applied 无水位必须保留（I-12）
    removed = store.cleanup_succeeded(30)
    assert removed == 0
    assert csv.exists()


def test_remove_batch_dir_deletes_row_before_dir(tmp_path, monkeypatch):
    """删行先行（本轮 #17）：目录删除失败（如 Windows 文件占用）时登记行已清，
    不留永久孤儿行；顺序反过来会让孤儿行永远无消费方。"""
    import yafip.data.staging as staging_mod

    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-rm", task_id="t-rm", task_type="bars.range",
        executor="tushare.bars.range", source="tushare", market=MARKET,
        dataset=DATASET_BARS, unit_key="2025-01-02", kind=KIND_BARS,
        df=_bars_df(), params_snapshot={},
    )

    def busy(path, *args, **kwargs):
        raise RuntimeError("目录被占用")

    monkeypatch.setattr(staging_mod.shutil, "rmtree", busy)
    with pytest.raises(RuntimeError):
        store._remove_batch_dir(store._batch_dir(DATASET_BARS, MARKET, "b-rm"))
    assert db.query_one("SELECT * FROM staging_batch WHERE batch_id='b-rm'") is None


def test_validate_instrument_rejects_duplicate_symbol(tmp_path):
    """股票名单与 ETF 名单合并进同一个 instrument 单元：同一代码出现两次必须拒收。"""
    db, repo, store = make_store(tmp_path)
    csv = store.write_unit(
        batch_id="b-dup", task_id="t1", task_type="meta.sync_all", executor="tushare.meta.sync_all",
        source="tushare", market=MARKET, dataset=DATASET_META, unit_key="meta",
        kind=KIND_INSTRUMENT,
        df=pd.DataFrame([
            {"symbol": "513100.SH", "asset_type": "ETF"},
            {"symbol": "600519.SH", "asset_type": "STOCK"},
            {"symbol": "513100.SH", "asset_type": "STOCK"},
        ]),
        params_snapshot={},
    )
    assert store.validate_unit(csv, market=MARKET, kind=KIND_INSTRUMENT) == ["instrument 单元 symbol 重复"]
