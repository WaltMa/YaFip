from __future__ import annotations

import re
from collections import Counter

import pandas as pd
import pytest

from conftest import FakeContext, FakeSource, make_db, seed_calendar

from yafip.config import ConfigService
from yafip.core.audit import AuditService
from yafip.data.market import MARKET_CN_A
from yafip.data.repository import Repository
from yafip.data.whitelist import (
    WhitelistError,
    WhitelistMemberExists,
    WhitelistMemberNotFound,
    WhitelistService,
)

MARKET = MARKET_CN_A

# 市值快照（万元）：600519 80 亿 / 000001 60 亿 / 000002 40 亿
MV = {
    "600519.SH": 800000.0,
    "000001.SZ": 600000.0,
    "000002.SZ": 400000.0,
}
AS_OF = "2025-01-06"


def seed_metrics(db, repo, as_of: str = AS_OF):
    for symbol, value in MV.items():
        repo.upsert_instrument(MARKET, [{"symbol": symbol, "name": "股票" + symbol[:6], "asset_type": "STOCK", "status": "L"}], source="tushare")
        repo.upsert_instrument_metric(MARKET, symbol, "total_mv", value, unit="万元", as_of_date=as_of, source="tushare")


def setup_service(tmp_path, with_metrics: bool = True, pin_threshold: bool = True):
    db = make_db(tmp_path)
    config = ConfigService(db)
    if pin_threshold:
        # 逻辑测试固定门槛 50 亿，与 DEFAULTS 解耦
        config.set_many({"whitelist.threshold_wan": "500000.0"})
    repo = Repository(db)
    audit = AuditService(db)
    source = FakeSource()
    service = WhitelistService(db, repo, config, audit)
    seed_calendar(db, MARKET)
    if with_metrics:
        seed_metrics(db, repo)
    return db, config, repo, service


def test_config_defaults_and_update(tmp_path):
    db, config, repo, service = setup_service(tmp_path, pin_threshold=False)

    view = service.config_view(MARKET)
    assert view["metric"] == "total_mv"
    assert view["threshold_wan"] == 2000000.0
    assert view["threshold_yi"] == 200.0

    updated = service.update_config({"threshold_yi": 60})
    assert updated["threshold_wan"] == 600000.0
    assert config.get("whitelist.threshold_wan") == "600000.0"

    with pytest.raises(WhitelistError):
        service.update_config({"metric": "total_mv_max"})
    with pytest.raises(WhitelistError):
        service.update_config({"threshold_wan": 0})


def test_recompute_reads_table_and_upserts_only_matching(tmp_path):
    db, config, repo, service = setup_service(tmp_path)

    result = service.recompute_handler(FakeContext("wl-1"), {"market": MARKET})
    assert result["as_of_date"] == AS_OF
    assert result["total_count"] == 3
    assert result["hit_count"] == 2  # 600519 / 000001

    rows = {r["symbol"]: r for r in db.query("SELECT * FROM whitelist_member")}
    assert set(rows) == {"000001.SZ", "600519.SH"}  # 只进不出：未命中不写落选行
    assert rows["600519.SH"]["metric_value"] == 800000.0
    assert rows["600519.SH"]["source"] == "rule"
    assert rows["600519.SH"]["rule_key"] == "total_mv_>_500000"
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='whitelist.recompute'") == 1

    # 提高门槛后重算：只 upsert 命中，已有成员保留（不删除、不落选）
    service.update_config({"threshold_yi": 70})
    second = service.recompute_handler(FakeContext("wl-2"), {"market": MARKET})
    assert second["hit_count"] == 1
    assert repo.member_count(MARKET) == 2
    assert repo.whitelist_codes(MARKET) == ["000001.SZ", "600519.SH"]


def test_recompute_missing_metrics_fails_with_guidance(tmp_path):
    db, config, repo, service = setup_service(tmp_path, with_metrics=False)
    with pytest.raises(WhitelistError, match="meta.sync_all"):
        service.recompute_handler(FakeContext("wl-fail"), {"market": MARKET})
    assert repo.member_count(MARKET) == 0


