# -*- coding: utf-8 -*-
"""样品实物身份迁移测试：同号、歧义、回滚、重跑与签收回执。"""
from __future__ import annotations

import pytest

from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()


def _ids():
    from app.services.sample_identity import identity_service
    return identity_service


def _reg():
    from app.services.sample_registry import SampleRegistryService
    return SampleRegistryService()


def _req():
    from app.services.analysis_request import AnalysisRequestService
    return AnalysisRequestService()


def _add_third_registration(**overrides):
    row = {
        "id": 6, "status": "待登记", "pending": True, "abnormal": False,
        "样品编号": "W17", "样品类型": "", "采集站位": "", "保存方式": "待确认",
        "存放位置": "待分配", "登记人": "库管丙", "登记日期": "2026-11-28",
        "备注说明": "正在录入，来源未定",
    }
    row.update(overrides)
    store.rows("sample_registry").append(row)
    return row


# ---------------------------------------------------------------------------
# 基本迁移：两个航次的 W17 + 只录样品号的旧草稿 + 已有批准记录
# ---------------------------------------------------------------------------
def test_migration_builds_two_identities_for_same_number():
    summary = _ids().migrate()

    assert summary["status"] == "success"
    w17 = [i for i in store.rows("sample_identity") if i["样品编号"] == "W17"]
    assert len(w17) == 2, "两个航次的 W17 应是两份实物，不能合并"
    assert {i["航次编号"] for i in w17} == {"CRUI-0001", "CRUI-0002"}
    assert all(i["status"] == "已核对" for i in w17)

    # 每份实物只有一份可领取登记
    for identity in w17:
        claims = store.find_by("sample_registry", "identity_id", identity["id"])
        assert len(claims) == 1

    # 已批准的旧申请仍可查到当时引用的入库登记，并挂上新身份
    approved = store.find("analysis_request", 5)
    assert approved["status"] == "已批准"
    assert approved["legacy_ref"] == "W17"
    assert approved["legacy_ref_source"] == "analysis_request.申请样品"
    assert approved["identity_id"] is not None
    legacy = _ids().legacy_registry_for_request(5)
    assert {r["航次编号"] for r in legacy["legacy_registry_refs"]} == {"CRUI-0001", "CRUI-0002"}


def test_old_draft_with_only_sample_number_stays_unresolved():
    _ids().migrate()
    draft = store.find("analysis_request", 4)
    assert draft.get("identity_id") is None
    assert draft["legacy_ref"] == "W17"
    assert draft["identity_resolution"] == "已核对（多份实物）"

    _req().run_action(4, "提交申请")
    entry, message = _req().run_action(4, "批准分析")
    assert entry is None
    assert "无法唯一定位实物" in message


def test_migration_is_idempotent():
    _ids().migrate()
    first = len(store.rows("sample_identity"))
    second = _ids().migrate()
    third = _ids().migrate()
    assert second["created_identities"] == 0
    assert third["created_identities"] == 0
    assert len(store.rows("sample_identity")) == first
    assert len(store.rows("_sample_identity_code")) == first


def test_verified_code_is_not_overwritten_by_rerun():
    _ids().migrate()
    code = next(c for c in store.rows("_sample_identity_code") if c["样品编号"] == "W17")
    _ids().verify_code(code["id"], operator="库管甲", station="A01", cruise="CRUI-0001", sample_type="水样")
    before = dict(_ids().get_code(code["id"]))

    _ids().migrate()

    after = _ids().get_code(code["id"])
    assert after["状态"] == "已核对"
    assert after["核对人"] == before["核对人"]
    assert after["采集站位"] == before["采集站位"] == "A01"


# ---------------------------------------------------------------------------
# 中途新增第三份同号登记：缺来源 → 保留待核
# ---------------------------------------------------------------------------
def test_third_registration_without_source_is_flagged_not_merged():
    _ids().migrate()
    _add_third_registration()

    summary = _ids().migrate()

    identities = [i for i in store.rows("sample_identity") if i["样品编号"] == "W17"]
    assert len(identities) == 3, "第三份登记应有自己的身份，不能并进已有实物"
    third = next(i for i in identities if i["来源单据"] == "sample_registry:6")
    assert third["status"] == "待核对"
    assert any(item["登记簿"] == 6 for item in summary["pending_review"])

    registry_row = store.find("sample_registry", 6)
    assert registry_row["identity_claim"] == "缺来源待核"

    entry, message = _reg().run_action(6, "执行入库")
    assert entry is None
    assert "待核" in message


