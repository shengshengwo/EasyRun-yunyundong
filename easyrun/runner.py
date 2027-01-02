"""跑步协调器：任务卡缓存、唯一 RunPlan、串行后台任务和可靠状态机。"""
from __future__ import annotations

import base64
import json
import random
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import ConfigStore
from .devices import random_device
from .errors import AppError, BusyError, PlanError, ProtocolError
from .faces import (FacePhoto, compare_face_with_retry, enrollment_scope,
                    face_capture_seconds, parse_face_time, parse_random_checks)
from .models import JobStatus, RunJob, RunPlan, TrackPoint, new_id, now_iso
from .protocol.client import EasyRunClient
from .protocol.codec import finish_editions
from .run_history import RunHistoryService
from .rules import evaluate_requirements
from .track import (build_plan, build_plan_amap, build_plan_cycle, haversine_m,
                    select_required_indices, snap_waypoints_to_checkpoints,
                    validate_required_indices)

ROUTE_LABELS = {"loop": "环线", "outback": "往返", "eight": "交叉线"}


def classify_finish_message(message: str) -> bool | None:
    """服务端可能以 code=200 返回“不合格”，必须按结果文案区分真实成绩。"""
    text = str(message or "")
    if any(marker in text for marker in ("不合格", "未合格", "未达标", "不达标")):
        return False
    if "合格" in text or "达标" in text:
        return True
    return None


