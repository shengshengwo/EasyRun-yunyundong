"""不可变领域模型。轨迹、计划和任务快照一旦生成就不再被界面修改。"""
from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping

from .errors import ValidationError

ROUTES = ("loop", "outback", "eight")
RUN_FIELDS = ("dist_km", "duration_s", "n_points", "marks", "cadence",
              "strides", "drift", "route", "quick_mode",
              "custom_distance", "custom_duration", "custom_pace", "custom_points",
              "cadence_mode")
CADENCE_MODES = ("variable", "constant")
RUN_LIMITS = {
    "dist_km": {"min": 1.5, "max": 10.0, "step": 0.1, "kind": "float"},
    "duration_s": {"min": 270, "max": 3600, "step": 10, "kind": "int"},
    "n_points": {"min": 20, "max": 500, "step": 10, "kind": "int"},
    "marks": {"min": 2, "max": 5, "step": 1, "kind": "int"},
    "cadence": {"min": 140, "max": 200, "step": 1, "kind": "int"},
}

DEFAULT_DEVICE_ID = "00000000-0000-0000-0000-000000000000"
DEFAULT_DEVICE_NAME = "iPhone 16 Pro"


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise ValidationError(f"{name} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} 必须是数字") from exc
    if not math.isfinite(number):
        raise ValidationError(f"{name} 必须是有限数字")
    return number


def _integer(value: Any, name: str) -> int:
    number = _number(value, name)
    if not number.is_integer():
        raise ValidationError(f"{name} 必须是整数")
    return int(number)


def _range_check(value: float, key: str) -> None:
    limit = RUN_LIMITS[key]
    if not limit["min"] <= value <= limit["max"]:
        raise ValidationError(f"{key} 需在 {limit['min']}–{limit['max']} 之间")


