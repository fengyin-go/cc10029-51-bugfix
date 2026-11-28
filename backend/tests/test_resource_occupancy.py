"""资源审批占用判定专项测试。

覆盖：
- 审批入口对实际占用的核对（同车同时段两张草稿不能都批准）；
- 资源与时段范围规则（不同车、不同时段沿用既有规则，不互相阻塞）；
- 候补排队、占用回执对两张申请都可查；
- 归还幂等：旧归还回执中断重试不能释放已交接给后续课程的占用；
- 归还后队首候补自动递补；
- 排课待办与占用回执对「这节课能否使用设备」给出一致结论；
- 临时换课后必须按调整后场次重新取得资格。
"""
from __future__ import annotations

import pytest

from app.services import resource_occupancy as occ
from app.services.class_schedule import ClassScheduleService
from app.services.resource_apply import ResourceApplyService
from app.store import store


FRIDAY_1400 = "周五十四点（2026-11-27 14:00-15:00）"
FRIDAY_1500 = "周五十五点（2026-11-27 15:00-16:00）"
FRIDAY_1400_ISO = "2026-11-27 14:00-15:00"


class TestResourceOccupancy:
    """资源审批占用判定与候补递补。"""

    def setup_method(self):
        store.rows("resource_apply").clear()
        store.rows("class_schedule").clear()
        self.svc = ResourceApplyService()
        self.sched = ClassScheduleService()

    def _apply(self, resource: str, slot: str, *, teacher: str = "王老师"):
        entry, _ = self.svc.create_entry({
            "申请资源": resource,
            "用途说明": "观摩课录播",
            "使用时间": slot,
            "申请教师": teacher,
        })
        return entry

    # ------------------------------------------------- 时段范围解析与重叠
    def test_time_range_overlap_rules(self):
        assert occ.ranges_overlap("2026-11-27 14:00-15:00", "2026-11-27 14:30-15:30")
        assert not occ.ranges_overlap("2026-11-27 14:00-15:00", "2026-11-27 15:00-16:00")
        assert not occ.ranges_overlap("2026-11-27 14:00-15:00", "2026-11-28 14:00-15:00")
        # 中文星期场次
        assert occ.ranges_overlap("周五十四点", "周五14点")
        assert occ.ranges_overlap("周五14:00-15:00", "周五14点半")
        assert not occ.ranges_overlap("周五十四点", FRIDAY_1500)
        # 自由文本回退为整串精确比对，沿用既有规则
        assert occ.ranges_overlap("周五下午", "周五下午")
        assert not occ.ranges_overlap("周五下午", "周五上午")

    # ------------------------------------------------- 审批入口占用核对
    def test_two_conflicting_drafts_cannot_both_be_approved(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        second = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="李老师")

        r1, _ = self.svc.run_action(first["id"], "审批领用")
        assert r1["status"] == "已批准"

        # 第二张同车同时段草稿走审批入口，必须核对实际占用并转候补
        r2, msg = self.svc.run_action(second["id"], "审批领用")
        assert r2 is not None
        assert r2["status"] == "候补"
        assert r2["审批结果"] == "候补"
        assert "候补" in msg

        # 台账中同车同时段只有一笔有效领用
        occupants = occ.active_occupants("移动摄录车A", FRIDAY_1400_ISO)
        assert len(occupants) == 1
        assert occupants[0]["id"] == first["id"]

    def test_registration_blocks_against_approved_occupancy(self):
        self._apply("移动摄录车A", FRIDAY_1400_ISO)
        store.find("resource_apply", 1)["status"] = "已批准"
        with pytest.raises(ValueError, match="资源冲突"):
            self._apply("移动摄录车A", FRIDAY_1400_ISO)

    def test_registration_blocks_again_once_slot_is_freed_and_retaken(self):
        # 归还释放后新申请可正常登记并取得资格；再次被领用时登记恢复拦截
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(first["id"], "确认归还")
        new_entry = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="李老师")
        self.svc.run_action(new_entry["id"], "审批领用")
        with pytest.raises(ValueError, match="资源冲突"):
            self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="赵老师")

    # ------------------------------------------------- 不同车/不同时段规则
    def test_other_resource_same_slot_uses_existing_rule(self):
        car_a = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        car_b = self._apply("移动摄录车B", FRIDAY_1400_ISO)
        self.svc.run_action(car_a["id"], "审批领用")
        result, _ = self.svc.run_action(car_b["id"], "审批领用")
        assert result["status"] == "已批准"

    def test_same_resource_next_slot_uses_existing_rule(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        nxt = self._apply("移动摄录车A", "2026-11-27 15:00-16:00")
        self.svc.run_action(first["id"], "审批领用")
        result, _ = self.svc.run_action(nxt["id"], "审批领用")
        assert result["status"] == "已批准"

    def test_overlapping_range_but_not_equal_string_is_conflict(self):
        first = self._apply("移动摄录车A", "2026-11-27 14:00-16:00")
        second = self._apply("移动摄录车A", "2026-11-27 15:00-15:30")
        self.svc.run_action(first["id"], "审批领用")
        result, _ = self.svc.run_action(second["id"], "审批领用")
        assert result["status"] == "候补"

    # ------------------------------------------------- 回执与候补双申请可查
    def test_receipt_and_waitlist_visible_from_both_applications(self):
        first = self._apply("移动摄录车A", FRIDAY_1400)
        second = self._apply("移动摄录车A", FRIDAY_1400, teacher="李老师")
        third = self._apply("移动摄录车A", FRIDAY_1400, teacher="赵老师")
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(second["id"], "审批领用")
        self.svc.run_action(third["id"], "审批领用")

        holder = store.find("resource_apply", first["id"])
        waiting = store.find("resource_apply", second["id"])
        waiting2 = store.find("resource_apply", third["id"])

        # 领用方回执
        assert "已取得占用" in holder["占用回执"]
        assert f"#{second['id']}" in holder["候补排队"]
        # 候补方：位次、回执、占用对象都可查
        assert waiting["候补排队"].startswith("第 1 位")
        assert waiting2["候补排队"].startswith("第 2 位")
        assert f"#{first['id']}" in waiting["占用回执"]
        assert "候补 2" in waiting2["占用回执"]

    # ------------------------------------------------- 归还幂等与递补
    def test_return_is_idempotent_and_hands_over_to_waitlist(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        second = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="李老师")
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(second["id"], "审批领用")
        assert store.find("resource_apply", second["id"])["status"] == "候补"

        result, msg = self.svc.run_action(first["id"], "确认归还")
        assert result["status"] == "已归还"
        assert "交接" in msg

        # 队首候补自动递补为有效领用
        promoted = store.find("resource_apply", second["id"])
        assert promoted["status"] == "已批准"
        assert "递补取得" in promoted["占用回执"]
        assert occ.active_occupants("移动摄录车A", FRIDAY_1400_ISO)[0]["id"] == second["id"]

        # 旧归还回执中断后重试：不能再次释放，也不能把占用从后续课程手里夺走
        retry, retry_msg = self.svc.run_action(first["id"], "确认归还")
        assert retry is None
        assert "必须已批准" in retry_msg
        still_holder = occ.active_occupants("移动摄录车A", FRIDAY_1400_ISO)
        assert len(still_holder) == 1
        assert still_holder[0]["id"] == second["id"]

    def test_return_without_waitlist_releases_slot(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(first["id"], "确认归还")
        assert occ.active_occupants("移动摄录车A", FRIDAY_1400_ISO) == []
        # 释放后新申请可以正常取得资格
        new_entry = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="李老师")
        result, _ = self.svc.run_action(new_entry["id"], "审批领用")
        assert result["status"] == "已批准"

    def test_rejecting_a_waitlist_entry_reorders_queue(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        second = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="李老师")
        third = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="赵老师")
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(second["id"], "审批领用")
        self.svc.run_action(third["id"], "审批领用")

        # 第二位之前的候补被退回，位次前移
        result, _ = self.svc.run_action(second["id"], "退回申请")
        assert result["status"] == "草稿"
        remaining = store.find("resource_apply", third["id"])
        assert remaining["status"] == "候补"
        assert remaining["候补排队"].startswith("第 1 位")

        # 退回后仍可重新走审批；占用未释放时依旧进候补，
        # 排队始终按登记先后（id）排序，#2 重新入队仍在 #3 之前
        again, _ = self.svc.run_action(second["id"], "审批领用")
        assert again["status"] == "候补"
        assert again["候补排队"].startswith("第 1 位")
        assert store.find("resource_apply", third["id"])["候补排队"].startswith("第 2 位")

    def test_active_occupancy_cannot_be_released_by_reject_action(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        self.svc.run_action(first["id"], "审批领用")
        result, msg = self.svc.run_action(first["id"], "退回申请")
        assert result is None
        assert "只能通过确认归还释放" in msg
        assert len(occ.active_occupants("移动摄录车A", FRIDAY_1400_ISO)) == 1

        self.svc.run_action(first["id"], "确认归还")
        result, msg = self.svc.run_action(first["id"], "退回申请")
        assert result is None
        assert "不能退回" in msg

    def test_waitlist_promotion_keeps_fifo_order(self):
        first = self._apply("移动摄录车A", FRIDAY_1400_ISO)
        second = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="李老师")
        third = self._apply("移动摄录车A", FRIDAY_1400_ISO, teacher="赵老师")
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(second["id"], "审批领用")
        self.svc.run_action(third["id"], "审批领用")
        self.svc.run_action(first["id"], "确认归还")

        # 第二位候补仍是候补，且位次前移
        remaining = store.find("resource_apply", third["id"])
        assert remaining["status"] == "候补"
        assert remaining["候补排队"].startswith("第 1 位")

        self.svc.run_action(second["id"], "确认归还")
        assert store.find("resource_apply", third["id"])["status"] == "已批准"