class RunManager:
    def __init__(self, store: ConfigStore, client: EasyRunClient, *,
                 split_delay: float = 0.8, task_ttl: float = 30.0,
                 history=None, amap=None, run_history=None, face_store=None,
                 rng=None, sleep=None, monotonic=None, face_enroll_checks: int = 30,
                 face_enroll_interval: float = 2.0) -> None:
        self.store = store
        self.client = client
        self.client.set_logger(self._log)
        self.split_delay = max(0.0, float(split_delay))
        self.task_ttl = max(0.0, float(task_ttl))
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._operation_lock = threading.RLock()
        self._task_lock = threading.Lock()
        self._plan: RunPlan | None = None
        self._job: RunJob | None = None
        self._logs: list[dict[str, Any]] = []
        self._next_log = 1
        self._task_cache = None
        self._task_cached_at = 0.0
        self._session_device = None
        self.history = history
        self.amap = amap
        self.face_store = face_store
        # 测试可注入确定性随机源、时钟与 sleep；生产默认使用系统随机源和真实时钟。
        self._rng = rng or random.SystemRandom()
        self._sleep = sleep or time.sleep
        self._clock = monotonic or time.monotonic
        self._face_enroll_checks = max(0, int(face_enroll_checks))
        self._face_enroll_interval = max(0.0, float(face_enroll_interval))
        self.run_history = run_history or RunHistoryService(client)
        self._log("[BOOT] 程序已就绪")

    def log_event(self, message: str) -> None:
        self._log(message)

    # ── 日志与状态 ────────────────────────────────────────────────
    def _log(self, message: str) -> None:
        with self._lock:
            self._logs.append({
                "index": self._next_log,
                "time": datetime.now().strftime("%H:%M:%S"),
                "message": str(message),
            })
            self._next_log += 1
            if len(self._logs) > 500:
                self._logs = self._logs[-500:]

    def logs_after(self, index: int = 0) -> tuple[list[dict[str, Any]], int]:
        try:
            after = max(0, int(index))
        except (TypeError, ValueError):
            after = 0
        with self._lock:
            items = [dict(item) for item in self._logs if item["index"] > after]
            return items, self._next_log - 1

    def public_state(self, logs_after: int = 0) -> dict[str, Any]:
        logs, next_index = self.logs_after(logs_after)
        with self._lock:
            plan = self._plan.public_dict() if self._plan else None
            job = self._job.public_dict() if self._job else None
        return {
            "plan": plan, "job": job, "logs": logs, "nextLogIndex": next_index,
            "loggedIn": self.client.logged_in,
        }

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._job is not None and self._job.status == JobStatus.RUNNING

    def available_checkpoint_count(self) -> int | None:
        with self._lock:
            task = self._task_cache
            return len(task.checkpoints) if task is not None else None

    def cached_task_rules(self):
        with self._lock:
            task = self._task_cache
            return task.rules if task is not None else None

    def cached_task(self):
        with self._lock:
            return self._task_cache

    def current_job(self) -> dict[str, Any] | None:
        """返回当前任务快照，供批量队列展示当前账号的实时进度。"""
        with self._lock:
            return self._job.public_dict() if self._job is not None else None

    def current_task(self):
        """返回当前任务快照，必要时按缓存策略刷新；不生成或冻结计划。"""
        return self._get_task()

    def _job_update(self, **fields: Any) -> None:
        with self._lock:
            if self._job is None:
                return
            for key, value in fields.items():
                setattr(self._job, key, value)
            if (self._job.status in {JobStatus.SUCCEEDED, JobStatus.UNQUALIFIED, JobStatus.FAILED}
                    and self.history is not None and self._plan is not None
                    and self._job.plan_id == self._plan.id):
                try:
                    self.history.record(self._job, self._plan, self.store.config)
                except Exception as exc:
                    self._log(f"[WARN] 本机历史记录写入失败：{exc}")
            self._condition.notify_all()

    def wait_for_job(self, job_id: str | None = None, timeout: float | None = None) -> dict[str, Any]:
        """测试/CLI 等待任务结束；Web 层不调用。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._condition:
            while True:
                if self._job is None:
                    raise PlanError("当前没有任务", code="no_job")
                if job_id is not None and self._job.id != job_id:
                    raise PlanError("任务不存在", code="no_job", status=404)
                if self._job.status != JobStatus.RUNNING:
                    return self._job.public_dict()
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("等待跑步任务超时")
                self._condition.wait(timeout=remaining)

    # ── 配置/会话变化 ────────────────────────────────────────────
    def invalidate_plan(self) -> None:
        with self._operation_lock:
            with self._lock:
                self._plan = None

    def reset_for_new_session(self, *, clear_auth: bool) -> None:
        """登录/切换账号或学校后，旧任务缓存与旧计划不能再沿用。"""
        with self._operation_lock:
            if clear_auth:
                self.client.clear_session()
            with self._lock:
                self._task_cache = None
                self._task_cached_at = 0.0
                self._plan = None
                self._session_device = None
                self._job = None
        self._log("[AUTH] 账号上下文已更新")

    def auto_random_changed(self) -> None:
        with self._operation_lock:
            with self._lock:
                self._session_device = None
                self._plan = None

    def randomize_device(self):
        with self._operation_lock:
            device = random_device(secrets.SystemRandom())
            self.store.update_device(device)
            with self._lock:
                self._session_device = device if self.store.config.auto_random_device else None
                self._plan = None
            self._log(f"[DEV] 已切换设备 {device.name}")
            return device

    # ── 任务卡与计划 ─────────────────────────────────────────────
    def _get_task(self, *, force: bool = False):
        with self._task_lock:
            now = time.monotonic()
            with self._lock:
                cached = self._task_cache
                cached_at = self._task_cached_at
            if cached is not None and not force and now - cached_at <= self.task_ttl:
                return cached
            try:
                task = self.client.task_card()
            except AppError:
                if cached is not None and not force:
                    self._log("[WARN] 刷新任务卡失败，继续使用上次任务快照")
                    return cached
                raise
            with self._lock:
                self._task_cache = task
                self._task_cached_at = now
            return task

    def ensure_plan(self, *, refresh_task: bool = False) -> RunPlan:
        """返回当前可执行计划。首次进入/上一轮结束后会按需更换一次设备。"""
        with self._operation_lock:
            config = self.store.config
            with self._lock:
                current = self._plan
                session_device = self._session_device
            picked_new_device = False
            if config.auto_random_device:
                if session_device is None:
                    session_device = random_device(secrets.SystemRandom())
                    config = self.store.update_device(session_device)
                    self._log(f"[DEV] 本轮使用 {session_device.name}")
                    picked_new_device = True
                device = session_device
            else:
                device = config.device
            task = self._get_task(force=refresh_task)
            with self._lock:
                current = self._plan
                last_job = self._job
                consumed = (last_job is not None
                            and last_job.status in {JobStatus.SUCCEEDED, JobStatus.UNQUALIFIED}
                            and last_job.plan_id == current.id) if current else False
                if (current is not None and not refresh_task and not picked_new_device
                        and not consumed
                        and current.settings == config.run and current.task.id == task.id
                        and current.task.checkpoints == task.checkpoints
                        and current.device == device):
                    return current
            custom = self._route_indices(config, task)
            plan, route_note = self._build_plan_for(config, task, device, custom)
            with self._lock:
                self._plan = plan
                self._session_device = session_device if config.auto_random_device else None
            self._log(f"[PLAN] 路线已生成：{plan.settings.dist_km:.1f} 公里 · "
                      f"{plan.total_points} 个轨迹点 · {route_note}")
            return plan

    def _route_indices(self, config, task) -> tuple[int, ...] | None:
        if not config.custom_route_indices:
            return None
        try:
            return validate_required_indices(config.custom_route_indices,
                                             len(task.checkpoints), config.run.marks)
        except PlanError as exc:
            # 任务卡换季/换校后旧的自定义选点可能失效；不阻断正常预览，回退到自动选点。
            self._log(f"[WARN] {exc.message}，本次改用自动选点")
            return None

    def _build_plan_for(self, config, task, device, custom: tuple[int, ...] | None):
        waypoints = list(config.custom_route_points)
        if config.route_source in {"local", "amap"} and waypoints:
            include_checkpoints = bool(config.custom_route_include_checkpoints)
            ordered = list(waypoints)
            if include_checkpoints:
                required = select_required_indices(len(task.checkpoints), config.run.marks)
                targets = [task.checkpoints[index] for index in required]
                ordered = list(snap_waypoints_to_checkpoints(waypoints, targets))
            if config.route_source == "local":
                cycle: list[tuple[float, float]] = []
                for point in ordered:
                    if not cycle or haversine_m(cycle[-1], point) > 0.01:
                        cycle.append(point)
                if len(cycle) < 2:
                    raise PlanError("自定义途经点过于接近，请至少保留两个不同的点",
                                    code="route_invalid", status=422)
                if haversine_m(cycle[-1], cycle[0]) > 0.5:
                    cycle.append(cycle[0])
                plan = build_plan_cycle(config.run, task, device, cycle,
                                        enforce_checkpoints=include_checkpoints)
                note = (f"本地免费选点 · {len(waypoints)} 个自定义点 · 任务打卡点自动补齐（就近吸附）"
                        if include_checkpoints else
                        f"本地纯自定义 · {len(waypoints)} 个自定义点 · 仅按手选点闭合")
            else:
                if self.amap is None:
                    raise PlanError("高德路线服务未初始化", code="amap_failed", status=502)
                cycle = self.amap.walking_cycle(ordered)
                plan = build_plan_amap(config.run, task, device, cycle,
                                       enforce_checkpoints=include_checkpoints)
                note = (f"高德地图选点 · {len(waypoints)} 个自定义点 · 任务打卡点自动补齐（就近吸附）"
                        if include_checkpoints else
                        f"高德纯自定义 · {len(waypoints)} 个自定义点 · 仅按手选点闭合")
        elif config.route_source == "amap":
            if self.amap is None:
                raise PlanError("高德路线服务未初始化", code="amap_failed", status=502)
            indices = (custom if custom is not None
                       else select_required_indices(len(task.checkpoints), config.run.marks))
            ordered = [task.checkpoints[index] for index in indices]
            cycle = self.amap.walking_cycle(ordered)
            plan = build_plan_amap(config.run, task, device, cycle,
                                   required_indices=custom)
            note = "高德步行" + (" · 自定义顺序" if custom is not None else "")
        else:
            plan = build_plan(config.run, task, device, required_indices=custom)
            note = ROUTE_LABELS.get(config.run.route, config.run.route)
            if custom is not None:
                note += " · 自定义顺序"
        return plan, note

    def apply_custom_route(self, *, source: str, route: str,
                           indices: list[int]) -> RunPlan:
        """原子保存路线方案并重新生成唯一计划；生成失败完整回滚。"""
        with self._operation_lock:
            previous = self.store.config
            task = self._get_task()
            candidate = previous.with_custom_route(source=source, route=route, indices=indices)
            if candidate.custom_route_indices:
                minimum = max(2, task.rules.min_marks or 0) if task.rules else 2
                if len(candidate.custom_route_indices) < minimum:
                    raise PlanError(f"当前任务要求至少选择 {minimum} 个打卡点",
                                    code="route_invalid", status=422)
                validate_required_indices(candidate.custom_route_indices,
                                          len(task.checkpoints), candidate.run.marks)
            self.store.replace(candidate)
            self.invalidate_plan()
            try:
                return self.ensure_plan()
            except Exception:
                self.store.replace(previous)
                self.invalidate_plan()
                raise

    def apply_amap_waypoints(self, waypoints: Any) -> RunPlan:
        return self.apply_waypoints(waypoints, source="amap", include_task_checkpoints=True)

    def apply_waypoints(self, waypoints: Any, *, source: str = "amap",
                        include_task_checkpoints: bool = True) -> RunPlan:
        """保存地图途经点并生成计划。

        默认将任务打卡点就近吸附到已选途经点；用户显式关闭时才按纯自定义闭合。
        生成失败时完整回滚到原配置与原计划。
        """
        with self._operation_lock:
            previous = self.store.config
            candidate = previous.with_waypoints(
                waypoints, source=source, include_checkpoints=include_task_checkpoints)
            self.store.replace(candidate)
            self.invalidate_plan()
            try:
                return self.ensure_plan()
            except Exception:
                self.store.replace(previous)
                self.invalidate_plan()
                raise

    # ── 执行 ─────────────────────────────────────────────────────
    def start_run(self, plan_id: str | None = None) -> RunJob:
        with self._operation_lock:
            with self._lock:
                if self._job is not None and self._job.status == JobStatus.RUNNING:
                    raise BusyError()
                previous_job = self._job
                current_plan = self._plan
            if plan_id:
                if current_plan is None or current_plan.id != plan_id:
                    raise PlanError("计划已更新或过期，请等待地图预览完成后重试",
                                    code="plan_stale")
                if previous_job is not None and previous_job.plan_id == plan_id \
                        and previous_job.status in {JobStatus.SUCCEEDED, JobStatus.UNQUALIFIED}:
                    raise PlanError("这一份计划已经执行完成，请生成新计划后再开始",
                                    code="plan_consumed")
                if current_plan.settings != self.store.config.run:
                    raise PlanError("运行参数已变化，请重新生成计划", code="plan_stale")
                if current_plan.task.id != self._get_task().id:
                    raise PlanError("任务卡已变化，请重新生成计划", code="plan_stale")
                plan = current_plan
                check = evaluate_requirements(plan.settings, self.store.config.gender,
                                              len(plan.task.checkpoints), plan.task.rules)
                if not check.passed:
                    raise PlanError("当前设置未通过达标检查：" + "；".join(check.reasons),
                                    code="requirements_not_met", status=422)
            else:
                # 直接跑：不需要先点开预览，这里同样生成并冻结唯一 RunPlan。
                config = self.store.config
                preliminary = evaluate_requirements(
                    config.run, config.gender, self.available_checkpoint_count(),
                    self.cached_task_rules())
                if not preliminary.passed:
                    raise PlanError("当前设置未通过达标检查：" + "；".join(preliminary.reasons),
                                    code="requirements_not_met", status=422)
                plan = self.ensure_plan()
                check = evaluate_requirements(plan.settings, self.store.config.gender,
                                              len(plan.task.checkpoints), plan.task.rules)
                if not check.passed:
                    raise PlanError("当前设置未通过达标检查：" + "；".join(check.reasons),
                                    code="requirements_not_met", status=422)
            if plan.task.run_face_status == "Y":
                if self.face_store is None:
                    raise PlanError("当前运行环境未启用本地人脸照片池，无法执行需要刷脸的跑区",
                                    code="face_store_unavailable", status=503)
                photos = self.face_store.list()
                if not photos:
                    raise PlanError("当前跑区需要人脸核验，请先在「人脸核验」上传至少一张照片",
                                    code="face_photo_required", status=422)
                if not any(photo.usable for photo in photos):
                    raise PlanError(
                        "本机人脸照片都不符合学校要求的 10–250 KB；请先在「人脸核验」页点击“自动压缩这些照片”",
                        code="face_photo_size_invalid", status=422)
            job = RunJob(
                id=new_id("run"), plan_id=plan.id, status=JobStatus.RUNNING,
                stage="starting", message="正在准备", total_points=plan.total_points,
                started_at=now_iso(),
            )
            with self._lock:
                self._job = job
            self._log(f"[RUN] 已开始执行：{plan.settings.dist_km:.1f} 公里 · "
                      f"预计 {plan.settings.duration_s} 秒")
            try:
                threading.Thread(target=self._execute, args=(job.id, plan),
                                 name=f"run-{job.id}", daemon=True).start()
            except Exception as exc:
                self._job_update(status=JobStatus.FAILED, stage="starting",
                                 message=f"无法启动后台任务：{exc}", error_code="thread_failed",
                                 finished_at=now_iso())
                raise PlanError(f"无法启动后台任务：{exc}", code="thread_failed", status=500) from exc
            return job

    def start_replay(self, record_id: Any) -> RunJob:
        """按学校历史记录的原轨迹创建一次新的复现任务（与普通跑步互斥）。"""
        with self._operation_lock:
            with self._lock:
                if self._job is not None and self._job.status == JobStatus.RUNNING:
                    raise BusyError()
            detail = self.run_history.require_replayable(record_id)
            source_id = detail["id"]
            job = RunJob(
                id=new_id("replay"), plan_id=f"replay:{source_id}", kind="replay",
                source_record_id=source_id, source_title=detail.get("taskName"),
                status=JobStatus.RUNNING, stage="starting", message="正在准备历史复现",
                total_points=detail["pointCount"], started_at=now_iso(),
            )
            with self._lock:
                self._job = job
            self._log(f"[REPLAY] 准备复现历史记录 · {detail['pointCount']} 个原始点")
            try:
                threading.Thread(target=self._execute_replay, args=(job.id, detail),
                                 name=f"replay-{job.id}", daemon=True).start()
            except Exception as exc:
                self._job_update(status=JobStatus.FAILED, stage="starting",
                                 message=f"无法启动复现任务：{exc}", error_code="thread_failed",
                                 finished_at=now_iso())
                raise PlanError(f"无法启动复现任务：{exc}", code="thread_failed", status=500) from exc
            return job

    def _replay_device(self, config):
        if not config.auto_random_device:
            return config.device
        with self._lock:
            current = self._session_device
        if current is None:
            current = random_device(secrets.SystemRandom())
            self.store.update_device(current)
            with self._lock:
                self._session_device = current
            self._log(f"[DEV] 本次复现使用 {current.name}")
        return current

    def _execute_replay(self, job_id: str, detail: dict[str, Any]) -> None:
        stage = "start"
        source_id = detail["id"]
        with self._lock:
            if self._job is None or self._job.id != job_id:
                return
        record_id: str | None = None
        try:
            config = self.store.config
            device = self._replay_device(config)
            task = self._get_task(force=True)
            self._job_update(stage="start", message="正在创建复现记录")
            started = self.client.run_start(
                task, device_id=device.id, device_name=device.name)
            raw_record_id = started.get("id")
            if raw_record_id is None or str(raw_record_id) == "":
                raise ProtocolError("开始复现失败：响应缺少记录 ID", code="start_failed")
            record_id = str(raw_record_id)
            record_start = str(started.get("recordStartTime") or "")
            student = str(started.get("studentId") or self.store.config.username)
            self._job_update(record_id=record_id, stage="split",
                             message="正在上传原始轨迹分段")

            raw_points = RunHistoryService.replay_points(detail)
            distance = float(detail.get("distanceKm") or config.run.dist_km)
            duration = int(detail.get("durationS") or config.run.duration_s)
            pace = float(detail.get("pace") or round(duration / 60 / distance, 2))
            cadence = int(detail.get("cadence") or config.run.cadence)
            marks = int(detail.get("marks") or config.run.marks)
            meta = {
                "crsRunRecordId": raw_record_id, "schoolId": task.school_id,
                "userName": student, "strides": config.run.strides,
                "speeds": f"{pace:.2f}", "cad": cadence,
            }
            self._log(f"[REPLAY] 开始上传历史轨迹 · {len(raw_points)} 个点 · "
                      f"{distance:.2f} 公里 / {duration} 秒")
            uploaded_total = 0
            for offset in range(0, len(raw_points), 10):
                chunk = raw_points[offset:offset + 10]
                if len(chunk) < 2:
                    self._log("[REPLAY] 末尾剩余单个轨迹点，已跳过")
                    continue
                stage = "split"
                self.client.split_points(chunk, meta, device_id=device.id,
                                         device_name=device.name)
                uploaded = min(offset + len(chunk), len(raw_points))
                uploaded_total = uploaded
                self._job_update(progress_points=uploaded_total,
                                 message=f"已上传原始轨迹 {uploaded_total}/{len(raw_points)} 点")
                self._log(f"[REPLAY] 已上传历史轨迹 {uploaded_total}/{len(raw_points)} 个点 · "
                          f"当前累计 {float(chunk[-1]['runMileage']) / 1000:.2f} 公里")
                if uploaded < len(raw_points) and self.split_delay:
                    self._sleep(self.split_delay)

            stage = "finish"
            self._job_update(stage="finish", message="正在提交复现结果")
            manage_list = list(detail.get("manageList") or [])
            if not manage_list:
                chosen = set(select_required_indices(len(task.checkpoints), marks))
                manage_list = [
                    {"point": f"{lon},{lat}", "marked": "Y" if index in chosen else "N",
                     "index": str(index) if index in chosen else ""}
                    for index, (lon, lat) in enumerate(task.checkpoints)
                ]
            sys_edition, app_edition = finish_editions(self.store.config.platform)
            finish_payload = {
                "recordMileage": f"{distance:.2f}", "recodeCadence": str(cadence),
                "recodePace": f"{pace:.2f}", "deviceName": device.name,
                "sysEdition": sys_edition, "appEdition": app_edition,
                "raIsStartPoint": "Y", "raIsEndPoint": "Y",
                "raRunArea": task.run_area, "recodeDislikes": str(marks),
                "raId": str(task.id), "raType": task.run_type,
                "id": record_id, "duration": str(duration),
                "recordStartTime": record_start, "manageList": manage_list, "remake": "0|{}",
                "extra": json.dumps(
                    {"shkScore": "0", "shkName": "{}", "devEnable": "0",
                     "rootEnable": "0", "emulatorName": ""},
                    separators=(",", ":")),
            }
            self._check_standard(finish_payload, device_id=device.id, device_name=device.name)
            finished = self.client.finish_run(
                finish_payload, device_id=device.id, device_name=device.name)
            message = str(finished.get("msg") or "复现完成")
            qualified = classify_finish_message(message)
            if qualified is False:
                self._log(f"[REPLAY] 历史复现未合格 · {message}")
                self._job_update(status=JobStatus.UNQUALIFIED, stage="result", message=message,
                                 progress_points=len(raw_points), finished_at=now_iso(),
                                 error_code="not_qualified", qualified=False)
            else:
                self._log(f"[REPLAY] 历史复现完成 · {message}")
                self._job_update(status=JobStatus.SUCCEEDED, stage="done", message=message,
                                 progress_points=len(raw_points), finished_at=now_iso(),
                                 error_code=None, qualified=qualified)
        except Exception as exc:
            if isinstance(exc, AppError):
                code, message = exc.code, exc.message
            else:
                code, message = "unexpected_error", f"复现异常：{exc}"
            self._log(f"[REPLAY] 历史复现失败 · {message}")
            self._job_update(status=JobStatus.FAILED, stage=stage, message=message,
                             error_code=code, finished_at=now_iso())
        finally:
            with self._lock:
                self._session_device = None
                self._condition.notify_all()

    # ── 刷脸执行辅助 ─────────────────────────────────────────────
    def _pick_face(self) -> tuple[FacePhoto, str]:
        if self.face_store is None:
            raise ProtocolError("本地人脸照片池不可用", code="face_store_unavailable", status=503)
        photo = self.face_store.choose(self._rng)
        loaded, payload = self.face_store.payload(photo.id)
        return loaded, payload

    @staticmethod
    def _face_status_text(status: str) -> str:
        return {
            "Y": "已录入，可以继续",
            "N": "未录入",
            "N0": "认证失败，需要重新录入",
            "N1": "审核中，暂时不能跑步",
        }.get(str(status or "").strip().upper(), "学校返回了无法识别的状态")

    def _face_precheck(self, plan: RunPlan) -> None:
        """在创建跑步记录前完成资格检查，必要时提交一次人脸录入。"""
        photo, face_b64 = self._pick_face()
        task = plan.task
        self._job_update(stage="face", message="正在检查人脸核验状态")
        self._log(f"[FACE] 跑区需要人脸核验 · 选用本地照片 #{photo.id[:8]}")
        scope = enrollment_scope(
            task.school_id or self.store.config.school_id, self.store.config.username)
        status = self.client.face_status(
            task.run_area, device_id=plan.device.id, device_name=plan.device.name)
        self._log(f"[FACE] 学校当前人脸状态：{self._face_status_text(status)}")
        if status == "Y":
            enrolled = self.face_store.enrolled_photo(scope)
            if enrolled and enrolled not in {item.id for item in self.face_store.list()}:
                raise ProtocolError(
                    "本机照片已在录入后更换，学校底照仍是之前提交的那张；请先在当前照片上点"
                    "“录入这张”重新提交，再开始跑步",
                    code="face_enrollment_stale", status=409)
            return
        if status in {"N", "N0"}:
            if not self.store.config.face_auto_enroll:
                raise ProtocolError(
                    "该账号尚未录入人脸；请在「人脸核验」手动录入，或开启“未录入时自动提交录入”",
                    code="face_enroll_required", status=422)
            self._job_update(stage="face", message="正在提交人脸录入")
            self.client.face_enroll(face_b64, device_id=plan.device.id,
                                    device_name=plan.device.name)
            self._log("[FACE] 已提交人脸录入，等待学校确认通过后再创建跑步记录")
            status = self._wait_for_face_enrollment(plan)
            if status != "Y":
                raise ProtocolError(
                    f"人脸录入已提交，但学校尚未确认通过（当前：{self._face_status_text(status)}）；"
                    "请稍后在人脸核验页确认状态为“已录入”后再开始跑步",
                    code="face_enroll_pending", status=409)
            self.face_store.mark_enrolled(scope, photo.id)
            self._log("[FACE] 学校已确认人脸录入通过，继续创建跑步记录")
            return
        if status == "N1":
            raise ProtocolError("身份认证审核中，暂停开始刷脸跑步",
                                code="face_review_pending", status=409)
        raise ProtocolError(f"服务端返回未知的人脸核验状态：{status or '空'}",
                            code="face_status_unknown", status=502)

    def _wait_for_face_enrollment(self, plan: RunPlan) -> str:
        """自动录入通常需要服务端落库/审核；未确认 Y 前绝不能先 run/start。"""
        task = plan.task
        status = "N"
        self._job_update(stage="face", message="正在等待学校确认人脸录入")
        for _ in range(self._face_enroll_checks):
            self._sleep(self._face_enroll_interval)
            status = self.client.face_status(
                task.run_area, device_id=plan.device.id, device_name=plan.device.name)
            self._log(f"[FACE] 等待学校确认录入结果：{self._face_status_text(status)}")
            if status == "Y":
                return status
            if status not in {"N", "N0", "N1"}:
                return status
        return status

    @staticmethod
    def _manage_list(plan: RunPlan) -> list[dict[str, str]]:
        marked = set(plan.required_checkpoints)
        return [
            {"point": f"{lon},{lat}", "marked": "Y" if index in marked else "N",
             "index": str(index) if index in marked else ""}
            for index, (lon, lat) in enumerate(plan.task.checkpoints)
        ]

    @staticmethod
    def _sent_mileage(point: TrackPoint) -> float:
        """与服务端实际收到的 runMileage 保持一致（4 位小数的米）。"""
        return float(f"{point.run_mileage:.4f}")

    def _finish_payload(self, plan: RunPlan, record_id: str, record_start: str,
                        manage_list: list[dict[str, str]], marked: int, *,
                        last: TrackPoint | None = None,
                        cadence: float | None = None) -> dict[str, Any]:
        """完成包；人脸失败提前结束时只按真正上报过的轨迹计算成绩字段。"""
        if last is None:
            mileage = plan.settings.dist_km
            duration = plan.settings.duration_s
            pace = plan.pace
            cadence_value = plan.average_cadence
        else:
            mileage = max(0.0, last.run_mileage / 1000.0)
            duration = max(0, last.run_time)
            pace = duration / 60.0 / mileage if mileage > 0 else plan.pace
            cadence_value = cadence if cadence is not None else plan.average_cadence
        sys_edition, app_edition = finish_editions(self.store.config.platform)
        return {
            "recordMileage": f"{mileage:.2f}",
            "recodeCadence": str(int(round(cadence_value))),
            "recodePace": f"{pace:.2f}", "deviceName": plan.device.name,
            "sysEdition": sys_edition, "appEdition": app_edition,
            "raIsStartPoint": "Y", "raIsEndPoint": "Y",
            "raRunArea": plan.task.run_area, "recodeDislikes": str(marked),
            "raId": str(plan.task.id), "raType": plan.task.run_type,
            "id": record_id, "duration": str(duration),
            "recordStartTime": record_start, "manageList": manage_list, "remake": "0|{}",
            "extra": json.dumps(
                {"shkScore": "0", "shkName": "{}", "devEnable": "0",
                 "rootEnable": "0", "emulatorName": ""},
                separators=(",", ":")),
        }

    def _check_standard(self, payload: dict[str, Any], *, device_id: str | None = None,
                        device_name: str | None = None) -> None:
        """调用 /run/isStandard；它失败只记日志，最终结果仍以 finish 为准。"""
        checker = getattr(self.client, "is_standard", None)
        if checker is None:
            return
        try:
            checker(payload, device_id=device_id, device_name=device_name)
        except Exception as exc:  # 预检接口不应阻断正式 finish
            self._log(f"[WARN] /run/isStandard 调用失败：{getattr(exc, 'message', exc)}")

    def _finish_face_failure(self, plan: RunPlan, record_id: str, record_start: str,
                             last_index: int, reason: str) -> dict[str, Any]:
        uploaded = plan.points[:last_index + 1]
        cadences = [point.cadence for point in uploaded if point.cadence > 0]
        cadence = sum(cadences) / len(cadences) if cadences else None
        payload = self._finish_payload(
            plan, record_id, record_start, self._manage_list(plan),
            len(set(plan.required_checkpoints)), last=plan.points[last_index], cadence=cadence)
        payload["appNoQualifiedReason"] = reason
        self._check_standard(payload, device_id=plan.device.id, device_name=plan.device.name)
        return self.client.finish_run(
            payload, device_id=plan.device.id, device_name=plan.device.name)

    def _upload_face_segment(self, plan: RunPlan, meta: dict[str, Any], start: int,
                             end: int, previous: dict[str, Any] | None,
                             start_epoch: int) -> None:
        """上报一段连续轨迹；previous 保证切段后包级增量字段仍然连续。"""
        points = plan.points[start:end + 1]
        payload_points = [point.to_payload(start_epoch=start_epoch) for point in points]
        chunk_meta = dict(meta)
        chunk_meta["orientationNum"] = end + 1
        cadences = [point.cadence for point in points if point.cadence > 0]
        if cadences:
            chunk_meta["runSteps"] = round(sum(cadences) / len(cadences), 2)
        self.client.split_points(
            payload_points, chunk_meta, device_id=plan.device.id,
            device_name=plan.device.name, previous=previous)
        uploaded = end + 1
        self._job_update(progress_points=uploaded,
                         message=f"已上传 {uploaded}/{plan.total_points} 个轨迹点")
        self._log(f"[SPLIT] 已上报 {uploaded}/{plan.total_points} 个轨迹点 · "
                  f"当前累计 {float(payload_points[-1]['runMileage']) / 1000:.2f} 公里")

    def _perform_face_check(self, plan: RunPlan, record_id: str, target_km: float,
                            face_time: float, due_ts: float):
        photo, face_b64 = self._pick_face()
        capture = face_capture_seconds(face_time, self._rng)
        self._job_update(stage="face",
                         message=f"正在完成人脸核验（抽查点 {target_km:g} km）")
        self._log(f"[FACE] 到达 {target_km:g} 公里抽查点 · 使用本机照片 #{photo.id[:8]} · "
                  f"等待 {capture:g} 秒后比对")
        self._sleep(capture)
        result = compare_face_with_retry(
            lambda: self.client.face_compare(
                face_b64, record_id, device_id=plan.device.id, device_name=plan.device.name),
            face_time=face_time, started_at=due_ts, clock=self._clock, sleep=self._sleep)
        if result.passed:
            outcome = "人脸核验通过"
        elif result.status == "EXPIRED":
            outcome = "识别窗口已结束，结果未采信"
        elif result.transient_exhausted:
            outcome = "学校接口异常，重试已用尽"
        else:
            outcome = "人脸核验未通过"
        detail = f"：{result.message}" if result.message else ""
        self._log(f"[FACE] {target_km:g} 公里抽查点：{outcome}（共请求 {result.attempts} 次）{detail}")
        return result

    @staticmethod
    def _record_start_epoch(record_start: str) -> int:
        """参考实现以学校 recordStartTime + 6 秒作为点位 ts 锚点。"""
        try:
            moment = datetime.strptime(str(record_start).strip(), "%Y-%m-%d %H:%M:%S")
            moment = moment.replace(tzinfo=timezone(timedelta(hours=8)))
            return int(moment.timestamp()) + 6
        except (TypeError, ValueError):
            return int(time.time()) + 6

    def _wait_until(self, started_at: float, target_seconds: float) -> None:
        """按声明用时等待到某轨迹点应出现的真实时刻。"""
        delay = float(target_seconds) - (self._clock() - started_at)
        if delay > 0:
            self._sleep(delay)

    def _execute(self, job_id: str, plan: RunPlan) -> None:
        stage = "start"
        record_id: str | None = None
        with self._lock:
            if self._job is None or self._job.id != job_id:
                return
        try:
            face_required = plan.task.run_face_status == "Y"
            if face_required:
                self._face_precheck(plan)
            self._job_update(stage="start", message="正在创建跑步记录")
            self._log("[RUN] 正在向学校创建跑步记录")
            run_started = self._clock()
            started = self.client.run_start(
                plan.task, device_id=plan.device.id, device_name=plan.device.name)
            raw_record_id = started.get("id")
            if raw_record_id is None or str(raw_record_id) == "":
                raise ProtocolError("开始跑步失败：响应缺少记录 ID", code="start_failed")
            record_id = str(raw_record_id)
            record_start = str(started.get("recordStartTime") or "")
            student = str(started.get("studentId") or self.store.config.username)
            self._job_update(record_id=record_id, stage="split", message="正在上传轨迹分段")
            start_epoch = self._record_start_epoch(record_start)
            payload_points = [point.to_payload(start_epoch=start_epoch) for point in plan.points]
            meta = {
                "crsRunRecordId": raw_record_id, "schoolId": plan.task.school_id,
                "userName": student, "strides": plan.settings.strides,
                "speeds": f"{plan.pace:.2f}", "cad": plan.settings.cadence,
            }
            if not face_required:
                if not plan.settings.quick_mode:
                    stage = "split"
                    for offset in range(0, len(payload_points), 10):
                        chunk = payload_points[offset:offset + 10]
                        chunk_meta = dict(meta)
                        cadences = [point.cadence for point in plan.points[offset:offset + len(chunk)]
                                    if point.cadence > 0]
                        if cadences:
                            chunk_meta["runSteps"] = round(sum(cadences) / len(cadences), 2)
                        uploaded = min(offset + len(chunk), len(payload_points))
                        self.client.split_points(
                            chunk, chunk_meta, device_id=plan.device.id, device_name=plan.device.name)
                        self._job_update(progress_points=uploaded,
                                         message=f"已上传 {uploaded}/{len(payload_points)} 个轨迹点")
                        self._log(f"[SPLIT] 已上报 {uploaded}/{len(payload_points)} 个轨迹点 · "
                                  f"当前累计 {float(chunk[-1]['runMileage']) / 1000:.2f} 公里")
                        if uploaded < len(payload_points) and self.split_delay:
                            self._sleep(self.split_delay)
                else:
                    self._job_update(progress_points=0, message="快速模式：跳过分段上传")
                    self._log("[RUN] 快速模式：跳过轨迹分段")
            else:
                stage = "split"
                face_time = parse_face_time(started.get("faceTime"))
                pending = list(parse_random_checks(started.get("randomList")))
                if pending:
                    window_text = f"{face_time:g} 秒" if face_time else "未限制"
                    self._log("[FACE] 本次人脸抽查点："
                              + "、".join(f"{item:g}" for item in pending)
                              + f" 公里 · 识别窗口 {window_text}")
                else:
                    self._log("[FACE] 本次没有下发人脸抽查点")
                if plan.settings.quick_mode:
                    self._log("[FACE] 快速模式已开启：刷脸任务仍会上报轨迹到抽查点，但不等待声明时长")
                if pending and face_time == 0:
                    self._log("[FACE] 学校未提供识别窗口，比对重试不会按窗口截断")
                check_index = 0
                last_uploaded = -1
                for offset in range(0, plan.total_points, 10):
                    batch_end = min(offset + 10, plan.total_points) - 1
                    cursor = offset
                    due: list[tuple[float, int]] = []
                    while (check_index < len(pending)
                           and self._sent_mileage(plan.points[batch_end])
                           >= pending[check_index] * 1000):
                        target = pending[check_index]
                        hit: int | None = None
                        if (last_uploaded >= 0
                                and self._sent_mileage(plan.points[last_uploaded])
                                >= target * 1000):
                            # 两个抽查点落在同一个采样点上：不再重复上报，但仍逐个比对。
                            hit = last_uploaded
                        else:
                            for index in range(cursor, batch_end + 1):
                                if self._sent_mileage(plan.points[index]) >= target * 1000:
                                    hit = index
                                    break
                        if hit is None:
                            raise ProtocolError(
                                f"无法定位抽查点 {target:g} km 对应的轨迹位置",
                                code="face_check_plan_error")
                        due.append((target, hit))
                        check_index += 1
                    for target, hit in due:
                        if not plan.settings.quick_mode:
                            self._wait_until(run_started, plan.points[hit].run_time)
                        if hit >= cursor:
                            previous = (plan.points[last_uploaded].to_payload(
                                start_epoch=start_epoch)
                                        if last_uploaded >= 0 else None)
                            self._upload_face_segment(
                                plan, meta, cursor, hit, previous, start_epoch)
                            cursor = hit + 1
                            last_uploaded = hit
                        due_ts = self._clock()
                        result = self._perform_face_check(
                            plan, record_id, target, face_time, due_ts)
                        if result.passed:
                            continue
                        if result.transient_exhausted:
                            # 与参考实现一致：接口异常补发用尽后不中止，交给服务端最终判定。
                            self._log(f"[FACE] 抽查点 {target:g} km 比对接口异常，"
                                      "继续跑完，最终结果以服务端为准")
                            continue
                        reason = f"人脸识别对比失败(抽查点 {target:g}km)"
                        if last_uploaded < 0:
                            raise ProtocolError(f"{reason}，且服务端尚未收到任何轨迹点",
                                                code="face_check_failed", status=409)
                        stage = "finish"
                        self._job_update(stage="finish", message=reason)
                        self._log(f"[FACE] {reason}，按已上报里程提前结束")
                        finished = self._finish_face_failure(
                            plan, record_id, record_start, last_uploaded, reason)
                        server_message = str(finished.get("msg") or "")
                        compare_detail = result.message or "学校未说明具体原因"
                        message = (f"{reason}：{compare_detail}"
                                   + (f"；学校结果：{server_message}" if server_message else ""))
                        self._log(f"[UNQUALIFIED] {message}")
                        self._job_update(
                            status=JobStatus.UNQUALIFIED, stage="result", message=message,
                            progress_points=last_uploaded + 1, finished_at=now_iso(),
                            error_code="face_check_failed", qualified=False)
                        return
                    if cursor <= batch_end:
                        if not plan.settings.quick_mode:
                            self._wait_until(run_started, plan.points[batch_end].run_time)
                        previous = (plan.points[last_uploaded].to_payload(
                            start_epoch=start_epoch)
                                    if last_uploaded >= 0 else None)
                        self._upload_face_segment(
                            plan, meta, cursor, batch_end, previous, start_epoch)
                        last_uploaded = batch_end
                    if (plan.settings.quick_mode and batch_end + 1 < plan.total_points
                            and self.split_delay):
                        self._sleep(self.split_delay)
                if check_index < len(pending):
                    missing = ", ".join(f"{item:g}" for item in pending[check_index:])
                    self._log(f"[FACE] 警告：轨迹总里程未覆盖学校抽查点 {missing} 公里，"
                              "未发起对应比对")

            stage = "finish"
            self._job_update(stage="finish", message="正在提交跑步结果")
            if plan.checkpoint_policy == "free":
                self._log("[ROUTE] 纯自定义路线：未强制经过任务打卡点，本次不将任务点标记为已打卡")
            manage_list = self._manage_list(plan)
            finish_payload = self._finish_payload(
                plan, record_id, record_start, manage_list,
                len(set(plan.required_checkpoints)))
            self._check_standard(finish_payload, device_id=plan.device.id,
                                 device_name=plan.device.name)
            finished = self.client.finish_run(
                finish_payload, device_id=plan.device.id, device_name=plan.device.name)
            message = str(finished.get("msg") or "跑步完成")
            qualified = classify_finish_message(message)
            if qualified is False:
                self._log(f"[UNQUALIFIED] 本次未合格 · 平均配速 {plan.pace:.2f} · {message}")
                self._job_update(status=JobStatus.UNQUALIFIED, stage="result", message=message,
                                 progress_points=plan.total_points, finished_at=now_iso(),
                                 error_code="not_qualified", qualified=False)
            else:
                self._log(f"[DONE] 跑步完成 · 平均配速 {plan.pace:.2f} · {message}")
                self._job_update(status=JobStatus.SUCCEEDED, stage="done", message=message,
                                 progress_points=plan.total_points, finished_at=now_iso(),
                                 error_code=None, qualified=qualified)
        except Exception as exc:
            if isinstance(exc, AppError):
                code, message = exc.code, exc.message
            else:
                code, message = "unexpected_error", f"执行异常：{exc}"
            self._log(f"[FAIL] 执行未完成：{message}")
            self._job_update(status=JobStatus.FAILED, stage=stage, message=message,
                             error_code=code, finished_at=now_iso())
        finally:
            with self._lock:
                self._session_device = None  # 下一轮（含下一份计划）重新选一次设备
                self._condition.notify_all()
