from __future__ import annotations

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
