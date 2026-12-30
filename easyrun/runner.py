"""跑步协调器：任务卡缓存、唯一 RunPlan、串行后台任务和可靠状态机。"""
from __future__ import annotations

import secrets
import threading
import time
from datetime import datetime
from typing import Any

from .config import ConfigStore
from .devices import random_device
from .errors import AppError, BusyError, PlanError, ProtocolError
from .models import JobStatus, RunJob, RunPlan, new_id, now_iso
from .protocol.client import EasyRunClient
from .run_history import RunHistoryService
from .rules import evaluate_requirements
from .track import (build_plan, build_plan_amap, build_plan_cycle, haversine_m, select_required_indices,
                    validate_required_indices)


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
                 history=None, amap=None, run_history=None) -> None:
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
        self.run_history = run_history or RunHistoryService(client)
        self._log("[BOOT] 新版内核已就绪")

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
            self._log(f"[PLAN] {plan.id} · {plan.settings.dist_km:.1f} km · "
                      f"{plan.total_points} 点 · {route_note}")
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
                for index in required:
                    checkpoint = task.checkpoints[index]
                    if min(haversine_m(checkpoint, point) for point in waypoints) > 8.0:
                        if all(haversine_m(checkpoint, point) > 0.5 for point in ordered):
                            ordered.append(checkpoint)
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
                note = (f"本地免费选点 · {len(waypoints)} 个自定义点 · 任务打卡点自动补齐"
                        if include_checkpoints else
                        f"本地纯自定义 · {len(waypoints)} 个自定义点 · 仅按手选点闭合")
            else:
                if self.amap is None:
                    raise PlanError("高德路线服务未初始化", code="amap_failed", status=502)
                cycle = self.amap.walking_cycle(ordered)
                plan = build_plan_amap(config.run, task, device, cycle,
                                       enforce_checkpoints=include_checkpoints)
                note = (f"高德地图选点 · {len(waypoints)} 个自定义点 · 任务打卡点自动补齐"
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
            note = config.run.route + (" · 自定义顺序" if custom is not None else "")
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
        return self.apply_waypoints(waypoints, source="amap", include_task_checkpoints=False)

    def apply_waypoints(self, waypoints: Any, *, source: str = "amap",
                        include_task_checkpoints: bool = False) -> RunPlan:
        """保存地图途经点并生成计划。

        默认只按手选途经点闭合（纯自定义）；显式开启自动补齐时才接入任务打卡点。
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
            job = RunJob(
                id=new_id("run"), plan_id=plan.id, status=JobStatus.RUNNING,
                stage="starting", message="正在准备", total_points=plan.total_points,
                started_at=now_iso(),
            )
            with self._lock:
                self._job = job
            self._log(f"[RUN] {job.id} 使用计划 {plan.id}")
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
            self._log(f"[REPLAY] 准备复现来源记录 {source_id} · {detail['pointCount']} 个原始点")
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
            self._log(f"[REPLAY] 来源 {source_id} → 新记录 {record_id} · 原始轨迹 "
                      f"{len(raw_points)} 点 · {distance:.2f} km / {duration}s")
            uploaded_total = 0
            for offset in range(0, len(raw_points), 10):
                chunk = raw_points[offset:offset + 10]
                if len(chunk) < 2:
                    self._log(f"[REPLAY] 末尾单点不单独上传（第 {offset + 1} 点）")
                    continue
                stage = "split"
                self.client.split_points(chunk, meta, device_id=device.id,
                                         device_name=device.name)
                uploaded = min(offset + len(chunk), len(raw_points))
                uploaded_total = uploaded
                self._job_update(progress_points=uploaded_total,
                                 message=f"已上传原始轨迹 {uploaded_total}/{len(raw_points)} 点")
                self._log(f"[REPLAY] 分段 {uploaded_total}/{len(raw_points)} · "
                          f"{chunk[-1]['runMileage']} m")
                if uploaded < len(raw_points) and self.split_delay:
                    time.sleep(self.split_delay)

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
            finish_payload = {
                "recordMileage": f"{distance:.2f}", "recodeCadence": str(cadence),
                "recodePace": f"{pace:.2f}", "deviceName": device.name,
                "sysEdition": "26.6", "appEdition": "3.6.6",
                "raIsStartPoint": "Y", "raIsEndPoint": "Y",
                "raRunArea": task.run_area, "recodeDislikes": str(marks),
                "raId": str(task.id), "raType": task.run_type,
                "id": record_id, "duration": str(duration),
                "recordStartTime": record_start, "manageList": manage_list, "remake": "1",
            }
            finished = self.client.finish_run(
                finish_payload, device_id=device.id, device_name=device.name)
            message = str(finished.get("msg") or "复现完成")
            qualified = classify_finish_message(message)
            if qualified is False:
                self._log(f"[REPLAY] 来源 {source_id} → record={record_id} 本次结果未合格 · {message}")
                self._job_update(status=JobStatus.UNQUALIFIED, stage="result", message=message,
                                 progress_points=len(raw_points), finished_at=now_iso(),
                                 error_code="not_qualified", qualified=False)
            else:
                self._log(f"[REPLAY] 来源 {source_id} → record={record_id} 完成 · {message}")
                self._job_update(status=JobStatus.SUCCEEDED, stage="done", message=message,
                                 progress_points=len(raw_points), finished_at=now_iso(),
                                 error_code=None, qualified=qualified)
        except Exception as exc:
            if isinstance(exc, AppError):
                code, message = exc.code, exc.message
            else:
                code, message = "unexpected_error", f"复现异常：{exc}"
            self._log(f"[REPLAY] 来源 {source_id} 失败 · {message}")
            self._job_update(status=JobStatus.FAILED, stage=stage, message=message,
                             error_code=code, finished_at=now_iso())
        finally:
            with self._lock:
                self._session_device = None
                self._condition.notify_all()

    def _execute(self, job_id: str, plan: RunPlan) -> None:
        stage = "start"
        record_id: str | None = None
        with self._lock:
            if self._job is None or self._job.id != job_id:
                return
        try:
            self._job_update(stage="start", message="正在创建跑步记录")
            self._log("[RUN] 开始跑步…")
            started = self.client.run_start(
                plan.task, device_id=plan.device.id, device_name=plan.device.name)
            raw_record_id = started.get("id")
            if raw_record_id is None or str(raw_record_id) == "":
                raise ProtocolError("开始跑步失败：响应缺少记录 ID", code="start_failed")
            record_id = str(raw_record_id)
            record_start = str(started.get("recordStartTime") or "")
            student = str(started.get("studentId") or self.store.config.username)
            self._job_update(record_id=record_id, stage="split", message="正在上传轨迹分段")
            payload_points = [point.to_payload() for point in plan.points]
            meta = {
                "crsRunRecordId": raw_record_id, "schoolId": plan.task.school_id,
                "userName": student, "strides": plan.settings.strides,
                "speeds": f"{plan.pace:.2f}", "cad": plan.settings.cadence,
            }
            if not plan.settings.quick_mode:
                stage = "split"
                for offset in range(0, len(payload_points), 10):
                    chunk = payload_points[offset:offset + 10]
                    chunk_meta = dict(meta)
                    cadences = [point.cadence for point in plan.points[offset:offset + len(chunk)]
                                if point.cadence > 0]
                    if cadences:
                        chunk_meta["runSteps"] = round(sum(cadences) / len(cadences), 2)
                    self.client.split_points(
                        chunk, chunk_meta, device_id=plan.device.id, device_name=plan.device.name)
                    uploaded = min(offset + len(chunk), len(payload_points))
                    self._job_update(progress_points=uploaded,
                                     message=f"已上传 {uploaded}/{len(payload_points)} 个轨迹点")
                    self._log(f"[SPLIT] {uploaded}/{len(payload_points)} · "
                              f"{chunk[-1]['runMileage']} m")
                    if uploaded < len(payload_points) and self.split_delay:
                        time.sleep(self.split_delay)
            else:
                self._job_update(progress_points=0, message="快速模式：跳过分段上传")
                self._log("[RUN] 快速模式，跳过分段上传")

            stage = "finish"
            self._job_update(stage="finish", message="正在提交跑步结果")
            marked = set(plan.required_checkpoints)
            if plan.checkpoint_policy == "free":
                self._log("[ROUTE] 纯自定义路线：未强制经过任务打卡点，本次不将任务点标记为已打卡")
            manage_list = [
                {"point": f"{lon},{lat}", "marked": "Y" if index in marked else "N",
                 "index": str(index) if index in marked else ""}
                for index, (lon, lat) in enumerate(plan.task.checkpoints)
            ]
            finish_payload = {
                "recordMileage": f"{plan.settings.dist_km:.2f}",
                "recodeCadence": str(int(round(plan.average_cadence))),
                "recodePace": f"{plan.pace:.2f}", "deviceName": plan.device.name,
                "sysEdition": "26.6", "appEdition": "3.6.6",
                "raIsStartPoint": "Y", "raIsEndPoint": "Y",
                "raRunArea": plan.task.run_area, "recodeDislikes": str(len(marked)),
                "raId": str(plan.task.id), "raType": plan.task.run_type,
                "id": record_id, "duration": str(plan.settings.duration_s),
                "recordStartTime": record_start, "manageList": manage_list, "remake": "1",
            }
            finished = self.client.finish_run(
                finish_payload, device_id=plan.device.id, device_name=plan.device.name)
            message = str(finished.get("msg") or "跑步完成")
            qualified = classify_finish_message(message)
            if qualified is False:
                self._log(f"[UNQUALIFIED] record={record_id} pace={plan.pace:.2f} · {message}")
                self._job_update(status=JobStatus.UNQUALIFIED, stage="result", message=message,
                                 progress_points=plan.total_points, finished_at=now_iso(),
                                 error_code="not_qualified", qualified=False)
            else:
                self._log(f"[DONE] record={record_id} pace={plan.pace:.2f} · {message}")
                self._job_update(status=JobStatus.SUCCEEDED, stage="done", message=message,
                                 progress_points=plan.total_points, finished_at=now_iso(),
                                 error_code=None, qualified=qualified)
        except Exception as exc:
            if isinstance(exc, AppError):
                code, message = exc.code, exc.message
            else:
                code, message = "unexpected_error", f"执行异常：{exc}"
            self._log(f"[FAIL] {stage} · {message}")
            self._job_update(status=JobStatus.FAILED, stage=stage, message=message,
                             error_code=code, finished_at=now_iso())
        finally:
            with self._lock:
                self._session_device = None  # 下一轮（含下一份计划）重新选一次设备
                self._condition.notify_all()
