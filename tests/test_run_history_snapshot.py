"""学校历史读取失败时，用上次成功读取的本机快照兜底。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from easyrun.errors import ProtocolError
from easyrun.run_history import RunHistoryService


class FakeHistoryClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def history_records(self):
        self.calls.append("list")
        if self.fail:
            raise ProtocolError("网络请求失败", code="network_error")
        return {"code": 200, "data": [{
            "id": "record-1", "raName": "测试任务", "recordMileage": "2.00",
            "recodePace": "5.00", "recodeCadence": "170", "duration": "600",
            "recordStartTime": "2027-01-01 10:00:00",
            "recordEndTime": "2027-01-01 10:10:00", "isQualified": "Y",
        }]}

    def history_record(self, record_id: str):
        self.calls.append("detail:" + record_id)
        if self.fail:
            raise ProtocolError("网络请求失败", code="network_error")
        return {"code": 200, "data": {
            "id": "record-1", "raName": "测试任务", "recordMileage": "2.00",
            "recodePace": "5.00", "duration": "600",
            "recordStartTime": "2027-01-01 10:00:00",
            "recordEndTime": "2027-01-01 10:10:00", "isQualified": "Y",
            "pointsList": [
                {"point": "117.1,31.7", "runMileage": "0", "runTime": "0"},
                {"point": "117.2,31.8", "runMileage": "100", "runTime": "60"},
            ],
            "manageList": [], "remake": "0|{}",
        }}


class RunHistorySnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.snapshot = Path(self.temp.name) / "data" / "remote-history.json"

    def test_successful_list_is_reused_when_school_is_unreachable(self) -> None:
        online = FakeHistoryClient()
        service = RunHistoryService(online, snapshot_path=self.snapshot)
        live = service.list()
        self.assertFalse(live["snapshot"])
        self.assertEqual(live["count"], 1)
        self.assertTrue(self.snapshot.is_file())

        offline = FakeHistoryClient(fail=True)
        cached = RunHistoryService(offline, snapshot_path=self.snapshot).list()
        self.assertTrue(cached["snapshot"])
        self.assertEqual(cached["count"], 1)
        self.assertEqual(cached["records"][0]["id"], "record-1")
        self.assertIn("网络请求失败", cached["warning"])
        self.assertEqual(offline.calls, ["list"])

    def test_cached_detail_keeps_points_available_offline(self) -> None:
        online = FakeHistoryClient()
        service = RunHistoryService(online, snapshot_path=self.snapshot)
        service.list()
        detail = service.detail("record-1")
        self.assertFalse(detail["snapshot"])
        self.assertEqual(detail["pointCount"], 2)

        offline = RunHistoryService(FakeHistoryClient(fail=True),
                                    snapshot_path=self.snapshot)
        cached = offline.detail("record-1")
        self.assertTrue(cached["snapshot"])
        self.assertEqual(cached["pointCount"], 2)
        self.assertEqual(cached["points"][1]["runMileage"], 100.0)
        self.assertTrue(cached["replayable"])

    def test_uncached_detail_and_corrupt_snapshot_do_not_mask_the_error(self) -> None:
        offline = RunHistoryService(FakeHistoryClient(fail=True),
                                    snapshot_path=self.snapshot)
        with self.assertRaises(ProtocolError):
            offline.list()
        self.snapshot.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ProtocolError):
            offline.list()
        with self.assertRaises(ProtocolError):
            offline.detail("record-1")


if __name__ == "__main__":
    unittest.main()