def test_registry_create_with_same_number_does_not_join_existing_identity():
    _ids().migrate()
    entry, missing = _reg().create_entry({
        "样品编号": "W17", "样品类型": "水样", "采集站位": "",
        "保存方式": "冷藏", "存放位置": "待分配", "登记人": "库管丙",
        "登记日期": "2026-11-28", "备注说明": "新到同号样品",
    })
    assert missing == []
    assert entry["identity_claim"] == "缺来源待核"
    other = store.find("sample_registry", 4)
    assert other["identity_id"] != entry["identity_id"], "不能领取已属于另一份实物的身份"

    entry2, message = _reg().run_action(entry["id"], "执行入库")
    assert entry2 is None, message


def test_librarian_can_complete_source_and_verify():
    _ids().migrate()
    entry, _ = _reg().create_entry({
        "样品编号": "W17", "采集站位": "", "登记人": "库管丙", "登记日期": "2026-11-28",
    })
    code = next(c for c in store.rows("_sample_identity_code") if c["身份_id"] == entry["id"])
    row, message = _ids().verify_code(code["id"], operator="库管丙", station="C03", cruise="CRUI-0003")
    assert row is not None, message
    assert row["状态"] == "已核对"
    assert store.find("sample_registry", entry["id"])["identity_claim"] == "唯一"

    entry2, message = _reg().run_action(entry["id"], "执行入库")
    assert entry2 is not None, message


def test_cannot_verify_second_identity_without_distinguishing_source():
    _ids().migrate()
    entry, _ = _reg().create_entry({"样品编号": "W17", "采集站位": "", "登记人": "库管丙"})
    code = next(c for c in store.rows("_sample_identity_code") if c["身份_id"] == entry["id"])
    row, message = _ids().verify_code(code["id"], operator="库管丙", station="A01", cruise="CRUI-0001")
    assert row is None
    assert "无法用站位/航次/类型区分" in message


# ---------------------------------------------------------------------------
# 回滚与重跑
# ---------------------------------------------------------------------------
def test_rollback_restores_previous_state_and_remigration_is_clean():
    _ids().migrate()
    old_ids = [i["身份编号"] for i in store.rows("sample_identity")]

    result, message = _ids().rollback()
    assert result["status"] == "rolled_back", message
    assert store.rows("sample_identity") == []
    assert store.rows("_sample_identity_code") == []
    assert store.find("sample_registry", 4).get("identity_id") is None
    assert store.find("analysis_request", 5).get("identity_id") is None

    summary = _ids().migrate()
    new_ids = [i["身份编号"] for i in store.rows("sample_identity")]
    assert summary["created_identities"] == 5
    assert set(old_ids).isdisjoint(new_ids), "重跑不应复用已回滚的身份编号"
    assert len(store.rows("sample_identity")) == 5
    assert len(store.rows("_sample_identity_code")) == 5


def test_single_rollback_only():
    _ids().migrate()
    _ids().rollback()
    result, message = _ids().rollback()
    assert result is None
    assert "不能重复回滚" in message


# ---------------------------------------------------------------------------
# 审批 / 回执 / 审计
# ---------------------------------------------------------------------------
def test_approved_request_remains_readable_after_upgrade_interruption():
    """模拟迁移中断：申请有身份引用，登记簿未回填。"""
    _ids().migrate()
    # 手工制造半途状态
    row = store.find("sample_registry", 4)
    identity_id = row.pop("identity_id")
    row.pop("identity_claim", None)

    summary = _ids().migrate()
    assert summary["status"] == "success"
    assert store.find("sample_registry", 4)["identity_id"] == identity_id
    assert len([i for i in store.rows("sample_identity") if i["样品编号"] == "W17"]) == 2, "不得制造第二份身份"


