"""应用内定时调度：按星期、固定时刻或时间范围触发，可跑自规划路线或复现历史成绩。

借鉴参考控制的“先预约再启动、状态落盘、未确认就暂停”原则：
- 下次执行时刻与最近一次触发写入 data/scheduler.json，重启不会在同一计划内重复补跑；
- 时间范围只在允许的起始星期内随机选一个时刻，并只触发一次；
- 错过容错时间、或上次启动结果未确认时不抢跑，明确显示原因；
- 历史复现任务绑定保存时的账号与学校，不能随账号切换悄悄转移。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import tempfile
import threading
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig, ConfigStore
from .errors import AppError, BusyError
from .history import HistoryStore
from .runner import RunManager

STATE_VERSION = 1
MISSED_GRACE_FLOOR = 90.0


def _empty_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION, "configKey": "", "nextEpoch": None, "pending": False,
        "lastResult": "待命", "lastAttempt": None, "lastMessage": "", "lastJobId": None,
        "lastHistoryId": None,
    }


class SchedulerService:
    def __init__(self, store: ConfigStore, manager: RunManager, history: HistoryStore,
                 batch=None, *, clock: Callable[[], datetime] = datetime.now,
                 tick_interval: float = 15.0, state_path: str | Path | None = None,
                 rng: Any = None) -> None:
        self.store, self.manager, self.history = store, manager, history
        self.batch = batch
        self.clock = clock
        self.tick_interval = max(1.0, float(tick_interval))
        self.state_path = Path(state_path) if state_path is not None else None
        self._rng = rng or random.SystemRandom()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._state = _empty_state()
        self._state_error = ""
        self._load_state()
        if not self._state_error:
            with self._lock:
                self._reconcile_after_load()
        elif self.manager is not None:
            self.manager.log_event(f"[SCHED] {self._state_error}")

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.wait(self.tick_interval):
            try:
                self.tick(self.clock())
            except Exception as exc:
                self.manager.log_event(f"[SCHED] 调度异常：{exc}")

    # ── 配置、时间与持久化 ─────────────────────────────────────────
    @staticmethod
    def _config_key(config: AppConfig) -> str:
        raw = {
            "enabled": config.schedule_enabled, "time": config.schedule_time,
            "windowEnd": config.schedule_window_end, "days": config.schedule_days,
            "mode": config.schedule_mode, "historyId": config.schedule_history_id,
            "historyOwner": config.schedule_history_owner,
        }
        return hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":"))
                              .encode("utf-8")).hexdigest()

    @staticmethod
    def _parse_hm(value: str) -> tuple[int, int]:
        hour, minute = (int(part) for part in value.split(":"))
        return hour, minute

    @staticmethod
    def _window_for_day(day, config: AppConfig) -> tuple[datetime, datetime]:
        sh, sm = SchedulerService._parse_hm(config.schedule_time)
        eh, em = SchedulerService._parse_hm(config.schedule_window_end or config.schedule_time)
        start = datetime.combine(day, dt_time(sh, sm))
        end = datetime.combine(day, dt_time(eh, em))
        if config.schedule_window_end and end < start:
            end += timedelta(days=1)
        return start, end

    def _grace(self) -> float:
        return max(MISSED_GRACE_FLOOR, self.tick_interval * 3.0 + 30.0)

    def _compute_next_epoch(self, config: AppConfig, now_epoch: float, *,
                            advance: bool = False) -> int | None:
        """从当前时刻向后找最近一次允许的机会；绝不把已过时刻当补跑。"""
        now = datetime.fromtimestamp(now_epoch)
        allowed = {int(part) for part in config.schedule_days.split(",") if part.isdigit()}
        if not allowed:
            return None
        if not config.schedule_window_end:
            for offset in range(0, 9):
                day = now.date() + timedelta(days=offset)
                if day.isoweekday() not in allowed:
                    continue
                start, _end = self._window_for_day(day, config)
                if start.timestamp() > now_epoch + 0.001:
                    return int(start.timestamp())
            return None
        best: int | None = None
        # 跨午夜的窗口从前一天开始，因此也要检查昨天这个起始运行日。
        for offset in range(-1, 10):
            day = now.date() + timedelta(days=offset)
            if day.isoweekday() not in allowed:
                continue
            start, end = self._window_for_day(day, config)
            start_epoch, end_epoch = start.timestamp(), end.timestamp()
            if advance and start_epoch <= now_epoch:
                # 刚在窗口内触发/跳过/失败：只能排到下一个起始日，不能在同一窗口再中一次。
                continue
            if now_epoch >= end_epoch:
                continue
            earliest = max(start_epoch, now_epoch + 2.0)
            latest = end_epoch - 1.0
            if latest < earliest:
                continue
            chosen = int(earliest) + self._rng.randint(0, int(latest - int(earliest)))
            if best is None or chosen < best:
                best = chosen
        return best

    def _format_epoch(self, epoch: float | None, config: AppConfig) -> str | None:
        if epoch is None:
            return None
        moment = datetime.fromtimestamp(float(epoch))
        pattern = "%Y-%m-%d %H:%M:%S" if config.schedule_window_end else "%Y-%m-%d %H:%M"
        return moment.strftime(pattern)

    def _load_state(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text("utf-8"))
            if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
                raise ValueError("版本或结构无效")
            pending = raw.get("pending", False)
            if not isinstance(pending, bool):
                raise ValueError("启动确认状态无效")
            next_epoch = raw.get("nextEpoch")
            if next_epoch is not None:
                if isinstance(next_epoch, bool):
                    raise ValueError("下次执行时间无效")
                next_epoch = float(next_epoch)
                if not math.isfinite(next_epoch) or next_epoch <= 0:
                    raise ValueError("下次执行时间无效")
            loaded = _empty_state()
            for key in ("configKey", "lastResult", "lastMessage"):
                value = raw.get(key, loaded[key])
                if not isinstance(value, str):
                    raise ValueError(f"{key} 无效")
                loaded[key] = value
            for key in ("lastAttempt", "lastJobId", "lastHistoryId"):
                value = raw.get(key)
                if value is not None and not isinstance(value, str):
                    raise ValueError(f"{key} 无效")
                loaded[key] = value
            loaded["pending"] = pending
            loaded["nextEpoch"] = next_epoch
            self._state = loaded
        except (OSError, ValueError, TypeError) as exc:
            self._state_error = (
                "定时状态文件损坏或无法读取，自动触发已暂停。请核对 data/scheduler.json；"
                "可重新保存定时设置来恢复调度。原因：" + str(exc))

    def _write_state(self) -> None:
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=self.state_path.name + ".", suffix=".tmp",
                                         dir=str(self.state_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(self._state, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.state_path)
        except Exception:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise

    def _pause_with_error(self, message: str) -> None:
        self._state_error = message
        self.manager.log_event(f"[SCHED] {message}")

    def _reconcile_after_load(self) -> None:
        config = self.store.config
        now_epoch = self.clock().timestamp()
        if self._state.get("pending"):
            self._pause_with_error(
                "上次定时启动结果未确认，调度已暂停。请先核对本机运行记录，再到定时页面重新保存计划恢复。")
            return
        key = self._config_key(config)
        if not config.schedule_enabled:
            self._state["configKey"] = key
            self._state["nextEpoch"] = None
            try:
                self._write_state()
            except OSError as exc:
                self._pause_with_error(f"定时状态无法保存，自动触发已暂停：{exc}")
            return
        if self._state.get("configKey") != key or self._state.get("nextEpoch") is None:
            self._state["configKey"] = key
            self._state["nextEpoch"] = self._compute_next_epoch(config, now_epoch, advance=True)
            try:
                self._write_state()
            except OSError as exc:
                self._pause_with_error(f"定时状态无法保存，自动触发已暂停：{exc}")
            return
        epoch = float(self._state["nextEpoch"])
        if now_epoch > epoch + self._grace():
            self._state["lastResult"] = "missed"
            self._state["lastAttempt"] = self._format_epoch(epoch, config)
            self._state["lastMessage"] = "程序在计划时刻未运行或休眠超过容错时间，本次已跳过且不会补跑"
            self._state["nextEpoch"] = self._compute_next_epoch(
                config, now_epoch, advance=True)
            try:
                self._write_state()
            except OSError as exc:
                self._pause_with_error(f"错过计划后无法保存下次时间，自动触发已暂停：{exc}")

    def reschedule(self) -> dict[str, Any]:
        """在定时设置被明确保存后重排下一次机会；启用/修改不补跑旧计划。"""
        with self._lock:
            config = self.store.config
            now_epoch = self.clock().timestamp()
            self._state_error = ""
            self._state["pending"] = False
            self._state["configKey"] = self._config_key(config)
            self._state["nextEpoch"] = (self._compute_next_epoch(config, now_epoch)
                                        if config.schedule_enabled else None)
            try:
                self._write_state()
            except OSError as exc:
                self._pause_with_error(f"定时状态保存失败，自动触发已暂停：{exc}")
                raise AppError("定时设置已保存，但调度状态写入失败；自动触发已暂停，请检查数据目录后重新保存",
                               code="schedule_state_error", status=500) from exc
            return self.status()

    # ── 状态与触发 ─────────────────────────────────────────────────
    def status(self, now: datetime | None = None) -> dict[str, Any]:
        config = self.store.config
        moment = now or self.clock()
        days = {int(part) for part in config.schedule_days.split(",") if part.isdigit()}
        with self._lock:
            error = self._state_error
            next_epoch = self._state.get("nextEpoch") if config.schedule_enabled and not error else None
            return {
                "enabled": config.schedule_enabled, "time": config.schedule_time,
                "windowEnd": config.schedule_window_end, "days": config.schedule_days,
                "skipIfQualified": config.schedule_skip_qualified,
                "mode": config.schedule_mode,
                "historyId": config.schedule_history_id,
                "historyTitle": config.schedule_history_title,
                "historyItems": [{"id": record_id, "title": title}
                                 for record_id, title in config.schedule_history_items],
                "historyCount": len(config.schedule_history_items),
                "lastHistoryId": self._state.get("lastHistoryId"),
                "historyBelongsToCurrentAccount": (
                    config.schedule_mode != "history"
                    or config.schedule_history_owner == config.schedule_owner),
                "lastResult": self._state.get("lastResult") or "待命",
                "lastAttempt": self._state.get("lastAttempt"),
                "lastMessage": self._state.get("lastMessage") or "",
                "error": error,
                "rangeEnabled": bool(config.schedule_window_end),
                "nextRun": self._format_epoch(next_epoch, config),
                "todayQualified": self.history.qualified_on(moment.strftime("%Y-%m-%d")),
            }

    def _dispatch_locked(self, config: AppConfig, moment: datetime) -> tuple[str, str, Any | None]:
        if self.manager.is_running or (self.batch is not None
                                       and getattr(self.batch, "running", False)):
            message = "到点但已有任务在执行，本次跳过"
            self.manager.log_event(f"[SCHED] {message}")
            return "busy", message, None
        if config.schedule_skip_qualified and self.history.qualified_on(
                moment.strftime("%Y-%m-%d")) > 0:
            message = "今天已有合格记录，按设置跳过"
            self.manager.log_event(f"[SCHED] {message}")
            return "skipped_qualified", message, None
        try:
            if config.schedule_mode == "history":
                if config.schedule_history_owner != config.schedule_owner:
                    raise AppError(
                        "这份定时的历史成绩属于其他账号或学校，不能跨账号执行；请重新选择历史记录",
                        code="schedule_history_owner_mismatch", status=409)
                items = list(config.schedule_history_items)
                if not items:
                    raise AppError("定时复现没有可用的历史成绩，请重新选择后保存",
                                   code="schedule_history_required", status=409)
                pool = items
                last_id = self._state.get("lastHistoryId")
                if len(items) > 1 and last_id:
                    without_last = [item for item in items if item[0] != last_id]
                    if without_last:
                        pool = without_last
                chosen_id, chosen_title = pool[self._rng.randint(0, len(pool) - 1)]
                job = self.manager.start_replay(chosen_id)
                self._state["lastHistoryId"] = chosen_id
                label = f"复现历史成绩《{chosen_title or '所选记录'}》"
            else:
                job = self.manager.start_run()
                label = "按当前自规划路线执行"
            message = f"{label}已触发"
            self.manager.log_event(f"[SCHED] {moment.strftime('%H:%M:%S')} 定时触发成功：{label}")
            return "triggered", message, job
        except AppError as exc:
            self.manager.log_event(f"[SCHED] 定时触发失败：{exc.message}")
            return "failed", exc.message, None

    def _reserve_locked(self, moment: datetime) -> None:
        self._state["pending"] = True
        self._state["lastAttempt"] = moment.strftime("%Y-%m-%d %H:%M:%S")
        try:
            self._write_state()
        except OSError as exc:
            self._state["pending"] = False
            self._pause_with_error(f"无法安全保存本次触发状态，定时未启动：{exc}")
            raise AppError("无法安全保存定时触发状态，本次没有启动；请检查数据目录",
                           code="schedule_state_error", status=500) from exc

    def _finish_locked(self, result: str, message: str, job: Any | None, *,
                       advance: bool, config: AppConfig, moment: datetime) -> None:
        self._state["pending"] = False
        self._state["lastResult"] = result
        self._state["lastMessage"] = message
        self._state["lastAttempt"] = moment.strftime("%Y-%m-%d %H:%M:%S")
        self._state["lastJobId"] = getattr(job, "id", None) if job is not None else None
        if advance:
            self._state["nextEpoch"] = self._compute_next_epoch(
                config, moment.timestamp(), advance=True)
        try:
            self._write_state()
        except OSError as exc:
            self._pause_with_error(
                f"任务已触发但下一次调度状态保存失败，自动触发已暂停：{exc}")

    def tick(self, now: datetime | None = None) -> str:
        moment = now or self.clock()
        now_epoch = moment.timestamp()
        config = self.store.config
        if not config.schedule_enabled:
            return "disabled"
        with self._lock:
            if self._state_error:
                return "state_error"
            if self._state.get("pending"):
                self._pause_with_error(
                    "上一次定时启动结果未确认，调度已暂停。请核对记录后重新保存定时设置。")
                return "state_error"
            key = self._config_key(config)
            if self._state.get("configKey") != key or self._state.get("nextEpoch") is None:
                self._state["configKey"] = key
                self._state["nextEpoch"] = self._compute_next_epoch(
                    config, now_epoch, advance=True)
                try:
                    self._write_state()
                except OSError as exc:
                    self._pause_with_error(f"重新排期时状态保存失败，自动触发已暂停：{exc}")
                    return "state_error"
                return "rescheduled"
            epoch = float(self._state["nextEpoch"])
            if now_epoch < epoch:
                return "idle"
            if now_epoch > epoch + self._grace():
                self._state["lastResult"] = "missed"
                self._state["lastAttempt"] = self._format_epoch(epoch, config)
                self._state["lastMessage"] = "程序在计划时刻未运行或休眠超过容错时间，本次已跳过且不会补跑"
                self._state["nextEpoch"] = self._compute_next_epoch(config, now_epoch)
                self.manager.log_event("[SCHED] 已错过本次计划，不补跑；已安排下一次")
                try:
                    self._write_state()
                except OSError as exc:
                    self._pause_with_error(f"错过计划后无法保存下次时间，自动触发已暂停：{exc}")
                    return "state_error"
                return "missed"
            try:
                self._reserve_locked(moment)
            except AppError:
                return "failed"
            result, message, job = self._dispatch_locked(config, moment)
            self._finish_locked(result, message, job, advance=True, config=config, moment=moment)
            return result

    def run_now(self, now: datetime | None = None) -> dict[str, Any]:
        """手动立即按已保存计划执行一次；不改变原定下一次时间，仍遵守忙碌/已合格跳过。"""
        moment = now or self.clock()
        config = self.store.config
        with self._lock:
            if self._state_error:
                raise AppError(self._state_error, code="schedule_state_error", status=409)
            if self._state.get("pending"):
                raise BusyError()
            now_epoch = moment.timestamp()
            next_epoch = self._state.get("nextEpoch")
            consumes_due_occurrence = bool(
                config.schedule_enabled and next_epoch is not None
                and float(next_epoch) <= now_epoch <= float(next_epoch) + self._grace())
            try:
                self._reserve_locked(moment)
            except AppError:
                raise
            result, message, job = self._dispatch_locked(config, moment)
            if result == "triggered":
                # 恰好点击在执行时刻内：这一次手动执行就算完成本次计划，避免调度线程马上再跑一遍。
                self._finish_locked("triggered_manual", message, job,
                                    advance=consumes_due_occurrence,
                                    config=config, moment=moment)
                return job.public_dict()
            self._finish_locked(result, message, None, advance=False, config=config, moment=moment)
            if result == "busy":
                raise BusyError()
            raise AppError(message or "定时计划当前无法执行", code="schedule_not_started", status=409)
