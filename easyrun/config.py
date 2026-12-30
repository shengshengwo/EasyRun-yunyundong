"""应用配置：不可变模型、严格读取、加锁更新与原子写盘。"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from .devices import DEVICES
from .errors import ConfigError, ValidationError
from .models import (DEFAULT_DEVICE_ID, DEFAULT_DEVICE_NAME, ROUTES, RUN_LIMITS,
                     DeviceIdentity, RunSettings)

DEFAULT_SCHOOL_URL = "http://192.0.2.10:8000/m-api/"
PROFILE_FIELDS = ("username", "password", "school_id", "school_name",
                  "school_url", "platform")


def _clean_string(value: Any, name: str, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{name} 必须是字符串")
    cleaned = value.strip() if name in {"username", "school_id", "school_name", "school_url"} else value
    if not allow_empty and not cleaned.strip():
        raise ValidationError(f"{name} 不能为空")
    return cleaned


def _parse_route_points(value: Any) -> tuple[tuple[float, float], ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("地图路线选点必须是坐标列表")
    points: list[tuple[float, float]] = []
    for item in value:
        if isinstance(item, Mapping):
            raw_lon, raw_lat = item.get("lon"), item.get("lat")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            raw_lon, raw_lat = item
        else:
            raise ValueError("路线点必须是 {lon, lat} 或 [lon, lat]")
        if isinstance(raw_lon, bool) or isinstance(raw_lat, bool):
            raise ValueError("路线坐标必须是数字")
        try:
            lon, lat = float(raw_lon), float(raw_lat)
        except (TypeError, ValueError) as exc:
            raise ValueError("路线坐标必须是数字") from exc
        if not (math.isfinite(lon) and math.isfinite(lat)):
            raise ValueError("路线坐标必须是有限数字")
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError("路线坐标超出合法范围")
        point = (round(lon, 6), round(lat, 6))
        if point in points:
            raise ValueError("路线不能重复添加同一个点")
        points.append(point)
    return tuple(points)


@dataclass(frozen=True, slots=True)
class AppConfig:
    username: str = ""
    password: str = ""
    school_id: str = "100"
    school_name: str = "XX学院"
    school_url: str = DEFAULT_SCHOOL_URL
    deviceid: str = DEFAULT_DEVICE_ID
    devicename: str = DEFAULT_DEVICE_NAME
    platform: str = "ios"
    run: RunSettings = field(default_factory=RunSettings)
    amap_key: str = ""
    amap_secret: str = ""
    auto_random_device: bool = True
    gender: str = "male"
    schedule_enabled: bool = False
    schedule_time: str = "07:30"
    schedule_days: str = "1,2,3,4,5,6,7"
    schedule_skip_qualified: bool = True
    route_source: str = "system"
    custom_route_indices: tuple[int, ...] = ()
    custom_route_points: tuple[tuple[float, float], ...] = ()
    custom_route_include_checkpoints: bool = False

    @property
    def device(self) -> DeviceIdentity:
        return DeviceIdentity(self.deviceid, self.devicename)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "AppConfig":
        if not isinstance(data, Mapping):
            raise ConfigError("配置文件根节点必须是对象")
        known_strings = ("username", "password", "school_id", "school_name",
                         "school_url", "deviceid", "devicename", "platform", "amap_key", "amap_secret")
        values: dict[str, str] = {}
        defaults = cls()
        for key in known_strings:
            raw = data.get(key, getattr(defaults, key))
            if raw is None:
                raw = ""
            if not isinstance(raw, str):
                raise ConfigError(f"配置项 {key} 必须是字符串")
            values[key] = raw
        try:
            run = RunSettings.from_mapping(data)
        except ValidationError as exc:
            raise ConfigError(f"运行参数无效：{exc.message}") from exc
        auto_random = data.get("auto_random_device", True)
        if not isinstance(auto_random, bool):
            raise ConfigError("配置项 auto_random_device 必须是布尔值")
        gender = data.get("gender", "male")
        if gender not in {"female", "male"}:
            raise ConfigError("配置项 gender 仅支持 female / male")
        schedule_enabled = data.get("schedule_enabled", False)
        schedule_skip = data.get("schedule_skip_qualified", True)
        if not isinstance(schedule_enabled, bool) or not isinstance(schedule_skip, bool):
            raise ConfigError("定时任务开关必须是布尔值")
        include_checkpoints = data.get("custom_route_include_checkpoints", False)
        if not isinstance(include_checkpoints, bool):
            raise ConfigError("custom_route_include_checkpoints 必须是布尔值")
        schedule_time = str(data.get("schedule_time", "07:30"))
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", schedule_time):
            raise ConfigError("schedule_time 必须是 HH:MM")
        schedule_days = str(data.get("schedule_days", "1,2,3,4,5,6,7"))
        day_items = [part.strip() for part in schedule_days.split(",") if part.strip()]
        if not day_items or any(part not in set("1234567") for part in day_items):
            raise ConfigError("schedule_days 必须是 1–7 的逗号分隔星期")
        schedule_days = ",".join(sorted(set(day_items)))
        route_source = str(data.get("route_source", "system"))
        if route_source not in {"system", "local", "amap"}:
            raise ConfigError("route_source 仅支持 system / local / amap")
        raw_custom = data.get("custom_route_indices", [])
        if not isinstance(raw_custom, (list, tuple)):
            raise ConfigError("custom_route_indices 必须是列表")
        custom_indices: list[int] = []
        for item in raw_custom:
            if isinstance(item, bool) or not isinstance(item, int) or item < 0:
                raise ConfigError("custom_route_indices 只能包含非负整数")
            custom_indices.append(item)
        if len(set(custom_indices)) != len(custom_indices):
            raise ConfigError("custom_route_indices 不能包含重复打卡点")
        if custom_indices and not 2 <= len(custom_indices) <= RUN_LIMITS["marks"]["max"]:
            raise ConfigError("custom_route_indices 数量需在 2–5 之间")
        try:
            custom_points = _parse_route_points(data.get("custom_route_points", []))
        except ValueError as exc:
            raise ConfigError(f"custom_route_points 无效：{exc}") from exc
        return cls(run=run, auto_random_device=auto_random, gender=gender,
                   schedule_enabled=schedule_enabled, schedule_time=schedule_time,
                   schedule_days=schedule_days, schedule_skip_qualified=schedule_skip,
                   route_source=route_source, custom_route_indices=tuple(custom_indices),
                   custom_route_points=custom_points,
                   custom_route_include_checkpoints=include_checkpoints,
                   **values)

    def to_storage_dict(self) -> dict[str, Any]:
        run = self.run.to_dict()
        return {
            "version": 2,
            "username": self.username, "password": self.password,
            "school_id": self.school_id, "school_name": self.school_name,
            "school_url": self.school_url,
            "deviceid": self.deviceid, "devicename": self.devicename,
            "platform": self.platform,
            **run,
            "auto_random_device": self.auto_random_device,
            "gender": self.gender,
            "schedule_enabled": self.schedule_enabled,
            "schedule_time": self.schedule_time,
            "schedule_days": self.schedule_days,
            "schedule_skip_qualified": self.schedule_skip_qualified,
            "route_source": self.route_source,
            "custom_route_indices": list(self.custom_route_indices),
            "custom_route_points": [[lon, lat] for lon, lat in self.custom_route_points],
            "custom_route_include_checkpoints": self.custom_route_include_checkpoints,
            "amap_key": self.amap_key,
            "amap_secret": self.amap_secret,
        }

    def public_dict(self) -> dict[str, Any]:
        return {
            "username": self.username, "schoolId": self.school_id,
            "schoolName": self.school_name, "schoolUrl": self.school_url,
            "device": self.device.to_dict(), "platform": self.platform,
            "run": self.run.to_dict(),
            "autoRandomDevice": self.auto_random_device,
            "gender": self.gender,
            "schedule": {
                "enabled": self.schedule_enabled, "time": self.schedule_time,
                "days": self.schedule_days, "skipIfQualified": self.schedule_skip_qualified,
            },
            "routeSource": self.route_source,
            "customRouteIndices": list(self.custom_route_indices),
            "customRoutePoints": [{"lon": lon, "lat": lat}
                                  for lon, lat in self.custom_route_points],
            "customRouteIncludeCheckpoints": self.custom_route_include_checkpoints,
            "passwordConfigured": bool(self.password),
            "amapKeyConfigured": bool(self.amap_key),
            "amapSecretConfigured": bool(self.amap_secret),
        }

    def with_run_patch(self, patch: Mapping[str, Any]) -> "AppConfig":
        updated = self.run.updated(patch)
        # 自定义路线的选点顺序就是实际踩点；改踩点数量后恢复自动选点，避免隐性不一致。
        custom = self.custom_route_indices
        if custom and updated.marks != len(custom):
            custom = ()
        return replace(self, run=updated, custom_route_indices=custom)

    def with_profile_patch(self, patch: Mapping[str, Any]) -> "AppConfig":
        if not isinstance(patch, Mapping):
            raise ValidationError("账号设置必须是对象")
        if not any(key in patch for key in PROFILE_FIELDS):
            raise ValidationError("没有可更新的账号设置")
        values: dict[str, Any] = {}
        for key in PROFILE_FIELDS:
            if key not in patch:
                continue
            if key == "password" and patch[key] == "":
                continue  # 空密码表示沿用已保存密码
            if key == "platform":
                value = _clean_string(patch[key], key, allow_empty=False).lower()
                if value not in {"ios", "android"}:
                    raise ValidationError("platform 仅支持 ios / android")
            elif key == "school_url":
                value = _clean_string(patch[key], key, allow_empty=False)
                if not value.lower().startswith(("http://", "https://")):
                    raise ValidationError("school_url 需以 http:// 或 https:// 开头")
            else:
                value = _clean_string(patch[key], key)
            values[key] = value
        return replace(self, **values)

    def with_device(self, device: DeviceIdentity) -> "AppConfig":
        return replace(self, deviceid=device.id, devicename=device.name)

    def with_school(self, *, school_id: str, school_name: str,
                    school_url: str) -> "AppConfig":
        school_id = _clean_string(str(school_id), "school_id", allow_empty=False).strip()
        school_name = _clean_string(str(school_name), "school_name", allow_empty=False).strip()
        school_url = _clean_string(str(school_url), "school_url", allow_empty=False).strip()
        if not school_id.isdigit():
            raise ValidationError("school_id 必须是数字编号")
        if not school_url.lower().startswith(("http://", "https://")):
            raise ValidationError("school_url 需以 http:// 或 https:// 开头")
        return replace(self, school_id=school_id, school_name=school_name,
                       school_url=school_url)

    def with_amap_key(self, key: Any) -> "AppConfig":
        if not isinstance(key, str):
            raise ValidationError("高德 Key 必须是字符串")
        cleaned = key.strip()
        if len(cleaned) > 128:
            raise ValidationError("高德 Key 长度异常")
        return replace(self, amap_key=cleaned)

    def with_route_source(self, source: Any) -> "AppConfig":
        if source not in {"system", "local", "amap"}:
            raise ValidationError("路线来源仅支持 system / local / amap")
        if source == "system":
            return replace(self, route_source=source, custom_route_indices=(),
                           custom_route_points=(), custom_route_include_checkpoints=False)
        return replace(self, route_source=source)

    def with_custom_route(self, *, source: Any, route: Any, indices: Sequence[int]) -> "AppConfig":
        if source not in {"system", "amap"}:
            raise ValidationError("路线来源仅支持 system / amap")
        if route not in ROUTES:
            raise ValidationError("路线形态仅支持 " + " / ".join(ROUTES))
        if not isinstance(indices, (list, tuple)):
            raise ValidationError("路线的打卡点顺序必须是列表")
        normalized: list[int] = []
        for item in indices:
            if isinstance(item, bool) or not isinstance(item, int) or item < 0:
                raise ValidationError("路线的打卡点编号无效")
            normalized.append(item)
        if len(set(normalized)) != len(normalized):
            raise ValidationError("路线不能重复选择同一个打卡点")
        if normalized and not 2 <= len(normalized) <= RUN_LIMITS["marks"]["max"]:
            raise ValidationError("自定义路线需选择 2–5 个打卡点")
        if normalized:
            run = self.run.updated({"route": route, "marks": len(normalized)})
        else:
            run = self.run.updated({"route": route})
        return replace(self, route_source=source, run=run,
                       custom_route_indices=tuple(normalized), custom_route_points=(),
                       custom_route_include_checkpoints=False)

    def with_amap_waypoints(self, points: Any) -> "AppConfig":
        return self.with_waypoints(points, source="amap")

    def with_waypoints(self, points: Any, *, source: str = "amap",
                       include_checkpoints: bool = False) -> "AppConfig":
        if source not in {"local", "amap"}:
            raise ValidationError("地图选点路线来源仅支持 local / amap")
        if not isinstance(include_checkpoints, bool):
            raise ValidationError("自动补齐任务打卡点必须是布尔值")
        try:
            parsed = _parse_route_points(points)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
        if len(parsed) < 2:
            raise ValidationError("请在地图上至少添加 2 个途经点")
        return replace(self, route_source=source, custom_route_indices=(),
                       custom_route_points=parsed,
                       custom_route_include_checkpoints=include_checkpoints)

    def with_amap_credentials(self, *, key: Any = None, secret: Any = None) -> "AppConfig":
        updates: dict[str, str] = {}
        for name, value in (("amap_key", key), ("amap_secret", secret)):
            if value is None:
                continue
            if not isinstance(value, str):
                raise ValidationError("高德 Key / 安全密钥必须是字符串")
            cleaned = value.strip()
            if len(cleaned) > 256:
                raise ValidationError("高德凭据长度异常")
            updates[name] = cleaned
        if not updates:
            raise ValidationError("没有可更新的高德凭据")
        return replace(self, **updates)

    def with_auto_random_device(self, enabled: Any) -> "AppConfig":
        if not isinstance(enabled, bool):
            raise ValidationError("自动随机设备必须是布尔值")
        return replace(self, auto_random_device=enabled)

    def with_gender(self, gender: Any) -> "AppConfig":
        if gender not in {"female", "male"}:
            raise ValidationError("达标标准仅支持女生（female）或男生（male）")
        return replace(self, gender=gender)

    def with_schedule_patch(self, patch: Mapping[str, Any]) -> "AppConfig":
        if not isinstance(patch, Mapping):
            raise ValidationError("定时任务设置必须是对象")
        candidate = self.to_storage_dict()
        for key in ("schedule_enabled", "schedule_time", "schedule_days",
                    "schedule_skip_qualified"):
            if key in patch:
                candidate[key] = patch[key]
        if "enabled" in patch: candidate["schedule_enabled"] = patch["enabled"]
        if "time" in patch: candidate["schedule_time"] = patch["time"]
        if "days" in patch: candidate["schedule_days"] = patch["days"]
        if "skipIfQualified" in patch: candidate["schedule_skip_qualified"] = patch["skipIfQualified"]
        try:
            validated = AppConfig.from_mapping(candidate)
        except ConfigError as exc:
            raise ValidationError(exc.message) from exc
        return replace(self, schedule_enabled=validated.schedule_enabled,
                       schedule_time=validated.schedule_time,
                       schedule_days=validated.schedule_days,
                       schedule_skip_qualified=validated.schedule_skip_qualified)


def load_config(path: Path) -> AppConfig:
    if not path.exists():
        return AppConfig()
    try:
        text = path.read_text("utf-8")
    except OSError as exc:
        raise ConfigError(f"无法读取配置 {path}：{exc}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"配置 {path} 不是有效 JSON：第 {exc.lineno} 行第 {exc.colno} 列 {exc.msg}") from exc
    return AppConfig.from_mapping(raw)  # 旧版 token/accounts 等未知字段在这里被丢弃


def save_config(config: AppConfig, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(config.to_storage_dict(), stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class ConfigStore:
    """单写者配置仓库：写盘成功后才替换内存中的不可变配置。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._config = load_config(self.path)

    @property
    def config(self) -> AppConfig:
        with self._lock:
            return self._config

    def _commit(self, candidate: AppConfig) -> AppConfig:
        try:
            save_config(candidate, self.path)
        except OSError as exc:
            raise ConfigError(f"保存配置失败：{exc}") from exc
        self._config = candidate
        return candidate

    def update_run(self, patch: Mapping[str, Any]) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_run_patch(patch))

    def replace(self, config: AppConfig) -> AppConfig:
        """提交一份已经完整校验的新配置；用于登录失败回滚等原子场景。"""
        if not isinstance(config, AppConfig):
            raise ValidationError("配置对象无效")
        with self._lock:
            return self._commit(config)

    def update_profile(self, patch: Mapping[str, Any]) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_profile_patch(patch))

    def update_device(self, device: DeviceIdentity) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_device(device))

    def update_school(self, *, school_id: str, school_name: str,
                      school_url: str) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_school(
                school_id=school_id, school_name=school_name, school_url=school_url))

    def update_amap_key(self, key: Any) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_amap_key(key))

    def update_route_source(self, source: Any) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_route_source(source))

    def update_custom_route(self, *, source: Any, route: Any,
                            indices: Any) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_custom_route(
                source=source, route=route, indices=indices))

    def update_amap_waypoints(self, points: Any) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_amap_waypoints(points))

    def update_waypoints(self, points: Any, *, source: str = "amap",
                         include_checkpoints: bool = False) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_waypoints(
                points, source=source, include_checkpoints=include_checkpoints))

    def update_amap_credentials(self, *, key: Any = None, secret: Any = None) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_amap_credentials(key=key, secret=secret))

    def update_auto_random_device(self, enabled: Any) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_auto_random_device(enabled))

    def update_gender(self, gender: Any) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_gender(gender))

    def apply_gender_settings(self, gender: Any, settings: Mapping[str, Any]) -> AppConfig:
        """一次写盘同时应用达标标准和整套历史参数，避免中间态。"""
        with self._lock:
            candidate = self._config.with_gender(gender).with_run_patch(settings)
            return self._commit(candidate)

    def update_schedule(self, patch: Mapping[str, Any]) -> AppConfig:
        with self._lock:
            return self._commit(self._config.with_schedule_patch(patch))


__all__ = ["AppConfig", "ConfigStore", "DEVICES", "load_config", "save_config"]