def test_recompute_no_hit_keeps_whitelist_unchanged(tmp_path):
    db, config, repo, service = setup_service(tmp_path)
    service.recompute_handler(FakeContext("wl-ok"), {"market": MARKET})

    # 无命中：白名单不变，不删除任何条目
    result = service.recompute_handler(
        FakeContext("wl-none"), {"market": MARKET, "value": 900000}
    )
    assert result["hit_count"] == 0
    assert repo.member_count(MARKET) == 2


def test_state_and_empty(tmp_path):
    db, config, repo, service = setup_service(tmp_path)
    assert service.state(MARKET) == set()

    service.recompute_handler(FakeContext("wl-state"), {"market": MARKET})
    assert service.state(MARKET) == {"000001.SZ", "600519.SH"}


def test_member_crud_without_rule(tmp_path):
    db, config, repo, service = setup_service(tmp_path)

    member = service.add_member(MARKET, "600519.SH", reason="手动维护")
    assert member["symbol"] == "600519.SH"
    assert member["source"] == "manual"
    assert repo.member_count() == 1

    with pytest.raises(WhitelistMemberExists):
        service.add_member(MARKET, "600519.sh")

    updated = service.update_member(MARKET, "600519.SH", reason="")
    assert updated["reason"] is None

    items, total = service.members(market=MARKET, keyword="600519")
    assert total == 1
    assert items[0]["symbol"] == "600519.SH"

    service.delete_member(MARKET, "600519.SH")
    assert repo.member_count() == 0
    assert db.scalar(
        "SELECT COUNT(*) FROM audit_log WHERE action LIKE 'whitelist.member_%'"
    ) == 3

    with pytest.raises(WhitelistError):
        service.add_member(MARKET, "600519")
    with pytest.raises(WhitelistMemberNotFound):
        service.update_member(MARKET, "000002.SZ", reason="x")
    with pytest.raises(WhitelistMemberNotFound):
        service.delete_member(MARKET, "000002.SZ")


def test_add_member_rejects_etf_and_index(tmp_path):
    db, config, repo, service = setup_service(tmp_path)
    for symbol in (
        "510300.SH", "159919.SZ", "000001.SH", "399001.SZ",
        "501018.SH", "508606.SH", "526020.SH", "180107.SZ",
    ):
        with pytest.raises(WhitelistError, match="暂不支持"):
            service.add_member(MARKET, symbol)
    assert repo.member_count() == 0


def test_add_member_stock_still_works(tmp_path):
    db, config, repo, service = setup_service(tmp_path)
    for symbol in ("600519.SH", "300750.SZ", "688981.SH", "920045.BJ"):
        member = service.add_member(MARKET, symbol)
        assert member["symbol"] == symbol
    assert repo.member_count(MARKET) == 4


def test_add_member_other_markets_unaffected(tmp_path):
    db, config, repo, service = setup_service(tmp_path)
    assert service.add_member("HK", "00700.HK")["symbol"] == "00700.HK"
    assert service.add_member("US", "AAPL")["symbol"] == "AAPL"
    assert repo.member_count() == 2


def test_add_member_hk_code_normalized_to_five_digits(tmp_path):
    """HK 代码入库必须补零到 5 位（Sina 接口与 bar_daily 主键口径）：
    0700.HK / 700 / 00700.HK 全部归一到同一主键，重复新增 409。"""
    db, config, repo, service = setup_service(tmp_path)
    assert service.add_member("HK", "0700.HK")["symbol"] == "00700.HK"
    from yafip.data.whitelist import WhitelistMemberExists

    with pytest.raises(WhitelistMemberExists):
        service.add_member("HK", "700")
    with pytest.raises(WhitelistMemberExists):
        service.add_member("HK", "00700.HK")
    assert repo.member_count("HK") == 1


