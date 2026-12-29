"""跑步达标规则：前端用于即时提示，后端在开始跑步前再次强制校验。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as clock_time
from typing import Any

from .models import RunSettings, TaskRules


@dataclass(frozen=True, slots=True)
class GenderRule:
    id: str
    label: str
    min_distance_km: float
    max_duration_s: int
    pace_min: float
    pace_max: float
    min_marks: int = 2

    @property
    def max_minutes(self) -> float:
        return round(self.max_duration_s / 60, 2)

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "label": self.label,
            "minDistanceKm": self.min_distance_km,
            "maxDurationS": self.max_duration_s,
            "maxMinutes": self.max_minutes,
            "paceMin": self.pace_min, "paceMax": self.pace_max,
            "minMarks": self.min_marks,
        }


GENDER_RULES: dict[str, GenderRule] = {
    "female": GenderRule("female", "女生", 1.5, 810, 3.0, 9.0, 2),
    "male": GenderRule("male", "男生", 2.0, 1080, 3.0, 9.0, 2),
}
LATEST_RUN_TIME = "22:00"


@dataclass(frozen=True, slots=True)
class EligibilityResult:
    passed: bool
    gender: str
    reasons: tuple[str, ...]

    def public_dict(self) -> dict[str, Any]:
        rule = GENDER_RULES[self.gender]
        return {
            "passed": self.passed, "gender": self.gender,
            "reasons": list(self.reasons), "rule": rule.public_dict(),
        }


def _clock(text: str | None) -> clock_time | None:
    if not text:
        return None
    try:
        hour, minute = (int(part) for part in text.split(":")[:2])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return clock_time(hour, minute)
    except (TypeError, ValueError):
        return None
    return None


def _within(now: clock_time, start: clock_time | None, end: clock_time | None) -> bool:
    if start is None or end is None:
        return True
    if start == end:
        return True
    if start < end:
        return start <= now <= end
    return now >= start or now <= end  # 跨午夜时段


def rules_public() -> dict[str, Any]:
    return {
        "genders": [rule.public_dict() for rule in GENDER_RULES.values()],
        "minMarks": 2, "paceMin": 3.0, "paceMax": 9.0,
        "latestTime": LATEST_RUN_TIME,
    }


def evaluate_requirements(settings: RunSettings, gender: str,
                          available_checkpoints: int | None = None,
                          task_rules: TaskRules | None = None,
                          now: datetime | None = None) -> EligibilityResult:
    rule = GENDER_RULES.get(gender)
    if rule is None:
        return EligibilityResult(False, str(gender), ("请选择女生或男生达标标准",))
    reasons: list[str] = []
    task = task_rules or TaskRules()
    required_marks = max(rule.min_marks, task.min_marks or 0)
    if settings.marks < required_marks:
        reasons.append(f"打卡点不足：要求不少于 {required_marks} 个，当前 {settings.marks} 个")
    if available_checkpoints is not None and settings.marks > available_checkpoints:
        reasons.append(
            f"打卡点设置过多：当前任务只有 {available_checkpoints} 个可用打卡点，设置为 {settings.marks} 个")
    min_distance = max(rule.min_distance_km, task.min_distance_km or 0.0)
    if settings.dist_km + 1e-9 < min_distance:
        source = "任务卡" if (task.min_distance_km or 0) > rule.min_distance_km else rule.label
        reasons.append(
            f"距离不足：{source}要求至少 {min_distance:.1f} 公里，当前 {settings.dist_km:.1f} 公里")
    if task.max_distance_km is not None and settings.dist_km - 1e-9 > task.max_distance_km:
        reasons.append(
            f"距离超出任务上限：最多 {task.max_distance_km:.1f} 公里，当前 {settings.dist_km:.1f} 公里")
    target_time_s = settings.duration_s * rule.min_distance_km / settings.dist_km
    if target_time_s - 1e-9 > rule.max_duration_s:
        reasons.append(
            f"超时：{rule.label}要求完成 {rule.min_distance_km:.1f} 公里不超过 "
            f"{rule.max_minutes:.2f} 分钟，按当前配速需要 {target_time_s / 60:.2f} 分钟")
    pace = settings.duration_s / 60 / settings.dist_km
    pace_min = max(rule.pace_min, task.min_pace or 0.0)
    pace_max = min(rule.pace_max, task.max_pace) if task.max_pace else rule.pace_max
    if pace + 1e-9 < pace_min:
        reasons.append(
            f"配速过快：要求在 {pace_min:.1f}–{pace_max:.1f} min/km 之间，当前 {pace:.2f} min/km")
    elif pace - 1e-9 > pace_max:
        reasons.append(
            f"配速过慢：要求在 {pace_min:.1f}–{pace_max:.1f} min/km 之间，当前 {pace:.2f} min/km")
    cadence_min = task.min_cadence if task.min_cadence is not None else 0
    cadence_max = task.max_cadence if task.max_cadence is not None else 999
    cadence_value = getattr(settings, "cadence", 170)
    cadence_mode = getattr(settings, "cadence_mode", "variable")
    if cadence_mode == "constant" and not cadence_min <= cadence_value <= cadence_max:
        reasons.append(
            f"步频不符合任务卡：要求 {cadence_min if cadence_min else '不限'}–{cadence_max if task.max_cadence else '不限'} spm，当前 {cadence_value} spm")
    elif cadence_mode == "variable":
        available_min = max(140, task.min_cadence or 140)
        available_max = min(200, task.max_cadence or 200)
        if available_min > available_max:
            reasons.append(
                f"步频不符合任务卡：自动变化可用 140–200 spm，与任务要求 "
                f"{task.min_cadence or '不限'}–{task.max_cadence or '不限'} spm 无交集")
    moment = now or datetime.now()
    now_clock = moment.time().replace(second=0, microsecond=0)
    hard_end = _clock(LATEST_RUN_TIME) or clock_time(22, 0)
    task_end = _clock(task.day_end)
    day_end = min(task_end, hard_end) if task_end is not None else hard_end
    day_start = _clock(task.day_start) or clock_time(0, 0)
    end_text = day_end.strftime("%H:%M")
    start_text = day_start.strftime("%H:%M")
    if not _within(now_clock, day_start, day_end):
        reasons.append(f"不在任务有效时段：允许 {start_text}–{end_text}，当前 {moment.strftime('%H:%M')}")
    return EligibilityResult(not reasons, rule.id, tuple(reasons))
