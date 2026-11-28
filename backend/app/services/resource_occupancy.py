"""资源占用判定内核：按「资源 + 时段范围」统一判断占用、候补与设备资格。

资源审批（resource_apply）和排课待办（class_schedule）共用本模块，
保证两处对「这节课能不能用上设备」给出一致结论：

- 同一资源只认时段范围重叠，而不是字符串全等；
- 只有状态为「已批准」的领用才算有效占用，候补/待审批不产生占用；
- 解析不了的自由文本时段回退为整串精确比对，沿用既有规则。
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from app.store import store

# 状态为「已批准」即资源的有效领用占用；候补是排队结果，不释放也不产生占用。
# 审批结果留痕字段与状态保持一致，内核以状态为准，兼容只写状态的历史数据。
APPROVED_RESULT = "通过"
WAITLIST_STATUS = "候补"
ACTIVE_STATUS = "已批准"

_DATE_RE = re.compile(r"(\d{4})\s*[-年/.]\s*(\d{1,2})\s*[-月/.]\s*(\d{1,2})\s*日?")
_CLOCK_RE = re.compile(r"(\d{1,2})\s*(?:[:：]\s*(\d{1,2})\s*分?|点)")
_CN_CLOCK_RE = re.compile(
    r"((?:二十[一二三四]?|十[一二三四五六七八九]?|[零一二两三四五六七八九]))\s*点"
    r"(?:([零一二两三四五六七八九十]+)\s*分)?"
)
# 完整时刻区间，如 14:00-15:00、14点-15点、14:00至15:30
_CLOCK_RANGE_RE = re.compile(
    r"(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?\s*[-~—至到]\s*(\d{1,2})\s*[:：点]\s*(\d{1,2})?\s*分?"
)
_WEEKDAY_RE = re.compile(r"(?:周|星期)\s*([一二三四五六日天])")
_WEEKDAY_INDEX = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7}

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}

# 未给具体时刻时，按一个工作日白天窗口判断重叠。
_DEFAULT_WINDOW = (8 * 60, 17 * 60)
# 半天描述对应的时刻窗口。
_PERIOD_WINDOWS = {
    "上午": (8 * 60, 12 * 60),
    "中午": (11 * 60, 14 * 60),
    "下午": (13 * 60, 17 * 60),
    "晚上": (18 * 60, 21 * 60),
}


def _cn_number(text: str) -> int | None:
    """把「十四、二十、二十三、四十五」这类不超过 59 的中文数字转成整数。"""
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        head, _, tail = text.partition("十")
        if head:
            tens = _CN_DIGITS.get(head)
            if tens is None:
                return None
        else:
            tens = 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(text)


def _to_minute(hour: str, minute: str | None) -> int:
    return int(hour) * 60 + (int(minute) if minute else 0)


def _clock_windows(text: str) -> list[tuple[int, int]]:
    """抽取时段内的时刻窗口；单点时刻按一小时窗口计，缺省按白天窗口。"""
    windows: list[tuple[int, int]] = []
    consumed: list[tuple[int, int]] = []
    for match in _CLOCK_RANGE_RE.finditer(text):
        start = _to_minute(match.group(1), match.group(2))
        end = _to_minute(match.group(3), match.group(4))
        windows.append((start, max(end, start + 1)))
        consumed.append(match.span())

    def _outside_range(span: tuple[int, int]) -> bool:
        return not any(c_start < span[1] and span[0] < c_end for c_start, c_end in consumed)

    for match in _CLOCK_RE.finditer(text):
        if not _outside_range(match.span()):
            continue
        start = _to_minute(match.group(1), match.group(2))
        # 「14点」未给分钟按整点单点处理（一小时窗口）；「14:30」视为精确时刻
        end = start + (60 if match.group(2) is None else 0)
        windows.append((start, max(end, start + 1)))
    for match in _CN_CLOCK_RE.finditer(text):
        if not _outside_range(match.span()):
            continue
        hour = _cn_number(match.group(1))
        minute = _cn_number(match.group(2)) if match.group(2) else 0
        if hour is None:
            continue
        start = hour * 60 + (minute or 0)
        end = start + (60 if match.group(2) is None else 0)
        windows.append((start, max(end, start + 1)))
    if windows:
        return windows
    for period, window in _PERIOD_WINDOWS.items():
        if period in text:
            return [window]
    return [_DEFAULT_WINDOW]


def parse_time_ranges(text: str) -> tuple[str, Any]:
    """把使用时间文本解析成可比较的时段范围。

    返回形态：
    - ("interval", [(日期键, 开始分, 结束分), ...])：带具体日期的时段；
    - ("weekday", (星期序号 1-7, 开始分, 结束分))：「周五十四点」这类周期场次；
    - ("point", 归一化原文)：解析不了的自由文本，按整串精确比对。
    """
    raw = str(text or "").strip()
    if not raw:
        return "point", ""

    dates = _DATE_RE.findall(raw)
    if dates:
        windows = _clock_windows(raw)
        ranges: list[tuple[str, int, int]] = []
        if len(dates) == 1:
            # 单日期可带多个时刻窗口（同一天的多段使用时间）
            year, month, day = dates[0]
            date_key = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
            ranges = [(date_key, start, end) for start, end in windows]
        else:
            # 多日期时按位置配对时刻窗口；缺窗口的日期使用白天默认窗口
            for index, (year, month, day) in enumerate(dates):
                date_key = f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
                start, end = windows[index] if index < len(windows) else _DEFAULT_WINDOW
                ranges.append((date_key, start, end))
        return "interval", ranges

    weekday_match = _WEEKDAY_RE.search(raw)
    if weekday_match:
        idx = _WEEKDAY_INDEX[weekday_match.group(1)]
        start, end = _clock_windows(raw)[0]
        return "weekday", (idx, start, end)

    return "point", re.sub(r"\s+", "", raw).casefold()


def ranges_overlap(left_text: str, right_text: str) -> bool:
    """判断两个使用时间文本的时段范围是否重叠。

    同形态按范围相交判断；不同形态（如具体日期 vs 星期场次）无法对应，
    回退为保守的不重叠；自由文本之间沿用整串相等的既有规则。
    """
    kind_left, value_left = parse_time_ranges(left_text)
    kind_right, value_right = parse_time_ranges(right_text)

    if kind_left != kind_right:
        return False
    if kind_left == "point":
        return bool(value_left) and value_left == value_right
    if kind_left == "weekday":
        day_l, start_l, end_l = value_left
        day_r, start_r, end_r = value_right
        return day_l == day_r and start_l < end_r and start_r < end_l

    # interval：日期相同且任一时刻窗口相交即视为同时段占用。
    for date_l, start_l, end_l in value_left:
        for date_r, start_r, end_r in value_right:
            if date_l == date_r and start_l < end_r and start_r < end_l:
                return True
    return False


def _resource_rows() -> list[dict[str, Any]]:
    return store.rows("resource_apply")


def _same_resource(row: dict[str, Any], resource: str) -> bool:
    return str(row.get("申请资源", "")).strip() == resource


def active_occupants(
    resource: str, time_text: str, *, exclude_id: int | None = None
) -> list[dict[str, Any]]:
    """同一资源、时段范围重叠且审批通过的有效领用（同车同时段只可能有一笔）。"""
    resource = str(resource or "").strip()
    return [
        row for row in _resource_rows()
        if (exclude_id is None or int(row.get("id", 0)) != exclude_id)
        and _same_resource(row, resource)
        and row.get("status") == ACTIVE_STATUS
        and ranges_overlap(str(row.get("使用时间", "")), time_text)
    ]


def waitlist_candidates(resource: str, time_text: str) -> list[dict[str, Any]]:
    """同一资源、时段范围重叠的候补申请，按登记先后（id）排队。"""
    resource = str(resource or "").strip()
    candidates = [
        row for row in _resource_rows()
        if _same_resource(row, resource)
        and row.get("status") == WAITLIST_STATUS
        and ranges_overlap(str(row.get("使用时间", "")), time_text)
    ]
    return sorted(candidates, key=lambda row: int(row.get("id", 0)))


def can_use_resource(resource: str, time_text: str, *, exclude_id: int | None = None) -> bool:
    """设备资格判定：没有任何有效占用时才能领用/排课。"""
    return not active_occupants(resource, time_text, exclude_id=exclude_id)


def resource_refs(remark: str) -> list[int]:
    """从备注说明中解析 resource_apply:<id> 形式的设备引用。"""
    return [int(num) for num in re.findall(r"resource_apply:(\d+)", str(remark or ""))]


def slot_covers(use_time_text: str, lesson_slot_text: str) -> bool:
    """领用时段是否覆盖排课场次（同一时段范围）。"""
    return ranges_overlap(use_time_text, lesson_slot_text)


def describe_rows(rows: Iterable[dict[str, Any]]) -> str:
    return "、".join(f"#{int(row.get('id', 0))}" for row in rows)
