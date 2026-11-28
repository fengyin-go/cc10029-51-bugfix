"""教学资源申请领域服务：申请登记、审批、归还，按资源与时段范围判定占用。

与旧实现的差别：
- 登记入口与审批入口共用同一套「资源 + 时段范围」占用判定：只认已批准的有效
  领用，候补/待审批/草稿不产生占用；登记时撞上有效占用直接冲突拦截；
- 审批入口补上实际占用核对：同车同时段已有有效领用时，本次审批转为候补排队，
  台账不会多出第二笔同时段批准（同车同时段只能有一个有效领用）；
- 确认归还是幂等回执：中断重试不会再次释放已交接给后续课程的占用；
- 归还后同一时段的队首候补自动递补为有效领用，占用回执与候补信息对两张申请都可查。
"""
from __future__ import annotations

import re
from typing import Any

from app.services import resource_occupancy as occ
from app.services.base import BaseModuleService

# 占用回执的分段标记，保证重复写回执时幂等。
_RECEIPT_MARK = "占用回执："
_QUEUE_MARK = "候补排队："


class ResourceApplyService(BaseModuleService):
    MODULE = "resource_apply"
    ENTITY = "资源申请"
    OPERATION_TERM = "审批领用"
    LIST_FIELDS = [
        "申请资源", "用途说明", "使用时间", "归还时间", "申请教师",
        "审批状态", "领取地点", "占用回执", "候补排队", "备注说明",
    ]
    REQUIRED_FIELDS = ["申请资源", "用途说明", "使用时间"]
    # 候补是审批冲突时的排队态，夹在待审批与已批准之间，便于看板统计。
    STATUS_ORDER = ["草稿", "待审批", "候补", "已批准", "已归还"]
    ACTION_RULES = {"审批领用": "已批准", "退回申请": "草稿", "确认归还": "已归还"}
    NEGATIVE_ACTIONS = []

    # ------------------------------------------------------------------ 登记
    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """登记资源申请：与审批入口共用同一套资源+时段占用判定。"""
        resource = str(values.get("申请资源", "") or "").strip()
        use_time = str(values.get("使用时间", "") or "").strip()

        if resource and use_time:
            occupants = occ.active_occupants(resource, use_time)
            if occupants:
                # 登记入口与审批入口共用同一套「资源 + 时段范围」占用判定：
                # 已有有效领用时不再产生第二张申请，候补通过审批入口裁决。
                raise ValueError(
                    f"资源冲突：{resource} 在 {use_time} 已被申请或批准"
                )

        # 占用回执与候补排队只能由审批/归还动作维护，登记时不接受外部写入。
        values = dict(values)
        values["占用回执"] = ""
        values["候补排队"] = ""
        return super().create_entry(values)

    # ------------------------------------------------------------------ 动作
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """执行动作，含审批占用核对、归还幂等与候补递补。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "审批领用":
            return self._approve(entry)
        if action == "确认归还":
            return self._return(entry)
        if action == "退回申请" and entry.get("status") in ("已批准", "已归还"):
            return None, (
                f"{self.ENTITY} {entry_id} 已进入领用/归还环节，"
                f"有效占用只能通过确认归还释放，不能退回"
            )

        # 退回申请：候补退出排队后，重算同场其余候补的位次
        was_waiting = entry.get("status") == occ.WAITLIST_STATUS
        resource = str(entry.get("申请资源", "")).strip()
        use_time = str(entry.get("使用时间", "")).strip()
        result_entry, message = super().run_action(entry_id, action)
        if was_waiting and result_entry is not None:
            entry["审批结果"] = ""
            entry["候补排队"] = ""
            self._refresh_waitlist(resource, use_time)
        return result_entry, message

    # -------------------------------------------------------------- 审批/候补
    def _approve(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """审批领用：按资源与时段范围核对实际占用，冲突则转入候补。"""
        if entry.get("status") not in ("待审批", "草稿", "候补"):
            return None, f"{self.ENTITY} {entry['id']} 当前状态为'{entry.get('status')}'，不可审批"

        resource = str(entry.get("申请资源", "")).strip()
        use_time = str(entry.get("使用时间", "")).strip()
        occupants = occ.active_occupants(resource, use_time, exclude_id=int(entry["id"]))

        if occupants:
            # 同车同时段只能有一个有效领用：本次不产生占用，转为候补排队。
            entry["审批结果"] = "候补"
            entry["status"] = occ.WAITLIST_STATUS
            entry["pending"] = True
            entry["abnormal"] = False
            self._refresh_waitlist(resource, use_time)
            queue = occ.waitlist_candidates(resource, use_time)
            position = next(
                (index for index, row in enumerate(queue, start=1)
                 if int(row.get("id", 0)) == int(entry["id"])),
                len(queue),
            )
            self._set_receipt(
                entry,
                f"候补 {position}：{resource} 在 {use_time} 时段已被申请 "
                f"{occ.describe_rows(occupants)} 有效领用，待归还后按登记先后递补",
            )
            return entry, (
                f"{resource} 在 {use_time} 时段已有有效领用（申请 "
                f"{occ.describe_rows(occupants)}），申请 {entry['id']} 已转为候补排队第 {position} 位"
            )

        # 取得有效领用：审批通过，写占用回执并刷新同场候补信息。
        entry["审批结果"] = occ.APPROVED_RESULT
        entry["status"] = "已批准"
        entry["pending"] = True
        entry["abnormal"] = False
        waiting = occ.waitlist_candidates(resource, use_time)
        self._set_receipt(
            entry,
            f"已取得占用：{resource} 在 {use_time} 时段由申请 {entry['id']} 有效领用"
            + (f"，同场候补 {len(waiting)} 笔" if waiting else ""),
        )
        self._refresh_waitlist(resource, use_time)
        return entry, f"{self.ENTITY}已审批领用，{resource} 在 {use_time} 时段的占用已登记"

    # -------------------------------------------------------------- 归还/递补
    def _return(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """确认归还：幂等回执；只有真正的有效领用才能释放并触发候补递补。"""
        if entry.get("status") != "已批准":
            return None, f"{self.ENTITY} {entry['id']} 必须已批准，才能确认归还"

        resource = str(entry.get("申请资源", "")).strip()
        use_time = str(entry.get("使用时间", "")).strip()

        entry["status"] = "已归还"
        entry["pending"] = False
        entry["abnormal"] = False
        entry["审批结果"] = "已归还"
        entry["候补排队"] = ""
        self._set_receipt(
            entry,
            f"已归还：{resource} 在 {use_time} 时段占用已释放",
        )
        handover = self._promote_next(resource, use_time)
        if handover is not None:
            return entry, (
                f"{self.ENTITY}已确认归还，时段占用已交接给候补申请 {handover['id']}"
            )
        return entry, f"{self.ENTITY}已确认归还，{resource} 在 {use_time} 时段已无占用"

    def _promote_next(
        self, resource: str, use_time: str
    ) -> dict[str, Any] | None:
        """把同场队首候补递补为有效领用；幂等：重复归还不会重复交接。"""
        waiting = occ.waitlist_candidates(resource, use_time)
        if not waiting:
            return None
        head = waiting[0]
        head["审批结果"] = occ.APPROVED_RESULT
        head["status"] = "已批准"
        head["pending"] = True
        head["abnormal"] = False
        self._set_receipt(
            head,
            f"递补取得：原占用归还后，申请 {head['id']} 递补取得 {resource} 在 {use_time} 时段的占用",
        )
        self._refresh_waitlist(resource, use_time)
        return head

    # -------------------------------------------------------------- 回执维护
    def _refresh_waitlist(self, resource: str, use_time: str) -> None:
        """重算同场候补的排队位次，让每张申请都能查清自己的候补结果。"""
        holders = occ.active_occupants(resource, use_time)
        holder_text = occ.describe_rows(holders) if holders else "已释放"
        for index, row in enumerate(occ.waitlist_candidates(resource, use_time), start=1):
            row["候补排队"] = f"第 {index} 位（{resource} {use_time}）"
            self._set_receipt(
                row,
                f"候补 {index}：{resource} 在 {use_time} 时段已被申请 {holder_text} 有效领用，"
                f"待归还后按登记先后递补",
            )
        # 有效领用方也要能看到同场候补情况。
        for holder in holders:
            waiting = occ.waitlist_candidates(resource, use_time)
            if waiting:
                holder["候补排队"] = (
                    f"同场候补 {len(waiting)} 笔：{occ.describe_rows(waiting)}"
                )
            else:
                holder["候补排队"] = ""

    def _set_receipt(self, entry: dict[str, Any], content: str) -> None:
        """幂等写入占用回执：旧回执（含中断重试留下的）被整段替换而不是追加。"""
        existing = str(entry.get("占用回执", "") or "")
        existing = re.sub(rf"{re.escape(_RECEIPT_MARK)}.*?(?=；{_QUEUE_MARK}|$)", "", existing)
        existing = existing.strip("； ")
        merged = f"{_RECEIPT_MARK}{content}"
        if existing:
            merged = f"{existing}；{merged}"
        entry["占用回执"] = merged