def test_add_member_us_rejects_invalid_and_cross_market(tmp_path):
    """白名单 US 入口必须有格式校验（normalize_symbol 的 US 路径不校验，
    _normalize 必须补 validate_symbol）：串市场后缀与任意串都拒绝。"""
    db, config, repo, service = setup_service(tmp_path)
    from yafip.data.whitelist import WhitelistError

    with pytest.raises(WhitelistError):
        service.add_member("US", "600519.SH")
    with pytest.raises(WhitelistError):
        service.add_member("US", "hello world")
    assert service.add_member("US", "BRK.B")["symbol"] == "BRK.B"
    assert repo.member_count("US") == 1


def test_update_member_preserves_computed_at(tmp_path):
    """改备注不改变「入选时间」：update_member 必须透传原 computed_at。"""
    db, config, repo, service = setup_service(tmp_path)
    service.add_member(MARKET, "600519.SH")
    old = "2023-06-01T00:00:00"
    db.execute(
        "UPDATE whitelist_member SET computed_at=? WHERE market=? AND symbol=?",
        (old, MARKET, "600519.SH"),
    )
    service.update_member(MARKET, "600519.SH", reason="新备注")
    member = repo.get_member(MARKET, "600519.SH")
    assert member["computed_at"] == old
    assert member["reason"] == "新备注"


def _seed_etf(repo, symbol, asset_type="ETF", name=None):
    repo.upsert_instrument(
        MARKET,
        [{"symbol": symbol, "name": name or symbol, "asset_type": asset_type, "list_date": "2013-05-15"}],
        source="tushare",
    )


def test_add_member_accepts_etf_from_metadata(tmp_path):
    """I-23 修订：ETF 以元数据落库的 asset_type='ETF' 放行（fund_basic 正向名单），
    不看代码前缀——元数据里是股票的代码仍按股票规则，不在元数据里的 ETF 代码段仍拒绝。"""
    db, config, repo, service = setup_service(tmp_path)
    _seed_etf(repo, "513100.SH", name="纳指ETF")
    _seed_etf(repo, "159915.SZ", name="创业板ETF")
    _seed_etf(repo, "501018.SH", name="某ETF")   # 501 段：不在任何 ETF 代码段白名单里

    for symbol in ("513100.SH", "159915.SZ", "501018.SH"):
        member = service.add_member(MARKET, symbol, reason="波段参照")
        assert member["symbol"] == symbol and member["source"] == "manual"
    assert repo.member_count(MARKET) == 3

    # 代码段像 ETF、元数据里是股票：走股票规则（不在股票代码段 → 拒绝）
    _seed_etf(repo, "159999.SZ", asset_type="STOCK")
    with pytest.raises(WhitelistError, match="暂不支持"):
        service.add_member(MARKET, "159999.SZ")

    # 元数据里是别的类型（LOF/指数等）：同样拒绝
    _seed_etf(repo, "161725.SZ", asset_type="LOF")
    with pytest.raises(WhitelistError, match="元数据全量同步"):
        service.add_member(MARKET, "161725.SZ")
    assert repo.member_count(MARKET) == 3

    # 代码规范化：小写/带空白也能添加，重复添加 409
    with pytest.raises(WhitelistMemberExists):
        service.add_member(MARKET, " 513100.sh ")


def test_add_member_etf_hint_before_metadata_sync(tmp_path):
    """还没同步元数据就添加 ETF：拒绝并提示先同步（而不是静默加入一个抓不到数的标的）。"""
    db, config, repo, service = setup_service(tmp_path)
    with pytest.raises(WhitelistError, match="元数据全量同步"):
        service.add_member(MARKET, "510880.SH")
    assert repo.member_count() == 0


# ======================================================================
# 精选 ETF 清单：状态展示与一键导入
# ======================================================================
def _bar_row(day):
    return {
        "symbol": "510880.SH", "trade_date": day, "open": 2.9, "high": 2.95, "low": 2.88,
        "close": 2.93, "pre_close": 2.9, "vol": 1000.0, "amount": 293.0,
    }


def _seed_curated(repo, asset_type="ETF", skip=()):
    from yafip.data.etf_catalog import CURATED_ETFS

    repo.upsert_instrument(
        MARKET,
        [
            {"symbol": symbol, "name": "基金" + symbol[:6], "asset_type": asset_type, "list_date": "2013-05-15"}
            for symbol, _category, _theme in CURATED_ETFS if symbol not in skip
        ],
        source="tushare",
    )


