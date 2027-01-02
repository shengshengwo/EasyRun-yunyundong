"""刷脸照片池、协议字段和比对重试策略的离线回归。"""
from __future__ import annotations

import base64
import hashlib
import tempfile
import unittest
from pathlib import Path

from easyrun.config import AppConfig
from easyrun.errors import AuthError, PlanError, ProtocolError, ValidationError
from easyrun.faces import (FACE_MAX_BYTES, FACE_MAX_PHOTOS, FaceStore, compare_face_with_retry,
                           decode_face_upload, detect_face_image, enrollment_scope,
                           face_capture_seconds,
                           parse_face_time, parse_random_checks)
from easyrun.protocol.client import EasyRunClient
from easyrun.protocol.codec import (APP_VERSION, finish_editions, platform_identity)


JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-test-body" * 800
PNG = b"\x89PNG\r\n\x1a\n" + b"png-test-body" * 800


def payload(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class FaceStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = FaceStore(Path(self.temp.name) / "faces")

    def test_add_keeps_original_bytes_and_deduplicates(self) -> None:
        photo, added = self.store.add("data:image/jpeg;base64," + payload(JPEG))
        self.assertTrue(added)
        self.assertTrue(photo.id.endswith(".jpg"))
        self.assertEqual(photo.content_type, "image/jpeg")
        self.assertEqual(photo.size, len(JPEG))
        self.assertEqual((self.store.directory / photo.id).read_bytes(), JPEG)

        again, added_again = self.store.add(payload(JPEG))
        self.assertFalse(added_again)
        self.assertEqual(again.id, photo.id)
        self.assertEqual(len(self.store.list()), 1)
        _loaded, encoded = self.store.payload(photo.id)
        self.assertEqual(base64.b64decode(encoded), JPEG)

    def test_png_is_supported_and_fake_images_are_rejected(self) -> None:
        photo, added = self.store.add(payload(PNG))
        self.assertTrue(added)
        self.assertEqual(photo.content_type, "image/png")
        self.assertTrue(photo.id.endswith(".png"))
        for bad in (payload(b"GIF89a-not-allowed"), payload(b"not-an-image"),
                    b"\xff\xd8\xffGIF", "not base64 !!!", "", None, 123):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    self.store.add(bad)

    def test_school_size_range_is_enforced_on_upload(self) -> None:
        with self.assertRaises(ValidationError):
            self.store.add(payload(b"\xff\xd8\xff" + b"x" * 100))
        with self.assertRaises(ValidationError):
            self.store.add(payload(b"\xff\xd8\xff" + b"x" * (FACE_MAX_BYTES + 1)))
        self.assertEqual(self.store.add(payload(JPEG))[0].size, len(JPEG))

    def test_invalid_types_and_missing_header_helpers(self) -> None:
        self.assertEqual(detect_face_image(JPEG), "jpg")
        self.assertEqual(detect_face_image(PNG), "png")
        self.assertIsNone(detect_face_image(b""))
        with self.assertRaises(ValidationError):
            decode_face_upload(None)
        with self.assertRaises(ValidationError):
            decode_face_upload(base64.b64encode(b"\xff\xd8\xff" + b"x" * FACE_MAX_BYTES).decode())

    def test_photo_limit_is_enforced(self) -> None:
        for index in range(FACE_MAX_PHOTOS):
            data = b"\xff\xd8\xff\xe0" + (f"photo-{index}-".encode() * 2000)
            self.store.add(payload(data))
        with self.assertRaises(ValidationError):
            self.store.add(payload(b"\xff\xd8\xff\xe0" + b"one-too-many-" * 1000))
        self.assertEqual(len(self.store.list()), FACE_MAX_PHOTOS)

    def test_read_delete_and_path_traversal_are_rejected(self) -> None:
        photo, _ = self.store.add(payload(JPEG))
        raw, content_type = self.store.read(photo.id)
        self.assertEqual(raw, JPEG)
        self.assertEqual(content_type, "image/jpeg")
        self.assertTrue(self.store.remove(photo.id))
        self.assertFalse(self.store.remove(photo.id))
        with self.assertRaises(Exception) as caught:
            self.store.read(photo.id)
        self.assertEqual(getattr(caught.exception, "code", None), "face_not_found")
        for bad in ("../config.json", "..\\config.json", "", None, "a" * 64 + ".gif"):
            with self.subTest(bad=bad):
                self.assertFalse(self.store.remove(bad))
                with self.assertRaises(Exception):
                    self.store.read(bad)

    def test_choose_requires_photos_and_ignores_unrelated_files(self) -> None:
        with self.assertRaises(PlanError) as caught:
            self.store.choose()
        self.assertEqual(caught.exception.code, "face_photo_required")
        self.store.directory.mkdir(parents=True, exist_ok=True)
        (self.store.directory / "notes.txt").write_text("not a face", encoding="utf-8")
        self.assertEqual(self.store.list(), [])
        photo, _ = self.store.add(payload(JPEG))
        self.assertEqual(self.store.choose().id, photo.id)

    def test_legacy_oversized_photos_are_listed_but_not_selected(self) -> None:
        self.store.directory.mkdir(parents=True, exist_ok=True)
        raw = b"\xff\xd8\xff\xe0" + b"legacy-too-large" * 20000
        legacy_id = hashlib.sha256(raw).hexdigest() + ".jpg"
        (self.store.directory / legacy_id).write_bytes(raw)
        photos = self.store.list()
        self.assertEqual(len(photos), 1)
        self.assertFalse(photos[0].usable)
        with self.assertRaises(PlanError) as caught:
            self.store.choose()
        self.assertEqual(caught.exception.code, "face_photo_size_invalid")
        valid, _ = self.store.add(payload(JPEG))
        self.assertEqual(self.store.choose().id, valid.id)

    def test_enrollment_marker_roundtrips_without_polluting_photo_pool(self) -> None:
        photo, _ = self.store.add(payload(JPEG))
        scope = enrollment_scope("100", "StudentA")
        self.assertIsNone(self.store.enrolled_photo(scope))
        self.store.mark_enrolled(scope, photo.id)
        self.assertEqual(self.store.enrolled_photo(scope), photo.id)
        self.assertEqual(len(FaceStore(self.store.directory).list()), 1)
        self.assertIsNone(self.store.enrolled_photo(enrollment_scope("100", "studentb")))
        with self.assertRaises(ValueError):
            self.store.mark_enrolled(scope, "../bad.jpg")


class FaceFieldTests(unittest.TestCase):
    def test_face_time_is_non_negative_and_finite(self) -> None:
        self.assertEqual(parse_face_time(None), 0.0)
        self.assertEqual(parse_face_time("60"), 60.0)
        for bad in (-1, "NaN", "inf", True, "abc", "0x10"):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    parse_face_time(bad)

    def test_random_checks_are_sorted_and_deduplicated(self) -> None:
        self.assertEqual(parse_random_checks(None), ())
        self.assertEqual(parse_random_checks(""), ())
        self.assertEqual(parse_random_checks([0.8, "0.2", 0.8]), (0.2, 0.8))
        self.assertEqual(parse_random_checks("[0.5, 0.1]"), (0.1, 0.5))
        self.assertEqual(parse_random_checks("0.3, 0.1"), (0.1, 0.3))
        for bad in ([-0.1], [0], ["abc"], [True], {"km": 0.2}, 0.2, "[broken"):
            with self.subTest(bad=bad):
                with self.assertRaises(ProtocolError):
                    parse_random_checks(bad)

    def test_capture_window_is_bounded(self) -> None:
        self.assertEqual(face_capture_seconds(0), 0.0)
        for window in (1, 5, 60, 999):
            seconds = face_capture_seconds(window)
            self.assertGreaterEqual(seconds, 0.0)
            self.assertLessEqual(seconds, 8.0)
            if window >= 6:
                self.assertGreaterEqual(seconds, 3.0)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class CompareRetryTests(unittest.TestCase):
    def run_compare(self, responses, *, face_time=60.0, started_at=0.0):
        clock = FakeClock()
        pending = list(responses)
        calls = []

        def request():
            calls.append(clock.now)
            item = pending.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        result = compare_face_with_retry(
            request, face_time=face_time, started_at=started_at,
            clock=clock, sleep=clock.sleep)
        return result, clock, calls

    def test_pass_y_returns_immediately(self) -> None:
        result, clock, calls = self.run_compare([{"code": 200, "data": {"status": "Y"}}])
        self.assertTrue(result.passed)
        self.assertEqual(result.attempts, 1)
        self.assertFalse(result.transient_exhausted)
        self.assertEqual(clock.sleeps, [])
        self.assertEqual(calls, [0.0])

    def test_status_n_is_definitive_and_never_retried(self) -> None:
        result, clock, _calls = self.run_compare([
            {"code": 200, "data": {"status": "N"}, "msg": "不通过"},
            {"code": 200, "data": {"status": "Y"}},
        ])
        self.assertFalse(result.passed)
        self.assertEqual(result.attempts, 1)
        self.assertFalse(result.transient_exhausted)
        self.assertEqual(result.status, "N")
        self.assertEqual(clock.sleeps, [])

    def test_nested_school_message_wins_over_generic_success_message(self) -> None:
        result, _clock, _calls = self.run_compare([{
            "code": 200, "msg": "操作成功",
            "data": {"status": "N", "msg": "人脸比对失败，与已注册照片不匹配"},
        }])
        self.assertFalse(result.passed)
        self.assertEqual(result.message, "人脸比对失败，与已注册照片不匹配")

    def test_non_200_retries_then_succeeds(self) -> None:
        result, clock, calls = self.run_compare([
            {"code": 500, "data": None, "msg": "服务异常"},
            {"code": 500, "data": None, "msg": "服务异常"},
            {"code": 200, "data": {"status": "Y"}},
        ])
        self.assertTrue(result.passed)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(clock.sleeps, [2.0, 2.0])
        self.assertEqual(calls, [0.0, 2.0, 4.0])

    def test_non_200_exhaustion_is_marked_transient(self) -> None:
        result, clock, _calls = self.run_compare([
            {"code": 500, "data": None}, {"code": 500, "data": None}, {"code": 500, "data": None},
        ])
        self.assertFalse(result.passed)
        self.assertTrue(result.transient_exhausted)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(clock.sleeps, [2.0, 2.0])

    def test_face_time_window_stops_retries_early(self) -> None:
        result, clock, _calls = self.run_compare(
            [{"code": 500, "data": None}] * 3, face_time=3.0, started_at=0.0)
        self.assertFalse(result.passed)
        self.assertTrue(result.transient_exhausted)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(clock.sleeps, [2.0])

    def test_late_pass_after_window_is_not_accepted(self) -> None:
        clock = FakeClock()

        def request():
            clock.now += 10.0  # 请求本身耗时，返回时已越过 5 秒识别窗口
            return {"code": 200, "data": {"status": "Y", "msg": "成功"}}

        result = compare_face_with_retry(
            request, face_time=5.0, started_at=0.0, clock=clock, sleep=clock.sleep)
        self.assertFalse(result.passed)
        self.assertTrue(result.transient_exhausted)
        self.assertEqual(result.status, "EXPIRED")
        self.assertEqual(result.attempts, 1)
        self.assertIn("迟到", result.message)

    def test_expired_window_never_sends_a_request(self) -> None:
        clock = FakeClock(start=12.0)
        calls = []

        def request():
            calls.append(clock.now)
            return {"code": 200, "data": {"status": "Y"}}

        result = compare_face_with_retry(
            request, face_time=10.0, started_at=0.0, clock=clock, sleep=clock.sleep)
        self.assertFalse(result.passed)
        self.assertTrue(result.transient_exhausted)
        self.assertEqual(result.attempts, 0)
        self.assertEqual(calls, [])
        self.assertIn("识别窗口已结束", result.message)

    def test_pass_before_window_deadline_is_still_accepted(self) -> None:
        clock = FakeClock()

        def request():
            clock.now += 4.9
            return {"code": 200, "data": {"status": "Y"}}

        result = compare_face_with_retry(
            request, face_time=5.0, started_at=0.0, clock=clock, sleep=clock.sleep)
        self.assertTrue(result.passed)
        self.assertFalse(result.transient_exhausted)
        self.assertEqual(result.attempts, 1)

    def test_network_protocol_error_is_retried(self) -> None:
        result, clock, _calls = self.run_compare([
            ProtocolError("网络请求失败", code="network_error"),
            {"code": 200, "data": {"status": "Y"}},
        ])
        self.assertTrue(result.passed)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(clock.sleeps, [2.0])

    def test_auth_error_is_not_retried(self) -> None:
        clock = FakeClock()

        def request():
            raise AuthError("bad login")

        with self.assertRaises(AuthError):
            compare_face_with_retry(request, face_time=60, started_at=0,
                                    clock=clock, sleep=clock.sleep)
        self.assertEqual(clock.sleeps, [])

    def test_200_without_pass_marker_fails_without_retry(self) -> None:
        result, clock, _calls = self.run_compare([{"code": 200, "data": None}])
        self.assertFalse(result.passed)
        self.assertFalse(result.transient_exhausted)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(clock.sleeps, [])


class ProtocolFaceMethodTests(unittest.TestCase):
    def test_protocol_identity_matches_verified_3_6_7(self) -> None:
        self.assertEqual(APP_VERSION, "3.6.7")
        self.assertEqual(platform_identity("ios"),
                         ("26.6", "LePao/3.6.7 (iPhone; iOS 26.6; Scale/3.00)"))
        self.assertEqual(platform_identity("android"), ("15", "okhttp/4.9.1"))
        self.assertEqual(finish_editions("ios"), ("iOS_26.6", "3.6.7"))
        self.assertEqual(finish_editions("android"), ("Android_15", "3.6.7"))

    def make_client(self, response):
        client = EasyRunClient(lambda: AppConfig())
        calls = []

        def fake_call(path, payload="", **kwargs):
            calls.append((path, payload, kwargs))
            if isinstance(response, BaseException):
                raise response
            return response

        client._call = fake_call  # type: ignore[method-assign]
        return client, calls

    def test_face_status_uses_run_area_and_returns_code(self) -> None:
        client, calls = self.make_client(
            {"code": 200, "data": {"runFaceStudentStatus": "n1"}})
        self.assertEqual(client.face_status("田径场", device_id="dev", device_name="Phone"), "N1")
        self.assertEqual(calls[0][0], "/run/getRlStatus")
        self.assertEqual(calls[0][1], {"raRunArea": "田径场"})
        self.assertEqual(calls[0][2]["device_id"], "dev")

    def test_face_status_missing_or_rejected_is_protocol_error(self) -> None:
        for response in ({"code": 500, "msg": "服务异常"}, {"code": 200, "data": {}},
                         {"code": 200, "data": {"runFaceStudentStatus": ""}}):
            with self.subTest(response=response):
                client, _calls = self.make_client(response)
                with self.assertRaises(ProtocolError):
                    client.face_status("A")

    def test_enroll_payload_and_failure(self) -> None:
        client, calls = self.make_client({"code": 200, "data": {"status": "Y"}})
        client.face_enroll("QUJD")
        self.assertEqual(calls[0][0], "/run/appFace/runFaceInfo")
        self.assertEqual(calls[0][1], {"faceBaseData": "QUJD"})
        client, _calls = self.make_client({"code": 500, "msg": "拒绝"})
        with self.assertRaises(ProtocolError) as caught:
            client.face_enroll("QUJD")
        self.assertEqual(caught.exception.code, "face_enroll_failed")
        with self.assertRaises(ValueError):
            client.face_enroll("")

    def test_compare_payload_and_raw_response(self) -> None:
        client, calls = self.make_client({"code": 200, "data": {"status": "Y"}})
        self.assertEqual(client.face_compare("QUJD", "record-1")["data"]["status"], "Y")
        self.assertEqual(calls[0][0], "/run/appFace/runFaceInfoComparison")
        self.assertEqual(calls[0][1], {"faceBaseData": "QUJD", "recordId": "record-1"})

    def test_standard_check_is_sent_before_finish(self) -> None:
        client, calls = self.make_client({"code": 200, "msg": "ok"})
        client.is_standard({"id": "record-1", "duration": "840"})
        self.assertEqual(calls[0][0], "/run/isStandard")
        self.assertEqual(calls[0][1], {"id": "record-1", "duration": "840"})

    def test_task_card_reads_cycle_metrics_and_face_status(self) -> None:
        client, _calls = self.make_client({"code": 200, "data": {
            "distance": "71.27", "qualifiedCount": 36, "raTargetNum": 280,
            "totalMileage": 420.0,
            "cralist": [{"id": "task-1", "raName": "晨跑", "raType": "1",
                         "raRunArea": "东操场", "points": "116.3,39.9|116.4,39.9",
                         "dayKm": "3", "runFaceStatus": "y"}],
        }})
        card = client.task_card()
        self.assertEqual(card.run_face_status, "Y")
        public = card.public_dict()
        self.assertEqual(public["runFaceStatus"], "Y")
        self.assertEqual(public["periodKm"], "71.27")
        self.assertEqual(public["qualifiedCount"], "36")
        self.assertEqual(public["targetCount"], "280")
        self.assertEqual(public["targetKm"], "420.0")
        self.assertEqual(public["dayLimitKm"], "3")
        # 这些是任务周期累计值，绝不能再以“今日”或含义不明的名称暴露。
        self.assertNotIn("todayKm", public)
        self.assertNotIn("qualified", public)
        self.assertNotIn("target", public)

    def test_split_points_anchor_keeps_increments_continuous(self) -> None:
        client, calls = self.make_client({"code": 200})
        meta = {"crsRunRecordId": "r-1", "strides": 0.8, "cad": 170,
                "orientationNum": 11}
        points = [{"runMileage": "1050.0000", "runTime": "305", "point": "a,b"}]
        client.split_points(points, meta, previous={"runMileage": "1000", "runTime": "275"})
        sent = calls[0][1]
        self.assertAlmostEqual(sent["mileage"], 50.0)
        self.assertEqual(sent["time"], 30.0)
        self.assertEqual(sent["StepNumber"], 62)
        self.assertEqual(sent["orientationNum"], 11)
        with self.assertRaises(ValueError):
            client.split_points(points, meta)


if __name__ == "__main__":
    unittest.main()
