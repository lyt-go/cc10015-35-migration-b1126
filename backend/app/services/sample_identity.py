"""样品身份领域服务：把「样品编号」从实物身份中拆出来，单独成为可核对的实物对象。

背景
----
样品登记簿过去以「样品编号」作主键：分析申请直接写样品编号，批准时按编号回查登记簿。
同号样品（两个航次都采到 W17、水样和拖网样共用 W17）一出现，编号就无法再唯一指向一份实物，
分析申请也会把不同实物当成同一份。这里引入独立实物身份：

- ``sample_identity``：一份实物一行（内部 id + 身份编号 SID-xxxx），保存编号、类型、航次、站位等来源信息；
- ``_sample_identity_code``：受控的「样品编号 → 身份」对应表，一行一条对应关系；
- ``_migration_log``：迁移回执与回滚日志（内部表，不出现在模块列表里）。

约定
----
- 存量引用最多解析到一个「已核对」的身份；同号且无法用站位/航次/类型区分的，保留待核，
  绝不默认合并成一份实物；
- 同一实物只有一份可领取记录（``sample_registry.identity_id`` 唯一）；
- 迁移可重复执行：已回填的申请不重复挂接，已核对的对应关系不被覆盖；
- 回滚只撤销该次迁移自己造出的身份与回填，迁移之后新增的登记和人工核对保留，
  重新迁移不会复用已回滚的身份编号，也不会产生第二份身份。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

IDENTITY_MODULE = "sample_identity"
CODE_MODULE = "_sample_identity_code"
REGISTRY_MODULE = "sample_registry"
REQUEST_MODULE = "analysis_request"
LOG_MODULE = "_migration_log"

# 对应表状态：只有「已核对」参与存量引用解析。
CODE_VERIFIED = "已核对"
CODE_PENDING = "待核对"
CODE_AMBIGUOUS = "歧义待核"
CODE_SUPERSEDED = "已失效"

# 身份状态
IDENTITY_PENDING = "待核对"
IDENTITY_VERIFIED = "已核对"
IDENTITY_VOID = "已注销"

# 登记簿领取状态
CLAIM_UNIQUE = "唯一"
CLAIM_DUPLICATE = "重复实物，待核"
CLAIM_NO_SOURCE = "缺来源待核"
CLAIM_AMBIGUOUS = "同号歧义待核"

OP_MIGRATE = "migrate"
OP_ROLLBACK = "rollback"


def _text(value: Any) -> str:
    """来源字段规范化：None、字符串 'None'、空白都当作空值。"""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text in ("None", "null", "—", "-") else text


class SampleIdentityService(BaseModuleService):
    MODULE = IDENTITY_MODULE
    ENTITY = "样品身份"
    OPERATION_TERM = "核对身份"
    LIST_FIELDS = [
        "身份编号", "样品编号", "样品类型", "航次编号", "采集站位",
        "来源模块", "来源单据", "核对状态", "核对人", "核对日期", "备注说明",
    ]
    REQUIRED_FIELDS = ["样品编号", "采集站位"]
    STATUS_ORDER = [IDENTITY_PENDING, IDENTITY_VERIFIED, IDENTITY_VOID]
    ACTION_RULES = {"核对身份": IDENTITY_VERIFIED, "注销身份": IDENTITY_VOID}
    NEGATIVE_ACTIONS = ["注销身份"]

    # ------------------------------------------------------------------
    # 通用列表 / 详情 / 登记
    # ------------------------------------------------------------------
    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = list(store.rows(self.MODULE))
        for field, expected in (filters or {}).items():
            rows = [r for r in rows if expected.casefold() in str(r.get(field, "")).casefold()]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [r for r in rows if keyword.casefold() in str(r.get(field, "")).casefold()]
        if status:
            rows = [r for r in rows if r.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, entry_id)

    def create_entry(self, values: dict[str, Any]):
        """手工登记一份实物身份；同号同站位的已核对身份直接复用，不造第二份。"""
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        sample_no = str(values.get("样品编号")).strip()
        station = _text(values.get("采集站位"))
        cruise = _text(values.get("航次编号"))
        sample_type = _text(values.get("样品类型"))

        matched = self.resolve(
            sample_no, station=station, cruise=cruise, sample_type=sample_type,
        )
        if matched is not None:
            if not matched.get("来源单据"):
                matched["来源单据"] = str(values.get("来源单据") or "")
            return matched, []

        identity = self._new_identity(
            sample_no=sample_no,
            station=station,
            cruise=cruise,
            sample_type=sample_type,
            source_module=str(values.get("来源模块") or "manual"),
            source_ref=str(values.get("来源单据") or ""),
            note=str(values.get("备注说明") or ""),
            verified=False,
        )
        status = self._auto_code_status(identity)
        code_row = self._attach_code(identity, status=status, source="manual", note="手工登记身份时生成")
        if status == CODE_VERIFIED:
            operator = str(values.get("核对人") or "库管")
            self._confirm_code_row(code_row, operator=operator, source="manual")
            self._mark_identity_verified(identity, operator=operator)
        identity["对应表id"] = code_row["id"]
        return identity, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        key = f"{self.MODULE}:{entry_id}:{action}"
        if store.is_idempotent(key):
            return None, f"动作「{action}」已执行，请勿重复操作"

        if action == "核对身份":
            code_row = self._code_for_identity(entry_id)
            if code_row is None:
                return None, "该身份还没有对应表关系，无法核对"
            if not _text(code_row.get("采集站位")):
                return None, "该身份缺少采集站位，请由库管补齐来源后再核对"
            self._confirm_code_row(code_row, operator=str(entry.get("核对人") or "库管"), source="manual")
            self._mark_identity_verified(entry, operator=str(entry.get("核对人") or "库管"))
            store.mark_idempotent(key)
            return entry, f"{self.ENTITY}已{action}"

        entry["核对状态"] = IDENTITY_VOID
        entry["status"] = IDENTITY_VOID
        entry["pending"] = False
        entry["abnormal"] = True
        for code_row in store.find_by(CODE_MODULE, "身份_id", entry_id):
            if code_row.get("状态") == CODE_VERIFIED:
                code_row["状态"] = CODE_SUPERSEDED
                code_row["变更原因"] = "身份注销"
        store.mark_idempotent(key)
        return entry, f"{self.ENTITY}已{action}"

    # ------------------------------------------------------------------
    # 对应表
    # ------------------------------------------------------------------
    def list_codes(self, *, sample_no: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        rows = list(store.rows(CODE_MODULE))
        if sample_no:
            rows = [r for r in rows if str(r.get("样品编号", "")) == sample_no]
        if status:
            rows = [r for r in rows if r.get("状态") == status]
        return rows

    def get_code(self, code_id: int) -> dict[str, Any] | None:
        return store.find(CODE_MODULE, code_id)

    def resolve(
        self,
        sample_no: str,
        *,
        station: str | None = None,
        cruise: str | None = None,
        sample_type: str | None = None,
    ) -> dict[str, Any] | None:
        """存量引用解析：返回最多一个已核对身份；多个候选时返回 None。"""
        verified = [
            r for r in store.find_by(CODE_MODULE, "样品编号", sample_no)
            if r.get("状态") == CODE_VERIFIED and r.get("身份_id")
        ]
        station = (station or "").strip()
        cruise = (cruise or "").strip()
        sample_type = (sample_type or "").strip()

        def matches(code_row: dict[str, Any]) -> bool:
            # 对应表里有值的字段必须与提示一致；对应表缺来源的字段不参与排除。
            checks = (
                ("采集站位", station),
                ("航次编号", cruise),
                ("样品类型", sample_type),
            )
            for field, hint in checks:
                if hint and str(code_row.get(field) or "").strip():
                    if str(code_row.get(field)).strip() != hint:
                        return False
            return True

        candidates = [r for r in verified if matches(r)]
        if len(candidates) != 1:
            return None
        identity = store.find(IDENTITY_MODULE, int(candidates[0]["身份_id"]))
        if identity is None or identity.get("status") not in (IDENTITY_PENDING, IDENTITY_VERIFIED):
            return None
        return identity

    def code_status_for(self, sample_no: str) -> str:
        rows = store.find_by(CODE_MODULE, "样品编号", sample_no)
        statuses = {str(r.get("状态")) for r in rows}
        if CODE_VERIFIED in statuses:
            verified = [r for r in rows if r.get("状态") == CODE_VERIFIED]
            return CODE_VERIFIED if len(verified) == 1 else "已核对（多份实物）"
        if CODE_AMBIGUOUS in statuses:
            return CODE_AMBIGUOUS
        if CODE_PENDING in statuses:
            return CODE_PENDING
        return "无对应关系"

    def verify_code(
        self,
        code_id: int,
        *,
        operator: str = "库管",
        station: str | None = None,
        cruise: str | None = None,
        sample_type: str | None = None,
        note: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """库管核对一条对应关系；可补录缺失来源。已核对的关系不会被覆盖。"""
        row = store.find(CODE_MODULE, code_id)
        if row is None:
            return None, f"对应关系 {code_id} 不存在"
        if row.get("状态") == CODE_VERIFIED:
            return row, "该对应关系已核对，无需重复核对"

        identity = store.find(IDENTITY_MODULE, int(row.get("身份_id") or 0))
        if identity is None or identity.get("status") == IDENTITY_VOID:
            return None, "对应关系指向的实物身份不存在或已注销"

        if station is not None and str(station).strip():
            row["采集站位"] = str(station).strip()
            identity["采集站位"] = str(station).strip()
        if cruise is not None and str(cruise).strip():
            row["航次编号"] = str(cruise).strip()
            identity["航次编号"] = str(cruise).strip()
        if sample_type is not None and str(sample_type).strip():
            row["样品类型"] = str(sample_type).strip()
            identity["样品类型"] = str(sample_type).strip()

        if not _text(row.get("采集站位")):
            return None, "该对应关系仍缺采集站位，请补齐来源后再核对"

        # 与同号其它已核对身份必须能靠来源区分，否则不能核成第二份实物。
        for other in store.find_by(CODE_MODULE, "样品编号", row.get("样品编号", "")):
            if other is row or other.get("状态") != CODE_VERIFIED:
                continue
            if not self._distinguishable(row, other):
                return None, (
                    "该对应关系与同号另一份已核对身份无法用站位/航次/类型区分，"
                    "不能核成两份实物；如确属同一份请勿重复核对"
                )

        self._confirm_code_row(row, operator=operator, source="manual")
        self._mark_identity_verified(identity, operator=operator)
        self._refresh_claim(int(identity["id"]))
        if note:
            row["核对说明"] = note
        return row, "对应关系已核对"

    def add_code(
        self,
        *,
        sample_no: str,
        identity_id: int,
        station: str = "",
        cruise: str = "",
        sample_type: str = "",
        status: str = CODE_PENDING,
        source: str = "manual",
        note: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        identity = store.find(IDENTITY_MODULE, identity_id)
        if identity is None:
            return None, f"实物身份 {identity_id} 不存在"
        if str(identity.get("样品编号", "")) != sample_no:
            return None, f"实物身份 {identity_id} 的样品编号为「{identity.get('样品编号')}」，与「{sample_no}」不一致"
        existing = self._code_for_identity(identity_id)
        if existing is not None:
            return existing, "该身份已有对应关系，未重复添加"
        if status == CODE_VERIFIED:
            for other in store.find_by(CODE_MODULE, "样品编号", sample_no):
                if other.get("状态") == CODE_VERIFIED and self._key(other) == self._key({
                    "采集站位": station or _text(identity.get("采集站位")),
                    "航次编号": cruise or _text(identity.get("航次编号")),
                    "样品类型": sample_type or _text(identity.get("样品类型")),
                }):
                    return None, f"样品编号「{sample_no}」同一来源已有已核对身份"
        row = self._append_code_row(
            sample_no=sample_no,
            identity_id=identity_id,
            station=station or _text(identity.get("采集站位")),
            cruise=cruise or _text(identity.get("航次编号")),
            sample_type=sample_type or _text(identity.get("样品类型")),
            status=status,
            source=source,
            note=note,
        )
        return row, "对应关系已登记"

    # ------------------------------------------------------------------
    # 登记簿挂接
    # ------------------------------------------------------------------
    def attach_registry_row(self, row: dict[str, Any], *, source: str = "sample_registry") -> dict[str, Any]:
        """给一条登记簿记录挂实物身份；已挂接的保持不变。

        同号多条登记时，只有来源（站位/航次/类型）能与同号其它登记区分的才自动核对，
        其余一律保留待核，绝不把不同实物并成一份。
        """
        existing_id = row.get("identity_id")
        if existing_id is not None:
            identity = store.find(IDENTITY_MODULE, int(existing_id))
            if identity is not None:
                return identity
            row.pop("identity_id", None)

        sample_no = str(row.get("样品编号", "")).strip()
        if not sample_no:
            return {}

        # 中断重跑：先按来源单据认领已经创建过的身份，避免第二份身份。
        source_ref = f"sample_registry:{row.get('id')}"
        identity = self._find_identity_by_source(source_ref)
        if identity is None:
            identity = self._new_identity(
                sample_no=sample_no,
                station=_text(row.get("采集站位")),
                cruise=_text(row.get("航次编号")),
                sample_type=_text(row.get("样品类型")),
                source_module=source,
                source_ref=source_ref,
                note=f"由登记簿 {row.get('id')} 挂接",
                verified=False,
            )
            status = self._auto_code_status(identity)
            self._attach_code(
                identity,
                status=status,
                source="migration" if source == "sample_registry" else "auto",
                note=f"由登记簿 {row.get('id')} 生成",
            )
            if status == CODE_VERIFIED:
                self._mark_identity_verified(identity, operator="")
        else:
            status = str((self._code_for_identity(int(identity["id"])) or {}).get("状态") or "")

        # 同一身份只能被一条登记领取。
        claims = [
            r for r in store.find_by(REGISTRY_MODULE, "identity_id", identity["id"])
            if int(r.get("id", 0)) != int(row.get("id", 0))
        ]
        if claims:
            row["identity_claim"] = CLAIM_DUPLICATE
            row["pending"] = True
            row["abnormal"] = True
            row["identity_claim_note"] = f"实物身份 {identity['身份编号']} 已被登记簿 {claims[0].get('id')} 领取"
            return identity

        row["identity_id"] = int(identity["id"])
        row["legacy_sample_no"] = str(row.get("样品编号", ""))
        if status == CODE_VERIFIED:
            row["identity_claim"] = CLAIM_UNIQUE
        elif status == CODE_AMBIGUOUS:
            # 身份本身与同号另一份无法区分，登记不能作为可领取记录。
            row["identity_claim"] = CLAIM_AMBIGUOUS
            row["pending"] = True
            row["abnormal"] = True
            row["identity_claim_note"] = "同号样品无法用站位/航次/类型区分，不能默认合并，保留待核"
        else:
            row["identity_claim"] = CLAIM_NO_SOURCE
            row["pending"] = True
        if status != CODE_VERIFIED:
            self._sync_code_note(identity, row)
        return identity

    def _sync_code_note(self, identity: dict[str, Any], row: dict[str, Any]) -> None:
        code_row = self._code_for_identity(int(identity["id"]))
        if code_row is not None and not code_row.get("说明"):
            code_row["说明"] = row.get("identity_claim_note", "")

    # ------------------------------------------------------------------
    # 存量迁移
    # ------------------------------------------------------------------
    def migrate(self, *, operator: str = "系统迁移", dry_run: bool = False) -> dict[str, Any]:
        """把登记簿存量登记迁移成独立实物身份，并回填分析申请引用。

        可安全重复执行：已挂接的登记只修引用不建新身份；已核对的对应关系保持原样；
        已回填的申请不重复挂接；中断后重跑按来源单据认领已建身份。
        """
        if dry_run:
            # 预览不占用回执号，也不写日志。
            return self._migrate_dry_run({
                "status": "dry_run",
                "receipt_id": None,
                "created_identities": 0,
                "linked_registry_rows": 0,
                "reused_registry_rows": 0,
                "uncertain_registry_rows": 0,
                "updated_requests": 0,
                "pending_review": [],
                "deferred_requests": [],
                "notes": [],
            })

        receipt_id = f"MIG-{store.next_id(LOG_MODULE):04d}"
        summary: dict[str, Any] = {
            "status": "success",
            "receipt_id": receipt_id,
            "created_identities": 0,
            "linked_registry_rows": 0,
            "reused_registry_rows": 0,
            "uncertain_registry_rows": 0,
            "updated_requests": 0,
            "pending_review": [],
            "deferred_requests": [],
            "notes": [],
        }

        before_rows = {
            name: [dict(r) for r in store.rows(name)]
            for name in (IDENTITY_MODULE, CODE_MODULE, REGISTRY_MODULE, REQUEST_MODULE)
        }
        created_ids: list[int] = []
        created_code_ids: list[int] = []
        try:
            # 1) 登记簿 → 实物身份
            for row in store.rows(REGISTRY_MODULE):
                already = row.get("identity_id")
                if already is not None and store.find(IDENTITY_MODULE, int(already)) is not None:
                    summary["reused_registry_rows"] += 1
                    # 中断/重跑后仍保留前一轮登记的待核项，不因为已挂接就漏报。
                    if row.get("identity_claim") in (CLAIM_DUPLICATE, CLAIM_NO_SOURCE, CLAIM_AMBIGUOUS):
                        summary["pending_review"].append(
                            self._row_pending_review(row)
                        )
                    continue
                before_count = len(store.rows(IDENTITY_MODULE))
                identity = self.attach_registry_row(row, source="sample_registry")
                if len(store.rows(IDENTITY_MODULE)) > before_count:
                    created_ids.append(int(identity["id"]))
                    summary["created_identities"] += 1
                if identity:
                    code_row = self._code_for_identity(int(identity["id"]))
                    if code_row and code_row.get("来源") == "migration":
                        created_code_ids.append(int(code_row["id"]))
                if row.get("identity_id"):
                    summary["linked_registry_rows"] += 1
                else:
                    summary["uncertain_registry_rows"] += 1
                if row.get("identity_claim") in (CLAIM_DUPLICATE, CLAIM_NO_SOURCE, CLAIM_AMBIGUOUS):
                    summary["pending_review"].append(self._row_pending_review(row))

            # 2) 分析申请 → 回填身份引用；无论能否解析都保存旧号码及来源
            for request in store.rows(REQUEST_MODULE):
                sample_ref = str(request.get("申请样品", "")).strip()
                if not sample_ref:
                    continue
                if "legacy_ref" not in request:
                    request["legacy_ref"] = sample_ref
                    request["legacy_ref_source"] = "analysis_request.申请样品"
                if "legacy_registry_refs" not in request:
                    request["legacy_registry_refs"] = self._registry_snapshot(sample_ref)

                identity = None
                if request.get("identity_id"):
                    identity = store.find(IDENTITY_MODULE, int(request["identity_id"]))
                if identity is None:
                    identity = self.resolve(sample_ref, **self._request_hints(request))
                if identity is not None:
                    if request.get("identity_id") != int(identity["id"]):
                        request["identity_id"] = int(identity["id"])
                        request["identity_no"] = identity.get("身份编号")
                        request["identity_sample_no"] = identity.get("样品编号")
                        request["identity_source"] = "对应表解析"
                        summary["updated_requests"] += 1
                    request.pop("identity_resolution", None)
                    summary["deferred_requests"].append(self._request_receipt(request, identity))
                else:
                    status = self.code_status_for(sample_ref)
                    request["identity_resolution"] = status
                    request.pop("identity_id", None)
                    request.pop("identity_no", None)
                    request.pop("identity_sample_no", None)
                    summary["deferred_requests"].append(self._request_receipt(request, None))

            pending_left = [
                r for r in store.rows(REQUEST_MODULE)
                if r.get("legacy_ref") and not r.get("identity_id")
            ]
            if pending_left:
                summary["notes"].append(
                    f"{len(pending_left)} 条分析申请仍只有旧引用，已保留原号码与来源，等待身份凭据"
                )

            log = {
                "id": store.next_id(LOG_MODULE),
                "receipt_id": receipt_id,
                "op": OP_MIGRATE,
                "operator": operator,
                "status": "committed",
                "summary": summary,
                "created_identity_ids": created_ids,
                "created_code_ids": created_code_ids,
                "before": before_rows,
                "created_at": self._now(),
            }
            store.rows(LOG_MODULE).append(log)
            result = dict(summary)
            result["receipt"] = log
            return result
        except Exception as exc:  # pragma: no cover - 防御性回滚
            for name, rows in before_rows.items():
                store._tables[name] = rows
            summary["status"] = "failed"
            summary["error"] = str(exc)
            return summary

    def _migrate_dry_run(self, summary: dict[str, Any]) -> dict[str, Any]:
        for row in store.rows(REGISTRY_MODULE):
            if not row.get("identity_id"):
                summary["created_identities"] += 1
        for request in store.rows(REQUEST_MODULE):
            sample_ref = str(request.get("申请样品", "")).strip()
            if sample_ref and not request.get("identity_id"):
                if self.resolve(sample_ref, **self._request_hints(request)) is not None:
                    summary["updated_requests"] += 1
        summary["status"] = "dry_run"
        summary["receipt"] = None
        return summary

    def rollback(self, receipt_id: str | None = None) -> tuple[dict[str, Any] | None, str]:
        """回滚最近一次（或指定）已提交迁移。

        只撤销这次迁移自己造出来的东西：新建的实物身份、迁移生成的对应关系、
        登记簿与分析申请上的身份回填。迁移之后新增的登记和新做的核对都会保留，
        已复核的对应关系不会因为回滚被覆盖。
        """
        logs = [r for r in store.rows(LOG_MODULE) if r.get("op") == OP_MIGRATE]
        if not logs:
            return None, "没有可回滚的迁移记录"
        if receipt_id:
            log = next((r for r in logs if r.get("receipt_id") == receipt_id), None)
            if log is None:
                return None, f"迁移回执 {receipt_id} 不存在"
            if log is not logs[-1]:
                return None, "只能按顺序回滚最近一次迁移，避免覆盖后续数据"
            skipped: list[dict[str, Any]] = []
        else:
            # 回滚最近一次真正改过数据的迁移。纯重跑（无新建、无回填）不改数据，
            # 但也一并收尾，避免「回滚一次」只落在一个空回执上。
            skipped = [
                candidate for candidate in logs
                if candidate.get("status") == "committed" and not self._migration_changed(candidate)
            ]
            changed = [
                candidate for candidate in logs
                if candidate.get("status") == "committed" and self._migration_changed(candidate)
            ]
            if not changed:
                rolled = [r for r in logs if r.get("status") == "rolled_back"]
                if rolled:
                    return None, f"迁移回执 {rolled[-1].get('receipt_id')} 已回滚，不能重复回滚"
                return None, "没有可回滚的迁移改动"
            log = changed[-1]
        if log.get("status") != "committed":
            return None, f"迁移回执 {log.get('receipt_id')} 已回滚，不能重复回滚"

        before = log.get("before", {})
        created_ids = {int(x) for x in log.get("created_identity_ids", [])}
        created_code_ids = {int(x) for x in log.get("created_code_ids", [])}
        # 迁移后由库管人工核对过的对应关系属于已复核数据，回滚也不能丢；
        # 迁移自动核对的（来源 migration/auto）需要随之撤销，才能干净重做。
        protected = {
            int(row["身份_id"])
            for row in store.rows(CODE_MODULE)
            if row.get("状态") == CODE_VERIFIED and row.get("身份_id") is not None
            and int(row["身份_id"]) in created_ids
            and row.get("来源") == "manual"
        }
        removed_ids = created_ids - protected

        store._tables[IDENTITY_MODULE] = [
            row for row in store.rows(IDENTITY_MODULE) if int(row.get("id", 0)) not in removed_ids
        ]
        store._tables[CODE_MODULE] = [
            row for row in store.rows(CODE_MODULE)
            if int(row.get("id", 0)) not in created_code_ids
            or (row.get("身份_id") is not None and int(row["身份_id"]) in protected)
        ]

        identity_fields = (
            "identity_id", "identity_no", "identity_sample_no", "identity_source",
            "legacy_sample_no", "identity_claim", "identity_claim_note", "migrated_by",
        )

        before_registry = {int(r["id"]): dict(r) for r in before.get(REGISTRY_MODULE, [])}
        for row in store.rows(REGISTRY_MODULE):
            rid = int(row.get("id", 0))
            if rid in before_registry:
                snapshot = before_registry[rid]
                kept = row.get("identity_id")
                if kept is not None and int(kept) in protected:
                    continue
                # 只还原身份相关字段，迁移之后发生的入库/移交等业务状态不动。
                for key in identity_fields:
                    if key in snapshot:
                        row[key] = snapshot[key]
                    else:
                        row.pop(key, None)
            elif row.get("identity_id") is not None and int(row["identity_id"]) in removed_ids:
                for key in identity_fields:
                    row.pop(key, None)

        before_requests = {int(r["id"]): dict(r) for r in before.get(REQUEST_MODULE, [])}
        request_identity_fields = (
            "identity_id", "identity_no", "identity_sample_no", "identity_source",
            "identity_resolution", "legacy_ref", "legacy_ref_source", "legacy_registry_refs",
        )
        for request in store.rows(REQUEST_MODULE):
            rid = int(request.get("id", 0))
            if rid in before_requests:
                kept = request.get("identity_id")
                if kept is not None and int(kept) in protected:
                    continue
                snapshot = before_requests[rid]
                # 只撤销迁移写入的引用，不把迁移后的提交/批准等状态一起回退。
                for key in request_identity_fields:
                    if key in snapshot:
                        request[key] = snapshot[key]
                    else:
                        request.pop(key, None)
            elif request.get("identity_id") is not None and int(request["identity_id"]) in removed_ids:
                for key in request_identity_fields:
                    request.pop(key, None)

        log["status"] = "rolled_back"
        for empty_log in skipped:
            # 空跑回执没有自己的改动，随本次回滚一并标记，避免留下悬空记录。
            empty_log["status"] = "skipped_on_rollback"
        store.rows(LOG_MODULE).append({
            "id": store.next_id(LOG_MODULE),
            "receipt_id": log.get("receipt_id"),
            "op": OP_ROLLBACK,
            "operator": "系统回滚",
            "status": "done",
            "summary": {
                "removed_identities": sorted(removed_ids),
                "kept_verified_identities": sorted(protected),
            },
            "created_at": self._now(),
        })
        return {
            "receipt_id": log.get("receipt_id"),
            "status": "rolled_back",
            "removed_identities": sorted(removed_ids),
            "kept_verified_identities": sorted(protected),
        }, f"迁移回执 {log.get('receipt_id')} 已回滚"

    @staticmethod
    def _migration_changed(log: dict[str, Any]) -> bool:
        """这次迁移是否真的改了数据（新建身份或回填申请）。"""
        summary = log.get("summary") or {}
        return bool(log.get("created_identity_ids")) or int(summary.get("updated_requests") or 0) > 0

    # ------------------------------------------------------------------
    # 审批校验 / 回执 / 审计
    # ------------------------------------------------------------------
    def check_identity_for_approval(self, request: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """分析申请批准前按实物身份校验；未迁移时保留旧编号回查，兼容已有批准流程。"""
        sample_ref = str(request.get("申请样品", "")).strip()
        identity = None
        if request.get("identity_id"):
            identity = store.find(IDENTITY_MODULE, int(request["identity_id"]))
            if identity is None:
                return None, "申请挂接的实物身份已不存在，不能批准；请重新核对身份"
        else:
            identity = self.resolve(sample_ref, **self._request_hints(request))

        if identity is None:
            code_rows = store.find_by(CODE_MODULE, "样品编号", sample_ref)
            if code_rows:
                status = self.code_status_for(sample_ref)
                return None, (
                    f"样品「{sample_ref}」的身份对应关系为「{status}」，"
                    "无法唯一定位实物，不能批准；请先补齐身份凭据并由库管核对"
                )
            return self._legacy_approval_check(sample_ref)

        if identity.get("status") == IDENTITY_VOID:
            return None, f"样品身份「{identity.get('身份编号')}」已注销，不能批准分析申请"
        if identity.get("status") != IDENTITY_VERIFIED:
            return None, (
                f"样品身份「{identity.get('身份编号')}」尚未核对，"
                "请由库管补齐来源并核对后再批准"
            )
        claims = store.find_by(REGISTRY_MODULE, "identity_id", identity["id"])
        if not claims:
            return None, f"样品身份「{identity.get('身份编号')}」还没有可领取的登记记录，不能批准"
        if len(claims) > 1:
            return None, f"样品身份「{identity.get('身份编号')}」有多份登记记录，实物归属待核，不能批准"
        claim = claims[0]
        if claim.get("status") not in ("已入库", "已移交"):
            return None, (
                f"样品「{sample_ref}」对应身份「{identity.get('身份编号')}」的登记尚未入库"
                f"（当前状态：{claim.get('status', '未知')}），不能批准分析申请"
            )
        if not request.get("identity_id"):
            request["identity_id"] = int(identity["id"])
            request["identity_no"] = identity.get("身份编号")
            request["identity_sample_no"] = identity.get("样品编号")
            request["identity_source"] = "批准时按对应表解析"
            request.setdefault("legacy_ref", sample_ref)
            request.setdefault("legacy_ref_source", "analysis_request.申请样品")
        return identity, ""

    def _legacy_approval_check(self, sample_ref: str) -> tuple[dict[str, Any] | None, str]:
        """未建对应表时的兼容路径：按编号回查登记簿，仅一份且已入库才放行。"""
        rows = store.find_by(REGISTRY_MODULE, "样品编号", sample_ref)
        if not rows:
            return None, ""
        if len(rows) > 1:
            return None, f"样品「{sample_ref}」在登记簿中有多份同号记录，实物归属待核，不能批准"
        row = rows[0]
        if row.get("status") not in ("已入库", "已移交"):
            return None, f"样品「{sample_ref}」尚未入库（当前状态：{row.get('status', '未知')}），不能批准分析申请"
        return None, ""

    def receipt(self, receipt_id: str | None = None, request_id: int | None = None) -> dict[str, Any]:
        """迁移回执：这次能否沿原引用签收，后续还需补什么身份凭据。

        回执不只看迁移那一瞬间：待核项和签收结论都按当前对应表重新统计，
        这样中途新登记的样品、库管后来补的来源都能在回执上如实反映。
        """
        logs = [r for r in store.rows(LOG_MODULE) if r.get("op") == OP_MIGRATE]
        log = None
        if receipt_id:
            log = next((r for r in logs if r.get("receipt_id") == receipt_id), None)
        elif logs:
            log = logs[-1]
        summary = dict((log or {}).get("summary") or {})
        pending_review = self.current_pending_review()
        payload: dict[str, Any] = {
            "receipt_id": (log or {}).get("receipt_id"),
            "status": (log or {}).get("status", "none"),
            "summary": summary,
            "pending_review": pending_review,
            "requests": summary.get("deferred_requests", []),
        }
        if request_id is not None:
            request = store.find(REQUEST_MODULE, request_id)
            if request is None:
                payload["sign_off"] = {"可以沿原引用签收": False, "原因": "申请单不存在"}
            else:
                identity = store.find(IDENTITY_MODULE, int(request["identity_id"])) if request.get("identity_id") else None
                if identity is None:
                    identity = self.resolve(
                        str(request.get("申请样品", "")).strip(), **self._request_hints(request),
                    )
                payload["sign_off"] = self._request_receipt(request, identity)
                payload["request"] = dict(request)
        return payload

    def current_pending_review(self) -> list[dict[str, Any]]:
        """按当前数据重新统计待核项：对应表未核对的行 + 归属待核的登记。"""
        items: list[dict[str, Any]] = []
        for code_row in store.rows(CODE_MODULE):
            if code_row.get("状态") in (CODE_VERIFIED, CODE_SUPERSEDED):
                continue
            identity = store.find(IDENTITY_MODULE, int(code_row.get("身份_id") or 0))
            source_ref = str((identity or {}).get("来源单据", ""))
            registry_id = None
            if source_ref.startswith(f"{REGISTRY_MODULE}:"):
                tail = source_ref.rsplit(":", 1)[-1]
                registry_id = int(tail) if tail.isdigit() else None
            items.append(self._review(
                kind="identity_ambiguous" if code_row.get("状态") == CODE_AMBIGUOUS else "identity_missing_source",
                sample_no=str(code_row.get("样品编号", "")),
                detail=str(code_row.get("说明") or f"对应关系 {code_row.get('id')} 待核"),
            ) | {
                "对应关系": code_row.get("id"),
                "身份_id": code_row.get("身份_id"),
                "登记簿": registry_id,
            })
        seen = {(item.get("对应关系"), item.get("身份_id")) for item in items}
        for row in store.rows(REGISTRY_MODULE):
            if row.get("identity_id") is None or row.get("identity_claim") not in (
                CLAIM_DUPLICATE, CLAIM_NO_SOURCE, CLAIM_AMBIGUOUS,
            ):
                continue
            code_row = self._code_for_identity(int(row["identity_id"]))
            if code_row is not None and (code_row.get("id"), code_row.get("身份_id")) in seen:
                continue
            items.append(self._row_pending_review(row))
        return items

    def legacy_registry_for_request(self, request_id: int) -> dict[str, Any] | None:
        """已批准/存量申请当时引用的入库登记；迁移前快照保证升级后仍可查。"""
        request = store.find(REQUEST_MODULE, request_id)
        if request is None:
            return None
        snapshot = request.get("legacy_registry_refs")
        if snapshot is None:
            snapshot = self._registry_snapshot(str(request.get("申请样品", "")))
        identity = store.find(IDENTITY_MODULE, int(request["identity_id"])) if request.get("identity_id") else None
        current_claims = (
            [dict(r) for r in store.find_by(REGISTRY_MODULE, "identity_id", identity["id"])]
            if identity is not None else []
        )
        return {
            "request_id": request_id,
            "申请样品": request.get("申请样品"),
            "status": request.get("status"),
            "legacy_ref": request.get("legacy_ref"),
            "legacy_ref_source": request.get("legacy_ref_source"),
            "legacy_registry_refs": snapshot,
            "identity": dict(identity) if identity is not None else None,
            "current_claims": current_claims,
        }

    def inventory(self) -> dict[str, Any]:
        """实际库存：实物身份、可领取登记、未挂接登记与待核项。"""
        identities = list(store.rows(IDENTITY_MODULE))
        claims = list(store.rows(REGISTRY_MODULE))
        claimed_ids = {int(r["identity_id"]) for r in claims if r.get("identity_id") is not None}
        per_identity = []
        for identity in identities:
            own = [r for r in claims if r.get("identity_id") == identity["id"]]
            per_identity.append({
                "身份_id": identity["id"],
                "身份编号": identity.get("身份编号"),
                "样品编号": identity.get("样品编号"),
                "status": identity.get("status"),
                "登记数": len(own),
                "可领取": len(own) == 1 and own[0].get("status") in ("已入库", "已移交") and own[0].get("identity_claim") == CLAIM_UNIQUE,
                "登记": [
                    {"id": r.get("id"), "status": r.get("status"), "领取": r.get("identity_claim")}
                    for r in own
                ],
            })
        return {
            "identities": len(identities),
            "registry_rows": len(claims),
            "linked_registry_rows": len([r for r in claims if r.get("identity_id") is not None]),
            "unlinked_registry_rows": [
                {"id": r.get("id"), "样品编号": r.get("样品编号"), "status": r.get("status"), "领取": r.get("identity_claim")}
                for r in claims if r.get("identity_id") is None
            ],
            "identities_without_claim": [
                i["身份编号"] for i in identities if int(i["id"]) not in claimed_ids
            ],
            "identities_with_multiple_claims": [
                i["身份编号"] for i in identities
                if len([r for r in claims if r.get("identity_id") == i["id"]]) > 1
            ],
            "per_identity": per_identity,
        }

    def audit(self) -> dict[str, Any]:
        """追查：批准记录、待核项、实际库存。"""
        approvals = []
        for request in store.rows(REQUEST_MODULE):
            if request.get("status") != "已批准":
                continue
            identity = store.find(IDENTITY_MODULE, int(request["identity_id"])) if request.get("identity_id") else None
            approvals.append({
                "request_id": request.get("id"),
                "申请样品": request.get("申请样品"),
                "identity_id": request.get("identity_id"),
                "identity_no": request.get("identity_no"),
                "legacy_ref": request.get("legacy_ref"),
                "legacy_ref_source": request.get("legacy_ref_source"),
                "legacy_registry_refs": request.get("legacy_registry_refs", []),
                "identity": dict(identity) if identity is not None else None,
            })
        pending_codes = [
            {"code_id": r.get("id"), "样品编号": r.get("样品编号"), "身份_id": r.get("身份_id"), "状态": r.get("状态")}
            for r in store.rows(CODE_MODULE)
            if r.get("状态") in (CODE_PENDING, CODE_AMBIGUOUS)
        ]
        pending_registry = [
            {"id": r.get("id"), "样品编号": r.get("样品编号"), "status": r.get("status"), "领取": r.get("identity_claim")}
            for r in store.rows(REGISTRY_MODULE)
            if r.get("identity_id") is None or r.get("identity_claim") in (
                CLAIM_DUPLICATE, CLAIM_NO_SOURCE, CLAIM_AMBIGUOUS,
            )
        ]
        return {
            "approvals": approvals,
            "pending_review": {"codes": pending_codes, "registry_rows": pending_registry},
            "pending_review_items": self.current_pending_review(),
            "inventory": self.inventory(),
        }

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    def _new_identity(
        self,
        *,
        sample_no: str,
        station: str,
        cruise: str,
        sample_type: str,
        source_module: str,
        source_ref: str,
        note: str,
        verified: bool,
    ) -> dict[str, Any]:
        row = {
            "id": store.next_id(IDENTITY_MODULE),
            "身份编号": self._next_identity_code(),
            "样品编号": sample_no,
            "样品类型": sample_type,
            "航次编号": cruise,
            "采集站位": station,
            "来源模块": source_module,
            "来源单据": source_ref,
            "核对状态": IDENTITY_VERIFIED if verified else IDENTITY_PENDING,
            "核对人": "",
            "核对日期": "",
            "备注说明": note,
            "status": IDENTITY_VERIFIED if verified else IDENTITY_PENDING,
            "pending": not verified,
            "abnormal": False,
        }
        store.rows(IDENTITY_MODULE).append(row)
        return row

    def _next_identity_code(self) -> str:
        # 序号只增不减：回滚后重新迁移不会复用旧身份编号。
        return f"SID-{store.next_seq('identity'):04d}"

    def _find_identity_by_source(self, source_ref: str) -> dict[str, Any] | None:
        return store.find_one_by(IDENTITY_MODULE, "来源单据", source_ref)

    def _auto_code_status(self, identity: dict[str, Any]) -> str:
        """判断新身份能否直接核对。

        缺站位，或与同号任何一份已核对身份无法用来源区分时，一律保留待核；
        绝不因为同号就把两份登记默认并成一份实物。
        """
        sample_no = str(identity.get("样品编号", ""))
        if not _text(identity.get("采集站位")):
            return CODE_PENDING
        verified = [
            r for r in store.find_by(CODE_MODULE, "样品编号", sample_no)
            if r.get("状态") == CODE_VERIFIED and int(r.get("身份_id") or 0) != int(identity["id"])
        ]
        for other in verified:
            if not self._distinguishable(identity, other):
                return CODE_AMBIGUOUS
        return CODE_VERIFIED

    def _attach_code(
        self,
        identity: dict[str, Any],
        *,
        status: str,
        source: str,
        note: str,
    ) -> dict[str, Any]:
        existing = self._code_for_identity(int(identity["id"]))
        if existing is not None:
            return existing
        return self._append_code_row(
            sample_no=str(identity.get("样品编号", "")),
            identity_id=int(identity["id"]),
            station=_text(identity.get("采集站位")),
            cruise=_text(identity.get("航次编号")),
            sample_type=_text(identity.get("样品类型")),
            status=status,
            source=source,
            note=note,
        )

    def _append_code_row(
        self,
        *,
        sample_no: str,
        identity_id: int,
        station: str,
        cruise: str,
        sample_type: str,
        status: str,
        source: str,
        note: str,
    ) -> dict[str, Any]:
        row = {
            "id": store.next_id(CODE_MODULE),
            "样品编号": sample_no,
            "身份_id": identity_id,
            "采集站位": station,
            "航次编号": cruise,
            "样品类型": sample_type,
            "状态": status,
            "来源": source,
            "核对人": "",
            "核对时间": "",
            "说明": note,
            "变更原因": "",
            "缺少来源": not bool(station),
        }
        store.rows(CODE_MODULE).append(row)
        return row

    def _confirm_code_row(self, row: dict[str, Any], *, operator: str, source: str) -> None:
        row["状态"] = CODE_VERIFIED
        row["核对人"] = operator or "库管"
        row["核对时间"] = self._now()
        row["来源"] = source
        row["缺少来源"] = _text(row.get("采集站位")) == ""

    def _mark_identity_verified(self, identity: dict[str, Any], *, operator: str) -> None:
        identity["核对状态"] = IDENTITY_VERIFIED
        identity["status"] = IDENTITY_VERIFIED
        identity["pending"] = False
        identity["abnormal"] = False
        identity["核对人"] = operator or identity.get("核对人") or "库管"
        identity["核对日期"] = self._now()

    def _refresh_claim(self, identity_id: int) -> None:
        """身份核对后，重新判定领取它的登记簿行是否可凭身份领取。"""
        code_row = self._code_for_identity(identity_id)
        if code_row is None:
            return
        status = code_row.get("状态")
        claims = store.find_by(REGISTRY_MODULE, "identity_id", identity_id)
        for row in claims:
            if len(claims) > 1:
                row["identity_claim"] = CLAIM_DUPLICATE
                row["pending"] = True
                row["abnormal"] = True
            elif status == CODE_VERIFIED:
                row["identity_claim"] = CLAIM_UNIQUE
                row["abnormal"] = False
            elif status == CODE_AMBIGUOUS:
                row["identity_claim"] = CLAIM_AMBIGUOUS
                row["pending"] = True
                row["abnormal"] = True
            else:
                row["identity_claim"] = CLAIM_NO_SOURCE
                row["pending"] = True

    @staticmethod
    def _distinguishable(left: dict[str, Any], right: dict[str, Any]) -> bool:
        """两条对应关系能否靠来源字段区分；任一关键字段两边都有值且不同即可。"""
        for field in ("采集站位", "航次编号", "样品类型"):
            a = _text(left.get(field))
            b = _text(right.get(field))
            if a and b and a != b:
                return True
        return False

    def _code_for_identity(self, identity_id: int) -> dict[str, Any] | None:
        rows = store.find_by(CODE_MODULE, "身份_id", identity_id)
        return rows[0] if rows else None

    def _registry_snapshot(self, sample_no: str) -> list[dict[str, Any]]:
        return [
            {
                "registry_id": r.get("id"),
                "样品编号": r.get("样品编号"),
                "采集站位": r.get("采集站位"),
                "航次编号": r.get("航次编号"),
                "样品类型": r.get("样品类型"),
                "status": r.get("status"),
                "存放位置": r.get("存放位置"),
            }
            for r in store.find_by(REGISTRY_MODULE, "样品编号", sample_no)
        ]

    def _request_hints(self, request: dict[str, Any]) -> dict[str, str]:
        """把分析申请里可选来源字段翻成 resolve() 的参数名。"""
        mapping = {"采集站位": "station", "航次编号": "cruise", "样品类型": "sample_type"}
        return {
            param: str(request.get(field) or "").strip()
            for field, param in mapping.items()
            if str(request.get(field) or "").strip()
        }

    def _request_receipt(self, request: dict[str, Any], identity: dict[str, Any] | None) -> dict[str, Any]:
        sample_ref = str(request.get("申请样品", "")).strip()
        base = {
            "request_id": request.get("id"),
            "申请样品": sample_ref,
            "status": request.get("status"),
            "legacy_ref": request.get("legacy_ref", sample_ref),
            "legacy_ref_source": request.get("legacy_ref_source", "analysis_request.申请样品"),
        }
        if identity is None:
            status = request.get("identity_resolution") or self.code_status_for(sample_ref)
            return dict(base, **{
                "可以沿原引用签收": False,
                "原因": f"对应表状态为「{status}」，无法唯一定位实物身份",
                "还需补充": [
                    "本次分析的样品身份凭据（样品编号 + 航次 + 采集站位/样品类型）",
                    "由库管核对对应关系后才能按新身份签收",
                ],
                "原引用登记": request.get("legacy_registry_refs", []),
            })
        claims = store.find_by(REGISTRY_MODULE, "identity_id", identity["id"])
        if len(claims) == 1:
            claim_status = claims[0].get("status")
            registry_id = claims[0].get("id")
        elif not claims:
            claim_status, registry_id = "无登记", None
        else:
            claim_status, registry_id = "多份登记", None
        return dict(base, **{
            "可以沿原引用签收": len(claims) == 1,
            "新身份编号": identity.get("身份编号"),
            "身份样品编号": identity.get("样品编号"),
            "登记状态": claim_status,
            "可领取登记": registry_id,
            "还需补充": [] if claim_status in ("已入库", "已移交") else ["登记入库"],
            "来源凭据": {
                "航次": identity.get("航次编号"),
                "站位": identity.get("采集站位"),
                "类型": identity.get("样品类型"),
                "来源单据": identity.get("来源单据"),
            },
        })

    @staticmethod
    def _review(*, kind: str, sample_no: str, detail: str) -> dict[str, Any]:
        return {"kind": kind, "样品编号": sample_no, "说明": detail, "状态": "待核"}

    def _row_pending_review(self, row: dict[str, Any]) -> dict[str, Any]:
        claim = row.get("identity_claim")
        kind = {
            CLAIM_DUPLICATE: "registry_duplicate",
            CLAIM_AMBIGUOUS: "identity_ambiguous",
        }.get(str(claim), "identity_missing_source")
        detail = row.get("identity_claim_note")
        if not detail:
            detail = (
                f"登记簿 {row.get('id')} 缺少站位/航次来源，身份待核"
                if kind == "identity_missing_source"
                else f"登记簿 {row.get('id')} 的实物归属待核（{claim}）"
            )
        return {
            "kind": kind,
            "样品编号": str(row.get("样品编号", "")),
            "登记簿": row.get("id"),
            "说明": detail,
            "状态": "待核",
        }

    @staticmethod
    def _key(row: dict[str, Any]) -> tuple[str, str, str]:
        return tuple(_text(row.get(field)) for field in ("采集站位", "航次编号", "样品类型"))

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timedelta, timezone

        return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


identity_service = SampleIdentityService()
