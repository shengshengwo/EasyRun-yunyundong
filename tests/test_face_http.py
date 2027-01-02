"""本地 HTTP 层的人脸照片接口回归：大请求、图片读取、设置保存与忙碌保护。"""
from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from easyrun.app import create_server, create_workbench
from easyrun.faces import enrollment_scope
from easyrun.models import JobStatus, RunJob, TaskCard


class FaceHTTPTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workbench = create_workbench(Path(self.temp.name) / "config.json", split_delay=0)
        self.server, self.port = create_server(self.workbench, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._close_server)

    def _close_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            self.url(path), data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read().decode("utf-8"))
            finally:
                error.close()

    def get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(self.url(path), timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read().decode("utf-8"))
            finally:
                error.close()

    def test_upload_200kb_list_image_and_delete(self) -> None:
        raw = b"\xff\xd8\xff\xe0" + b"large-photo-body" * 14_000
        self.assertGreater(len(raw), 200_000)
        self.assertLessEqual(len(raw), 250_000)
        status, result = self.post("/api/faces", {
            "data": "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii"),
        })
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertTrue(result["data"]["added"])
        self.assertEqual(result["data"]["count"], 1)
        photo_id = result["data"]["photo"]["id"]

        _status, listing = self.get("/api/faces")
        self.assertEqual(listing["data"]["count"], 1)
        self.assertEqual(listing["data"]["limit"], 20)
        self.assertEqual(listing["data"]["usableCount"], 1)
        self.assertEqual(listing["data"]["minBytes"], 10 * 1024)
        self.assertEqual(listing["data"]["maxBytes"], 250_000)
        with urllib.request.urlopen(self.url(f"/api/faces/image/{photo_id}"), timeout=10) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(response.read(), raw)

        status, result = self.post("/api/faces/delete", {"id": photo_id})
        self.assertEqual(status, 200)
        self.assertTrue(result["data"]["deleted"])
        self.assertEqual(result["data"]["count"], 0)
        status, result = self.get(f"/api/faces/image/{photo_id}")
        self.assertEqual(status, 404)
        self.assertEqual(result["error"]["code"], "face_not_found")

    def test_upload_validation_and_image_path_traversal(self) -> None:
        or_delete = self.post("/api/faces", {"data": "not-base64"})
        self.assertEqual(or_delete[0], 422)
        self.assertEqual(or_delete[1]["error"]["code"], "invalid_request")
        for raw in (b"\xff\xd8\xff" + b"x" * 100,
                    b"\xff\xd8\xff" + b"x" * 250_000):
            status, result = self.post("/api/faces", {
                "data": base64.b64encode(raw).decode("ascii"),
            })
            self.assertEqual(status, 422)
            self.assertEqual(result["error"]["code"], "invalid_request")
        status, result = self.get("/api/faces/image/..%2Fconfig.json")
        self.assertEqual(status, 404)
        self.assertEqual(result["error"]["code"], "face_not_found")
        status, result = self.post("/api/faces/delete", {"id": "../config.json"})
        self.assertEqual(status, 404)

    def test_enrollment_setting_roundtrips_and_state_reports_count(self) -> None:
        raw = b"\xff\xd8\xff\xe0" + b"setting-photo" * 1000
        status, _result = self.post("/api/faces", {
            "data": base64.b64encode(raw).decode("ascii"),
        })
        self.assertEqual(status, 200)
        status, result = self.post("/api/faces/settings", {"autoEnroll": False})
        self.assertEqual(status, 200)
        self.assertFalse(result["data"]["config"]["faceAutoEnroll"])
        stored = json.loads(Path(self.workbench.store.path).read_text("utf-8"))
        self.assertFalse(stored["face_auto_enroll"])
        self.assertTrue(self.workbench.manager.store.config.face_auto_enroll is False)
        status, result = self.get("/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(result["data"]["faceCount"], 1)
        self.assertEqual(result["data"]["faceUsableCount"], 1)
        self.assertEqual(result["data"]["faceLimit"], 20)
        self.assertEqual(result["data"]["faceMinBytes"], 10 * 1024)
        self.assertEqual(result["data"]["faceMaxBytes"], 250_000)
        self.assertEqual(result["data"]["appVersion"], "1.1.0")
        self.assertFalse(result["data"]["config"]["faceAutoEnroll"])

    def test_mutations_are_rejected_while_a_job_is_running(self) -> None:
        self.workbench.manager._job = RunJob(
            id="run-busy", plan_id="plan-busy", status=JobStatus.RUNNING)
        try:
            status, result = self.post("/api/faces", {
                "data": base64.b64encode(b"\xff\xd8\xff\xe0busy").decode("ascii"),
            })
            self.assertEqual(status, 409)
            self.assertEqual(result["error"]["code"], "busy")
            status, result = self.post("/api/faces/settings", {"autoEnroll": False})
            self.assertEqual(status, 409)
        finally:
            self.workbench.manager._job = None

    def test_face_status_reports_not_required_and_required(self) -> None:
        task = TaskCard(
            id="task-1", name="测试任务", run_type="1", run_area="东操场",
            school_id="100", checkpoints=((116.3, 39.9), (116.4, 39.9)),
            run_face_status="",
        )
        self.workbench.manager.current_task = lambda: task
        self.assertFalse(self.workbench.api.face_status()["required"])
        from dataclasses import replace
        face_task = replace(task, run_face_status="Y")
        self.workbench.manager.current_task = lambda: face_task
        calls = []

        def status(run_area):
            calls.append(run_area)
            return "Y"

        self.workbench.client.face_status = status
        result = self.workbench.api.face_status()
        self.assertTrue(result["required"])
        self.assertEqual(result["status"], "Y")
        self.assertEqual(calls, ["东操场"])

    def test_state_flags_replaced_photos_as_stale_enrollment(self) -> None:
        first = b"\xff\xd8\xff\xe0" + b"first-photo-" * 1000
        status, result = self.post("/api/faces", {
            "data": base64.b64encode(first).decode("ascii"),
        })
        self.assertEqual(status, 200)
        photo_id = result["data"]["photo"]["id"]
        store = self.workbench.face_store
        scope = enrollment_scope(self.workbench.store.config.school_id,
                                 self.workbench.store.config.username)
        store.mark_enrolled(scope, photo_id)
        _status, state = self.get("/api/state")
        self.assertFalse(state["data"]["faceEnrollmentStale"])

        self.post("/api/faces/delete", {"id": photo_id})
        second = b"\xff\xd8\xff\xe0" + b"second-photo-" * 1000
        self.post("/api/faces", {"data": base64.b64encode(second).decode("ascii")})
        _status, state = self.get("/api/state")
        self.assertTrue(state["data"]["faceEnrollmentStale"])

    def test_account_photo_assignment_blocks_deletion_until_cleared(self) -> None:
        raw = b"\xff\xd8\xff\xe0" + b"account-face-" * 1500
        status, result = self.post("/api/faces", {
            "data": base64.b64encode(raw).decode("ascii"),
        })
        self.assertEqual(status, 200)
        photo_id = result["data"]["photo"]["id"]
        status, _result = self.post("/api/accounts/add", {
            "username": "StudentA", "password": "pw", "school_id": "100",
        })
        self.assertEqual(status, 200)
        status, result = self.post("/api/accounts/face", {
            "username": "StudentA", "photoId": photo_id,
        })
        self.assertEqual(status, 200)
        account = result["data"]["accounts"][0]
        self.assertEqual(account["facePhotoId"], photo_id)
        self.assertTrue(account["facePhotoAvailable"])
        self.assertTrue(account["facePhotoUsable"])
        self.assertTrue(account["deviceName"])
        self.assertNotIn("password", account)

        status, result = self.post("/api/faces/delete", {"id": photo_id})
        self.assertEqual(status, 409)
        self.assertEqual(result["error"]["code"], "face_assigned_to_accounts")
        self.assertIn("StudentA", result["error"]["message"])

        status, _result = self.post("/api/accounts/face", {
            "username": "StudentA", "photoId": None,
        })
        self.assertEqual(status, 200)
        status, result = self.post("/api/faces/delete", {"id": photo_id})
        self.assertEqual(status, 200)
        self.assertTrue(result["data"]["deleted"])

    def test_manual_batch_enrollment_uses_that_accounts_isolated_config(self) -> None:
        raw = b"\xff\xd8\xff\xe0" + b"enroll-account-face-" * 1000
        status, result = self.post("/api/faces", {
            "data": base64.b64encode(raw).decode("ascii"),
        })
        self.assertEqual(status, 200)
        photo_id = result["data"]["photo"]["id"]
        self.post("/api/accounts/add", {
            "username": "StudentA", "password": "pw-account", "school_id": "100",
        })
        self.post("/api/accounts/face", {"username": "StudentA", "photoId": photo_id})
        calls = []

        class FakeEnrollClient:
            def __init__(self, provider):
                self.config = provider()

            def set_logger(self, _logger):
                return None

            def face_enroll(self, face_base64, **kwargs):
                calls.append((self.config.username, self.config.password,
                              self.config.face_auto_enroll, kwargs))
                self.assert_face = base64.b64decode(face_base64)
                return {"code": 200, "data": {"status": "Y"}}

        with patch("easyrun.api.EasyRunClient", FakeEnrollClient):
            status, result = self.post("/api/accounts/face/enroll", {"username": "StudentA"})
        self.assertEqual(status, 200)
        self.assertTrue(result["data"]["submitted"])
        self.assertEqual(result["data"]["username"], "StudentA")
        self.assertEqual(len(calls), 1)
        username, password, auto_enroll, kwargs = calls[0]
        self.assertEqual((username, password, auto_enroll), ("StudentA", "pw-account", False))
        self.assertTrue(kwargs["device_id"])
        self.assertTrue(kwargs["device_name"])
        scope = enrollment_scope("100", "StudentA")
        self.assertEqual(self.workbench.face_store.enrolled_photo(scope), photo_id)
        self.assertIsNone(self.workbench.face_store.enrolled_photo(
            enrollment_scope("100", "main-account")))

    def test_batch_api_rejects_non_boolean_enrollment_switch(self) -> None:
        status, result = self.post("/api/batch/start", {
            "gender": "male", "allowFaceEnroll": "yes",
        })
        self.assertEqual(status, 422)
        self.assertEqual(result["error"]["code"], "invalid_request")


if __name__ == "__main__":
    unittest.main()
