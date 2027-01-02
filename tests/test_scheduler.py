"""定时刷：两种执行内容、时间范围、持久化防重复、错过不补跑与账号归属。"""
from __future__ import annotations

import json
import random
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from easyrun.app import create_workbench
from easyrun.config import ConfigStore
from easyrun.errors import AppError, BusyError, ValidationError
from easyrun.scheduler import SchedulerService


class Clock:
    def __init__(self, moment: datetime) -> None:
        self.now = moment

    def __call__(self) -> datetime:
        return self.now

    def set(self, moment: datetime) -> None:
        self.now = moment


class FakeManager:
    def __init__(self) -> None:
        self.is_running = False
        self.starts = 0
        self.replays: list[str] = []
        self.logs: list[str] = []

    def _job(self, prefix: str):
        return SimpleNamespace(id=f"{prefix}-job-1", public_dict=lambda: {
            "id": f"{prefix}-job-1", "status": "running", "kind": prefix})

    def start_run(self):
        self.starts += 1
        return self._job("run")

    def start_replay(self, record_id: str):
        self.replays.append(record_id)
        return self._job("replay")

    def log_event(self, message: str) -> None:
        self.logs.append(message)


class FakeHistory:
    def __init__(self) -> None:
        self.today = 0

    def qualified_on(self, _date: str) -> int:
        return self.today


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = ConfigStore(self.root / "config.json")
        self.manager = FakeManager()
        self.history = FakeHistory()
        self.clock = Clock(datetime(2027, 1, 4, 7, 0, 0))  # 周一
        self.state_path = self.root / "data" / "scheduler.json"
        self.scheduler = self.make_scheduler()

    def make_scheduler(self, *, rng=None, state_path=None):
        return SchedulerService(
            self.store, self.manager, self.history, clock=self.clock,
            tick_interval=15.0, state_path=state_path or self.state_path,
            rng=rng or random.Random(17))

    def configure(self, patch: dict, scheduler=None) -> dict:
        scheduler = scheduler or self.scheduler
        self.store.update_schedule(patch)
        return scheduler.reschedule()

    def test_fixed_time_fires_once_advances_next_day_and_persists(self) -> None:
        status = self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned",
        })
        self.assertEqual(self.clock.now.isoweekday(), 1)
        self.assertEqual(status["nextRun"], "2027-01-04 07:30")
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 29, 59)), "idle")
        self.assertEqual(self.manager.starts, 0)
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 30, 3)), "triggered")
        self.assertEqual(self.manager.starts, 1)
        status = self.scheduler.status()
        self.assertEqual(status["nextRun"], "2027-01-05 07:30")
        self.assertEqual(status["lastResult"], "triggered")
        self.assertIn("自规划路线", status["lastMessage"])
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 30, 20)), "idle")
        self.assertEqual(self.manager.starts, 1)
        stored = json.loads(self.state_path.read_text("utf-8"))
        self.assertFalse(stored["pending"])
        self.assertEqual(stored["lastResult"], "triggered")

        restarted = self.make_scheduler()
        self.assertEqual(restarted.tick(datetime(2027, 1, 4, 7, 30, 30)), "idle")
        self.assertEqual(self.manager.starts, 1)

    def test_weekday_filter_skips_weekend(self) -> None:
        clock = Clock(datetime(2027, 1, 8, 8, 0, 0))  # 周五，已过执行时间
        scheduler = SchedulerService(
            self.store, self.manager, self.history, clock=clock, state_path=self.state_path,
            rng=random.Random(18), tick_interval=15)
        self.store.update_schedule({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        status = scheduler.reschedule()
        self.assertEqual(status["nextRun"], "2027-01-11 07:30")  # 下周一
        self.assertEqual(scheduler.tick(datetime(2027, 1, 10, 7, 30, 0)), "idle")  # 周日

    def test_range_picks_one_moment_inside_window_then_waits_next_day(self) -> None:
        status = self.configure({
            "enabled": True, "time": "07:00", "windowEnd": "08:00", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        self.assertTrue(status["rangeEnabled"])
        self.assertEqual(status["nextRun"], self.scheduler._format_epoch(
            self.scheduler._state["nextEpoch"], self.store.config))
        chosen = datetime.strptime(status["nextRun"], "%Y-%m-%d %H:%M:%S")
        self.assertGreaterEqual(chosen, datetime(2027, 1, 4, 7, 0, 2))
        self.assertLessEqual(chosen, datetime(2027, 1, 4, 7, 59, 59))
        self.assertEqual(self.scheduler.tick(chosen - timedelta(seconds=1)), "idle")
        self.assertEqual(self.scheduler.tick(chosen), "triggered")
        self.assertEqual(self.manager.starts, 1)
        next_status = self.scheduler.status()
        next_chosen = datetime.strptime(next_status["nextRun"], "%Y-%m-%d %H:%M:%S")
        self.assertEqual(next_chosen.date(), datetime(2027, 1, 5).date())
        self.assertGreaterEqual(next_chosen, datetime(2027, 1, 5, 7, 0, 0))
        self.assertLess(next_chosen, datetime(2027, 1, 5, 8, 0, 0))
        self.assertEqual(self.scheduler.tick(chosen), "idle")
        self.assertEqual(self.manager.starts, 1)

    def test_range_enabled_mid_window_never_schedules_in_the_past(self) -> None:
        self.clock.now = datetime(2027, 1, 4, 7, 30, 0)
        status = self.configure({
            "enabled": True, "time": "07:00", "windowEnd": "08:00",
            "days": "1,2,3,4,5", "skipIfQualified": False, "mode": "planned"})
        chosen = datetime.strptime(status["nextRun"], "%Y-%m-%d %H:%M:%S")
        self.assertGreaterEqual(chosen, datetime(2027, 1, 4, 7, 30, 2))
        self.assertLessEqual(chosen, datetime(2027, 1, 4, 7, 59, 59))

    def test_overnight_range_can_cross_midnight_using_start_day_weekday(self) -> None:
        self.clock.now = datetime(2027, 1, 4, 23, 30, 0)  # 周一
        status = self.configure({
            "enabled": True, "time": "23:00", "windowEnd": "01:00", "days": "1",
            "skipIfQualified": False, "mode": "planned"})
        chosen = datetime.strptime(status["nextRun"], "%Y-%m-%d %H:%M:%S")
        self.assertGreaterEqual(chosen, datetime(2027, 1, 4, 23, 30, 2))
        self.assertLessEqual(chosen, datetime(2027, 1, 5, 0, 59, 59))
        self.assertEqual(self.scheduler.tick(chosen), "triggered")
        # 只允许周一开始；下一次是下周一深夜，而不是本周二。
        next_chosen = datetime.strptime(self.scheduler.status()["nextRun"], "%Y-%m-%d %H:%M:%S")
        self.assertGreaterEqual(next_chosen, datetime(2027, 1, 11, 23, 0, 2))
        self.assertLessEqual(next_chosen, datetime(2027, 1, 12, 0, 59, 59))

    def test_missed_occurrence_is_skipped_without_catch_up(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 35, 0)), "missed")
        self.assertEqual(self.manager.starts, 0)
        status = self.scheduler.status()
        self.assertEqual(status["lastResult"], "missed")
        self.assertIn("不会补跑", status["lastMessage"])
        self.assertEqual(status["nextRun"], "2027-01-05 07:30")

    def test_busy_and_skip_qualified_advance_without_starting(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        self.manager.is_running = True
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 30, 0)), "busy")
        self.assertEqual(self.scheduler.status()["lastResult"], "busy")
        self.assertEqual(self.manager.starts, 0)
        self.assertEqual(self.scheduler.status()["nextRun"], "2027-01-05 07:30")
        self.manager.is_running = False

        self.clock.now = datetime(2027, 1, 5, 7, 0, 0)
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": True, "mode": "planned"})
        self.history.today = 1
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 5, 7, 30, 0)), "skipped_qualified")
        self.assertEqual(self.scheduler.status()["lastResult"], "skipped_qualified")
        self.assertEqual(self.manager.starts, 0)

    def test_history_mode_replays_selected_record_and_never_planned_route(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "history", "historyId": "rec-123",
            "historyTitle": "十月晨跑"},
            scheduler=self.scheduler)
        config = self.store.config
        self.assertEqual(config.schedule_mode, "history")
        self.assertEqual(config.schedule_history_owner, config.schedule_owner)
        self.assertTrue(self.scheduler.status()["historyBelongsToCurrentAccount"])
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 30, 0)), "triggered")
        self.assertEqual(self.manager.replays, ["rec-123"])
        self.assertEqual(self.manager.starts, 0)
        self.assertEqual(self.scheduler.status()["lastResult"], "triggered")
        self.assertIn("十月晨跑", self.scheduler.status()["lastMessage"])
        self.assertEqual(self.scheduler.status()["nextRun"], "2027-01-05 07:30")

    def test_history_schedule_is_blocked_after_account_switch_until_resaved(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "history", "historyId": "rec-123",
            "historyTitle": "旧账号成绩"})
        self.store.update_profile({"username": "other-student"})
        self.assertFalse(self.scheduler.status()["historyBelongsToCurrentAccount"])
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 30, 0)), "failed")
        self.assertEqual(self.manager.replays, [])
        self.assertEqual(self.manager.starts, 0)
        self.assertIn("其他账号或学校", self.scheduler.status()["lastMessage"])
        self.assertEqual(self.scheduler.status()["nextRun"], "2027-01-05 07:30")
        self.assertIn("属于其他账号或学校", "\n".join(self.manager.logs))

    def test_history_multi_select_varies_choice_and_avoids_immediate_repeat(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "history",
            "historyItems": [{"id": "rec-a", "title": "十月晨跑"},
                             {"id": "rec-b", "title": "十一月夜跑"}]})
        status = self.scheduler.status()
        self.assertEqual(status["historyCount"], 2)
        self.assertEqual([item["id"] for item in status["historyItems"]], ["rec-a", "rec-b"])
        self.assertEqual(self.store.config.schedule_history_items,
                         (("rec-a", "十月晨跑"), ("rec-b", "十一月夜跑")))
        self.scheduler.run_now(datetime(2027, 1, 4, 7, 5, 0))
        first = self.manager.replays[-1]
        self.assertIn(first, {"rec-a", "rec-b"})
        self.scheduler.run_now(datetime(2027, 1, 4, 7, 6, 0))
        second = self.manager.replays[-1]
        self.assertNotEqual(second, first)
        self.assertEqual(json.loads(self.state_path.read_text("utf-8"))["lastHistoryId"], second)
        # 重启后仍记得上一次用过哪条，继续避免连续相同。
        restarted = self.make_scheduler()
        restarted.run_now(datetime(2027, 1, 4, 7, 7, 0))
        third = self.manager.replays[-1]
        self.assertNotEqual(third, second)
        self.assertIn(third, {"rec-a", "rec-b"})
        self.assertIn(restarted.status()["lastMessage"], {"复现历史成绩《十月晨跑》已触发",
                                                          "复现历史成绩《十一月夜跑》已触发"})

    def test_pending_dispatch_from_crash_pauses_until_explicit_resave(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        stored = json.loads(self.state_path.read_text("utf-8"))
        stored["pending"] = True
        self.state_path.write_text(json.dumps(stored), encoding="utf-8")
        restarted = self.make_scheduler()
        status = restarted.status()
        self.assertTrue(status["error"])
        self.assertIn("上次定时启动结果未确认", status["error"])
        self.assertIsNone(status["nextRun"])
        self.assertEqual(restarted.tick(datetime(2027, 1, 4, 7, 30, 0)), "state_error")
        self.assertEqual(self.manager.starts, 0)
        # 人在核对记录后重新保存计划，才恢复自动调度。
        self.clock.now = datetime(2027, 1, 4, 7, 31, 0)
        status = restarted.reschedule()
        self.assertFalse(status["error"])
        self.assertGreater(status["nextRun"], "2027-01-04 07:30")
        self.assertEqual(restarted.tick(datetime(2027, 1, 4, 7, 31, 0)), "idle")
        self.assertEqual(self.manager.starts, 0)

    def test_corrupt_state_pauses_and_resave_recovers(self) -> None:
        self.store.update_schedule({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text("{broken", encoding="utf-8")
        broken = self.make_scheduler()
        self.assertIn("定时状态文件损坏", broken.status()["error"])
        self.assertEqual(broken.tick(datetime(2027, 1, 4, 7, 30, 0)), "state_error")
        self.assertEqual(self.manager.starts, 0)
        recovered = broken.reschedule()
        self.assertFalse(recovered["error"])
        self.assertEqual(json.loads(self.state_path.read_text("utf-8"))["version"], 1)

    def test_run_now_uses_saved_mode_without_moving_next_occurrence(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "history", "historyId": "rec-now",
            "historyTitle": "立即复现"})
        before = self.scheduler.status()["nextRun"]
        job = self.scheduler.run_now(datetime(2027, 1, 4, 7, 5, 0))
        self.assertEqual(job["kind"], "replay")
        self.assertEqual(self.manager.replays, ["rec-now"])
        self.assertEqual(self.manager.starts, 0)
        status = self.scheduler.status()
        self.assertEqual(status["lastResult"], "triggered_manual")
        self.assertEqual(status["nextRun"], before)
        self.assertIn("立即复现", status["lastMessage"])

    def test_run_now_refuses_busy_and_qualified_without_reserving_next(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": True, "mode": "planned"})
        before = self.scheduler.status()["nextRun"]
        self.manager.is_running = True
        with self.assertRaises(BusyError):
            self.scheduler.run_now(datetime(2027, 1, 4, 7, 5, 0))
        self.manager.is_running = False
        self.history.today = 1
        with self.assertRaises(AppError) as caught:
            self.scheduler.run_now(datetime(2027, 1, 4, 7, 5, 0))
        self.assertEqual(caught.exception.code, "schedule_not_started")
        self.assertEqual(self.manager.starts, 0)
        self.assertEqual(self.scheduler.status()["nextRun"], before)
        self.assertFalse(self.scheduler.status()["error"])

    def test_run_now_during_due_occurrence_consumes_it_to_prevent_duplicate(self) -> None:
        self.configure({
            "enabled": True, "time": "07:30", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": False, "mode": "planned"})
        job = self.scheduler.run_now(datetime(2027, 1, 4, 7, 30, 5))
        self.assertEqual(job["kind"], "run")
        self.assertEqual(self.manager.starts, 1)
        self.assertEqual(self.scheduler.status()["lastResult"], "triggered_manual")
        self.assertEqual(self.scheduler.status()["nextRun"], "2027-01-05 07:30")
        self.assertEqual(self.scheduler.tick(datetime(2027, 1, 4, 7, 30, 6)), "idle")
        self.assertEqual(self.manager.starts, 1)

    def test_config_validates_range_mode_and_history_fields(self) -> None:
        with self.assertRaises(ValidationError):
            self.store.update_schedule({"windowEnd": "07:30", "time": "07:30"})
        with self.assertRaises(ValidationError):
            self.store.update_schedule({"mode": "unknown"})
        with self.assertRaises(ValidationError):
            self.store.update_schedule({"mode": "history", "historyId": ""})
        with self.assertRaises(ValidationError):
            self.store.update_schedule({"windowEnd": "25:00"})
        # 切回自规划路线时清空历史绑定，避免旧记录在后台被误用。
        self.store.update_schedule({
            "mode": "history", "historyId": "rec-old", "historyTitle": "旧成绩"})
        self.store.update_schedule({"mode": "planned"})
        config = self.store.config
        self.assertEqual((config.schedule_mode, config.schedule_history_id,
                          config.schedule_history_title, config.schedule_history_owner),
                         ("planned", "", "", ""))


class ScheduleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workbench = create_workbench(Path(self.temp.name) / "config.json")

    def test_save_history_schedule_revalidates_and_reassigns_owner(self) -> None:
        detail = {"id": "rec-api", "taskName": "学校历史晨跑"}
        self.workbench.run_history.require_replayable = lambda record_id: {
            **detail, "id": str(record_id)}
        result = self.workbench.api.update_schedule({
            "enabled": True, "time": "06:45", "windowEnd": "07:30", "days": "1,2,3,4,5",
            "skipIfQualified": True, "mode": "history", "historyId": "rec-api"})
        schedule = result["config"]["schedule"]
        self.assertEqual(schedule["mode"], "history")
        self.assertEqual(schedule["windowEnd"], "07:30")
        self.assertEqual(schedule["historyId"], "rec-api")
        self.assertEqual(schedule["historyTitle"], "学校历史晨跑")
        self.assertTrue(schedule["historyBelongsToCurrentAccount"])
        self.assertTrue(result["scheduler"]["rangeEnabled"])
        self.assertIsNotNone(result["scheduler"]["nextRun"])
        self.assertFalse(result["scheduler"]["error"])
        stored = json.loads((Path(self.temp.name) / "data" / "scheduler.json").read_text("utf-8"))
        self.assertEqual(stored["version"], 1)
        self.assertFalse(stored["pending"])

        self.workbench.store.update_profile({"username": "another-account"})
        state = self.workbench.scheduler.status()
        self.assertFalse(state["historyBelongsToCurrentAccount"])
        # 重新从界面保存同一记录：必须按当前账号重新核验并重新绑定。
        result = self.workbench.api.update_schedule({
            "enabled": True, "time": "06:45", "windowEnd": "07:30", "days": "1,2,3,4,5",
            "skipIfQualified": True, "mode": "history", "historyId": "rec-api"})
        self.assertTrue(result["config"]["schedule"]["historyBelongsToCurrentAccount"])
        self.assertEqual(self.workbench.store.config.schedule_history_owner,
                         self.workbench.store.config.schedule_owner)

    def test_save_history_schedule_rejects_unknown_or_invalid_id(self) -> None:
        def fail(record_id):
            raise AppError("读取历史轨迹失败：学校记录不存在", code="history_failed", status=502)

        self.workbench.run_history.require_replayable = fail
        with self.assertRaises(AppError):
            self.workbench.api.update_schedule({
                "enabled": True, "mode": "history", "historyId": "missing"})
        self.assertEqual(self.workbench.store.config.schedule_mode, "planned")

    def test_save_history_multi_select_validates_each_and_stores_canonical_titles(self) -> None:
        titles = {"rec-a": "十月晨跑", "rec-b": "十一月夜跑"}
        calls = []

        def detail(record_id):
            calls.append(record_id)
            return {"id": record_id, "taskName": titles[record_id]}

        self.workbench.run_history.require_replayable = detail
        result = self.workbench.api.update_schedule({
            "enabled": True, "time": "06:45", "windowEnd": "", "days": "1,2,3,4,5",
            "skipIfQualified": True, "mode": "history",
            "historyItems": [{"id": "rec-a", "title": "旧标题"}, {"id": "rec-b"}]})
        schedule = result["config"]["schedule"]
        self.assertEqual(calls, ["rec-a", "rec-b"])
        self.assertEqual(schedule["historyCount"], 2)
        self.assertEqual(schedule["historyItems"],
                         [{"id": "rec-a", "title": "十月晨跑"},
                          {"id": "rec-b", "title": "十一月夜跑"}])
        self.assertEqual(schedule["historyId"], "rec-a")
        self.assertEqual(result["scheduler"]["historyCount"], 2)
        self.assertEqual(self.workbench.store.config.schedule_history_items,
                         (("rec-a", "十月晨跑"), ("rec-b", "十一月夜跑")))
        saved = json.loads((Path(self.temp.name) / "config.json").read_text("utf-8"))
        self.assertEqual([item["id"] for item in saved["schedule_history_items"]], ["rec-a", "rec-b"])

        # 新选择里只要有一条不可复现，整次保存都拒绝，不覆盖上一组有效选择。
        def one_bad(record_id):
            if record_id == "rec-bad":
                raise AppError("该记录没有可用的原始轨迹点", code="history_not_replayable", status=422)
            return detail(record_id)

        self.workbench.run_history.require_replayable = one_bad
        with self.assertRaises(AppError) as caught:
            self.workbench.api.update_schedule({
                "enabled": True, "mode": "history",
                "historyItems": [{"id": "rec-a", "title": "十月晨跑"},
                                 {"id": "rec-bad", "title": "损坏记录"}]})
        self.assertIn("损坏记录", caught.exception.message)
        self.assertEqual([item[0] for item in
                          self.workbench.store.config.schedule_history_items], ["rec-a", "rec-b"])


if __name__ == "__main__":
    unittest.main()