class TestScheduleAndReceiptConsistency:
    """排课待办与占用回执的设备资格结论必须一致。"""

    def setup_method(self):
        store.rows("resource_apply").clear()
        store.rows("class_schedule").clear()
        self.svc = ResourceApplyService()
        self.sched = ClassScheduleService()

    def _schedule(self, slot: str, ref_id: int):
        entry, _ = self.sched.create_entry({
            "课程名称": "初中数学观摩课",
            "授课教师": "周老师",
            "上课时间": slot,
            "备注说明": f"随堂录播 resource_apply:{ref_id}",
        })
        return entry

    def test_approved_device_allows_original_schedule(self):
        applied, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A",
            "用途说明": "观摩课录播",
            "使用时间": FRIDAY_1400_ISO,
            "申请教师": "王老师",
        })
        self.svc.run_action(applied["id"], "审批领用")
        lesson = self._schedule(FRIDAY_1400_ISO, applied["id"])

        result, msg = self.sched.run_action(lesson["id"], "确认排课")
        assert result is not None, msg
        assert result["status"] == "已确认"

    def test_waitlisted_device_blocks_schedule_and_tells_clerk_next_step(self):
        first, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "录播",
            "使用时间": FRIDAY_1400_ISO, "申请教师": "王老师",
        })
        waiting, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "观摩课录播",
            "使用时间": FRIDAY_1400_ISO, "申请教师": "李老师",
        })
        self.svc.run_action(first["id"], "审批领用")
        self.svc.run_action(waiting["id"], "审批领用")
        lesson = self._schedule(FRIDAY_1400_ISO, waiting["id"])

        result, msg = self.sched.run_action(lesson["id"], "确认排课")
        assert result is None
        assert "重新取得资格" in msg
        assert "候补" in msg

        # 归还递补后，同一节课就能按原计划排课——两处结论一致
        self.svc.run_action(first["id"], "确认归还")
        result, msg = self.sched.run_action(lesson["id"], "确认排课")
        assert result is not None, msg
        assert result["status"] == "已确认"

    def test_temporary_reschedule_requires_new_qualification(self):
        applied, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "观摩课录播",
            "使用时间": FRIDAY_1400_ISO, "申请教师": "王老师",
        })
        self.svc.run_action(applied["id"], "审批领用")

        # 临时换课后，排课场次变成新时段，原领用时段不再覆盖
        lesson = self._schedule("2026-11-28 10:00-11:00", applied["id"])
        result, msg = self.sched.run_action(lesson["id"], "确认排课")
        assert result is None
        assert "时段不匹配" in msg
        assert "重新取得资格" in msg

    def test_schedule_without_device_ref_uses_existing_rule(self):
        lesson, _ = self.sched.create_entry({
            "课程名称": "普通自习", "授课教师": "周老师", "上课时间": FRIDAY_1400_ISO,
        })
        result, _ = self.sched.run_action(lesson["id"], "确认排课")
        assert result["status"] == "已确认"

    def test_schedule_adjustment_rechecks_device_eligibility(self):
        applied, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "观摩课录播",
            "使用时间": FRIDAY_1400_ISO, "申请教师": "王老师",
        })
        self.svc.run_action(applied["id"], "审批领用")
        lesson = self._schedule(FRIDAY_1400_ISO, applied["id"])
        self.sched.run_action(lesson["id"], "确认排课")

        # 申请调整后执行调整：换了场次，设备资格被同一内核重新核对
        lesson["上课时间"] = "2026-11-28 10:00-11:00"
        self.sched.run_action(lesson["id"], "申请调整")
        result, msg = self.sched.run_action(lesson["id"], "执行调整")
        assert result is None
        assert "重新取得资格" in msg

        # 重新登记覆盖新场次的申请并取得资格后，调整才能执行
        moved, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "换场录播",
            "使用时间": "2026-11-28 10:00-11:00", "申请教师": "王老师",
        })
        self.svc.run_action(moved["id"], "审批领用")
        lesson["备注说明"] = f"resource_apply:{moved['id']}"
        result, _ = self.sched.run_action(lesson["id"], "执行调整")
        assert result is not None
        assert result["status"] == "已确认"

    def test_missing_resource_application_blocks_schedule(self):
        lesson = self._schedule(FRIDAY_1400_ISO, 99999)
        result, msg = self.sched.run_action(lesson["id"], "确认排课")
        assert result is None
        assert "不存在" in msg

    def test_friday_fourteen_car_scenario_end_to_end(self):
        """周五十四点：车在确认归还、观摩课在确认临时换课的完整业务流。"""
        car, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "周五十四点观摩课",
            "使用时间": FRIDAY_1400, "申请教师": "王老师",
        })
        backup, _ = self.svc.create_entry({
            "申请资源": "移动摄录车A", "用途说明": "候补观摩课",
            "使用时间": FRIDAY_1400, "申请教师": "李老师",
        })
        self.svc.run_action(car["id"], "审批领用")
        self.svc.run_action(backup["id"], "审批领用")

        # 归还与换课结果同时落地前，候补课不能排
        backup_lesson = self._schedule(FRIDAY_1400, backup["id"])
        result, _ = self.sched.run_action(backup_lesson["id"], "确认排课")
        assert result is None

        # 车辆确认归还 → 候补递补，课务员从两张申请都能查清占用与候补结果
        self.svc.run_action(car["id"], "确认归还")
        assert store.find("resource_apply", backup["id"])["status"] == "已批准"
        result, _ = self.sched.run_action(backup_lesson["id"], "确认排课")
        assert result["status"] == "已确认"

        # 若观摩课临时换到新场次，即使已递补也要重新取得资格
        moved, _ = self.sched.create_entry({
            "课程名称": "换场后的观摩课", "授课教师": "李老师",
            "上课时间": "周五十六点",
            "备注说明": f"resource_apply:{backup['id']}",
        })
        result, msg = self.sched.run_action(moved["id"], "确认排课")
        assert result is None
        assert "重新取得资格" in msg