def test_approve_requires_unique_identity():
    _ids().migrate()
    # 同号两份都核对过，申请只有号码 → 无法批准
    entry, message = _req().run_action(4, "批准分析")
    assert entry is None
    assert "身份唯一" in message or "无法唯一定位" in message


def test_approve_with_source_hint_resolves_correct_identity():
    _ids().migrate()
    draft = store.find("analysis_request", 4)
    draft["采集站位"] = "A01"
    draft["航次编号"] = "CRUI-0001"
    draft["status"] = "已提交"

    entry, message = _req().run_action(4, "批准分析")
    assert entry is not None, message
    assert entry["identity_id"] == 4
    assert entry["identity_no"] == "SID-0004"


def test_receipt_explains_sign_off_and_missing_credentials():
    _ids().migrate()
    payload = _ids().receipt(request_id=4)
    sign_off = payload["sign_off"]
    assert sign_off["可以沿原引用签收"] is False
    assert sign_off["legacy_ref"] == "W17"
    assert sign_off["还需补充"]

    payload5 = _ids().receipt(request_id=5)
    assert payload5["sign_off"]["可以沿原引用签收"] is True
    assert payload5["sign_off"]["新身份编号"] == "SID-0004"
    assert payload5["sign_off"]["登记状态"] == "已入库"


def test_audit_tracks_approvals_pending_and_inventory():
    _ids().migrate()
    _add_third_registration()
    _ids().migrate()

    audit = _ids().audit()
    approved_ids = {item["request_id"] for item in audit["approvals"]}
    assert 5 in approved_ids
    assert any(item["request_id"] == 5 and item["identity_no"] for item in audit["approvals"])
    assert any(row["id"] == 6 for row in audit["pending_review"]["registry_rows"])
    inventory = audit["inventory"]
    assert inventory["identities_with_multiple_claims"] == []
    assert all(item["登记数"] <= 1 for item in inventory["per_identity"])


def test_registry_receive_blocked_when_identity_unverified():
    _ids().migrate()
    entry, _ = _reg().create_entry({"样品编号": "W17", "采集站位": "", "登记人": "库管丙"})
    result, message = _reg().run_action(entry["id"], "移交样品")
    assert result is None
    assert "待核" in message