@dataclass(frozen=True, slots=True)
class RunSettings:
    dist_km: float = 3.0
    duration_s: int = 840
    n_points: int = 50
    marks: int = 5
    cadence: int = 170
    strides: float = 0.8
    drift: bool = True
    route: str = "loop"
    quick_mode: bool = False
    custom_distance: bool = False
    custom_duration: bool = False
    custom_pace: bool = False
    custom_points: bool = False
    cadence_mode: str = "variable"

    def __post_init__(self) -> None:
        for key in ("dist_km", "duration_s", "n_points", "marks", "cadence"):
            _range_check(float(getattr(self, key)), key)
        if abs(float(self.strides)) < 0.2 or float(self.strides) > 2.0:
            raise ValidationError("strides 需在 0.2–2.0 之间")
        if self.route not in ROUTES:
            raise ValidationError("路线仅支持 " + " / ".join(ROUTES))
        for key in ("drift", "quick_mode", "custom_distance", "custom_duration",
                    "custom_pace", "custom_points"):
            if not isinstance(getattr(self, key), bool):
                raise ValidationError(f"{key} 必须是布尔值")
        if self.cadence_mode not in CADENCE_MODES:
            raise ValidationError("cadence_mode 仅支持 variable / constant")

    @property
    def pace(self) -> float:
        return round(self.duration_s / 60 / self.dist_km, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dist_km": self.dist_km, "duration_s": self.duration_s,
            "pace": self.pace, "n_points": self.n_points, "marks": self.marks,
            "cadence": self.cadence, "strides": self.strides, "drift": self.drift,
            "route": self.route, "quick_mode": self.quick_mode,
            "custom_distance": self.custom_distance, "custom_duration": self.custom_duration,
            "custom_pace": self.custom_pace, "custom_points": self.custom_points,
            "cadence_mode": self.cadence_mode,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "RunSettings":
        if not isinstance(data, Mapping):
            raise ValidationError("运行参数必须是对象")
        def value(key: str, default: Any) -> Any:
            return data[key] if key in data else default
        try:
            dist = _number(value("dist_km", 3.0), "dist_km")
            duration = _integer(value("duration_s", 840), "duration_s")
            n_points = _integer(value("n_points", 50), "n_points")
            marks = _integer(value("marks", 5), "marks")
            cadence = _integer(value("cadence", 170), "cadence")
            strides = _number(value("strides", 0.8), "strides")
            drift = value("drift", True)
            route = str(value("route", "loop")).strip().lower()
            quick = value("quick_mode", False)
            custom_distance = value("custom_distance", False)
            custom_duration = value("custom_duration", False)
            custom_pace = value("custom_pace", False)
            custom_points = value("custom_points", False)
            cadence_mode = str(value("cadence_mode", "variable")).strip().lower()
            return cls(dist_km=dist, duration_s=duration, n_points=n_points,
                       marks=marks, cadence=cadence, strides=strides,
                       drift=drift, route=route, quick_mode=quick,
                       custom_distance=custom_distance, custom_duration=custom_duration,
                       custom_pace=custom_pace, custom_points=custom_points,
                       cadence_mode=cadence_mode)
        except ValidationError:
            raise
        except (TypeError, ValueError) as exc:
            raise ValidationError("运行参数格式不正确") from exc

    def updated(self, patch: Mapping[str, Any]) -> "RunSettings":
        """只提交 pace 时反推时长；同批有 duration_s 时以时长为最终口径。"""
        if not isinstance(patch, Mapping):
            raise ValidationError("更新内容必须是对象")
        known = set(RUN_FIELDS) | {"pace"}
        if not any(key in patch for key in known):
            raise ValidationError("没有可更新的运行参数")
        raw = self.to_dict()
        for key in RUN_FIELDS:
            if key in patch:
                raw[key] = patch[key]
        if "pace" in patch:
            pace = _number(patch["pace"], "pace")
            if not 1.0 <= pace <= 30.0:
                raise ValidationError("pace 需在 1.0–30.0 之间")
            if "duration_s" not in patch:
                duration = int(round(pace * 60 * float(raw["dist_km"])))
                limit = RUN_LIMITS["duration_s"]
                if not limit["min"] <= duration <= limit["max"]:
                    raise ValidationError(
                        f"按当前配速与距离换算的时长 {duration}s 超出 "
                        f"{limit['min']}–{limit['max']}s，请同时调整距离或时长")
                raw["duration_s"] = duration
        return RunSettings.from_mapping(raw)


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    id: str
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"id": self.id, "name": self.name}


@dataclass(frozen=True, slots=True)
class TaskRules:
    min_distance_km: float | None = None
    max_distance_km: float | None = None
    min_pace: float | None = None
    max_pace: float | None = None
    min_cadence: int | None = None
    max_cadence: int | None = None
    min_marks: int | None = None
    day_start: str | None = None
    day_end: str | None = None
    morning_start: str | None = None
    morning_end: str | None = None
    morning_required: bool = False

    def public_dict(self) -> dict[str, Any]:
        return {
            "minDistanceKm": self.min_distance_km, "maxDistanceKm": self.max_distance_km,
            "minPace": self.min_pace, "maxPace": self.max_pace,
            "minCadence": self.min_cadence, "maxCadence": self.max_cadence,
            "minMarks": self.min_marks,
            "dayStart": self.day_start, "dayEnd": self.day_end,
            "morningStart": self.morning_start, "morningEnd": self.morning_end,
            "morningRequired": self.morning_required,
        }


