"""样品登记领域服务：样品全生命周期管理，接受采样、拖网、沉积物等模块自动登记。

登记簿上的「样品编号」只是业务号码，实物身份由 `sample_identity` 承载：
每次登记都会挂接（或复用）一个实物身份，同号样品不会被默认合并成一份。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.sample_identity import identity_service
from app.store import store


class SampleRegistryService(BaseModuleService):
    MODULE = "sample_registry"
    ENTITY = "样品登记簿"
    OPERATION_TERM = "确认登记"
    LIST_FIELDS = ["样品编号", "样品类型", "采集站位", "保存方式", "存放位置", "登记人", "登记日期", "备注说明"]
    # 库管可以先只录样品编号，缺来源的登记会挂到「待核」身份上，补齐后再核对。
    REQUIRED_FIELDS = ["样品编号"]
    STATUS_ORDER = ["待登记", "已登记", "已入库", "已移交"]
    ACTION_RULES = {"确认登记": "已登记", "执行入库": "已入库", "移交样品": "已移交"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        # 新登记一律挂接实物身份；同号同来源若无法区分，身份会停在待核。
        identity = identity_service.attach_registry_row(entry, source="sample_registry")
        if identity:
            entry["identity_no"] = identity.get("身份编号")
        return entry, []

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

        # 出库/移交前必须能唯一对应到一份实物身份。
        if action in ("执行入库", "移交样品"):
            problem = self._check_claimable(entry)
            if problem:
                return None, problem

        entry["status"] = target
        entry["pending"] = target in ("待登记", "已登记")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        store.mark_idempotent(idempotent_key)

        return entry, f"{self.ENTITY}已{action}"

    def _check_claimable(self, entry: dict[str, Any]) -> str:
        identity_id = entry.get("identity_id")
        if identity_id is None:
            return (
                f"登记簿 {entry.get('id')} 尚未挂接实物身份，不能{entry.get('status', '')}"
                "（请先核对样品身份或补齐来源）"
            )
        identity = store.find("sample_identity", int(identity_id))
        if identity is None or identity.get("status") == "已注销":
            return f"登记簿 {entry.get('id')} 挂接的实物身份不存在或已注销，不能办理"
        if entry.get("identity_claim") not in (None, "唯一"):
            return (
                f"登记簿 {entry.get('id')} 的实物归属待核（{entry.get('identity_claim')}），"
                "不能作为可领取记录"
            )
        if identity.get("status") != "已核对":
            return (
                f"实物身份「{identity.get('身份编号')}」尚未核对，"
                "请由库管补齐来源并核对后再办理"
            )
        others = [
            r for r in store.find_by(self.MODULE, "identity_id", identity_id)
            if int(r.get("id", 0)) != int(entry.get("id", 0))
        ]
        if others:
            return f"实物身份「{identity.get('身份编号')}」已有另一份登记记录，不能重复领取"
        return ""

    def is_sample_checked_in(self, sample_no: str) -> bool:
        """检查样品是否已入库；同号多份时只有唯一一份入库才算已入库。"""
        identity = identity_service.resolve(sample_no)
        if identity is not None:
            claims = store.find_by(self.MODULE, "identity_id", identity["id"])
            return len(claims) == 1 and claims[0].get("status") in ("已入库", "已移交")
        rows = store.find_by(self.MODULE, "样品编号", sample_no)
        return len(rows) == 1 and rows[0].get("status") == "已入库"

    def get_samples_by_station(self, station: str) -> list[dict[str, Any]]:
        """获取某站位下的所有样品。"""
        return store.find_by(self.MODULE, "采集站位", station)