# ---------------------------------------------------------------------------
# 完整演练：两航次 W17 + 旧草稿 + 已批准记录；中途第三份登记；回滚后重做
# ---------------------------------------------------------------------------
def test_full_scenario_with_third_registration_rollback_and_audit():
    ids = _ids()
    reg = _reg()
    req = _req()

    # 1) 第一次迁移：两航次 W17、旧草稿、已有批准记录
    first = ids.migrate(operator="迁移员甲")
    assert first["created_identities"] == 5
    w17 = [i for i in store.rows("sample_identity") if i["样品编号"] == "W17"]
    assert len(w17) == 2

    # 2) 中途新增第三份同号登记（库管只录了样品号），再跑一次迁移
    third, missing = reg.create_entry({
        "样品编号": "W17", "保存方式": "冷藏", "存放位置": "待分配",
        "登记人": "库管丙", "登记日期": "2026-11-28",
    })
    assert missing == []
    second = ids.migrate(operator="迁移员乙")
    identities = [i for i in store.rows("sample_identity") if i["样品编号"] == "W17"]
    assert len(identities) == 3, "第三份登记必须有自己的身份"
    assert second["created_identities"] == 0, "新登记在登记时已挂身份，迁移不再新建"
    assert any(item.get("登记簿") == third["id"] for item in second["pending_review"])

    # 3) 实验员按旧号码提交原草稿 → 无法沿原引用批准
    req.run_action(4, "提交申请")
    entry, message = req.run_action(4, "批准分析")
    assert entry is None
    assert "无法唯一定位实物" in message

    # 4) 回执：能不能签收 + 要补什么
    receipt = ids.receipt(request_id=4)
    assert receipt["sign_off"]["可以沿原引用签收"] is False
    assert receipt["sign_off"]["legacy_ref"] == "W17"
    assert receipt["sign_off"]["还需补充"]
    assert any(item.get("登记簿") == third["id"] for item in receipt["pending_review"])

    # 5) 回滚最近一次迁移：迁移建的身份撤掉，登记时新建的第三份保留
    result, _ = ids.rollback()
    assert result["status"] == "rolled_back"
    remaining = store.rows("sample_identity")
    assert [i["来源单据"] for i in remaining] == [f"sample_registry:{third['id']}"]
    assert store.find("analysis_request", 5).get("identity_id") is None
    # 已办批准记录仍然存在、仍可读
    assert store.find("analysis_request", 5)["status"] == "已批准"
    assert ids.legacy_registry_for_request(5)["legacy_registry_refs"]

    # 6) 重做迁移
    redo = ids.migrate(operator="迁移员乙")
    assert redo["status"] == "success"
    assert redo["created_identities"] == 5
    assert len([i for i in store.rows("sample_identity") if i["样品编号"] == "W17"]) == 3, "重做不得产生第二份身份"
    assert len(store.find_by("sample_registry", "identity_id", third["identity_id"])) == 1, "第三份仍只有一份登记"

    # 7) 追查：批准记录 / 待核项 / 实际库存
    audit = ids.audit()
    approved = {item["request_id"]: item for item in audit["approvals"]}
    assert approved[5]["identity_no"], "已批准申请应挂上实物身份"
    assert approved[5]["legacy_registry_refs"], "改挂新身份仍保留旧号码及当时登记"
    assert any(row["id"] == third["id"] for row in audit["pending_review"]["registry_rows"])

    inventory = audit["inventory"]
    assert inventory["identities_with_multiple_claims"] == []
    assert all(item["登记数"] <= 1 for item in inventory["per_identity"])
    # 第三份仍待核，不可领取
    third_identity = store.find("sample_identity", third["identity_id"])
    third_inventory = next(i for i in inventory["per_identity"] if i["身份_id"] == third_identity["id"])
    assert third_inventory["可领取"] is False

    entry, message = reg.run_action(third["id"], "执行入库")
    assert entry is None, "待核身份不能被当成可领取记录"

    # 8) 库管补齐来源并核对后，第三份才可领取
    code = next(c for c in store.rows("_sample_identity_code") if c["身份_id"] == third_identity["id"])
    row, message = ids.verify_code(code["id"], operator="库管丙", station="D04", cruise="CRUI-0003")
    assert row is not None, message
    entry, message = reg.run_action(third["id"], "执行入库")
    assert entry is not None, message


def test_rollback_does_not_revert_approvals_or_new_registrations():
    """回滚迁移不能把迁移之后办完的批准、新登记一起抹掉。"""
    ids = _ids()
    req = _req()
    ids.migrate()

    # 迁移之后：批准一条申请、新增一条同号登记
    entry, message = req.run_action(5, "批准分析")
    assert entry is not None, message
    new_row, _ = _reg().create_entry({"样品编号": "W17", "登记人": "库管丙"})
    new_identity_id = new_row["identity_id"]

    ids.rollback()

    assert store.find("analysis_request", 5)["status"] == "已批准", "已办批准不能因回滚消失"
    assert store.find("sample_registry", new_row["id"]) is not None, "迁移后新登记不能因回滚消失"
    assert store.find("sample_identity", new_identity_id) is not None
    assert store.find("sample_identity", new_identity_id)["来源单据"] == f"sample_registry:{new_row['id']}"


def test_resolve_returns_at_most_one_verified_identity():
    ids = _ids()
    ids.migrate()
    # 摘要里只有号码：两份已核对实物 → 解析不出（不会随便挑一份）
    assert ids.resolve("W17") is None
    # 带可区分来源才能落到唯一一份
    first = ids.resolve("W17", station="A01")
    second = ids.resolve("W17", station="B02")
    assert first is not None and second is not None
    assert first["id"] != second["id"]
    # 来源对不上任何一份 → 无结果
    assert ids.resolve("W17", station="Z99") is None


def test_pending_codes_do_not_participate_in_resolution():
    ids = _ids()
    ids.migrate()
    code = next(c for c in store.rows("_sample_identity_code") if c["样品编号"] == "W17")
    code["状态"] = "待核对"
    # 只剩一份已核对，按号码仍可唯一解析；但该身份本身也要处于在册状态
    identity = ids.resolve("W17")
    assert identity is None or identity["id"] != code["身份_id"]