@dataclass(frozen=True, slots=True)
class TaskCard:
    id: str
    name: str
    run_type: str
    run_area: str
    school_id: str
    checkpoints: tuple[tuple[float, float], ...]
    # 前四项来自 getHomeRunInfo 的任务周期累计/目标，不是“今日”数据。
    period_km: str = "0"
    qualified_count: str = "0"
    target_count: str = "--"
    target_km: str = "--"
    day_limit_km: str = "--"
    run_face_status: str = ""
    rules: TaskRules | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "runType": self.run_type,
            "runArea": self.run_area, "schoolId": self.school_id,
            "periodKm": self.period_km, "qualifiedCount": self.qualified_count,
            "targetCount": self.target_count, "targetKm": self.target_km,
            "dayLimitKm": self.day_limit_km,
            "runFaceStatus": self.run_face_status,
            "rules": self.rules.public_dict() if self.rules else None,
            "checkpoints": [{"lon": lon, "lat": lat} for lon, lat in self.checkpoints],
        }


@dataclass(frozen=True, slots=True)
class TrackPoint:
    lon: float
    lat: float
    run_mileage: float
    run_time: int
    speed: float
    timestamp: int
    cadence: float = 0.0

    def to_payload(self, *, start_epoch: int | None = None) -> dict[str, Any]:
        # 计划可能在开跑前几十秒就生成；真正上报时由执行器按服务端的
        # recordStartTime 重新锚定 ts，避免点位时间早于跑步记录开始时间。
        timestamp = self.timestamp if start_epoch is None else start_epoch + self.run_time
        return {
            "point": f"{self.lon:.8f},{self.lat:.8f}", "runStatus": "1",
            "speed": f"{self.speed:.2f}", "isFence": "Y", "isMock": False,
            "runMileage": f"{self.run_mileage:.4f}", "runTime": str(self.run_time),
            "ts": str(timestamp),
        }

    def public_dict(self) -> dict[str, Any]:
        return {
            "lon": round(self.lon, 8), "lat": round(self.lat, 8),
            "runMileage": round(self.run_mileage, 4), "runTime": self.run_time,
            "speed": round(self.speed, 2),
            "cadence": round(self.cadence, 1),
        }


@dataclass(frozen=True, slots=True)
class RunPlan:
    id: str
    created_at: str
    settings: RunSettings
    task: TaskCard
    device: DeviceIdentity
    required_checkpoints: tuple[int, ...]
    points: tuple[TrackPoint, ...]
    seed: int
    checkpoint_policy: str = "required"

    @property
    def pace(self) -> float:
        return self.settings.pace

    @property
    def total_points(self) -> int:
        return len(self.points)

    @property
    def average_cadence(self) -> float:
        values = [point.cadence for point in self.points if point.cadence > 0]
        return sum(values) / len(values) if values else float(self.settings.cadence)

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "createdAt": self.created_at,
            "settings": self.settings.to_dict(),
            "task": self.task.public_dict(),
            "device": self.device.to_dict(),
            "requiredCheckpoints": list(self.required_checkpoints),
            "checkpointPolicy": self.checkpoint_policy,
            "checkpoints": [{"lon": lon, "lat": lat} for lon, lat in self.task.checkpoints],
            "points": [point.public_dict() for point in self.points],
            "totalPoints": self.total_points,
        }


class JobStatus(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    UNQUALIFIED = "unqualified"
    FAILED = "failed"


@dataclass(slots=True)
class RunJob:
    id: str
    plan_id: str
    kind: str = "run"
    source_record_id: str | None = None
    source_title: str | None = None
    status: JobStatus = JobStatus.IDLE
    stage: str = "idle"
    message: str = ""
    progress_points: int = 0
    total_points: int = 0
    record_id: str | None = None
    error_code: str | None = None
    qualified: bool | None = None
    started_at: str | None = None
    finished_at: str | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "planId": self.plan_id, "kind": self.kind,
            "sourceRecordId": self.source_record_id, "sourceTitle": self.source_title,
            "status": self.status.value,
            "stage": self.stage, "message": self.message,
            "progressPoints": self.progress_points, "totalPoints": self.total_points,
            "recordId": self.record_id, "errorCode": self.error_code,
            "qualified": self.qualified,
            "startedAt": self.started_at, "finishedAt": self.finished_at,
        }


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
