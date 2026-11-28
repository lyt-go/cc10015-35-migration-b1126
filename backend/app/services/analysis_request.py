"""分析申请领域服务：批准分析前按样品实物身份校验是否已入库。

申请里保留旧引用（申请样品号码 + 来源），迁移后追加 identity_id 等新字段。
已批准的历史申请仍可按旧号码查到当时引用的入库登记，不受升级影响。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.sample_identity import identity_service
from app.store import store


class AnalysisRequestService(BaseModuleService):
    MODULE = "analysis_request"
    ENTITY = "分析申请单"
    OPERATION_TERM = "提交申请"
    LIST_FIELDS = ["申请样品", "分析项目", "分析方法", "预期周期", "申请人", "审批人", "申请日期", "备注说明"]
    REQUIRED_FIELDS = ["申请样品", "分析项目", "分析方法"]
    STATUS_ORDER = ["草稿", "已提交", "已批准", "已驳回"]
    ACTION_RULES = {"提交申请": "已提交", "批准分析": "已批准", "驳回申请": "已驳回"}
    NEGATIVE_ACTIONS = ["驳回申请"]

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等检查
        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        if store.is_idempotent(idempotent_key):
            return None, f"动作「{action}」已执行，请勿重复操作"

        # 批准分析前按实物身份校验；旧引用只在能唯一解析时才放行。
        if action == "批准分析":
            _, problem = identity_service.check_identity_for_approval(entry)
            if problem:
                return None, problem

        entry["status"] = target
        entry["pending"] = target in ("草稿", "已提交")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        store.mark_idempotent(idempotent_key)

        return entry, f"{self.ENTITY}已{action}"

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        # 起草时能解析就顺手挂身份；解析不了不影响保存，批准时再校验。
        for field in ("采集站位", "航次编号", "样品类型"):
            if str(values.get(field) or "").strip():
                entry[field] = str(values[field]).strip()
        sample_ref = str(entry.get("申请样品", "")).strip()
        entry["legacy_ref"] = sample_ref
        entry["legacy_ref_source"] = "analysis_request.申请样品"
        entry["legacy_registry_refs"] = identity_service._registry_snapshot(sample_ref)
        identity = identity_service.resolve(sample_ref, **identity_service._request_hints(entry))
        entry["identity_resolution"] = identity_service.code_status_for(sample_ref)
        if identity is not None:
            entry["identity_id"] = int(identity["id"])
            entry["identity_no"] = identity.get("身份编号")
            entry["identity_sample_no"] = identity.get("样品编号")
            entry["identity_source"] = "创建时按对应表解析"
        return entry, []
