"""回归：自定义路线默认就近吸附任务打卡点；用户仍可显式关闭为纯自定义。"""
from __future__ import annotations

import math
import unittest
from types import SimpleNamespace

from easyrun.config import AppConfig, ConfigStore
from easyrun.errors import ConfigError, ValidationError
from easyrun.models import DeviceIdentity, JobStatus, RunJob, RunSettings, TaskCard
from easyrun.runner import RunManager
from easyrun.track import build_plan_cycle, haversine_m, select_required_indices, snap_waypoints_to_checkpoints


WAYPOINTS = (
    (116.3900, 39.9000),
    (116.3910, 39.9000),
    (116.3910, 39.9010),
    (116.3900, 39.9010),
)
CHECKPOINTS = (
    (116.3890, 39.8995),
    (116.3920, 39.8995),
    (116.3920, 39.9020),
    (116.3888, 39.9020),
    (116.3905, 39.8990),
)


def make_task() -> TaskCard:
    return TaskCard(
        id="task-1", name="测试任务", run_type="1", run_area="测试区域",
        school_id="100", checkpoints=CHECKPOINTS,
    )


def make_settings(**changes) -> RunSettings:
    values = dict(dist_km=3.0, duration_s=840, n_points=120, marks=5, drift=False)
    values.update(changes)
    return RunSettings(**values)


