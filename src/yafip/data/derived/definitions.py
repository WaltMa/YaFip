"""自定义指标定义与看盘模板的读写。

内置指标不落库（以 data/derived/indicators.py 的常量为唯一来源），本模块只管理
`indicator_def` 中的自定义定义与 `chart_profile` 看盘模板。
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from yafip.core.audit import AuditService
from yafip.core.db import Database, now_iso
from yafip.data.derived import dsl
from yafip.data.derived.aggregate import PERIODS
from yafip.data.derived.errors import DerivedParamError
from yafip.data.market import require_market

ADJ_MODES = ("raw", "qfq", "hfq")
PANELS = ("main", "sub")


def _json_object(value: Any, label: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DerivedParamError(f"{label} 必须是对象")
    return value


def _json_list(value: Any, label: str) -> list:
    if value is None:
        return []
    if not isinstance(value, list):
        raise DerivedParamError(f"{label} 必须是数组")
    return value


class DefinitionStore:
    def __init__(self, db: Database, audit: AuditService | None = None):
        self.db = db
        self.audit = audit

    # -- 自定义指标 ---------------------------------------------------------
    def list_indicators(self, include_disabled: bool = False) -> list[dict]:
        """自定义指标列表；include_disabled 供管理页列出已停用项。"""
        if include_disabled:
            rows = self.db.query("SELECT * FROM indicator_def ORDER BY created_at, id")
        else:
            rows = self.db.query("SELECT * FROM indicator_def WHERE enabled=1 ORDER BY created_at, id")
        return [self._indicator(row) for row in rows]

    def get_indicator(self, identifier: str) -> dict | None:
        row = self.db.query_one("SELECT * FROM indicator_def WHERE id=?", (identifier,))
        return self._indicator(row) if row is not None else None

    def custom_exprs(self, def_ids: set[str]) -> dict[str, str]:
        if not def_ids:
            return {}
        marks = ",".join("?" for _ in def_ids)
        rows = self.db.query(
            f"SELECT id, expr FROM indicator_def WHERE enabled=1 AND id IN ({marks})", tuple(sorted(def_ids))
        )
        return {str(row["id"]): str(row["expr"]) for row in rows}

    def create_indicator(self, body: dict[str, Any]) -> dict:
        name = str(body.get("name") or "").strip()
        if not name:
            raise DerivedParamError("指标名称不能为空")
        expr = str(body.get("expr") or "").strip()
        dsl.describe(expr)  # 非法表达式不写入
        panel = body.get("panel") or "sub"
        if panel not in PANELS:
            raise DerivedParamError("panel 只能是 main 或 sub")
        schema = _json_object(body.get("param_schema_json"), "param_schema_json")
        defaults = _json_object(body.get("default_params_json"), "default_params_json")
        identifier = f"ind_{uuid.uuid4().hex[:12]}"
        stamp = now_iso()
        self.db.execute(
            "INSERT INTO indicator_def(id, name, kind, expr, panel, param_schema_json, default_params_json, "
            "builtin, enabled, version, created_at, updated_at) VALUES(?,?,?,?,?,?,?,0,1,1,?,?)",
            (identifier, name, "CUSTOM", expr, panel, json.dumps(schema, ensure_ascii=False),
             json.dumps(defaults, ensure_ascii=False), stamp, stamp),
        )
        self._audit("derived.indicator.create", identifier, name)
        return self.get_indicator(identifier) or {}

    def update_indicator(self, identifier: str, body: dict[str, Any]) -> dict:
        current = self._custom(identifier)
        name = str(body.get("name") or current["name"]).strip()
        if not name:
            raise DerivedParamError("指标名称不能为空")
        expr = str(body.get("expr") or current["expr"]).strip()
        dsl.describe(expr)
        panel = body.get("panel") or current["panel"]
        if panel not in PANELS:
            raise DerivedParamError("panel 只能是 main 或 sub")
        schema = _json_object(
            body.get("param_schema_json", current["param_schema_json"]), "param_schema_json"
        )
        defaults = _json_object(
            body.get("default_params_json", current["default_params_json"]), "default_params_json"
        )
        enabled = bool(body.get("enabled", bool(current["enabled"])))
        self.db.execute(
            "UPDATE indicator_def SET name=?, expr=?, panel=?, param_schema_json=?, default_params_json=?, "
            "enabled=?, version=version+1, updated_at=? WHERE id=?",
            (name, expr, panel, json.dumps(schema, ensure_ascii=False), json.dumps(defaults, ensure_ascii=False),
             1 if enabled else 0, now_iso(), identifier),
        )
        self._audit("derived.indicator.update", identifier, name)
        return self.get_indicator(identifier) or {}

    def delete_indicator(self, identifier: str) -> None:
        self._custom(identifier)
        self.db.execute(
            "UPDATE indicator_def SET enabled=0, version=version+1, updated_at=? WHERE id=?",
            (now_iso(), identifier),
        )
        self._audit("derived.indicator.delete", identifier)

    def _custom(self, identifier: str) -> dict:
        if str(identifier).startswith("builtin."):
            raise DerivedParamError("内置指标不可修改或删除")
        item = self.get_indicator(str(identifier))
        if item is None:
            raise DerivedParamError(f"自定义指标不存在：{identifier}")
        return item

    @staticmethod
    def _indicator(row) -> dict:
        item = dict(row)
        item["param_schema_json"] = json.loads(item.get("param_schema_json") or "{}")
        item["default_params_json"] = json.loads(item.get("default_params_json") or "{}")
        item["builtin"] = False
        return item

    # -- 看盘模板 -----------------------------------------------------------
    def list_profiles(self, market: str | None = None) -> list[dict]:
        if market:
            rows = self.db.query(
                "SELECT * FROM chart_profile WHERE market IS NULL OR market=? ORDER BY period, created_at, id",
                (market,),
            )
        else:
            rows = self.db.query("SELECT * FROM chart_profile ORDER BY period, created_at, id")
        return [self._profile(row) for row in rows]

    def get_profile(self, identifier: str) -> dict | None:
        row = self.db.query_one("SELECT * FROM chart_profile WHERE id=?", (identifier,))
        return self._profile(row) if row is not None else None

    def create_profile(self, body: dict[str, Any]) -> dict:
        values = self._profile_values(body)
        identifier = f"prof_{uuid.uuid4().hex[:12]}"
        stamp = now_iso()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO chart_profile(id, name, market, period, adj_mode, main_json, sub_json, is_default, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (identifier, values["name"], values["market"], values["period"], values["adj_mode"],
                 values["main_json"], values["sub_json"], values["is_default"], stamp, stamp),
            )
            if values["is_default"]:
                self._clear_default(conn, values["market"], values["period"], identifier)
        self._audit("derived.profile.create", identifier, values["name"])
        return self.get_profile(identifier) or {}

    def update_profile(self, identifier: str, body: dict[str, Any]) -> dict:
        current = self.get_profile(identifier)
        if current is None:
            raise DerivedParamError(f"看盘模板不存在：{identifier}")
        merged = {
            "name": body.get("name", current["name"]),
            "market": body.get("market", current["market"]),
            "period": body.get("period", current["period"]),
            "adj_mode": body.get("adj_mode", current["adj_mode"]),
            "main_json": body.get("main_json", current["main_json"]),
            "sub_json": body.get("sub_json", current["sub_json"]),
            "is_default": body.get("is_default", bool(current["is_default"])),
        }
        values = self._profile_values(merged)
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE chart_profile SET name=?, market=?, period=?, adj_mode=?, main_json=?, sub_json=?, "
                "is_default=?, updated_at=? WHERE id=?",
                (values["name"], values["market"], values["period"], values["adj_mode"], values["main_json"],
                 values["sub_json"], values["is_default"], now_iso(), identifier),
            )
            if values["is_default"]:
                self._clear_default(conn, values["market"], values["period"], identifier)
        self._audit("derived.profile.update", identifier, values["name"])
        return self.get_profile(identifier) or {}

    def delete_profile(self, identifier: str) -> None:
        if self.get_profile(identifier) is None:
            raise DerivedParamError(f"看盘模板不存在：{identifier}")
        self.db.execute("DELETE FROM chart_profile WHERE id=?", (identifier,))
        self._audit("derived.profile.delete", identifier)

    @staticmethod
    def _clear_default(conn, market: str | None, period: str, keep: str) -> None:
        """每个 market + period 至多一个默认模板。"""
        conn.execute(
            "UPDATE chart_profile SET is_default=0 WHERE period=? AND id<>? "
            "AND ((market IS NULL AND ? IS NULL) OR market=?)",
            (period, keep, market, market),
        )

    @staticmethod
    def _profile_values(body: dict[str, Any]) -> dict:
        name = str(body.get("name") or "").strip()
        if not name:
            raise DerivedParamError("模板名称不能为空")
        market = body.get("market")
        if market is not None:
            market = require_market(str(market))
        period = body.get("period") or "D"
        if period not in PERIODS:
            raise DerivedParamError("period 只能是 D/W/M/Q/Y")
        adj_mode = body.get("adj_mode") or "qfq"
        if adj_mode not in ADJ_MODES:
            raise DerivedParamError("adj_mode 只能是 raw/qfq/hfq")
        return {
            "name": name,
            "market": market,
            "period": period,
            "adj_mode": adj_mode,
            "main_json": json.dumps(_json_list(body.get("main_json"), "main_json"), ensure_ascii=False),
            "sub_json": json.dumps(_json_list(body.get("sub_json"), "sub_json"), ensure_ascii=False),
            "is_default": 1 if body.get("is_default") else 0,
        }

    @staticmethod
    def _profile(row) -> dict:
        item = dict(row)
        item["main_json"] = json.loads(item.get("main_json") or "[]")
        item["sub_json"] = json.loads(item.get("sub_json") or "[]")
        item["is_default"] = bool(item["is_default"])
        return item

    def _audit(self, action: str, target: str, detail: str = "") -> None:
        if self.audit is not None:
            self.audit.write(action, target, detail)