def test_curated_catalog_integrity():
    """精选清单自检：39 只、代码唯一且格式合法、分类数量与方案一致、不含货币 ETF。"""
    from yafip.data.etf_catalog import CATEGORY_ORDER, CURATED_ETFS, CURATED_SYMBOLS, curated_reason

    symbols = [symbol for symbol, _category, _theme in CURATED_ETFS]
    assert len(symbols) == 39 and len(set(symbols)) == 39
    assert all(re.fullmatch(r"\d{6}\.(SH|SZ)", symbol) for symbol in symbols)
    counts = Counter(category for _symbol, category, _theme in CURATED_ETFS)
    assert counts == {
        "跨境指数": 8, "红利": 4, "A股宽基": 6,
        "扩展·黄金": 1, "扩展·行业主题": 15, "扩展·债券商品": 5,
    }
    assert CATEGORY_ORDER == ("跨境指数", "红利", "A股宽基", "扩展·黄金", "扩展·行业主题", "扩展·债券商品")
    assert not {"511990.SH", "511880.SH", "159001.SZ"} & CURATED_SYMBOLS  # 明确不收货币 ETF
    assert curated_reason("513100.SH") == "精选ETF·跨境指数·纳斯达克100"
    assert curated_reason("600519.SH") == "精选ETF"


def test_etf_catalog_reports_state_per_symbol(tmp_path):
    db, config, repo, service = setup_service(tmp_path)

    # 还没同步元数据：全部 missing，并给出下一步提示
    before = service.etf_catalog()
    assert before["meta_synced"] is False
    assert before["counts"] == {"total": 39, "available": 0, "in_whitelist": 0, "backfilled": 0, "needs_backfill": 0}
    assert {item["state"] for item in before["items"]} == {"missing"}
    assert all("元数据全量同步" in item["hint"] for item in before["items"])

    repo.upsert_instrument(
        MARKET,
        [
            {"symbol": "513100.SH", "name": "纳指ETF", "asset_type": "ETF", "list_date": "2013-05-15",
             "ext_json": '{"benchmark": "纳斯达克100指数收益率", "fund_type": "股票型", "management": "国泰基金"}'},
            {"symbol": "510880.SH", "name": "红利ETF", "asset_type": "ETF", "list_date": "2007-01-18",
             "ext_json": "不是 JSON"},
            {"symbol": "515080.SH", "name": "某基金", "asset_type": "LOF"},
        ],
        source="tushare",
    )
    service.add_member(MARKET, "513100.SH")
    repo.upsert_bars(
        MARKET,
        pd.DataFrame([_bar_row("2025-01-02"), _bar_row("2025-01-03")]),
        source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )

    view = service.etf_catalog()
    items = {item["symbol"]: item for item in view["items"]}
    assert view["meta_synced"] is True
    assert view["counts"] == {"total": 39, "available": 2, "in_whitelist": 1, "backfilled": 1, "needs_backfill": 1}
    nasdaq = items["513100.SH"]
    assert (nasdaq["state"], nasdaq["in_whitelist"], nasdaq["bars"]) == ("available", True, None)
    assert (nasdaq["category"], nasdaq["theme"], nasdaq["list_date"]) == ("跨境指数", "纳斯达克100", "2013-05-15")
    assert (nasdaq["name"], nasdaq["benchmark"], nasdaq["fund_type"]) == (
        "纳指ETF", "纳斯达克100指数收益率", "股票型",
    )
    dividend = items["510880.SH"]
    assert (dividend["state"], dividend["in_whitelist"]) == ("available", False)
    assert dividend["bars"] == {"first_date": "2025-01-02", "last_date": "2025-01-03", "rows": 2}
    assert dividend["benchmark"] is None  # ext_json 损坏不影响列表展示
    assert (items["515080.SH"]["state"], items["510300.SH"]["state"]) == ("not_etf", "missing")
    # 需要回填 = 已在白名单，且（没有行情 / 行情落后于水位 / 首根 K 线晚于上市日）
    assert nasdaq["needs_backfill"] is True      # 在白名单、无行情
    assert dividend["needs_backfill"] is False   # 有行情但不在白名单
    assert view["counts"]["needs_backfill"] == 1

    service.add_member(MARKET, "510880.SH")
    repo.set_sync_state(MARKET, "2025-01-06", status="ok")
    items = {item["symbol"]: item for item in service.etf_catalog()["items"]}
    assert items["510880.SH"]["needs_backfill"] is True  # 行情止于 01-03，水位已到 01-06：中间有缺口

    # 只靠增量、没回填过历史：末根对齐了水位也不行——首根 K 线远晚于上市日
    # （现实顺序：导入 → 先跑了增量把末根推到水位 → 弹窗不得误判成「历史最新」而禁用回填按钮）
    repo.set_sync_state(MARKET, "2025-01-03", status="ok")
    view = service.etf_catalog()
    items = {item["symbol"]: item for item in view["items"]}
    assert items["510880.SH"]["needs_backfill"] is True

    # 回填完整（首根 = 上市日、行情到水位）→ 不再需要回填
    repo.upsert_bars(
        MARKET,
        pd.DataFrame([
            {**_bar_row("2013-05-15"), "symbol": "513100.SH"},  # 首根 = 上市日
            {**_bar_row("2025-01-03"), "symbol": "513100.SH"},  # 末根 = 水位
        ]),
        source="tushare", currency="CNY", vol_unit="手", amount_unit="千元",
    )
    view = service.etf_catalog()
    items = {item["symbol"]: item for item in view["items"]}
    assert items["513100.SH"]["needs_backfill"] is False
    assert items["510880.SH"]["needs_backfill"] is True   # 首根 2025-01-02 远晚于上市日 2007-01-18
    assert (view["watermark"], view["counts"]["needs_backfill"]) == ("2025-01-03", 1)