def distance_to_closed_polygon_m(point: tuple[float, float],
                                 polygon: tuple[tuple[float, float], ...]) -> float:
    """用局部等距平面近似计算点到闭合多边形边界的最短距离（测试范围很小）。"""
    lat0 = math.radians(sum(item[1] for item in polygon) / len(polygon))
    lon_scale = 111320.0 * math.cos(lat0)
    lat_scale = 111320.0

    def xy(item: tuple[float, float]) -> tuple[float, float]:
        return ((item[0] - polygon[0][0]) * lon_scale, (item[1] - polygon[0][1]) * lat_scale)

    px, py = xy(point)
    best = float("inf")
    for a, b in zip(polygon, polygon[1:] + polygon[:1]):
        ax, ay = xy(a)
        bx, by = xy(b)
        dx, dy = bx - ax, by - ay
        denom = dx * dx + dy * dy
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
        best = min(best, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return best


class CustomRoutePolicyTests(unittest.TestCase):
    def test_config_defaults_to_snap_and_explicit_opt_out_round_trips(self) -> None:
        default = AppConfig()
        self.assertTrue(default.custom_route_include_checkpoints)
        automatic = default.with_waypoints(WAYPOINTS, source="local")
        self.assertTrue(automatic.custom_route_include_checkpoints)
        self.assertTrue(automatic.public_dict()["customRouteIncludeCheckpoints"])

        pure = default.with_waypoints(WAYPOINTS, source="local", include_checkpoints=False)
        self.assertFalse(pure.custom_route_include_checkpoints)
        self.assertFalse(pure.public_dict()["customRouteIncludeCheckpoints"])
        self.assertTrue(pure.to_storage_dict()["custom_route_include_checkpoints"] is False)
        self.assertFalse(AppConfig.from_mapping(pure.to_storage_dict()).custom_route_include_checkpoints)

        boosted = default.with_waypoints(WAYPOINTS, source="local", include_checkpoints=True)
        self.assertTrue(boosted.custom_route_include_checkpoints)
        self.assertTrue(boosted.public_dict()["customRouteIncludeCheckpoints"])
        self.assertTrue(boosted.to_storage_dict()["custom_route_include_checkpoints"])
        loaded = AppConfig.from_mapping(boosted.to_storage_dict())
        self.assertEqual(loaded.custom_route_points, WAYPOINTS)
        self.assertTrue(loaded.custom_route_include_checkpoints)
        # 老版本配置没有该字段：采用新的安全默认，开启自动吸附。
        legacy = boosted.to_storage_dict()
        legacy.pop("custom_route_include_checkpoints")
        self.assertTrue(AppConfig.from_mapping(legacy).custom_route_include_checkpoints)
        # “恢复默认路线”清空自定义点，但保留新的默认开启策略供下次选点使用。
        restored = loaded.with_route_source("system")
        self.assertEqual(restored.custom_route_points, ())
        self.assertTrue(restored.custom_route_include_checkpoints)

    def test_config_rejects_non_bool_policy(self) -> None:
        with self.assertRaises(ConfigError):
            AppConfig.from_mapping({"custom_route_include_checkpoints": "yes"})
        with self.assertRaises(ValidationError):
            AppConfig().with_waypoints(WAYPOINTS, source="local", include_checkpoints=1)

    def test_pure_local_route_uses_only_user_points_and_is_closed(self) -> None:
        settings = make_settings()
        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        cycle = list(WAYPOINTS) + [WAYPOINTS[0]]
        plan = build_plan_cycle(settings, task, device, cycle, seed=7, now=1_700_000_000,
                                enforce_checkpoints=False)
        self.assertEqual(plan.checkpoint_policy, "free")
        self.assertEqual(plan.required_checkpoints, ())
        self.assertEqual(plan.public_dict()["checkpointPolicy"], "free")
        self.assertEqual(plan.public_dict()["requiredCheckpoints"], [])
        self.assertEqual(len(plan.points), settings.n_points)
        self.assertLess(haversine_m(WAYPOINTS[0], (plan.points[0].lon, plan.points[0].lat)), 0.01)
        for point in plan.points:
            location = (point.lon, point.lat)
            self.assertLess(distance_to_closed_polygon_m(location, WAYPOINTS), 0.05)
            self.assertGreater(min(haversine_m(location, cp) for cp in CHECKPOINTS), 40.0)

    def test_optional_enforcement_keeps_explicit_task_checkpoints(self) -> None:
        settings = make_settings()
        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        cycle = list(WAYPOINTS) + [WAYPOINTS[0]]
        plan = build_plan_cycle(settings, task, device, cycle, seed=7, now=1_700_000_000,
                                enforce_checkpoints=True)
        self.assertEqual(plan.checkpoint_policy, "required")
        self.assertEqual(plan.required_checkpoints, (0, 1, 2, 3, 4))
        for index in plan.required_checkpoints:
            checkpoint = CHECKPOINTS[index]
            self.assertLess(min(haversine_m(checkpoint, (p.lon, p.lat)) for p in plan.points), 0.01)

    def test_manager_defaults_to_pure_and_can_opt_into_auto_fill(self) -> None:
        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        manager = SimpleNamespace(amap=None)
        pure_config = AppConfig(run=make_settings()).with_waypoints(
            WAYPOINTS, source="local", include_checkpoints=False)
        pure_plan, pure_note = RunManager._build_plan_for(
            manager, pure_config, task, device, None)
        self.assertEqual(pure_plan.checkpoint_policy, "free")
        self.assertEqual(pure_plan.required_checkpoints, ())
        self.assertIn("仅按手选点闭合", pure_note)
        for point in pure_plan.points:
            self.assertLess(distance_to_closed_polygon_m((point.lon, point.lat), WAYPOINTS), 0.05)
            self.assertGreater(min(haversine_m((point.lon, point.lat), cp) for cp in CHECKPOINTS), 40.0)

        boosted_config = AppConfig(run=make_settings()).with_waypoints(
            WAYPOINTS, source="local", include_checkpoints=True)
        boosted_plan, boosted_note = RunManager._build_plan_for(
            manager, boosted_config, task, device, None)
        self.assertEqual(boosted_plan.checkpoint_policy, "required")
        self.assertEqual(boosted_plan.required_checkpoints, (0, 1, 2, 3, 4))
        self.assertIn("自动补齐", boosted_note)
        for index in boosted_plan.required_checkpoints:
            checkpoint = CHECKPOINTS[index]
            self.assertLess(min(haversine_m(checkpoint, (p.lon, p.lat)) for p in boosted_plan.points), 0.01)

    def test_amap_pure_does_not_send_task_points_to_planner(self) -> None:
        seen: list[tuple[tuple[float, float], ...]] = []

        class FakeAmap:
            def walking_cycle(self, ordered):
                seen.append(tuple(ordered))
                return list(WAYPOINTS) + [WAYPOINTS[0]]

        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        config = AppConfig(run=make_settings()).with_waypoints(
            WAYPOINTS, source="amap", include_checkpoints=False)
        plan, note = RunManager._build_plan_for(
            SimpleNamespace(amap=FakeAmap()), config, task, device, None)
        self.assertEqual(seen, [WAYPOINTS])
        self.assertEqual(plan.checkpoint_policy, "free")
        self.assertEqual(plan.required_checkpoints, ())
        self.assertIn("仅按手选点闭合", note)

    def test_config_store_persists_policy(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "config.json"
            store = ConfigStore(path)
            store.update_waypoints(WAYPOINTS, source="local", include_checkpoints=True)
            reloaded = ConfigStore(path).config
            self.assertEqual(reloaded.route_source, "local")
            self.assertTrue(reloaded.custom_route_include_checkpoints)
            self.assertEqual(reloaded.custom_route_points, WAYPOINTS)
            store.update_waypoints(WAYPOINTS, source="local", include_checkpoints=False)
            self.assertFalse(ConfigStore(path).config.custom_route_include_checkpoints)
            store.update_waypoints(WAYPOINTS, source="local")
            self.assertTrue(ConfigStore(path).config.custom_route_include_checkpoints)

    def test_finish_payload_only_marks_enforced_task_points(self) -> None:
        import tempfile
        from pathlib import Path

        class FakeClient:
            def __init__(self) -> None:
                self.finish_payload = None

            def set_logger(self, _log) -> None:
                pass

            def run_start(self, *_args, **_kwargs):
                return {"id": "record-1", "recordStartTime": "2026-12-30 18:00:00", "studentId": "qa"}

            def split_points(self, *_args, **_kwargs) -> None:
                pass

            def finish_run(self, payload, **_kwargs):
                self.finish_payload = payload
                return {"msg": "跑步完成"}

        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        with tempfile.TemporaryDirectory() as folder:
            for include, expected_policy, expected_marks, expected_yes in (
                (False, "free", "0", 0),
                (True, "required", "5", 5),
            ):
                path = Path(folder) / f"config-{include}.json"
                config = AppConfig(username="qa", password="qa",
                                   run=make_settings(quick_mode=True)).with_waypoints(
                    WAYPOINTS, source="local", include_checkpoints=include)
                from easyrun.config import save_config
                save_config(config, path)
                store = ConfigStore(path)
                client = FakeClient()
                manager = RunManager(store, client, split_delay=0.0)
                plan, _note = RunManager._build_plan_for(manager, store.config, task, device, None)
                self.assertEqual(plan.checkpoint_policy, expected_policy)
                manager._job = RunJob(
                    id="job-1", plan_id=plan.id, status=JobStatus.RUNNING,
                    total_points=plan.total_points,
                )
                manager._execute("job-1", plan)
                payload = client.finish_payload
                self.assertIsNotNone(payload)
                self.assertEqual(payload["recodeDislikes"], str(expected_marks))
                self.assertEqual(
                    sum(item["marked"] == "Y" for item in payload["manageList"]), expected_yes)
                for item in payload["manageList"]:
                    self.assertEqual(item["marked"] == "Y", item["index"] != "")

    def test_snap_moves_nearest_waypoints_without_adding_vertices(self) -> None:
        user_waypoints = (
            (CHECKPOINTS[3][0] + 0.00012, CHECKPOINTS[3][1] - 0.00010),
            (CHECKPOINTS[0][0] + 0.00010, CHECKPOINTS[0][1] + 0.00011),
            (CHECKPOINTS[4][0] - 0.00013, CHECKPOINTS[4][1] + 0.00009),
            (CHECKPOINTS[2][0] - 0.00009, CHECKPOINTS[2][1] - 0.00012),
            (CHECKPOINTS[1][0] - 0.00011, CHECKPOINTS[1][1] + 0.00010),
        )
        snapped = snap_waypoints_to_checkpoints(user_waypoints, CHECKPOINTS)
        self.assertEqual(len(snapped), len(user_waypoints))
        self.assertEqual(set(snapped), set(CHECKPOINTS))
        for target in CHECKPOINTS:
            self.assertEqual(sum(haversine_m(target, point) < 0.01 for point in snapped), 1)

    def test_snap_uses_distinct_waypoints_when_targets_share_a_favourite(self) -> None:
        waypoints = ((116.3900, 39.9000), (116.3950, 39.9000))
        targets = ((116.39001, 39.90001), (116.39002, 39.90002))
        snapped = snap_waypoints_to_checkpoints(waypoints, targets)
        self.assertEqual(len(snapped), 2)
        self.assertEqual(set(snapped), set(targets))

    def test_snap_with_fewer_waypoints_keeps_detour_local(self) -> None:
        required = select_required_indices(len(CHECKPOINTS), 5)
        targets = [CHECKPOINTS[index] for index in required]
        snapped = snap_waypoints_to_checkpoints(WAYPOINTS, targets)
        # Four waypoints snap in place; only the fifth checkpoint becomes an
        # extra vertex, inserted on its nearest edge instead of appended last.
        self.assertEqual(len(snapped), 5)
        self.assertEqual(set(snapped), set(targets))
        self.assertNotIn(WAYPOINTS[-1], snapped)
        self.assertGreater(haversine_m(snapped[-1], snapped[0]), 10.0)

    def test_manager_auto_fill_uses_snapped_waypoints_and_still_hits_every_target(self) -> None:
        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        config = AppConfig(run=make_settings()).with_waypoints(
            WAYPOINTS, source="local", include_checkpoints=True)
        plan, note = RunManager._build_plan_for(
            SimpleNamespace(amap=None), config, task, device, None)
        self.assertIn("就近吸附", note)
        self.assertEqual(plan.required_checkpoints, (0, 1, 2, 3, 4))
        for index in plan.required_checkpoints:
            checkpoint = CHECKPOINTS[index]
            self.assertTrue(any(
                haversine_m(checkpoint, (point.lon, point.lat)) < 0.01
                for point in plan.points))
        # The old append-all algorithm created nine vertices for this fixture.
        # Snapping keeps the route compact: four snapped corners plus one
        # locally inserted task checkpoint.
        expected_vertices = snap_waypoints_to_checkpoints(
            WAYPOINTS, [CHECKPOINTS[index] for index in plan.required_checkpoints])
        self.assertEqual(len(expected_vertices), 5)
        self.assertEqual(len(set(expected_vertices)), 5)

    def test_amap_auto_fill_sends_snapped_vertices_to_walking_planner(self) -> None:
        seen: list[tuple[tuple[float, float], ...]] = []

        class FakeAmap:
            def walking_cycle(self, ordered):
                seen.append(tuple(ordered))
                return list(ordered) + [ordered[0]]

        task = make_task()
        device = DeviceIdentity("device-1", "Test Phone")
        config = AppConfig(run=make_settings()).with_waypoints(
            WAYPOINTS, source="amap", include_checkpoints=True)
        plan, note = RunManager._build_plan_for(
            SimpleNamespace(amap=FakeAmap()), config, task, device, None)
        required = select_required_indices(len(CHECKPOINTS), 5)
        expected = list(snap_waypoints_to_checkpoints(
            WAYPOINTS, [CHECKPOINTS[index] for index in required]))
        self.assertEqual(seen, [tuple(expected)])
        self.assertIn("就近吸附", note)
        for index in plan.required_checkpoints:
            checkpoint = CHECKPOINTS[index]
            self.assertLess(min(
                haversine_m(checkpoint, (point.lon, point.lat)) for point in plan.points), 0.01)


if __name__ == "__main__":
    unittest.main()
