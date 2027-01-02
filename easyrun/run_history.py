"""学校服务端历史记录：读取列表/原始轨迹点并做边界校验，附带本机只读快照。

只读快照用于学校接口暂时不可达时保留上次成功读取的历史；不生成轨迹，
原始点仍用于展示与按原记录复现。
"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import AppError, ProtocolError, ValidationError
from .protocol.client import EasyRunClient

_RECORD_KEYS = frozenset({"recordMileage", "recodePace", "recordStartTime",
                          "recordEndTime", "duration", "raName"})
_RECORD_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value: Any) -> float | None:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, Mapping):
        return list(value.values())
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return []
            if isinstance(parsed, list):
                return parsed
    return []


def _code(response: Any) -> int | None:
    if not isinstance(response, Mapping):
        return None
    try:
        return int(response.get("code"))
    except (TypeError, ValueError):
        return None


def _qualified(raw: Mapping[str, Any]) -> bool | None:
    for key in ("isQualified", "qualified"):
        if key not in raw or raw[key] is None:
            continue
        value = raw[key]
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in {"1", "true", "y", "yes", "合格", "达标"}:
            return True
        if text in {"0", "false", "n", "no", "不合格", "未合格", "未达标", "不达标"}:
            return False
    return None


def _iter_record_dicts(node: Any) -> Iterable[Mapping[str, Any]]:
    """兼容 rank[].rankList[]、data.records[]、data[] 等返回层次。"""
    stack = [node]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            parsed = _as_list(current)
            if parsed:
                stack.extend(reversed(parsed))
            continue
        if isinstance(current, Mapping):
            if "id" in current and any(key in current for key in _RECORD_KEYS):
                yield current
                continue
            for value in reversed(list(current.values())):
                if isinstance(value, (Mapping, list, str)):
                    stack.append(value)
        elif isinstance(current, list):
            stack.extend(reversed(current))


def _normalize_summary(raw: Mapping[str, Any]) -> dict[str, Any]:
    rid = str(raw.get("id") or raw.get("recordId") or raw.get("crsRunRecordId") or "").strip()
    mileage = _positive(raw.get("recordMileage"))
    duration_value = _positive(raw.get("duration"))
    duration = int(round(duration_value)) if duration_value is not None else None
    pace = _positive(raw.get("recodePace"))
    if pace is None and mileage and duration:
        pace = round(duration / 60 / mileage, 2)
    cadence = _positive(raw.get("recodeCadence"))
    start = str(raw.get("recordStartTime") or raw.get("startTime") or "").strip()
    end = str(raw.get("recordEndTime") or raw.get("endTime") or "").strip()
    return {
        "id": rid,
        "taskName": str(raw.get("raName") or raw.get("taskName") or "跑步记录").strip(),
        "startTime": start,
        "endTime": end,
        "sortTime": end or start,
        "distanceKm": round(mileage, 2) if mileage is not None else None,
        "durationS": duration,
        "pace": round(pace, 2) if pace is not None else None,
        "cadence": int(round(cadence)) if cadence is not None else None,
        "qualified": _qualified(raw),
    }


def _normalize_point(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    lon = lat = None
    text = raw.get("point")
    if isinstance(text, str) and "," in text:
        parts = text.split(",")
        if len(parts) == 2:
            lon, lat = _finite(parts[0]), _finite(parts[1])
    if lon is None or lat is None:
        lon, lat = _finite(raw.get("lon")), _finite(raw.get("lat"))
    if lon is None or lat is None or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    mileage = _finite(raw.get("runMileage"))
    elapsed = _finite(raw.get("runTime"))
    if mileage is None or elapsed is None or mileage < 0 or elapsed < 0:
        return None
    speed = _finite(raw.get("speed"))
    timestamp = _finite(raw.get("ts"))
    return {
        "lon": round(lon, 8), "lat": round(lat, 8),
        "runMileage": mileage, "runTime": elapsed, "speed": speed,
        "ts": int(timestamp) if timestamp is not None and timestamp > 0 else None,
    }


def _normalize_manage(value: Any) -> list[dict[str, str]]:
    parsed: Any = value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = None
    if not isinstance(parsed, list):
        return []
    result: list[dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, Mapping):
            continue
        point = str(item.get("point") or "").strip()
        marked = "Y" if str(item.get("marked") or "").upper() == "Y" else "N"
        index = str(item.get("index") or "")
        result.append({"point": point, "marked": marked, "index": index})
    return result


class RunHistoryService:
    def __init__(self, client: EasyRunClient,
                 snapshot_path: str | Path | None = None) -> None:
        self.client = client
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None
        self._snapshot_lock = threading.RLock()

    def _read_snapshot(self) -> dict[str, Any]:
        if self.snapshot_path is None:
            return {}
        with self._snapshot_lock:
            try:
                raw = json.loads(self.snapshot_path.read_text("utf-8"))
            except (OSError, ValueError):
                return {}
        if not isinstance(raw, dict):
            return {}
        records = raw.get("records")
        details = raw.get("details")
        return {
            "savedAt": str(raw.get("savedAt") or ""),
            "records": records if isinstance(records, list) else [],
            "details": details if isinstance(details, dict) else {},
        }

    def _write_snapshot(self, records: list[dict[str, Any]],
                        details: Mapping[str, Any]) -> None:
        if self.snapshot_path is None:
            return
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        saved_at = time.strftime("%Y-%m-%d %H:%M:%S")
        payload = {"version": 1, "savedAt": saved_at,
                   "records": records, "details": dict(details)}
        with self._snapshot_lock:
            fd, temporary = tempfile.mkstemp(
                prefix=self.snapshot_path.name + ".", suffix=".tmp",
                dir=str(self.snapshot_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                    json.dump(payload, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.snapshot_path)
            except Exception:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise

    @staticmethod
    def _validated(response: Any, action: str) -> Mapping[str, Any]:
        if not isinstance(response, Mapping):
            raise ProtocolError(f"{action}失败：服务端响应格式异常", code="history_failed", status=502)
        if _code(response) != 200:
            message = response.get("msg") or response.get("message") or "服务端拒绝"
            raise ProtocolError(f"{action}失败：{message}", code="history_failed", status=502)
        return response

    @staticmethod
    def clean_id(record_id: Any) -> str:
        if not isinstance(record_id, (str, int)) or isinstance(record_id, bool):
            raise ValidationError("缺少历史记录 ID")
        rid = str(record_id).strip()
        if not _RECORD_ID.fullmatch(rid):
            raise ValidationError("历史记录 ID 格式不正确")
        return rid

    def list(self) -> dict[str, Any]:
        try:
            response = self._validated(self.client.history_records(), "读取学校历史")
        except AppError as exc:
            snapshot = self._read_snapshot()
            if snapshot.get("records"):
                return {"records": snapshot["records"],
                        "count": len(snapshot["records"]),
                        "snapshot": True, "snapshotAt": snapshot.get("savedAt", ""),
                        "warning": exc.message}
            raise
        seen: set[str] = set()
        records: list[dict[str, Any]] = []
        for raw in _iter_record_dicts(response.get("data")):
            item = _normalize_summary(raw)
            if not item["id"] or not _RECORD_ID.fullmatch(item["id"]) or item["id"] in seen:
                continue
            seen.add(item["id"])
            records.append(item)
        records.sort(key=lambda item: (item["sortTime"], item["id"]), reverse=True)
        try:
            self._write_snapshot(records, self._read_snapshot().get("details", {}))
        except OSError:
            pass
        return {"records": records, "count": len(records), "snapshot": False}

    def detail(self, record_id: Any) -> dict[str, Any]:
        rid = self.clean_id(record_id)
        try:
            response = self._validated(self.client.history_record(rid), "读取历史轨迹")
        except AppError as exc:
            snapshot = self._read_snapshot()
            cached = snapshot.get("details", {}).get(rid)
            if isinstance(cached, Mapping):
                return {**cached, "snapshot": True,
                        "snapshotAt": snapshot.get("savedAt", ""), "warning": exc.message}
            raise
        data = response.get("data")
        if not isinstance(data, Mapping):
            raise ProtocolError("读取历史轨迹失败：服务端未返回记录详情", code="history_failed", status=502)
        summary = _normalize_summary({**data, "id": data.get("id") or rid})
        summary["id"] = rid
        raw_points = _as_list(data.get("pointsList"))
        points: list[dict[str, Any]] = []
        invalid = 0
        fallback_ts = int(time.time())
        for raw in raw_points:
            if isinstance(raw, str) and not raw.strip():
                continue
            point = _normalize_point(raw)
            if point is None:
                invalid += 1
                continue
            if point["ts"] is None:
                point["ts"] = fallback_ts + int(point["runTime"])
            points.append(point)
        manage_list = _normalize_manage(data.get("manageList"))
        marked_count = sum(1 for item in manage_list if item["marked"] == "Y")
        repair = str(data.get("remake") or "").strip()
        result = {
            **summary,
            "points": points,
            "pointCount": len(points),
            "invalidPoints": invalid,
            "manageList": manage_list,
            "marks": marked_count or None,
            "remake": repair,
            "replayable": len(points) >= 2 and invalid == 0,
            "notReplayableReason": (
                "该记录没有可用的原始轨迹点" if len(points) < 2
                else ("该记录包含格式异常的轨迹点，无法保证原样复现" if invalid else "")
            ),
        }
        try:
            snapshot = self._read_snapshot()
            details = dict(snapshot.get("details", {}))
            details[rid] = result
            self._write_snapshot(snapshot.get("records", []), details)
        except OSError:
            pass
        return {**result, "snapshot": False}

    @staticmethod
    def replay_points(detail: Mapping[str, Any]) -> list[dict[str, str]]:
        """将已校验的原始点还原为协议字段；坐标/里程/时间/ts 全部来自原记录。"""
        payload: list[dict[str, str]] = []
        for point in detail.get("points", []):
            speed = point.get("speed")
            payload.append({
                "point": f"{point['lon']:.8f},{point['lat']:.8f}",
                "runStatus": "1",
                "speed": f"{float(speed):.2f}" if speed and speed > 0 else "5.00",
                "isFence": "Y", "isMock": False,
                "runMileage": f"{float(point['runMileage']):.4f}".rstrip("0").rstrip(".") or "0",
                "runTime": str(int(point["runTime"])) if float(point["runTime"]).is_integer()
                else str(point["runTime"]),
                "ts": str(point["ts"]),
            })
        return payload

    def require_replayable(self, record_id: Any) -> dict[str, Any]:
        detail = self.detail(record_id)
        if not detail["replayable"]:
            raise AppError(detail["notReplayableReason"] or "该记录无法复现",
                           code="history_not_replayable", status=422)
        return detail


__all__ = ["RunHistoryService"]
