"""StagingStore：staging → validate → commit 三段式入库。

- 文件本体：`data/staging/{dataset}/{market}/{batch_id}/`，每单元一个 CSV，
  同目录一份 `manifest.json`；
- 状态机：created → validated → applied → archived；任一环节失败置 failed 并保留文件；
- commit()：单事务批量 upsert + 写 staging_batch(applied)，失败整体回滚，DB 零污染；
- 保留策略与重跑复用（替代已删除的 fetch_progress）
  - incremental：文件保留到其交易日被 sync_state 水位覆盖后才允许清理；
  - range：applied 成功后即可清理；
  - 兜底：retention_days 清理孤儿/过期文件。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from yafip.core.db import Database, now_iso
from yafip.data.repository import Repository

DATASET_BARS = "bars"
DATASET_META = "meta"

KIND_BARS = "bars"
KIND_ADJ = "adj"
KIND_INSTRUMENT = "instrument"
KIND_METRIC = "metric"

CREATED = "created"
VALIDATED = "validated"
APPLIED = "applied"
FAILED = "failed"
ARCHIVED = "archived"

BARS_COLUMNS = [
    "symbol", "trade_date", "open", "high", "low", "close",
    "pre_close", "vol", "amount",
]
ADJ_COLUMNS = ["symbol", "trade_date", "adj_factor"]
INSTRUMENT_COLUMNS = [
    "symbol", "name", "asset_type", "exchange", "currency",
    "list_date", "delist_date", "status", "ext_json",
]
METRIC_COLUMNS = ["symbol", "metric_key", "metric_value", "unit", "as_of_date"]

# DB 提交单写队列：staging 抓取/校验并行，提交串行，
# 避免 SQLite 写锁竞争（database is locked）。
_COMMIT_LOCK = threading.Lock()


def commit_lock() -> threading.Lock:
    """提交单写队列（I-14）：派生层等「长写事务」必须复用，避免与 staging 提交撞写锁。"""
    return _COMMIT_LOCK


class StagingError(ValueError):
    code = "7001"
    http_status = 400


class StagingStore:
    def __init__(self, root: Path, db: Database, repo: Repository, audit: Any = None):
        self.root = Path(root) / "data" / "staging"
        self.db = db
        self.repo = repo
        self.audit = audit  # AuditService；None 时跳过审计（测试友好）

    # ------------------------------------------------------------------
    # 路径与文件
    # ------------------------------------------------------------------
    def _batch_dir(self, dataset: str, market: str, batch_id: str) -> Path:
        return self.root / dataset / market / batch_id

    def _manifest_path(self, dataset: str, market: str, batch_id: str) -> Path:
        return self._batch_dir(dataset, market, batch_id) / "manifest.json"

    @staticmethod
    def _checksum(text: str) -> str:
        return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]

    @classmethod
    def _symbols_fingerprint(cls, symbols: Any) -> str:
        """标的集合指纹：复用过滤只需全等比较，不必把 1480 个代码写进每个单元。"""
        ordered = sorted({str(s) for s in (symbols or [])})
        return cls._checksum("\n".join(ordered))

    # ------------------------------------------------------------------
    # 写单元
    # ------------------------------------------------------------------
    def write_unit(
        self,
        *,
        batch_id: str,
        task_id: str,
        task_type: str,
        executor: str,
        source: str,
        market: str,
        dataset: str,
        unit_key: str,
        kind: str,
        df: pd.DataFrame,
        params_snapshot: dict[str, Any],
        columns: list[str] | None = None,
        target_symbols: Any = None,
        failed_symbols: list[dict] | None = None,
    ) -> Path:
        """写单元 CSV + 登记 manifest；返回 CSV 路径。

        failed_symbols：该单元抓取时源侧失败的标的（akshare 部分成功）。记录到 manifest
        后 reusable_units 会拒绝复用含失败标的的单元，重跑时强制重抓补齐。
        """
        batch_dir = self._batch_dir(dataset, market, batch_id)
        batch_dir.mkdir(parents=True, exist_ok=True)
        cols = columns or list(df.columns)
        csv_path = batch_dir / f"unit_{unit_key}_{kind}.csv"
        df[cols].to_csv(csv_path, index=False)
        checksum = self._checksum(csv_path.read_text(encoding="utf-8"))

        manifest = self._load_manifest(dataset, market, batch_id)
        if manifest is None:
            manifest = {
                "batch_id": batch_id,
                "task_id": task_id,
                "task_type": task_type,
                "executor": executor,
                "source": source,
                "market": market,
                "dataset": dataset,
                "params_snapshot": params_snapshot,
                "created_at": now_iso(),
                "units": {},
            }
            # 批次目标标的集合（任务输入），用于重跑复用时与当前白名单做全等比较。
            # 单元内的 symbols_hash 是「当日实际有数据的标的」，两者不可混用。
            if target_symbols is not None:
                manifest["target_symbols_hash"] = self._symbols_fingerprint(target_symbols)
        # 单元标的集合只存指纹（全等比较即可）；旧版 manifest 的完整 symbols 列表
        # 会让每个单元多出约 15KB，随单元数增长导致每次状态更新重写几十 MB。
        symbols = sorted({str(s) for s in df["symbol"].dropna().unique()}) if "symbol" in df.columns else []
        failed = sorted({
            str(item.get("symbol")) for item in (failed_symbols or [])
            if isinstance(item, dict) and item.get("symbol")
        })
        manifest["units"][csv_path.name] = {
            "unit_key": unit_key,
            "kind": kind,
            "rows": int(len(df)),
            "columns": cols,
            "checksum": checksum,
            "symbols_hash": self._symbols_fingerprint(symbols),
            "symbol_count": len(symbols),
            "status": CREATED,
            "error": None,
            # 非空表示该单元缺标的：不得复用于增量重跑（否则缺失会被永久固化）
            "failed_symbols": failed,
        }
        self._save_manifest(dataset, market, batch_id, manifest)
        self._sync_batch_table(batch_id, manifest)
        return csv_path

    def _load_manifest(self, dataset: str, market: str, batch_id: str) -> dict | None:
        path = self._manifest_path(dataset, market, batch_id)
        for attempt in range(5):
            try:
                if not path.exists():
                    return None
                return json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                # 并发清理刚删掉批次目录：按“无 manifest”处理
                return None
            except PermissionError:
                # Windows：另一线程正要原子替换 manifest，短暂重试
                if attempt == 4:
                    raise
                time.sleep(0.05)
        return None

    def _save_manifest(self, dataset: str, market: str, batch_id: str, manifest: dict) -> None:
        path = self._manifest_path(dataset, market, batch_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 状态更新会频繁整体重写：紧凑 JSON 避免 indent 放大体积（旧版 24MB → 约 0.3MB）
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        # 同目录原子替换，读者永远看到完整旧版或完整新版。
        # Windows 上若有并发读者尚未关闭文件，os.replace 会抛 PermissionError，做有界重试。
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (attempt + 1))

    def _sync_batch_table(self, batch_id: str, manifest: dict) -> None:
        total = sum(u["rows"] for u in manifest["units"].values())
        statuses = {u["status"] for u in manifest["units"].values()}
        # 混合 {applied, validated} 归为最保守的 validated（该批次仍有未提交单元）；
        # 含 created 才落 created。
        status = APPLIED if statuses == {APPLIED} else FAILED if FAILED in statuses else (
            VALIDATED if statuses <= {APPLIED, VALIDATED} else CREATED
        )
        units = manifest["units"].values()
        validated_at = max((str(u.get("validated_at") or "") for u in units), default="") or None
        applied_at = max((str(u.get("applied_at") or "") for u in units), default="") or None
        error = next(
            (u.get("error") for u in units if u.get("status") == FAILED and u.get("error")),
            None,
        )
        # manifest 指纹：只摘要元数据 + 单元状态/校验和，避免对完整 units 反复序列化
        fingerprint = {
            "batch_id": manifest.get("batch_id"),
            "task_type": manifest.get("task_type"),
            "executor": manifest.get("executor"),
            "units": sorted(
                (name, u.get("status"), u.get("checksum"))
                for name, u in manifest["units"].items()
            ),
        }
        checksum = self._checksum(json.dumps(fingerprint, sort_keys=True, ensure_ascii=False))
        self.db.execute(
            """
            INSERT INTO staging_batch(
                batch_id, task_id, market, dataset, file_path, rows, checksum,
                status, validated_at, applied_at, error, created_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(batch_id) DO UPDATE SET
                task_id=excluded.task_id, market=excluded.market, dataset=excluded.dataset,
                file_path=excluded.file_path, rows=excluded.rows, checksum=excluded.checksum,
                status=excluded.status, validated_at=excluded.validated_at,
                applied_at=excluded.applied_at, error=excluded.error
            """,
            (
                batch_id, manifest.get("task_id"), manifest.get("market"),
                manifest.get("dataset"), str(self._manifest_path(
                    manifest["dataset"], manifest["market"], batch_id)),
                total, checksum, status, validated_at, applied_at, error, now_iso(),
            ),
        )

    def mark_unit_status(
        self,
        dataset: str,
        market: str,
        batch_id: str,
        file_name: str,
        status: str,
        *,
        error: str | None = None,
        validated_at: str | None = None,
        applied_at: str | None = None,
    ) -> None:
        missing = self._mark_units_status(
            dataset, market, batch_id, [file_name], status,
            error=error, validated_at=validated_at, applied_at=applied_at,
        )
        if missing:
            raise StagingError(f"staging 单元不存在：{batch_id}/{file_name}")

    def _mark_units_status(
        self,
        dataset: str,
        market: str,
        batch_id: str,
        file_names: list[str],
        status: str,
        *,
        error: str | None = None,
        validated_at: str | None = None,
        applied_at: str | None = None,
    ) -> list[str]:
        """同批次多个单元一次性改状态：manifest 只读、写各一次，返回批次中不存在的单元名。

        逐单元改状态时每次都要重写整份 manifest（O(N²)）：万级单元的批次提交后
        标 applied 要几十分钟。其余单元照常标记；调用方决定如何处理缺失单元。
        """
        manifest = self._load_manifest(dataset, market, batch_id)
        if manifest is None:
            return list(file_names)
        now = now_iso()
        missing: list[str] = []
        touched = False
        for file_name in file_names:
            unit = manifest["units"].get(file_name)
            if unit is None:
                missing.append(file_name)
                continue
            unit["status"] = status
            if error is not None:
                unit["error"] = error
            # 时间戳默认取当前：生产路径（fetcher/meta）不传也能在批次表留痕
            if validated_at is None and status == VALIDATED:
                validated_at = now
            if applied_at is None and status == APPLIED:
                applied_at = now
            if validated_at:
                unit["validated_at"] = validated_at
            if applied_at:
                unit["applied_at"] = applied_at
            touched = True
        if touched:
            self._save_manifest(dataset, market, batch_id, manifest)
            self._sync_batch_table(batch_id, manifest)
        return missing

    # ------------------------------------------------------------------
    # 校验
    # ------------------------------------------------------------------
    def validate_unit(
        self,
        unit_path: Path,
        *,
        market: str,
        kind: str,
        start: str | None = None,
        end: str | None = None,
        whitelist_codes: set[str] | None = None,
        enforce_whitelist: bool = False,
        adj_policy: tuple[str, float | None] = ("FACTOR", None),
    ) -> list[str]:
        """返回校验错误列表；空列表 = 通过。"""
        errors: list[str] = []
        try:
            df = pd.read_csv(unit_path)
        except Exception as exc:  # noqa: BLE001
            return [f"CSV 读取失败：{exc}"]

        if df.empty:
            return ["行数为 0"]

        if kind == KIND_BARS:
            errors += self._validate_bars(df, market, start, end, whitelist_codes, enforce_whitelist)
        elif kind == KIND_ADJ:
            adj_type, fallback = adj_policy
            if adj_type == "FACTOR" and (df.get("adj_factor") is None or df["adj_factor"].isna().any()):
                errors.append("复权因子缺失（FACTOR 模式不允许空值）")
            if adj_type == "FACTOR" and "adj_factor" in df.columns and (df["adj_factor"] <= 0).any():
                # 0/负因子会让查询层除零产生 NULL 价格，必须拒绝
                errors.append("复权因子必须大于 0（FACTOR 模式）")
            errors += self._validate_key_unique(df, market)
        elif kind == KIND_INSTRUMENT:
            if "symbol" not in df.columns or df["symbol"].isna().any():
                errors.append("instrument 单元缺少 symbol")
            elif df["symbol"].duplicated().any():
                # 股票名单与 ETF 名单合并进同一个单元：同一代码出现两次说明名单撞车
                errors.append("instrument 单元 symbol 重复")
        elif kind == KIND_METRIC:
            if "symbol" not in df.columns or "metric_key" not in df.columns:
                errors.append("metric 单元缺少 symbol/metric_key")
        else:
            errors.append(f"未知单元类型：{kind}")
        return errors

    def _validate_key_unique(self, df: pd.DataFrame, market: str) -> list[str]:
        errors: list[str] = []
        if df.duplicated(subset=["symbol", "trade_date"]).any():
            errors.append("(symbol, trade_date) 存在重复行")
        return errors

    def _validate_bars(
        self,
        df: pd.DataFrame,
        market: str,
        start: str | None,
        end: str | None,
        whitelist_codes: set[str] | None,
        enforce_whitelist: bool,
    ) -> list[str]:
        errors: list[str] = []
        required = {"symbol", "trade_date", "open", "high", "low", "close", "vol", "amount"}
        missing_cols = required - set(df.columns)
        if missing_cols:
            return [f"缺少必填列：{', '.join(sorted(missing_cols))}"]

        # amount 可空（美股无 amount 接口）；OHLC + vol 必须非空
        nonnull = df[["open", "high", "low", "close", "vol"]].notna()
        if not nonnull.all().all():
            errors.append("必填列存在空值")
        for column in ("open", "high", "low", "close"):
            if (df[column] < 0).any():
                errors.append(f"价格列 {column} 出现负数")
        bad_ohlc = df[(df["high"] < df[["open", "close", "low"]].max(axis=1)) |
                      (df["low"] > df[["open", "close", "high"]].min(axis=1))]
        if not bad_ohlc.empty:
            errors.append("OHLC 逻辑不成立（high 非最高或 low 非最低）")

        dates = [str(d) for d in df["trade_date"]]
        bad_dates = [d for d in dates if len(d) != 10]
        if bad_dates:
            errors.append(f"存在非法日期：{bad_dates[:3]}")
        if start and end:
            out_of_range = [d for d in dates if d < start or d > end]
            if out_of_range:
                errors.append(f"日期超出请求区间：{out_of_range[:3]}")

        errors += self._validate_key_unique(df, market)

        if enforce_whitelist and whitelist_codes is not None:
            outside = set(df["symbol"]) - whitelist_codes
            if outside:
                errors.append(f"含非白名单标的：{sorted(outside)[:5]}")
        return errors

    # ------------------------------------------------------------------
    # 提交（单事务，原子）
    # ------------------------------------------------------------------
    def commit_units(
        self,
        dataset: str,
        market: str,
        units: list[tuple[Path, str]],  # (csv_path, kind)；batch 由路径推导（支持跨 batch 复用）
        *,
        source: str,
        adj_policy: tuple[str, float | None] = ("FACTOR", None),
        currency: str | None = None,
        vol_unit: str | None = None,
        amount_unit: str | None = None,
    ) -> int:
        """单事务批量入库 + 状态登记（各自 manifest applied）；任一失败整体回滚。

        batch 由每个单元路径的父目录推导：同一任务新写的单元与重跑复用的
        （被 kill 的旧 batch）validated 单元可在一次提交中同时入库。
        """
        if dataset == DATASET_BARS and not (currency and vol_unit and amount_unit):
            # I-15：单位三元组必须显式落库，无全局隐式约定。
            # 拒绝缺参提交，防止新写路径漏传后 NULL 单位静默入库。
            raise StagingError(
                "bars 提交必须显式提供 currency/vol_unit/amount_unit"
                "（I-15：单位显式落库；调用 market_units(market) 获取）"
            )
        with _COMMIT_LOCK:  # 单写队列：全库提交串行
            return self._commit_locked(
                dataset, market, units,
                source=source, adj_policy=adj_policy,
                currency=currency, vol_unit=vol_unit, amount_unit=amount_unit,
            )

    @staticmethod
    def _group_by_batch(units: list[tuple[Path, str]]) -> dict[str, list[str]]:
        """按批次归并单元文件名（保持首次出现顺序）。"""
        grouped: dict[str, list[str]] = {}
        for csv_path, _kind in units:
            grouped.setdefault(csv_path.parent.name, []).append(csv_path.name)
        return grouped

    def _commit_locked(
        self,
        dataset: str,
        market: str,
        units: list[tuple[Path, str]],
        *,
        source: str,
        adj_policy: tuple[str, float | None],
        currency: str | None,
        vol_unit: str | None,
        amount_unit: str | None,
    ) -> int:
        grouped = self._group_by_batch(units)
        try:
            with self.db.tx():
                manifests: dict[str, dict | None] = {}
                for csv_path, kind in units:
                    batch_id = csv_path.parent.name
                    # 同批次 manifest 只读一次：万级单元逐个重解析整份 manifest，
                    # 会把写事务白白拖长到十分钟级（期间持有 SQLite 写锁，其它线程写入超时）
                    if batch_id not in manifests:
                        manifests[batch_id] = self._load_manifest(dataset, market, batch_id)
                    if manifests[batch_id] is None:
                        raise StagingError(f"batch 不存在：{batch_id}（{csv_path.name}）")
                    df = pd.read_csv(csv_path)
                    if kind == KIND_BARS:
                        self.repo.upsert_bars(
                            market, df, source=source,
                            currency=currency, vol_unit=vol_unit, amount_unit=amount_unit,
                        )
                    elif kind == KIND_ADJ:
                        adj_type, _fallback = adj_policy
                        self.repo.upsert_adj(market, df, source=source, adj_type=adj_type)
                    elif kind == KIND_INSTRUMENT:
                        self.repo.upsert_instrument(market, df.to_dict("records"), source=source)
                    elif kind == KIND_METRIC:
                        for record in df.to_dict("records"):
                            self.repo.upsert_instrument_metric(
                                market, record["symbol"], record["metric_key"],
                                record.get("metric_value"),
                                unit=record.get("unit"), as_of_date=record.get("as_of_date"),
                                source=source,
                            )
        except Exception as exc:  # noqa: BLE001
            # 回滚由 tx() 负责；标记失败单元，文件保留供人工核对与重跑
            for batch_id, file_names in grouped.items():
                try:
                    self._mark_units_status(
                        dataset, market, batch_id, file_names, FAILED, error=str(exc)[:500],
                    )
                except Exception:  # noqa: BLE001 - 回滚已完成；标记只是尽力而为，不得掩盖原始错误
                    pass
            raise StagingError(f"staging 提交失败（已回滚）：{exc}") from exc

        # COMMIT 成功后才标 applied：若在 COMMIT 前写 manifest，断电/硬杀会留下
        # “已 applied 但 DB 无数据”的假象，下次增量会跳过该日并推进水位 → 永久数据空洞。
        # 该循环必须在回滚 try 之外：数据已提交，标记失败只能告警，绝不能反报“已回滚”。
        # 按批次一次性标记（_mark_units_status）：逐单元重写整份 manifest 是 O(N²)。
        mark_errors: list[str] = []
        for batch_id, file_names in grouped.items():
            try:
                missing = self._mark_units_status(dataset, market, batch_id, file_names, APPLIED)
            except Exception as exc:  # noqa: BLE001 - 提交结果不可被状态标记失败改写
                mark_errors.extend(f"{name}: {type(exc).__name__}: {exc}" for name in file_names)
                continue
            mark_errors.extend(f"{name}: StagingError: staging 单元不存在" for name in missing)
        if mark_errors and self.audit is not None:
            try:
                self.audit.write(
                    "staging.mark_applied_failed", ",".join(sorted(grouped)),
                    "; ".join(mark_errors)[:500],
                )
            except Exception:  # noqa: BLE001 - 告警失败不影响提交结果
                pass
        if self.audit is not None:
            try:
                self.audit.write(
                    "staging.commit", ",".join(sorted(grouped)),
                    f"units={len(units)} market={market}",
                )
            except Exception:  # noqa: BLE001 - 审计写失败不得反报已成功的提交
                pass
        return len(units)

    # ------------------------------------------------------------------
    # 重跑复用与保留策略
    # ------------------------------------------------------------------
    def reusable_units(
        self,
        dataset: str,
        market: str,
        *,
        kinds: tuple[str, ...] | None = None,
        task_type: str | None = None,
        executor: str | None = None,
        symbols: set[str] | None = None,
    ) -> list[dict]:
        """扫描已有 batch：返回 status in (validated, applied) 且未清理的单元。

        全维度过滤：任务类型 / 执行器 / 标的集合必须与当前任务一致，
        防止 bars.range 遗留文件被 bars.incremental 误用。
        同一 (unit_key, kind) 存在多个遗留批次时按批次 created_at 新者优先
        （批目录名是 uuid，旧实现按字典序遍历使复用选择不确定）。
        """
        found: list[dict] = []
        base = self.root / dataset / market
        if not base.exists():
            return found
        candidates: list[tuple[str, Path, dict]] = []
        for batch_dir in base.iterdir():
            if not batch_dir.is_dir():
                continue
            manifest = self._load_manifest(dataset, market, batch_dir.name)
            if manifest is None:
                continue
            candidates.append((str(manifest.get("created_at") or ""), batch_dir, manifest))
        candidates.sort(key=lambda item: item[0], reverse=True)
        for _created_at, batch_dir, manifest in candidates:
            if task_type is not None and manifest.get("task_type") != task_type:
                continue
            if executor is not None and manifest.get("executor") != executor:
                continue
            expected_symbols_hash = (
                self._symbols_fingerprint(symbols) if symbols is not None else None
            )
            batch_symbols_hash = manifest.get("target_symbols_hash")
            if expected_symbols_hash is not None and batch_symbols_hash is not None:
                if batch_symbols_hash != expected_symbols_hash:
                    continue
            for file_name, unit in manifest.get("units", {}).items():
                if unit["status"] not in (VALIDATED, APPLIED):
                    continue
                if kinds and unit["kind"] not in kinds:
                    continue
                # 含失败标的的单元不完整：复用会让缺失永久固化，强制重抓
                if unit.get("failed_symbols"):
                    continue
                # 新批次用批次级 target_symbols_hash 比对；旧批次没有该字段时
                # 退回单元级比对（兼容旧 manifest 的完整 symbols 列表/指纹）。
                if expected_symbols_hash is not None and batch_symbols_hash is None:
                    actual = unit.get("symbols_hash")
                    if actual is None:
                        actual = self._symbols_fingerprint(unit.get("symbols") or [])
                    if actual != expected_symbols_hash:
                        continue
                path = batch_dir / file_name
                if not path.exists():
                    continue
                found.append({
                    "batch_id": batch_dir.name,
                    "file_name": file_name,
                    "path": path,
                    "kind": unit["kind"],
                    "unit_key": unit["unit_key"],
                    "status": unit["status"],
                    "columns": unit["columns"],
                    "task_type": manifest.get("task_type"),
                    "executor": manifest.get("executor"),
                    "symbols": unit.get("symbols"),
                })
        return found

    def _remove_batch_dir(self, batch_dir: Path) -> None:
        """目录与 staging_batch 登记行同批删除，避免只增不减的孤儿行。

        先删行后删目录：两步之间崩溃的最坏结果是「行没了、目录还在」，
        下轮清理按无 manifest 分支兜底删除；反过来（先目录后行）崩溃会留下
        永远无消费方的孤儿行。
        """
        self.db.execute("DELETE FROM staging_batch WHERE batch_id=?", (batch_dir.name,))
        shutil.rmtree(batch_dir, ignore_errors=True)

    def cleanup_succeeded(self, retention_days: int = 30) -> int:
        """任务成功后自动清理：读取当前水位，按保留策略删除已完成的过程文件。

        只删 cleanup() 判定可清理的批次——incremental applied 未过水位、validated
        待复用、created/failed 未过期的都保留（I-10 / I-12）。由 TaskCenter 的
        success hook 调用，失败/杀死的任务不触发，断点续传不受影响。
        """
        watermarks = {
            str(row["market"]): row["last_trade_date"]
            for row in self.db.query(
                "SELECT market, last_trade_date FROM sync_state WHERE dataset='bars' AND scope='WHITELIST'"
            )
        }
        return self.cleanup(retention_days, watermarks)

    def cleanup(
        self,
        retention_days: int,
        watermark_by_market: dict[str, str | None],
    ) -> int:
        """按保留策略清理
        - incremental 文件保留到其交易日 <= 水位（水位覆盖后才可清理）；
        - range 文件 applied 后即可清理；
        - 兜底：created/failed 超过 retention_days 的孤儿文件清理。
        只删已 applied 或过期的文件；清理写 audit 由调用方负责。
        """
        removed = 0
        cutoff = (date.today() - timedelta(days=max(1, retention_days))).isoformat()
        base = self.root
        if not base.exists():
            return 0
        for dataset_dir in base.iterdir():
            if not dataset_dir.is_dir():
                continue
            for market_dir in dataset_dir.iterdir():
                if not market_dir.is_dir():
                    continue
                market = market_dir.name
                watermark = watermark_by_market.get(market)
                for batch_dir in market_dir.iterdir():
                    if not batch_dir.is_dir():
                        continue
                    manifest = self._load_manifest(dataset_dir.name, market, batch_dir.name)
                    if manifest is None:
                        # 无 manifest 可能是另一任务 write_unit 的半成品
                        # （mkdir → 写 CSV → 最后写 manifest）。只清理超过保留期的目录，
                        # 否则成功回调触发的并发清理会删掉正在写入的单元。
                        try:
                            dir_date = date.fromtimestamp(batch_dir.stat().st_mtime).isoformat()
                        except FileNotFoundError:
                            # 目录已被（并发清理）删掉：登记行可能是上次删除中断的孤儿，一并清掉
                            self.db.execute("DELETE FROM staging_batch WHERE batch_id=?", (batch_dir.name,))
                            continue
                        if dir_date < cutoff:
                            self._remove_batch_dir(batch_dir)
                            removed += 1
                        continue
                    created = str(manifest.get("created_at") or "")[:10]
                    task_type = manifest.get("task_type")
                    removable = True
                    for file_name, unit in manifest.get("units", {}).items():
                        status = unit["status"]
                        if status in (CREATED, FAILED):
                            if created >= cutoff:
                                removable = False
                                break
                        elif status == VALIDATED:
                            if dataset_dir.name == DATASET_META:
                                # meta validated 重跑成本低：超过保留期可清理，避免无限堆积
                                if created < cutoff:
                                    continue
                                removable = False
                                break
                            # bars validated 的可清规则（否则孤儿批次无界滞留）：
                            # - incremental：复用窗口从水位+1 起，unit_key ≤ 水位的单元
                            #   永远不会再进任何未来增量窗口（复用也按标的集合隔离，
                            #   失配批次同样被覆盖）→ 可清；
                            # - range：复用只发生在 incremental 分支（I-11），range
                            #   validated 从不参与复用 → 超保留期即清；
                            # - 无水位（从未推进）一律保留：重跑仍可能复用（I-10/I-12）。
                            if task_type == "bars.incremental":
                                if watermark is not None and str(unit["unit_key"]) <= watermark:
                                    continue
                                removable = False
                                break
                            if created < cutoff:
                                continue
                            removable = False
                            break
                        elif status == APPLIED:
                            # incremental 文件保留到水位覆盖其交易日；
                            # 无水位（从未成功推进）也必须保留——水位保护不是"有水位才保护"
                            if (
                                dataset_dir.name == DATASET_BARS
                                and task_type == "bars.incremental"
                                and (watermark is None or unit["unit_key"] > watermark)
                            ):
                                removable = False
                                break
                            # range applied / meta applied / incremental 已被水位覆盖 → 可清理
                    if removable:
                        self._remove_batch_dir(batch_dir)
                        removed += 1
        if removed and self.audit is not None:
            self.audit.write("staging.cleanup", str(self.root), f"removed={removed}")
        return removed
