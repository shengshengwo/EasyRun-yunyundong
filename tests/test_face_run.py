"""刷脸执行状态机回归：上报顺序、里程连续性、录入/审核/重试/提前结束。"""
from __future__ import annotations

import base64
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from easyrun.config import ConfigStore
from easyrun.errors import PlanError, ProtocolError
from easyrun.faces import FaceStore, enrollment_scope
from easyrun.models import (DeviceIdentity, JobStatus, RunJob, RunSettings, TaskCard,
                            now_iso)
from easyrun.runner import RunManager
from easyrun.track import build_plan


CHECKPOINTS = (
    (116.3890, 39.8995),
    (116.3920, 39.8995),
    (116.3920, 39.9020),
    (116.3888, 39.9020),
    (116.3905, 39.8990),
)
SETTINGS = RunSettings(dist_km=2.0, duration_s=720, n_points=50, marks=3, drift=False)
DEVICE = DeviceIdentity("device-1", "Test Phone")


def threshold_at(plan, index: int) -> float:
    """取略低于该点已上报里程的抽查点，避免浮点边界影响触发位置。"""
    reported_m = float(f"{plan.points[index].run_mileage:.4f}")
    return (reported_m - 0.001) / 1000.0


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeClient:
    def __init__(self, task, *, status="Y", thresholds=(), compare_responses=None,
                 finish_message="合格", face_time=60.0, status_after_enroll="Y") -> None:
        self.task = task
        self.status = status
        self.thresholds = list(thresholds)
        self.compare_responses = list(compare_responses or [])
        self.finish_message = finish_message
        self.face_time = face_time
        self.status_after_enroll = status_after_enroll
        self.enrolled = False
        self.calls: list[dict] = []
        self.last_reported: float | None = None
        self.clock = None

    def now(self) -> float | None:
        return None if self.clock is None else self.clock.now

    def set_logger(self, _logger) -> None:
        return

    def task_card(self):
        self.calls.append({"kind": "task_card"})
        return self.task

    def face_status(self, run_area, **_kwargs):
        self.calls.append({"kind": "face_status", "run_area": run_area})
        value = self.status
        if self.enrolled:
            value = self.status_after_enroll
            if isinstance(value, list):
                value = value.pop(0) if value else "N"
        if isinstance(value, BaseException):
            raise value
        return value

    def face_enroll(self, face_base64, **_kwargs):
        self.calls.append({"kind": "face_enroll", "length": len(face_base64)})
        self.enrolled = True
        return {"code": 200, "data": {"status": "Y"}}

    def run_start(self, task, **_kwargs):
        self.calls.append({"kind": "run_start", "task": task.id, "at": self.now()})
        return {"id": "record-1", "recordStartTime": "2026-12-31 10:00:00",
                "studentId": "student-1", "faceTime": self.face_time,
                "randomList": list(self.thresholds)}

    def split_points(self, points, meta, *, device_id=None, device_name=None, previous=None):
        self.last_reported = float(points[-1]["runMileage"])
        self.calls.append({
            "kind": "split", "points": [point["point"] for point in points],
            "mileages": [point["runMileage"] for point in points],
            "timestamps": [point["ts"] for point in points],
            "previous": previous, "last_point": points[-1],
            "orientationNum": meta.get("orientationNum"), "at": self.now(),
        })
        return {"code": 200}

    def face_compare(self, face_base64, record_id, **_kwargs):
        item = (self.compare_responses.pop(0) if self.compare_responses
                else {"code": 200, "data": {"status": "Y"}})
        self.calls.append({"kind": "compare", "record_id": record_id,
                           "last_reported": self.last_reported, "response": item,
                           "at": self.now()})
        if isinstance(item, BaseException):
            raise item
        return item

    def finish_run(self, payload, **_kwargs):
        self.calls.append({"kind": "finish", "payload": dict(payload), "at": self.now()})
        return {"code": 200, "msg": self.finish_message}

    def is_standard(self, payload, **_kwargs):
        self.calls.append({"kind": "standard", "payload": dict(payload), "at": self.now()})
        return {"code": 200, "msg": "ok"}


class FaceRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def make_env(self, *, face_required=True, status="Y", threshold_indices=(),
                 compare_responses=None, photos=1, auto_enroll=True, quick=True,
                 face_time=60.0, name="env", status_after_enroll="Y",
                 enroll_checks=3) -> SimpleNamespace:
        root = Path(self.temp.name) / name
        root.mkdir(parents=True, exist_ok=True)
        task = TaskCard(
            id="task-1", name="刷脸测试任务", run_type="1", run_area="东操场",
            school_id="100", checkpoints=CHECKPOINTS,
            run_face_status="Y" if face_required else "",
        )
        settings = SETTINGS.updated({"quick_mode": quick})
        plan = build_plan(settings, task, DEVICE, seed=7, now=1_700_000_000)
        thresholds = [threshold_at(plan, index) for index in threshold_indices]
        client = FakeClient(task, status=status, thresholds=thresholds,
                            compare_responses=compare_responses, face_time=face_time,
                            status_after_enroll=status_after_enroll)
        store = ConfigStore(root / "config.json")
        store.update_run(settings.to_dict())
        store.update_face_auto_enroll(auto_enroll)
        face_store = FaceStore(root / "data" / "faces")
        for index in range(photos):
            raw = b"\xff\xd8\xff\xe0" + (f"face-{name}-{index}-".encode() * 1000)
            face_store.add(base64.b64encode(raw).decode("ascii"))
        clock = FakeClock()
        client.clock = clock
        manager = RunManager(store, client, split_delay=0, face_store=face_store,
                             rng=random.Random(11), sleep=clock.sleep, monotonic=clock,
                             face_enroll_checks=enroll_checks, face_enroll_interval=2.0)
        return SimpleNamespace(manager=manager, plan=plan, client=client, clock=clock,
                               store=store, face_store=face_store, task=task)

    def execute(self, env: SimpleNamespace) -> RunJob:
        plan = env.plan
        job = RunJob(id="run-test", plan_id=plan.id, status=JobStatus.RUNNING,
                     stage="starting", started_at=now_iso(), total_points=plan.total_points)
        env.manager._job = job
        env.manager._execute(job.id, plan)
        return env.manager._job

    @staticmethod
    def calls(env: SimpleNamespace, kind: str) -> list[dict]:
        return [call for call in env.client.calls if call["kind"] == kind]

    def test_thresholds_are_checked_after_mileage_is_reported(self) -> None:
        indices = [2, 6, 14, 27]
        env = self.make_env(threshold_indices=indices)
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(job.error_code, None)
        self.assertTrue(job.qualified)
        kinds = [call["kind"] for call in env.client.calls]
        self.assertEqual(kinds[:2], ["face_status", "run_start"])
        self.assertEqual(kinds[-1], "finish")
        self.assertNotIn("face_enroll", kinds)

        splits = self.calls(env, "split")
        expected = [point.to_payload()["point"] for point in env.plan.points]
        self.assertEqual([point for call in splits for point in call["points"]], expected)
        previous = None
        for call in splits:
            self.assertEqual(call["previous"], previous)
            previous = call["last_point"]
        self.assertEqual([call["orientationNum"] for call in splits],
                         sorted(call["orientationNum"] for call in splits))

        compares = self.calls(env, "compare")
        thresholds = [threshold_at(env.plan, index) for index in indices]
        self.assertEqual(len(compares), len(thresholds))
        for call, threshold in zip(compares, thresholds):
            # 上报字段保留 4 位小数，比较坐标按同一量级允许 0.01 米误差。
            self.assertGreaterEqual(call["last_reported"] + 0.01, threshold * 1000.0)
        # 每个抽查点前都必须已经上报过轨迹，且不是把所有点传完才统一比对。
        compare_positions = [index for index, call in enumerate(env.client.calls)
                             if call["kind"] == "compare"]
        finish_position = kinds.index("finish")
        self.assertLess(compare_positions[-1], finish_position)
        self.assertGreater(len(splits), len(thresholds))

        finish = self.calls(env, "finish")[0]["payload"]
        self.assertNotIn("appNoQualifiedReason", finish)
        self.assertEqual(finish["recordMileage"], "2.00")
        self.assertEqual(finish["duration"], str(SETTINGS.duration_s))
        self.assertEqual(finish["recodePace"], f"{env.plan.pace:.2f}")
        # 四次停留，没有重试等待。
        self.assertEqual(len(env.clock.sleeps), 4)
        self.assertTrue(all(0.0 <= value <= 8.0 for value in env.clock.sleeps))

    def test_not_enrolled_auto_submits_before_run_start(self) -> None:
        for status in ("N", "N0"):
            with self.subTest(status=status):
                env = self.make_env(status=status, threshold_indices=[5], name=f"enroll-{status}")
                job = self.execute(env)
                self.assertEqual(job.status, JobStatus.SUCCEEDED)
                kinds = [call["kind"] for call in env.client.calls]
                self.assertEqual(kinds[:4],
                                 ["face_status", "face_enroll", "face_status", "run_start"])

    def test_auto_enrollment_waits_until_school_confirms_y(self) -> None:
        env = self.make_env(status="N", status_after_enroll=["N1", "Y"],
                            threshold_indices=[5], name="enroll-wait")
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        kinds = [call["kind"] for call in env.client.calls]
        self.assertEqual(kinds[:5],
                         ["face_status", "face_enroll", "face_status", "face_status", "run_start"])
        self.assertEqual(env.clock.sleeps.count(2.0), 2)

    def test_unconfirmed_auto_enrollment_never_starts_a_record(self) -> None:
        env = self.make_env(status="N", status_after_enroll="N1",
                            threshold_indices=[5], name="enroll-pending")
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(job.error_code, "face_enroll_pending")
        kinds = [call["kind"] for call in env.client.calls]
        self.assertNotIn("run_start", kinds)
        self.assertNotIn("finish", kinds)
        self.assertEqual(kinds.count("face_status"), 1 + 3)

    def test_auto_enrollment_records_the_submitted_photo(self) -> None:
        env = self.make_env(status="N", threshold_indices=[5], name="enroll-marker")
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        scope = enrollment_scope(env.task.school_id, env.store.config.username)
        self.assertEqual(env.face_store.enrolled_photo(scope), env.face_store.list()[0].id)

    def test_replaced_photo_pool_blocks_stale_enrollment_before_run_start(self) -> None:
        env = self.make_env(status="N", threshold_indices=[5], name="enroll-stale")
        self.assertEqual(self.execute(env).status, JobStatus.SUCCEEDED)
        old = env.face_store.list()[0]
        env.face_store.remove(old.id)
        replacement = b"\xff\xd8\xff\xe0" + b"replacement-" * 2000
        env.face_store.add(base64.b64encode(replacement).decode("ascii"))
        env.client.calls.clear()
        job = RunJob(id="run-stale", plan_id=env.plan.id, status=JobStatus.RUNNING,
                     stage="starting", started_at=now_iso(), total_points=env.plan.total_points)
        env.manager._job = job
        env.manager._execute(job.id, env.plan)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(job.error_code, "face_enrollment_stale")
        self.assertNotIn("run_start", [call["kind"] for call in env.client.calls])

    def test_not_enrolled_without_auto_submit_stops_before_run_start(self) -> None:
        env = self.make_env(status="N", auto_enroll=False, threshold_indices=[5])
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(job.error_code, "face_enroll_required")
        kinds = [call["kind"] for call in env.client.calls]
        self.assertNotIn("run_start", kinds)
        self.assertNotIn("finish", kinds)

    def test_review_pending_and_unknown_status_are_blocked(self) -> None:
        cases = (("N1", "face_review_pending"), ("weird", "face_status_unknown"))
        for status, code in cases:
            with self.subTest(status=status):
                env = self.make_env(status=status, threshold_indices=[5], name=f"blocked-{code}")
                job = self.execute(env)
                self.assertEqual(job.status, JobStatus.FAILED)
                self.assertEqual(job.error_code, code)
                kinds = [call["kind"] for call in env.client.calls]
                self.assertEqual(kinds, ["face_status"])

    def test_compare_failure_finishes_with_reported_mileage_only(self) -> None:
        env = self.make_env(
            threshold_indices=[4, 24],
            compare_responses=[{"code": 200, "data": {"status": "N"}, "msg": "不通过"}],
        )
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.UNQUALIFIED)
        self.assertEqual(job.error_code, "face_check_failed")
        self.assertFalse(job.qualified)
        self.assertEqual(job.progress_points, 5)
        self.assertEqual(len(self.calls(env, "compare")), 1)
        self.assertEqual(len(self.calls(env, "finish")), 1)
        finish = self.calls(env, "finish")[0]["payload"]
        last = env.plan.points[4]
        target = threshold_at(env.plan, 4)
        self.assertEqual(finish["recordMileage"], f"{last.run_mileage / 1000.0:.2f}")
        self.assertEqual(finish["duration"], str(last.run_time))
        self.assertEqual(finish["appNoQualifiedReason"],
                         f"人脸识别对比失败(抽查点 {target:g}km)")
        uploaded = [point for call in self.calls(env, "split") for point in call["points"]]
        self.assertEqual(uploaded, [point.to_payload()["point"] for point in env.plan.points[:5]])

    def test_non_200_is_retried_then_success_continues(self) -> None:
        env = self.make_env(
            threshold_indices=[4],
            compare_responses=[{"code": 500, "data": None}, {"code": 500, "data": None},
                               {"code": 200, "data": {"status": "Y"}}],
        )
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(len(self.calls(env, "compare")), 3)
        self.assertEqual(env.clock.sleeps.count(2.0), 2)

    def test_late_pass_returned_by_slow_request_is_not_logged_as_passed(self) -> None:
        env = self.make_env(threshold_indices=[4], name="late-pass")

        def slow_compare(*_args, **_kwargs):
            env.client.calls.append({"kind": "compare", "response": "late-Y"})
            # 模拟请求本身耗时超过 faceTime，返回时窗口已经结束。
            env.clock.now += env.client.face_time + 1.0
            return {"code": 200, "data": {"status": "Y", "msg": "比对成功"}}

        env.client.face_compare = slow_compare
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        messages = [item["message"] for item in env.manager._logs]
        self.assertTrue(any("识别窗口已结束，结果未采信" in item for item in messages))
        self.assertFalse(any("人脸核验通过" in item for item in messages))
        # 未采信的迟到结果按暂时性异常处理，最终仍以学校 finish 为准。
        self.assertEqual(len(self.calls(env, "compare")), 1)
        self.assertEqual(len(self.calls(env, "finish")), 1)

    def test_non_200_exhaustion_continues_and_leaves_verdict_to_server(self) -> None:
        env = self.make_env(
            threshold_indices=[4],
            compare_responses=[{"code": 500, "data": None}] * 3,
        )
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(len(self.calls(env, "compare")), 3)
        finish = self.calls(env, "finish")[0]["payload"]
        self.assertNotIn("appNoQualifiedReason", finish)
        uploaded = [point for call in self.calls(env, "split") for point in call["points"]]
        self.assertEqual(len(uploaded), len(env.plan.points))

    def test_network_error_during_compare_retries(self) -> None:
        env = self.make_env(
            threshold_indices=[4],
            compare_responses=[ProtocolError("网络断开", code="network_error"),
                               {"code": 200, "data": {"status": "Y"}}],
        )
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(len(self.calls(env, "compare")), 2)

    def test_status_endpoint_failure_aborts_before_start(self) -> None:
        env = self.make_env(status=ProtocolError("状态接口异常", code="face_status_failed"),
                            threshold_indices=[4])
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.FAILED)
        self.assertEqual(job.error_code, "face_status_failed")
        kinds = [call["kind"] for call in env.client.calls]
        self.assertEqual(kinds, ["face_status"])

    def test_quick_mode_still_reports_segments_for_face_checks(self) -> None:
        env = self.make_env(threshold_indices=[9, 25], quick=True)
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual(len(self.calls(env, "compare")), 2)
        uploaded = [point for call in self.calls(env, "split") for point in call["points"]]
        self.assertEqual(uploaded, [point.to_payload()["point"] for point in env.plan.points])

    def test_non_face_task_never_calls_face_endpoints(self) -> None:
        env = self.make_env(face_required=False, threshold_indices=[])
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        self.assertEqual([call["kind"] for call in env.client.calls][0], "run_start")
        self.assertEqual(self.calls(env, "face_status"), [])
        self.assertEqual(self.calls(env, "compare"), [])
        self.assertEqual(self.calls(env, "finish")[0]["payload"]["recordMileage"], "2.00")

    def test_normal_mode_uses_declared_duration_and_anchors_timestamps(self) -> None:
        env = self.make_env(threshold_indices=[5, 20], quick=False, name="realtime-face")
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        hit_time = env.plan.points[5].run_time
        compares = self.calls(env, "compare")
        self.assertGreaterEqual(compares[0]["at"], hit_time)
        finish = self.calls(env, "finish")[0]
        self.assertAlmostEqual(finish["at"], float(SETTINGS.duration_s), places=3)
        self.assertEqual(finish["payload"]["duration"], str(SETTINGS.duration_s))
        self.assertEqual(finish["payload"]["sysEdition"], "iOS_26.6")
        self.assertEqual(finish["payload"]["appEdition"], "3.6.7")
        self.assertEqual(finish["payload"]["remake"], "0|{}")
        self.assertIn('"shkScore":"0"', finish["payload"]["extra"])
        kinds = [call["kind"] for call in env.client.calls]
        self.assertLess(kinds.index("standard"), kinds.index("finish"))

        base = int(datetime(2026, 12, 31, 10, 0, 0,
                            tzinfo=timezone(timedelta(hours=8))).timestamp()) + 6
        expected = [str(base + point.run_time) for point in env.plan.points]
        split_timestamps = [ts for call in self.calls(env, "split")
                            for ts in call["timestamps"]]
        self.assertEqual(split_timestamps, expected)

    def test_non_face_normal_mode_does_not_wait_the_declared_duration(self) -> None:
        env = self.make_env(face_required=False, threshold_indices=[],
                            quick=False, name="realtime-normal")
        job = self.execute(env)
        self.assertEqual(job.status, JobStatus.SUCCEEDED)
        splits = self.calls(env, "split")
        self.assertEqual(len(splits), 5)
        finish = self.calls(env, "finish")[0]
        # 普通跑区不做人脸检查，绝不能为了“像真人”把用户卡在 20 多分钟的等待上。
        self.assertLess(finish["at"], 60)
        base = int(datetime(2026, 12, 31, 10, 0, 0,
                            tzinfo=timezone(timedelta(hours=8))).timestamp()) + 6
        expected = [str(base + point.run_time) for point in env.plan.points]
        self.assertEqual([ts for call in splits for ts in call["timestamps"]], expected)

    def test_missing_photo_is_rejected_before_creating_record(self) -> None:
        env = self.make_env(photos=0, threshold_indices=[4])
        env.manager._plan = env.plan
        with patch("easyrun.runner.evaluate_requirements",
                   return_value=SimpleNamespace(passed=True, reasons=[])):
            with self.assertRaises(PlanError) as caught:
                env.manager.start_run(env.plan.id)
        self.assertEqual(caught.exception.code, "face_photo_required")
        self.assertNotIn("run_start", [call["kind"] for call in env.client.calls])


if __name__ == "__main__":
    unittest.main()