def test_import_etf_adds_curated_members(tmp_path):
    from yafip.data.etf_catalog import CURATED_SYMBOLS

    db, config, repo, service = setup_service(tmp_path)
    _seed_curated(repo)

    result = service.import_etf(CURATED_SYMBOLS)
    assert (len(result["added"]), result["existed"], result["invalid"]) == (39, [], [])
    assert repo.member_count(MARKET) == 39
    member = repo.get_member(MARKET, "510880.SH")
    assert member["reason"] == "精选ETF·红利·上证红利" and member["source"] == "manual"
    # 审计：逐只 member_add（与手工新增同一路径）+ 一次导入汇总
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='whitelist.member_add'") == 39
    assert db.scalar("SELECT COUNT(*) FROM audit_log WHERE action='whitelist.etf_import'") == 1

    # 重复导入：只报 existed，不报错
    again = service.import_etf(["513100.sh", "510880.SH"])
    assert (again["added"], sorted(again["existed"]), again["invalid"]) == ([], ["510880.SH", "513100.SH"], [])


def test_import_etf_reports_invalid_instead_of_skipping(tmp_path):
    """不在清单里、不在元数据里的代码都进 invalid 并带原因——不静默跳过。"""
    db, config, repo, service = setup_service(tmp_path)
    _seed_curated(repo, skip={"510050.SH"})

    result = service.import_etf(["513100.SH", "510050.SH", "159999.SZ", "600519.SH"])
    assert result["added"] == ["513100.SH"]
    errors = {item["symbol"]: item["error"] for item in result["invalid"]}
    assert set(errors) == {"510050.SH", "159999.SZ", "600519.SH"}
    assert "元数据全量同步" in errors["510050.SH"]
    assert errors["159999.SZ"] == "不在精选清单中"
    assert repo.member_count(MARKET) == 1

    custom = service.import_etf(["510300.SH"], reason="对照基准")
    assert custom["added"] == ["510300.SH"]
    assert repo.get_member(MARKET, "510300.SH")["reason"] == "对照基准"

    with pytest.raises(WhitelistError, match="请选择"):
        service.import_etf([])
    with pytest.raises(WhitelistError, match="请选择"):
        service.import_etf(["  "])
