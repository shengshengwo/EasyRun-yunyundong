"""应用内定时调度：按星期与时刻触发一次，支持当天已合格跳过。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from typing import Any, Callable

from .config import ConfigStore
from .errors import AppError
from .history import HistoryStore
from .runner import RunManager


class SchedulerService:
    def __init__(self, store: ConfigStore, manager: RunManager, history: HistoryStore,
                 batch=None, *, clock: Callable[[], datetime] = datetime.now,
                 tick_interval: float = 15.0) -> None:
        self.store, self.manager, self.history = store, manager, history
        self.batch = batch
        self.clock = clock
        self.tick_interval = max(1.0, float(tick_interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._fired: tuple[str, int, int] | None = None
        self._last_result = "待命"
        self._last_attempt: str | None = None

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

    @staticmethod
    def _next_run(now: datetime, clock_text: str, days: set[int]) -> str | None:
        try:
            hour, minute = (int(part) for part in clock_text.split(":"))
        except (ValueError, AttributeError):
            return None
        candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(days=1)
        for _ in range(8):
            if candidate.isoweekday() in days:
                return candidate.strftime("%Y-%m-%d %H:%M")
            candidate += timedelta(days=1)
        return None

    def status(self, now: datetime | None = None) -> dict[str, Any]:
        config = self.store.config
        moment = now or self.clock()
        days = {int(part) for part in config.schedule_days.split(",") if part.isdigit()}
        with self._lock:
            return {
                "enabled": config.schedule_enabled, "time": config.schedule_time,
                "days": config.schedule_days, "skipIfQualified": config.schedule_skip_qualified,
                "lastResult": self._last_result, "lastAttempt": self._last_attempt,
                "nextRun": self._next_run(moment, config.schedule_time, days)
                if config.schedule_enabled else None,
                "todayQualified": self.history.qualified_on(moment.strftime("%Y-%m-%d")),
            }

    def tick(self, now: datetime | None = None) -> str:
        moment = now or self.clock()
        config = self.store.config
        if not config.schedule_enabled:
            return "disabled"
        try:
            hour, minute = (int(part) for part in config.schedule_time.split(":"))
        except ValueError:
            return "invalid"
        days = {int(part) for part in config.schedule_days.split(",") if part.isdigit()}
        key = (moment.strftime("%Y-%m-%d"), hour, minute)
        with self._lock:
            if self._fired == key:
                return "already_fired"
            if moment.isoweekday() not in days or moment.hour != hour or moment.minute != minute:
                return "idle"
            self._fired = key
        if self.manager.is_running or (self.batch is not None and getattr(self.batch, "running", False)):
            result = "busy"
            self.manager.log_event("[SCHED] 到点但已有任务在执行，本次跳过")
        elif config.schedule_skip_qualified and self.history.qualified_on(moment.strftime("%Y-%m-%d")) > 0:
            result = "skipped_qualified"
            self.manager.log_event("[SCHED] 今天已有合格记录，按设置跳过")
        else:
            try:
                job = self.manager.start_run()
                result = "triggered"
                self.manager.log_event(
                    f"[SCHED] {moment.strftime('%H:%M')} 定时触发成功，任务 {job.id}")
            except AppError as exc:
                result = "failed"
                self.manager.log_event(f"[SCHED] 定时触发失败：{exc.message}")
        with self._lock:
            self._last_result = result
            self._last_attempt = moment.strftime("%Y-%m-%d %H:%M:%S")
        return result
