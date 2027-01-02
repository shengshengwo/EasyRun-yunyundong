"""批量账号隔离、指定照片与顺序队列回归。"""
from __future__ import annotations

import base64
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from easyrun.accounts import AccountProfile, AccountStore, BatchService
from easyrun.config import AppConfig
from easyrun.errors import AppError, BusyError, PlanError, ValidationError
from easyrun.faces import (FACE_MAX_BYTES, AssignedFacePool, FaceStore,
                           enrollment_scope)
from easyrun.runner import RunManager

MISSING = object()


def photo_bytes(marker: str) -> bytes:
    return b"\xff\xd8\xff\xe0" + (marker.encode("ascii") * 2500)


def encoded(marker: str) -> str:
    return base64.b64encode(photo_bytes(marker)).decode("ascii")


class FakeClient:
    def __init__(self, provider):
        self.provider = provider
        self.log = None

    def set_logger(self, logger) -> None:
        self.log = logger


class FakeManager:
    timeout_value = MISSING

    def __init__(self, memory, client, *, face_users, outcomes, gates, **kwargs):
        self.store = memory
        self.client = client
        self.face_store = kwargs["face_store"]
        self.kwargs = kwargs
        self.username = memory.config.username
        self.face_users = face_users
        self.outcomes = outcomes
        self.gate = gates.get(self.username)
        self.started = False
        self.finished = False
        self._log = None
        self.wait_timeout = MISSING

    def ensure_plan(self):
        return SimpleNamespace(
            id=f"plan-{self.username}",
            task=SimpleNamespace(run_face_status="Y" if self.username in self.face_users else "N"),
        )

    def start_run(self, plan_id):
        self.started = True
        return SimpleNamespace(id=f"job-{self.username}")

    def current_job(self):
        if not self.started or self.finished:
            return None
        return {"id": f"job-{self.username}", "status": "running",
                "message": f"正在执行 {self.username}", "progressPoints": 12,
                "totalPoints": 50, "stage": "split"}

    def wait_for_job(self, job_id, timeout=MISSING):
        self.wait_timeout = timeout
        if self.gate is not None:
            if not self.gate.wait(5):
                raise AssertionError("测试未放行批量任务")
        self.finished = True
        outcome = self.outcomes.get(self.username)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome or {"status": "succeeded", "qualified": True,
                           "message": "跑步完成：合格", "recordId": f"record-{self.username}"}


class BatchBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.face_store = FaceStore(self.root / "data" / "faces")
        self.base = replace(
            AppConfig(), username="main", password="main-secret",
            face_auto_enroll=True, school_id="100")
        self.store = SimpleNamespace(config=self.base)
        self.main_manager = SimpleNamespace(is_running=False)
        self.accounts = AccountStore(self.root / "data" / "accounts.json")
        self.logs: list[str] = []
        self.managers: list[FakeManager] = []
        self.gates: dict[str, threading.Event] = {}
        self.outcomes: dict[str, object] = {}
        self.face_users: set[str] = set()

    def add_account(self, username: str, marker: str | None = None):
        profile = self.accounts.add({"username": username, "password": f"pw-{username}",
                                     "school_id": "100"}, self.base)
        if marker is not None:
            photo, _added = self.face_store.add(encoded(marker))
            profile = self.accounts.set_face_photo(username, photo.id)
        return profile

    def service(self) -> BatchService:
        def factory(memory, client, **kwargs):
            manager = FakeManager(memory, client, face_users=self.face_users,
                                  outcomes=self.outcomes, gates=self.gates, **kwargs)
            self.managers.append(manager)
            return manager

        return BatchService(
            self.accounts, self.store, self.main_manager, history=SimpleNamespace(),
            split_delay=0, log=self.logs.append, face_store=self.face_store,
            manager_factory=factory, client_factory=FakeClient)

    @staticmethod
    def wait_until(predicate, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()


class AccountStoreTests(BatchBase):
    def test_per_account_device_and_face_assignment_persist(self) -> None:
        first = self.add_account("StudentA")
        second = self.add_account("StudentB")
        self.assertNotEqual(first.device_id, second.device_id)
        self.assertNotEqual(first.device_id, self.base.deviceid)
        self.assertIsNone(first.face_photo_id)

        photo, _ = self.face_store.add(encoded("face-a"))
        updated = self.accounts.set_face_photo("studenta", photo.id)
        self.assertEqual(updated.face_photo_id, photo.id)
        reloaded = AccountStore(self.accounts.path)
        rows = {item.username: item for item in reloaded.list()}
        self.assertEqual(rows["StudentA"].face_photo_id, photo.id)
        self.assertEqual(rows["StudentA"].device_id, first.device_id)
        self.assertEqual(rows["StudentB"].device_id, second.device_id)

        public = reloaded.list()[0].public_dict()
        self.assertEqual(public["facePhotoId"], photo.id)
        self.assertEqual(public["deviceName"], first.device_name)
        self.assertNotIn("password", public)
        self.assertNotIn("deviceId", public)

    def test_account_names_are_unique_without_case_and_remove_case_insensitively(self) -> None:
        self.add_account("StudentA")
        with self.assertRaises(ValidationError):
            self.add_account("studenta")
        self.assertTrue(self.accounts.remove("STUDENTA"))
        self.assertEqual(self.accounts.list(), [])

    def test_legacy_account_without_device_gets_stable_fallback(self) -> None:
        path = self.root / "data" / "legacy-accounts.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"accounts": [{
            "username": "Legacy", "password": "pw", "schoolId": "100",
            "schoolName": "测试学校", "schoolUrl": "https://example.test",
        }]}), encoding="utf-8")
        first = AccountStore(path).list()[0]
        second = AccountStore(path).list()[0]
        self.assertEqual(first.device_id, second.device_id)
        self.assertEqual(first.device_name, second.device_name)
        self.assertTrue(first.device_id)
        self.assertTrue(first.device_name)

    def test_photo_assignment_rejects_unknown_account(self) -> None:
        with self.assertRaises(AppError) as caught:
            self.accounts.set_face_photo("missing", None)
        self.assertEqual(caught.exception.code, "account_not_found")


class AssignedFacePoolTests(BatchBase):
    def test_pool_only_exposes_and_encodes_the_assigned_photo(self) -> None:
        first, _ = self.face_store.add(encoded("first-face"))
        second, _ = self.face_store.add(encoded("second-face"))
        pool = AssignedFacePool(self.face_store, first.id, label="账号 A ")
        self.assertEqual([item.id for item in pool.list()], [first.id])
        self.assertEqual(pool.choose().id, first.id)
        loaded, payload = pool.payload(first.id)
        self.assertEqual(loaded.id, first.id)
        self.assertEqual(base64.b64decode(payload), photo_bytes("first-face"))
        with self.assertRaises(AppError):
            pool.payload(second.id)

    def test_unassigned_or_unusable_photo_is_refused(self) -> None:
        empty = AssignedFacePool(self.face_store, None, label="账号 A ")
        self.assertEqual(empty.list(), [])
        with self.assertRaises(PlanError) as caught:
            empty.choose()
        self.assertEqual(caught.exception.code, "face_photo_required")

        legacy = b"\xff\xd8\xff\xe0" + b"legacy-unusable" * 20000
        import hashlib
        legacy_id = hashlib.sha256(legacy).hexdigest() + ".jpg"
        self.face_store.directory.mkdir(parents=True, exist_ok=True)
        (self.face_store.directory / legacy_id).write_bytes(legacy)
        oversized = AssignedFacePool(self.face_store, legacy_id)
        with self.assertRaises(PlanError) as caught:
            oversized.choose()
        self.assertEqual(caught.exception.code, "face_photo_size_invalid")
        self.assertGreater(len(legacy), FACE_MAX_BYTES)

    def test_enrollment_marker_remains_scoped_to_school_and_account(self) -> None:
        photo, _ = self.face_store.add(encoded("marker-face"))
        first = AssignedFacePool(self.face_store, photo.id)
        second = AssignedFacePool(self.face_store, photo.id)
        first.mark_enrolled(enrollment_scope("100", "StudentA"), photo.id)
        self.assertEqual(first.enrolled_photo(enrollment_scope("100", "StudentA")), photo.id)
        self.assertIsNone(second.enrolled_photo(enrollment_scope("100", "StudentB")))


