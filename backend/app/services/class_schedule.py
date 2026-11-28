"""排课编排领域服务：排课单登记、确认、调整，含教师时段冲突与设备资格核对。

设备资格核对与资源申请的占用回执共用 resource_occupancy 内核：
排课单备注里以 resource_apply:<id> 引用设备申请，确认排课时按同一套
「资源 + 时段范围」规则判断这节课能否按原计划用上设备，结论与占用回执一致。
"""
from __future__ import annotations

from typing import Any

from app.services import resource_occupancy as occ
from app.services.base import BaseModuleService
from app.store import store


class ClassScheduleService(BaseModuleService):
    MODULE = "class_schedule"
    ENTITY = "排课单"
    OPERATION_TERM = "确认排课"
    LIST_FIELDS = ["课程名称", "授课教师", "上课时间", "上课地点", "授课班级", "起止周次", "课时数量", "备注说明"]
    REQUIRED_FIELDS = ["课程名称", "授课教师", "上课时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已调整"]
    ACTION_RULES = {"确认排课": "已确认", "申请调整": "已调整", "执行调整": "已确认"}
    NEGATIVE_ACTIONS = []

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """创建排课单：检测教师和教室在同一时段的冲突。"""
        teacher = str(values.get("授课教师", "") or "").strip()
        time_slot = str(values.get("上课时间", "") or "").strip()
        classroom = str(values.get("上课地点", "") or "").strip()

        if teacher and time_slot:
            for row in store.rows("class_schedule"):
                if (str(row.get("授课教师", "")).strip() == teacher
                        and str(row.get("上课时间", "")).strip() == time_slot
                        and row.get("status") == "已确认"):
                    raise ValueError(
                        f"排课冲突：教师 {teacher} 在 {time_slot} 时段已有已确认的排课"
                    )

        if classroom and time_slot:
            for row in store.rows("class_schedule"):
                if (str(row.get("上课地点", "")).strip() == classroom
                        and str(row.get("上课时间", "")).strip() == time_slot
                        and row.get("status") == "已确认"):
                    raise ValueError(
                        f"教室冲突：{classroom} 在 {time_slot} 时段已被占用"
                    )

        return super().create_entry(values)

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """执行动作；确认排课/执行调整时核对设备资格，口径与占用回执一致。"""
        entry = self.get_entry(entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action in ("确认排课", "执行调整"):
            if action == "确认排课" and entry.get("status") not in ("待确认", "草稿", "已调整"):
                return None, f"{self.ENTITY} {entry_id} 当前状态为'{entry.get('status')}'，不可确认"
            if action == "执行调整" and entry.get("status") != "已调整":
                return None, f"{self.ENTITY} {entry_id} 必须先申请调整，才能执行调整"

            message = self._check_device_eligibility(entry)
            if message:
                return None, message

        return super().run_action(entry_id, action)

    def _check_device_eligibility(self, entry: dict[str, Any]) -> str:
        """核对排课引用的资源申请是否仍支撑本节课的设备使用。

        返回空串表示可以排课；否则返回课务员需要看到的处置说明。
        """
        lesson_slot = str(entry.get("上课时间", "") or "").strip()
        refs = occ.resource_refs(str(entry.get("备注说明", "")))
        for ref_id in refs:
            applied = store.find("resource_apply", ref_id)
            if applied is None:
                return (
                    f"{self.ENTITY} {entry['id']} 引用的资源申请 {ref_id} 不存在，"
                    f"无法确认设备资格，请重新登记申请"
                )
            resource = str(applied.get("申请资源", "")).strip()
            if applied.get("status") != "已批准":
                return (
                    f"设备未落实：课程「{entry.get('课程名称', '')}」引用的 {resource} 申请 "
                    f"{ref_id} 当前为'{applied.get('status', '')}'，尚未取得有效占用，"
                    f"须等调整后的场次重新取得资格后再排课"
                )
            if not occ.slot_covers(str(applied.get("使用时间", "")), lesson_slot):
                return (
                    f"设备时段不匹配：{resource} 申请 {ref_id} 的领用时段"
                    f"（{applied.get('使用时间', '')}）不覆盖本节课（{lesson_slot}），"
                    f"须按调整后的场次重新取得资格"
                )
            if not occ.can_use_resource(resource, str(applied.get("使用时间", "")),
                                        exclude_id=int(applied["id"])):
                return (
                    f"设备冲突：{resource} 在 {lesson_slot} 时段存在其他有效占用，"
                    f"须等调整后的场次重新取得资格"
                )
        return ""
