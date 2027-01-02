"""EasyRun 协议客户端：只负责网络、鉴权会话和协议字段，不保存配置、不生成轨迹。"""
from __future__ import annotations

import hashlib
import json
import random
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable, Mapping, Sequence

from ..config import AppConfig
from ..errors import AuthError, PlanError, ProtocolError
from ..models import TaskCard, TaskRules
from ..schools import endpoint_candidates
from .codec import (APPSECRET, APP_VERSION, DEFAULT_MAPI_URL, build_envelope, decode_response,
                    platform_identity)

Logger = Callable[[str], None]
ConfigProvider = Callable[[], AppConfig]


def _message(response: Any, default: str) -> str:
    if isinstance(response, Mapping):
        return str(response.get("msg") or response.get("message") or default)
    return default


def _code(response: Any) -> int | None:
    if not isinstance(response, Mapping):
        return None
    try:
        return int(response.get("code"))
    except (TypeError, ValueError):
        return None


def _optional_float(value: Any) -> float | None:
    if value in (None, "", "0", 0, "-", "--"):
        return None
    try:
        number = float(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def _clock_text(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) < 2 or len(parts) > 3 or not all(part.isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{hour:02d}:{minute:02d}"


class EasyRunClient:
    def __init__(self, config_provider: ConfigProvider, *, log: Logger | None = None,
                 opener: Callable[..., Any] | None = None, timeout: float = 20.0) -> None:
        self._config_provider = config_provider
        self._log = log or (lambda _message: None)
        self._open = opener or urllib.request.urlopen
        self._timeout = timeout
        self._token = ""
        self._auth_lock = threading.RLock()

    @property
    def logged_in(self) -> bool:
        return bool(self._token)

    def set_logger(self, log: Logger) -> None:
        self._log = log

    def clear_session(self) -> None:
        with self._auth_lock:
            self._token = ""

    def login(self, username: str, password: str) -> bool:
        """账号密码登录。服务端会话凭证只保存在本实例内存。"""
        username = str(username or "").strip()
        password = str(password or "")
        if not username or not password:
            raise AuthError("账号和密码不能为空")
        config = self._config_provider()
        payload = {"userName": username, "password": password,
                   "schoolId": str(config.school_id), "type": "1"}
        with self._auth_lock:
            try:
                response = self._call("/login/appLogin", payload, auth=False)
            except ProtocolError as exc:
                raise AuthError(f"登录失败：{exc.message}") from exc
            if _code(response) == 200 and isinstance(response.get("data"), Mapping):
                token = response["data"].get("token")
                if token:
                    self._token = str(token)
                    self._log("[AUTH] 账号密码登录成功")
                    return True
            raise AuthError(f"登录失败：{_message(response, '账号或密码错误')}")

    def ensure_login(self) -> None:
        if self._token:
            return
        with self._auth_lock:
            if self._token:
                return
            config = self._config_provider()
            if not config.username or not config.password:
                raise AuthError("尚未配置可用的账号和密码")
            self.login(config.username, config.password)

    def _call(self, path: str, payload: Any = "", *, base: str | None = None,
              gzip_body: bool = False, auth: bool = True, timeout: float | None = None,
              device_id: str | None = None, device_name: str | None = None) -> Any:
        if auth:
            self.ensure_login()
        config = self._config_provider()
        raw_base = base or config.school_url or DEFAULT_MAPI_URL
        candidates = ((raw_base.rstrip("/") + "/",) if base else endpoint_candidates(raw_base))
        if not candidates:
            raise ProtocolError("学校接口地址未配置", code="bad_endpoint")
        now = str(int(time.time()))
        request_uuid = str(uuid.uuid4()).upper()
        sign_source = (f"platform={config.platform}&utc={now}&uuid={request_uuid}"
                       f"&appsecret={APPSECRET}")
        sign = hashlib.md5(sign_source.encode("utf-8")).hexdigest()
        sys_version, user_agent = platform_identity(config.platform)
        headers = {
            "deviceid": device_id or config.deviceid,
            "user-agent": user_agent,
            "sysversion": sys_version,
            "content-type": "application/json",
            "version": APP_VERSION,
            "isapp": "app",
            "token": self._token if auth else "",
            "accept-encoding": "gzip, deflate",
            "accept": "*/*",
            "devicename": device_name or config.devicename,
            "platform": config.platform,
            "uuid": request_uuid,
            "sign": sign,
            "utc": now,
        }
        data = json.dumps(build_envelope(payload, gzip_body=gzip_body),
                          separators=(",", ":")).encode("utf-8")
        self._log(f"[NET] → {path}")
        last_problem = ""
        for index, candidate in enumerate(candidates):
            url = candidate.rstrip("/") + "/" + path.lstrip("/")
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            http_status = 200
            try:
                with self._open(request, timeout=timeout or self._timeout) as response:
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                http_status = exc.code
                if auth and exc.code == 401:
                    self.clear_session()
                raw = exc.read() if exc.fp else b""
                exc.close()
            except Exception as exc:
                raise ProtocolError(f"网络请求失败：{exc}", code="network_error") from exc
            response = decode_response(raw) if raw else {"code": -http_status, "msg": "空响应"}
            has_more = index + 1 < len(candidates)
            if not isinstance(response, (dict, list)):
                last_problem = "服务端响应格式异常"
                if has_more and http_status in (404, 405):
                    continue
                raise ProtocolError(last_problem, code="bad_response")
            code = _code(response)
            if has_more and (http_status in (404, 405) or
                             (http_status >= 400 and code in (404, 405))):
                last_problem = _message(response, f"HTTP {http_status}")
                continue
            shown = json.dumps(response, ensure_ascii=False)
            shown = re.sub(r'("token"\s*:\s*")[^"]*(")', r"\1***\2", shown)
            self._log(f"[NET] ← {shown[:180]}")
            return response
        raise ProtocolError(f"接口地址不可用：{last_problem or '未知错误'}", code="bad_endpoint")

    def task_card(self) -> TaskCard:
        config = self._config_provider()
        response = self._call("/run/getHomeRunInfo")
        if _code(response) != 200 or not isinstance(response.get("data"), Mapping):
            raise ProtocolError(f"获取任务卡失败：{_message(response, '服务端未返回任务')}",
                                code="task_failed", status=502)
        data = response["data"]
        tasks = data.get("cralist") or []
        if not isinstance(tasks, list) or not tasks or not isinstance(tasks[0], Mapping):
            raise PlanError("当前没有可用的跑步任务", code="no_task", status=409)
        task = tasks[0]
        raw_points = task.get("points") or ""
        pieces = raw_points.split("|") if isinstance(raw_points, str) else list(raw_points)
        checkpoints: list[tuple[float, float]] = []
        for piece in pieces:
            if not str(piece).strip():
                continue
            try:
                lon, lat = [float(part.strip()) for part in str(piece).split(",", 1)]
            except (TypeError, ValueError, IndexError):
                raise ProtocolError("任务卡打卡点格式异常", code="bad_response") from None
            checkpoints.append((lon, lat))
        if not checkpoints:
            raise PlanError("任务卡没有可用的打卡点", code="checkpoint_error", status=409)
        task_id = task.get("id")
        if task_id is None:
            raise ProtocolError("任务卡缺少任务 ID", code="bad_response")
        min_cadence = _optional_float(task.get("raCadenceMin"))
        max_cadence = _optional_float(task.get("raCadenceMax"))
        min_marks = _optional_float(task.get("raMinDislikes"))
        rules = TaskRules(
            min_distance_km=_optional_float(task.get("raSingleMileageMin")),
            max_distance_km=_optional_float(task.get("raSingleMileageMax")),
            min_pace=_optional_float(task.get("raPaceMin")),
            max_pace=_optional_float(task.get("raPaceMax")),
            min_cadence=int(min_cadence) if min_cadence else None,
            max_cadence=int(max_cadence) if max_cadence else None,
            min_marks=int(min_marks) if min_marks else None,
            day_start=_clock_text(task.get("dayStartTime")),
            day_end=_clock_text(task.get("dayEndTime")),
            morning_start=_clock_text(task.get("morningStartTime")),
            morning_end=_clock_text(task.get("morningEndTime")),
            # 实测 isMorning 只是学校的晨跑统计标记，不是本次跑步的时段门槛。
            morning_required=False,
        )
        return TaskCard(
            id=str(task_id), name=str(task.get("raName") or "跑步任务"),
            run_type=str(task.get("raType") or ""), run_area=str(task.get("raRunArea") or ""),
            school_id=str(task.get("schoolId") or config.school_id),
            checkpoints=tuple(checkpoints),
            # 这些是学校任务周期的累计/目标值；dayKm 是单日计入上限，不是今日已跑。
            period_km=str(data.get("distance") or "0"),
            qualified_count=str(data.get("qualifiedCount") or "0"),
            target_count=str(data.get("raTargetNum") or "--"),
            target_km=str(data.get("totalMileage") or task.get("raMileageNum") or "--"),
            day_limit_km=str(task.get("dayKm") or "--"),
            run_face_status=str(task.get("runFaceStatus") or "").strip().upper(),
            rules=rules,
            raw=task,
        )

    def run_start(self, task: TaskCard, *, device_id: str | None = None,
                  device_name: str | None = None) -> Mapping[str, Any]:
        payload = {"raRunArea": task.run_area, "raType": task.run_type, "raId": task.id}
        response = self._call("/run/start", payload, device_id=device_id, device_name=device_name)
        if _code(response) != 200 or not isinstance(response.get("data"), Mapping):
            raise ProtocolError(f"开始跑步失败：{_message(response, '服务端拒绝')}",
                                code="start_failed", status=502)
        return response["data"]

    # ── 刷脸跑：状态、录入与跑中抽查比对 ─────────────────────────────
    def face_status(self, run_area: str, *, device_id: str | None = None,
                    device_name: str | None = None) -> str:
        response = self._call("/run/getRlStatus", {"raRunArea": str(run_area)},
                              device_id=device_id, device_name=device_name)
        if _code(response) != 200 or not isinstance(response.get("data"), Mapping):
            raise ProtocolError(f"获取人脸核验状态失败：{_message(response, '服务端未返回状态')}",
                                code="face_status_failed", status=502)
        raw = response["data"].get("runFaceStudentStatus")
        if raw is None or str(raw).strip() == "":
            raise ProtocolError("人脸核验状态缺失", code="bad_response")
        return str(raw).strip().upper()

    def face_enroll(self, face_base64: str, *, device_id: str | None = None,
                    device_name: str | None = None) -> Mapping[str, Any]:
        if not face_base64:
            raise ValueError("face_base64 must not be empty")
        response = self._call("/run/appFace/runFaceInfo",
                              {"faceBaseData": face_base64},
                              device_id=device_id, device_name=device_name)
        if _code(response) != 200:
            raise ProtocolError(f"提交人脸录入失败：{_message(response, '服务端拒绝')}",
                                code="face_enroll_failed", status=502)
        return response

    def face_compare(self, face_base64: str, record_id: str, *, device_id: str | None = None,
                     device_name: str | None = None) -> Any:
        if not face_base64 or not record_id:
            raise ValueError("face_base64 and record_id must not be empty")
        return self._call("/run/appFace/runFaceInfoComparison",
                          {"faceBaseData": face_base64, "recordId": str(record_id)},
                          device_id=device_id, device_name=device_name)

    def split_points(self, points: Sequence[Mapping[str, Any]], meta: Mapping[str, Any], *,
                     device_id: str | None = None,
                     device_name: str | None = None,
                     previous: Mapping[str, Any] | None = None) -> Mapping[str, Any]:
        if not points:
            raise ValueError("points must not be empty")
        strides = float(meta.get("strides") or 0.8)
        cadence = float(meta.get("cad", 170))
        baseline = points[0] if previous is None else previous
        mileage = float(points[-1]["runMileage"]) - float(baseline["runMileage"])
        elapsed = float(points[-1]["runTime"]) - float(baseline["runTime"])
        if mileage <= 0 or elapsed <= 0:
            raise ValueError("split segment must advance mileage and elapsed time")
        if meta.get("runSteps") is not None:
            try:
                run_steps = round(float(meta["runSteps"]), 2)
            except (TypeError, ValueError):
                run_steps = random.uniform(cadence, cadence + 8)
        else:
            # 历史复现或旧调用未提供逐段步频时保持原有行为。
            run_steps = random.uniform(cadence, cadence + 8)
        payload = {
            "StepNumber": int(mileage / strides), "a": 0, "b": None, "c": None,
            "mileage": mileage, "orientationNum": int(meta.get("orientationNum") or 0),
            "runSteps": run_steps, "cardPointList": list(points),
            "simulateNum": 0, "time": elapsed, "crsRunRecordId": meta["crsRunRecordId"],
            "speeds": meta.get("speeds", "5.50"), "schoolId": meta.get("schoolId", 100),
            "strides": strides, "userName": meta.get("userName", ""),
        }
        response = self._call("/run/splitPointCheating", payload, gzip_body=True,
                              device_id=device_id, device_name=device_name)
        if _code(response) != 200:
            raise ProtocolError(f"分段上传失败：{_message(response, '服务端拒绝')}",
                                code="split_failed", status=502)
        return response

    def finish_run(self, payload: Mapping[str, Any], *, device_id: str | None = None,
                   device_name: str | None = None) -> Mapping[str, Any]:
        response = self._call("/run/finish", payload, device_id=device_id, device_name=device_name)
        if _code(response) != 200:
            raise ProtocolError(f"结束上传失败：{_message(response, '服务端拒绝')}",
                                code="finish_failed", status=502)
        return response

    def is_standard(self, payload: Mapping[str, Any], *, device_id: str | None = None,
                    device_name: str | None = None) -> Mapping[str, Any]:
        """与参考客户端一致：finish 前用同一份 payload 调一次校验接口。

        该接口的返回不作为最终成绩依据；最终结果仍以 /run/finish 的 msg 为准。
        """
        return self._call("/run/isStandard", payload, device_id=device_id,
                          device_name=device_name)

    # ── 学校历史记录（只读取；复现由 RunManager 统一占用执行槽位） ──────────
    def _history_table(self) -> str:
        school_id = str(self._config_provider().school_id or "").strip()
        if not re.fullmatch(r"[0-9]{1,12}", school_id):
            raise ProtocolError("学校编号格式异常，无法读取历史记录", code="history_failed")
        return f"crs_run_record{school_id}"

    def history_records(self) -> Any:
        return self._call("/run/crsReocordInfoList", {"tableName": self._history_table()})

    def history_record(self, record_id: str) -> Any:
        return self._call("/run/crsReocordInfo", {"id": str(record_id), "tableName": self._history_table()})
