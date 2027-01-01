"""白名单（纯集合，只进不出，规则读表）。

- 无 included / enabled：白名单恒为存储范围，空时日 K 任务直接拒绝；
- 规则任务只做 `INSERT ... ON CONFLICT DO UPDATE`（新增/更新指标），
  **不删除、不整表替换、不写落选行**；删条目只有 Web 人工一条路径（记审计）；
- ：规则从 `instrument_metric` 读表（元数据缺失 → 明确失败提示先跑 meta.sync_all），
  不再实时打 `daily_basic`；只进不出语义不变。
"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from typing import Any, Iterable

from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.core.db import Database, now_iso
from yafip.data.base import ETF_ASSET_TYPE
from yafip.data.etf_catalog import CATEGORY_ORDER, CURATED_ETFS, CURATED_SYMBOLS, curated_reason
from yafip.data.market import (
    MARKET_CN_A,
    MarketError,
    normalize_symbol,
    require_market,
    validate_symbol,
)
from yafip.data.repository import Repository

LATEST_METRIC = "total_mv"
METRIC_LABEL = "最新交易日总市值（万元）"
# 「首根 K 线晚于上市日 = 历史没回填」判定的容忍天数（上市初期停牌、日历口径差异）
BACKFILL_SLACK_DAYS = 10


class WhitelistError(ValueError):
    code = "5001"


class WhitelistMemberExists(WhitelistError):
    http_status = 409


class WhitelistMemberNotFound(WhitelistError):
    http_status = 404


def _cn_a_daily_covered(code: str) -> bool:
    """tushare daily（按 trade_date 全市场）实际覆盖的股票：沪 6xxxxx、深 00/30xxxx、北交所。

    只回答「是不是股票」。其余标的不靠前缀放行——不用前缀黑名单，也不用 ETF 代码段白名单
    （新基金段 501/508/526/180 已实测漏过）；ETF 走元数据的正向名单（见 _cn_a_supported）。
    """
    num, _, exch = code.partition(".")
    if exch == "BJ":
        return True
    if exch == "SH":
        return num.startswith("6")
    if exch == "SZ":
        return num.startswith(("00", "30"))
    return False


def _ext_fields(raw: Any) -> dict:
    """instrument.ext_json（JSON 字符串）→ dict；缺失或损坏时返回空 dict，不影响列表展示。"""
    if not raw or not isinstance(raw, str):
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class WhitelistService:
    def __init__(
        self,
        db: Database,
        repo: Repository,
        config: ConfigService,
        audit: AuditService,
    ):
        self.db = db
        self.repo = repo
        self.config = config
        self.audit = audit

    # -- 配置 ---------------------------------------------------------------
    def config_view(self, market: str | None = None) -> dict:
        threshold_wan = self.config.get_float("whitelist.threshold_wan", 2000000.0)
        return {
            "metric": LATEST_METRIC,
            "metric_label": METRIC_LABEL,
            "threshold_wan": threshold_wan,
            "threshold_yi": round(threshold_wan / 10000.0, 4),
            "members": self.repo.member_count(market),
            "as_of_date": self.repo.whitelist_as_of_date(market),
            "computed_at": self.repo.whitelist_computed_at(market),
        }

    def update_config(self, payload: dict[str, Any], actor: str = "ui") -> dict:
        values: dict[str, str] = {}
        metric = str(payload.get("metric") or LATEST_METRIC)
        if metric != LATEST_METRIC:
            raise WhitelistError("当前仅支持“最新交易日总市值”口径")
        values["whitelist.metric"] = LATEST_METRIC

        threshold: float | None = None
        if payload.get("threshold_wan") is not None:
            threshold = float(payload["threshold_wan"])
        elif payload.get("threshold_yi") is not None:
            threshold = float(payload["threshold_yi"]) * 10000.0
        if threshold is not None:
            if not math.isfinite(threshold) or threshold <= 0:
                raise WhitelistError("门槛必须为大于 0 的有限数字")
            values["whitelist.threshold_wan"] = str(threshold)

        self.config.set_many(values)
        self.audit.write("whitelist.config", "app_config", str(values), actor=actor)
        return self.config_view()

    # -- 规则任务（仅手动触发；按市场；读表 ；只进不出） -------------------
    def recompute_handler(self, ctx, params: dict) -> dict:
        market = require_market(str(params.get("market") or "CN_A"))
        metric = str(params.get("metric") or LATEST_METRIC)
        op = str(params.get("op") or ">")
        value = float(params.get("value") or self.config.get_float("whitelist.threshold_wan", 2000000.0))
        if metric != LATEST_METRIC or op != ">":
            raise WhitelistError("本期仅支持 total_mv > value 规则")

        ctx.progress(15, "读取市值指标", f"{market} {metric}")
        rows = self.repo.db.query(
            "SELECT * FROM instrument_metric WHERE market=? AND metric_key=?",
            (market, metric),
        )
        if not rows:
            raise WhitelistError(
                f"{market} 元数据指标为空：请先运行 meta.sync_all 同步元数据与市值，再更新白名单"
            )
        as_of = max(str(r["as_of_date"] or "") for r in rows)
        current = [r for r in rows if str(r["as_of_date"] or "") == as_of]
        stale_days = (date.today() - date.fromisoformat(as_of)).days if as_of else 999
        if stale_days > 7:
            ctx.log("WARN", f"市值指标 as_of={as_of} 距今 {stale_days} 天，建议重新运行 meta.sync_all")
        ctx.checkpoint()

        ctx.progress(55, "计算命中标的", f"{len(current)} 条市值 @ {as_of}")
        hits = [
            r for r in current
            if r["metric_value"] is not None and float(r["metric_value"]) > value
        ]
        ctx.progress(80, "写入白名单（只进不出）", f"命中 {len(hits)}")
        rule_key = f"{metric}_{op}_{int(value)}"
        for r in hits:
            self.repo.upsert_member(
                market, r["symbol"], rule_key=rule_key,
                metric_value=r["metric_value"], as_of_date=as_of,
                reason=None, source="rule",
            )
        ctx.progress(100, "完成", f"{as_of} 命中 {len(hits)} / 总 {len(current)}，只进不出")
        self.audit.write(
            "whitelist.recompute", market,
            f"{as_of} hit={len(hits)} total={len(current)} rule={rule_key}",
        )
        return {
            "market": market,
            "as_of_date": as_of,
            "total_count": len(current),
            "hit_count": len(hits),
            "rule_key": rule_key,
            "threshold_wan": value,
        }

    # -- 成员 CRUD（人工维护；删除唯一路径） --------------------------------
    @staticmethod
    def _normalize(market: str, symbol: str) -> str:
        """入库前规范化 + 校验：与抓取主键口径一致。

        先 normalize_symbol（HK 补零到 5 位——Sina 接口要求 00700，否则 4/5 位
        混存会让该标的永远对不上 bar_daily 主键），再 validate_symbol（格式校验；
        normalize_symbol 的 US 路径不校验格式，必须补一道）。
        """
        try:
            code = normalize_symbol(market, symbol)
            return validate_symbol(market, code)
        except MarketError as exc:
            raise WhitelistError(f"symbol 格式不合法（{market}）：{exc}") from exc

    def add_member(
        self,
        market: str,
        symbol: str,
        *,
        reason: str | None = None,
        actor: str = "ui",
    ) -> dict:
        code = self._normalize(market, symbol)
        if market == MARKET_CN_A and not self._cn_a_supported(code):
            raise WhitelistError(
                "当前 A 股抓取仅覆盖股票与 ETF：股票按代码段放行；"
                "ETF 须先经「元数据全量同步」进入基金名单后再添加；LOF/REITs/指数暂不支持"
            )
        if self.repo.get_member(market, code) is not None:
            raise WhitelistMemberExists(f"标的已存在：{market}:{code}")

        text = (str(reason).strip() if reason is not None else "") or "手动维护"
        self.repo.upsert_member(market, code, reason=text, source="manual")
        self.audit.write("whitelist.member_add", f"{market}:{code}", actor=actor)
        return self.repo.get_member(market, code) or {}

    def _cn_a_supported(self, code: str) -> bool:
        """A 股手工新增的覆盖判定（I-23）：股票看代码段；ETF 只认元数据落库的 asset_type。"""
        if _cn_a_daily_covered(code):
            return True
        return self.repo.asset_types(MARKET_CN_A, [code]).get(code) == ETF_ASSET_TYPE

    def update_member(
        self,
        market: str,
        symbol: str,
        *,
        reason: str | None = None,
        actor: str = "ui",
    ) -> dict:
        code = self._normalize(market, symbol)
        current = self.repo.get_member(market, code)
        if current is None:
            raise WhitelistMemberNotFound(f"标的不存在：{market}:{code}")

        new_reason = str(reason).strip() if reason is not None else current.get("reason")
        self.repo.upsert_member(
            market, code,
            rule_key=current.get("rule_key"),
            metric_value=current.get("metric_value"),
            as_of_date=current.get("as_of_date"),
            computed_at=current.get("computed_at"),  # 改备注不改变「入选时间」语义
            reason=new_reason or None,
            source=current.get("source") or "manual",
        )
        self.audit.write(
            "whitelist.member_update",
            f"{market}:{code}",
            f"reason={'set' if new_reason else 'cleared'}",
            actor=actor,
        )
        return self.repo.get_member(market, code) or {}

    def delete_member(self, market: str, symbol: str, *, actor: str = "ui") -> None:
        code = self._normalize(market, symbol)
        if not self.repo.delete_member(market, code):
            raise WhitelistMemberNotFound(f"标的不存在：{market}:{code}")
        self.audit.write("whitelist.member_delete", f"{market}:{code}", actor=actor)

    def members(
        self,
        *,
        market: str | None = None,
        page: int = 1,
        page_size: int = 50,
        keyword: str | None = None,
    ) -> tuple[list[dict], int]:
        items, total = self.repo.members(
            market=market, page=page, page_size=page_size, keyword=keyword
        )
        for item in items:
            value = item.get("metric_value")
            item["metric_yi"] = round(float(value) / 10000.0, 2) if value is not None else None
        return items, total

    # -- 精选 ETF 清单（内置常量，一键导入） ---------------------------------
    def etf_catalog(self, market: str = MARKET_CN_A) -> dict:
        """精选 ETF 清单及每只的现状，供白名单页展示与一键导入。

        - state：available（在元数据的 ETF 名单里，可导入）/ missing（元数据里没有，
          多半是还没同步）/ not_etf（元数据里不是 ETF，如代码被挪用）；
        - in_whitelist：已在白名单；bars：已有行情的范围（None = 历史尚未回填）。
        """
        market = require_market(market)
        symbols = [symbol for symbol, _category, _theme in CURATED_ETFS]
        instruments = self.repo.instruments_by_symbols(market, symbols)
        members = set(self.repo.whitelist_codes(market))
        coverage = self.repo.bar_coverage(market, symbols) if market == MARKET_CN_A else {}
        # 「需要回填」判定（I-26）：已在白名单，且满足任一——
        #   1) 没有行情；
        #   2) 行情止于水位之前（增量只从水位往后抓，说明中间有缺口）；
        #   3) 首根 K 线晚于上市日（说明加入白名单后没回填过历史——只靠增量的话行情
        #      从加入那天才开始；回填完整的形态是首根 K 线 = 上市日，精选 39 只实测全部如此）。
        # 只看 2) 会漏掉「导入后先跑了增量」的顺序：末根对齐水位但历史整体缺失。
        watermark = self.repo.sync_state_watermark(market) if market == MARKET_CN_A else None
        items = []
        for symbol, category, theme in CURATED_ETFS:
            info = instruments.get(symbol)
            ext = _ext_fields(info.get("ext_json")) if info else {}
            if info is None:
                state, hint = "missing", "元数据里没有这只基金：请先运行「元数据全量同步」"
            elif info.get("asset_type") != ETF_ASSET_TYPE:
                state, hint = "not_etf", "元数据里它不是 ETF，无法导入"
            else:
                state, hint = "available", None
            in_whitelist = symbol in members
            bars = coverage.get(symbol)
            behind_watermark = bool(
                in_whitelist and bars and watermark and (bars["last_date"] or "") < watermark
            )
            history_missing = False
            if in_whitelist and bars:
                listed = info.get("list_date")
                first = bars.get("first_date")
                if listed and first:
                    try:
                        slack = date.fromisoformat(listed) + timedelta(days=BACKFILL_SLACK_DAYS)
                        history_missing = date.fromisoformat(first) > slack
                    except ValueError:
                        history_missing = False
            items.append({
                "symbol": symbol,
                "category": category,
                "theme": theme,
                "name": info.get("name") if info else None,
                "list_date": info.get("list_date") if info else None,
                "benchmark": ext.get("benchmark"),
                "fund_type": ext.get("fund_type"),
                "state": state,
                "hint": hint,
                "in_whitelist": in_whitelist,
                "bars": bars,
                "needs_backfill": in_whitelist and (not bars or behind_watermark or history_missing),
            })
        return {
            "market": market,
            "meta_synced": self.repo.has_asset_type(market, ETF_ASSET_TYPE),
            "watermark": watermark,
            "categories": list(CATEGORY_ORDER),
            "items": items,
            "counts": {
                "total": len(items),
                "available": sum(1 for item in items if item["state"] == "available"),
                "in_whitelist": sum(1 for item in items if item["in_whitelist"]),
                "backfilled": sum(1 for item in items if item["bars"]),
                "needs_backfill": sum(1 for item in items if item["needs_backfill"]),
            },
        }

    def import_etf(
        self,
        symbols: Iterable[str],
        *,
        market: str = MARKET_CN_A,
        reason: str | None = None,
        actor: str = "ui",
    ) -> dict:
        """把精选清单里的 ETF 加入白名单：逐只走 add_member（同一门禁、同一审计路径）。

        返回 added / existed / invalid 三组；invalid 带原因（不在清单里、不在元数据里等），
        调用方必须把 invalid 明确展示出来，不得静默跳过。
        """
        market = require_market(market)
        wanted = {str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()}
        if not wanted:
            raise WhitelistError("请选择要导入的 ETF")
        added: list[str] = []
        existed: list[str] = []
        invalid: list[dict] = []
        for symbol, _category, _theme in CURATED_ETFS:
            if symbol not in wanted:
                continue
            try:
                self.add_member(market, symbol, reason=reason or curated_reason(symbol), actor=actor)
                added.append(symbol)
            except WhitelistMemberExists:
                existed.append(symbol)
            except WhitelistError as exc:
                invalid.append({"symbol": symbol, "error": str(exc)})
        for symbol in sorted(wanted - CURATED_SYMBOLS):
            invalid.append({"symbol": symbol, "error": "不在精选清单中"})
        if added:
            self.audit.write(
                "whitelist.etf_import", market,
                f"added={len(added)} existed={len(existed)} invalid={len(invalid)}",
                actor=actor,
            )
        return {"market": market, "added": added, "existed": existed, "invalid": invalid}

    # -- 抓取侧入口 ---------------------------------------------------------
    def state(self, market: str) -> set[str]:
        """返回该市场的白名单代码集合；空集表示空白名单（抓取应拒绝）。"""
        return set(self.repo.whitelist_codes(market))