class BatchServiceTests(BatchBase):
    def test_accounts_run_sequentially_with_isolated_config_and_no_photo_bleed(self) -> None:
        first = self.add_account("StudentA", "face-a")
        second = self.add_account("StudentB", "face-b")
        self.outcomes["StudentB"] = {"status": "unqualified", "qualified": False,
                                     "message": "学校判定未合格", "recordId": "r-b"}
        service = self.service()
        status = service.start("female")
        self.assertTrue(status["running"])
        self.assertTrue(BatchServiceTests.wait_until(lambda: not service.running))
        self.assertEqual([item.username for item in self.managers], ["StudentA", "StudentB"])
        self.assertEqual([item["status"] for item in service.results], ["succeeded", "unqualified"])
        self.assertEqual(service.results[0]["qualified"], True)
        self.assertEqual(service.results[1]["message"], "学校判定未合格")
        self.assertEqual(service.status()["queued"], 0)
        self.assertEqual(self.store.config, self.base)
        self.assertEqual(self.base.face_auto_enroll, True)

        for profile, manager in zip((first, second), self.managers):
            config = manager.store.config
            self.assertEqual(config.username, profile.username)
            self.assertEqual(config.password, f"pw-{profile.username}")
            self.assertEqual(config.deviceid, profile.device_id)
            self.assertEqual(config.devicename, profile.device_name)
            self.assertFalse(config.auto_random_device)
            self.assertFalse(config.face_auto_enroll)
            self.assertEqual(config.gender, "female")
            self.assertEqual([photo.id for photo in manager.face_store.list()],
                             [profile.face_photo_id])
            self.assertIs(manager.wait_timeout, MISSING)
        self.assertNotEqual(first.face_photo_id, second.face_photo_id)
        self.assertTrue(self.logs[0].startswith("[BATCH]"))
        self.assertIn("确认合格 1", self.logs[-1])
        self.assertIn("未合格 1", self.logs[-1])

    def test_auto_enrollment_requires_explicit_batch_opt_in(self) -> None:
        self.add_account("StudentA", "face-a")
        service = self.service()
        service.start(allow_face_enroll=True)
        self.assertTrue(self.wait_until(lambda: not service.running))
        self.assertTrue(self.managers[0].store.config.face_auto_enroll)

    def test_face_task_without_assigned_photo_fails_before_run_start(self) -> None:
        self.add_account("StudentA")
        self.face_users.add("StudentA")  # 即使主照片池有图也不能借给批量账号
        self.face_store.add(encoded("main-only-face"))
        service = self.service()
        service.start()
        self.assertTrue(self.wait_until(lambda: not service.running))
        self.assertEqual(service.results[0]["status"], "failed")
        self.assertIn("尚未指定可用照片", service.results[0]["message"])
        self.assertFalse(self.managers[0].started)
        self.assertEqual(service.results[0].get("recordId"), None)

    def test_long_job_is_not_marked_failed_after_waiting(self) -> None:
        self.add_account("StudentA", "face-a")
        gate = self.gates["StudentA"] = threading.Event()
        service = self.service()
        service.start()
        self.assertTrue(self.wait_until(lambda: len(self.managers) == 1 and self.managers[0].started))
        status = service.status()
        self.assertTrue(status["running"])
        self.assertEqual(status["current"], "StudentA")
        self.assertEqual(status["currentJob"]["progressPoints"], 12)
        self.assertEqual(status["completed"], 0)
        self.assertTrue(self.wait_until(lambda: service.status()["currentJob"] is not None))
        gate.set()
        self.assertTrue(self.wait_until(lambda: not service.running))
        manager = self.managers[0]
        self.assertIs(manager.wait_timeout, MISSING)
        self.assertEqual(service.results[0]["status"], "succeeded")

    def test_stop_only_after_current_account_finishes(self) -> None:
        self.add_account("StudentA", "face-a")
        self.add_account("StudentB", "face-b")
        gate = self.gates["StudentA"] = threading.Event()
        service = self.service()
        service.start()
        self.assertTrue(self.wait_until(lambda: len(self.managers) == 1 and self.managers[0].started))
        stopping = service.stop_after_current()
        self.assertTrue(stopping["running"])
        self.assertTrue(stopping["stopping"])
        self.assertEqual(stopping["queued"], 2)
        time.sleep(0.05)
        self.assertEqual(len(self.managers), 1, "当前账号结束前不应开始任何后续账号")
        gate.set()
        self.assertTrue(self.wait_until(lambda: not service.running))
        self.assertEqual(len(self.managers), 1)
        self.assertEqual([item["status"] for item in service.results], ["succeeded", "stopped"])
        self.assertEqual(service.results[1]["message"], "已按要求停止，未开始此账号")
        self.assertEqual(service.status()["queued"], 0)
        self.assertFalse(service.status()["stopping"])

    def test_main_account_is_skipped_and_busy_guards_apply(self) -> None:
        student = self.add_account("StudentA", "face-a")
        # 旧名单可能已含主账号；直接写入存储记录以覆盖升级场景。
        self.accounts._accounts.insert(0, AccountProfile(
            "main", "pw-main", student.school_id, student.school_name, student.school_url,
            None, "A3B1C2D4-E5F6-4A7B-8C9D-0E1F2A3B4C5D", "iPhone 15"))
        service = self.service()
        status = service.start()
        self.assertEqual(status["completed"], 1)  # 跳过的主账号
        self.assertTrue(self.wait_until(lambda: not service.running))
        self.assertEqual(self.managers[0].username, "StudentA")
        self.assertEqual(service.results[0]["status"], "already_logged_in")

        self.gates["StudentA"] = threading.Event()
        service.start()
        self.assertTrue(self.wait_until(lambda: len(self.managers) == 2 and self.managers[1].started))
        with self.assertRaises(BusyError):
            service.start()
        self.gates["StudentA"].set()
        self.assertTrue(self.wait_until(lambda: not service.running))

        self.main_manager.is_running = True
        with self.assertRaises(BusyError):
            service.start()

    def test_expected_failures_are_recorded_and_do_not_abort_queue(self) -> None:
        self.add_account("StudentA", "face-a")
        self.add_account("StudentB", "face-b")
        self.outcomes["StudentA"] = PlanError("学校暂未开放该任务", code="task_unavailable")
        service = self.service()
        service.start()
        self.assertTrue(self.wait_until(lambda: not service.running))
        self.assertEqual([item["status"] for item in service.results], ["failed", "succeeded"])
        self.assertEqual(service.results[0]["message"], "学校暂未开放该任务")
        self.assertEqual(len(self.managers), 2)

    def test_unexpected_error_is_reported_without_leaking_password(self) -> None:
        self.add_account("StudentA", "face-a")
        self.outcomes["StudentA"] = RuntimeError("连接被中断")
        service = self.service()
        service.start()
        self.assertTrue(self.wait_until(lambda: not service.running))
        self.assertEqual(service.results[0]["status"], "failed")
        self.assertIn("执行异常：连接被中断", service.results[0]["message"])
        self.assertNotIn("pw-StudentA", service.results[0]["message"])

    def test_real_manager_exposes_current_job_snapshot(self) -> None:
        self.assertTrue(callable(getattr(RunManager, "current_job", None)))


if __name__ == "__main__":
    unittest.main()
