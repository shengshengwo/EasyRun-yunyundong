"""纯函数轨迹规划：输入任务卡与参数，输出固定、可复现、经过打卡点的 RunPlan。"""
from __future__ import annotations

import math
import random
import secrets
import time
from typing import Iterable, Sequence

from .errors import PlanError
from .models import (DeviceIdentity, RunPlan, RunSettings, TaskCard, TrackPoint,
                     new_id)

Coordinate = tuple[float, float]
REQUIRED_PRIORITY = (0, 1, 2, 3, 5)


def haversine_m(a: Coordinate, b: Coordinate) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlon, dlat = lon2 - lon1, lat2 - lat1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(h)))


def select_required_indices(checkpoint_count: int, marks: int) -> tuple[int, ...]:
    if checkpoint_count < marks:
        raise PlanError(
            f"任务只有 {checkpoint_count} 个打卡点，无法生成需要踩 {marks} 个点的计划",
            code="checkpoint_error")
    preferred = [index for index in REQUIRED_PRIORITY if index < checkpoint_count]
    if len(preferred) < marks:
        preferred.extend(index for index in range(checkpoint_count) if index not in preferred)
    return tuple(preferred[:marks])


def validate_required_indices(indices: Sequence[int], checkpoint_count: int,
                              marks: int) -> tuple[int, ...]:
    """校验自定义路线显式指定的打卡点顺序（0 基、无重复、数量等于踩点数）。"""
    values = tuple(indices)
    if len(values) != marks:
        raise PlanError(f"自定义路线选了 {len(values)} 个点，与当前踩点数 {marks} 不一致",
                        code="route_invalid")
    if len(set(values)) != len(values):
        raise PlanError("自定义路线不能重复选择打卡点", code="route_invalid")
    if any(isinstance(value, bool) or not isinstance(value, int)
           or not 0 <= value < checkpoint_count for value in values):
        raise PlanError("自定义路线包含当前任务不存在的打卡点，请重新选择",
                        code="route_invalid")
    return values


def _distance_to_segment_m(point: Coordinate, start: Coordinate,
                           end: Coordinate) -> tuple[float, float]:
    """Return (distance, progress 0..1) from point to the planar segment start→end."""
    lat0 = math.radians((start[1] + end[1] + point[1]) / 3.0)
    lon_scale = 111320.0 * max(0.1, math.cos(lat0))
    lat_scale = 111320.0
    px, py = (point[0] - start[0]) * lon_scale, (point[1] - start[1]) * lat_scale
    dx, dy = (end[0] - start[0]) * lon_scale, (end[1] - start[1]) * lat_scale
    length_sq = dx * dx + dy * dy
    if length_sq <= 1e-9:
        return math.hypot(px, py), 0.0
    progress = min(1.0, max(0.0, (px * dx + py * dy) / length_sq))
    return math.hypot(px - progress * dx, py - progress * dy), progress


def _collapse_adjacent_vertices(vertices: Sequence[Coordinate],
                                tolerance_m: float = 0.01) -> list[Coordinate]:
    compact: list[Coordinate] = []
    for point in vertices:
        if not compact or haversine_m(compact[-1], point) > tolerance_m:
            compact.append(point)
    if len(compact) > 1 and haversine_m(compact[-1], compact[0]) <= tolerance_m:
        compact.pop()
    return compact


def snap_waypoints_to_checkpoints(waypoints: Sequence[Coordinate],
                                  targets: Sequence[Coordinate]) -> tuple[Coordinate, ...]:
    """Keep the user's route shape and make it pass required checkpoints.

    Every required checkpoint is assigned to a distinct nearest waypoint
    (minimum total displacement over all assignments, not a greedy pick), and
    that waypoint is moved exactly onto the checkpoint. The vertex order and
    count therefore stay unchanged whenever enough waypoints exist.

    If there are fewer waypoints than checkpoints, the remaining checkpoints
    are inserted on the nearest polygon edge instead of being appended at the
    end. This keeps any unavoidable detour local instead of crossing the whole
    route.
    """
    vertices = [(float(lon), float(lat)) for lon, lat in waypoints]
    required = [(float(lon), float(lat)) for lon, lat in targets]
    if not vertices or not required:
        return tuple(vertices)

    # State: used-checkpoint mask -> (total displacement metres, waypoint per checkpoint).
    assignments: dict[int, tuple[float, list[int]]] = {0: (0.0, [-1] * len(required))}
    for waypoint_index, waypoint in enumerate(vertices):
        updated = dict(assignments)
        for mask, (cost, mapping) in assignments.items():
            for target_index, target in enumerate(required):
                bit = 1 << target_index
                if mask & bit:
                    continue
                new_mask = mask | bit
                new_cost = cost + haversine_m(target, waypoint)
                previous = updated.get(new_mask)
                if previous is None or new_cost < previous[0] - 1e-9:
                    new_mapping = list(mapping)
                    new_mapping[target_index] = waypoint_index
                    updated[new_mask] = (new_cost, new_mapping)
        assignments = updated

    # Prefer assigning as many checkpoints as possible; break ties by total movement.
    _, (_, mapping) = min(assignments.items(),
                          key=lambda item: (-item[0].bit_count(), item[1][0]))
    adjusted = list(vertices)
    remaining: list[Coordinate] = []
    for target_index, waypoint_index in enumerate(mapping):
        if waypoint_index >= 0:
            adjusted[waypoint_index] = required[target_index]
        else:
            remaining.append(required[target_index])
    compact = _collapse_adjacent_vertices(adjusted)
    if not remaining:
        return tuple(compact)

    if len(compact) < 2:
        compact.extend(remaining)
        return tuple(compact)

    # Only needed when the number of checkpoints exceeds the number of waypoints.
    insertions: list[list[tuple[float, Coordinate]]] = [[] for _ in compact]
    for target in remaining:
        if any(haversine_m(target, vertex) <= 0.01 for vertex in compact):
            continue
        best_edge, best_distance, best_progress = 0, float("inf"), 0.0
        for index, start in enumerate(compact):
            end = compact[(index + 1) % len(compact)]
            distance, progress = _distance_to_segment_m(target, start, end)
            if distance < best_distance:
                best_edge, best_distance, best_progress = index, distance, progress
        insertions[best_edge].append((best_progress, target))

    snapped: list[Coordinate] = []
    for index, vertex in enumerate(compact):
        snapped.append(vertex)
        for _, target in sorted(insertions[index], key=lambda item: item[0]):
            snapped.append(target)
    return tuple(snapped)


def _route_pattern(ordered: Sequence[Coordinate], route: str) -> list[Coordinate]:
    if route == "outback":
        return list(ordered) + list(ordered[-2::-1])
    if route == "eight":
        mid = (len(ordered) + 1) // 2
        first, second = list(ordered[:mid]), list(ordered[mid:])
        return first + second[::-1] + first[::-1] + second
    return list(ordered) + list(ordered)


def _build_cycle_dense(pattern: Sequence[Coordinate], target_m: float,
                       step_m: float = 5.0) -> tuple[list[Coordinate], list[float]]:
    cycle = list(pattern) + [pattern[0]]
    cycle_length = sum(haversine_m(a, b) for a, b in zip(cycle, cycle[1:]))
    if cycle_length < 0.5:
        raise PlanError("打卡点几乎重合，无法生成有效路线", code="checkpoint_error")
    repeats = max(1, int(math.ceil(target_m / cycle_length)) + 1)
    dense: list[Coordinate] = [cycle[0]]
    cumulative = [0.0]
    total = 0.0
    for _ in range(repeats):
        for a, b in zip(cycle, cycle[1:]):
            segment = haversine_m(a, b)
            if segment < 1e-6:
                continue
            steps = max(1, int(math.ceil(segment / step_m)))
            piece = segment / steps
            for step in range(1, steps + 1):
                fraction = step / steps
                dense.append((a[0] + (b[0] - a[0]) * fraction,
                              a[1] + (b[1] - a[1]) * fraction))
                total += piece
                cumulative.append(total)
            if total >= target_m:
                return dense, cumulative
    return dense, cumulative


def _resample(dense: Sequence[Coordinate], cumulative: Sequence[float],
              target_m: float, count: int) -> list[Coordinate]:
    output: list[Coordinate] = []
    cursor = 0
    last = len(dense) - 1
    for index in range(count):
        distance = target_m * index / (count - 1)
        while cursor < last - 1 and cumulative[cursor + 1] < distance:
            cursor += 1
        span = cumulative[cursor + 1] - cumulative[cursor]
        fraction = 0.0 if span <= 1e-9 else (distance - cumulative[cursor]) / span
        fraction = min(1.0, max(0.0, fraction))
        a, b = dense[cursor], dense[cursor + 1]
        output.append((a[0] + (b[0] - a[0]) * fraction,
                       a[1] + (b[1] - a[1]) * fraction))
    return output


def _snap_required(samples: list[Coordinate], ordered: Sequence[Coordinate]) -> None:
    used: set[int] = set()
    for checkpoint in ordered:
        choices = [(haversine_m(checkpoint, point), index)
                   for index, point in enumerate(samples) if index not in used]
        if not choices:
            return
        _distance, nearest = min(choices)
        samples[nearest] = checkpoint
        used.add(nearest)


def _drift(point: Coordinate, amplitude_m: float, rng: random.Random) -> Coordinate:
    if amplitude_m <= 0:
        return point
    lat_m = 111320.0
    lon_m = 111320.0 * max(0.1, math.cos(math.radians(point[1])))
    return (point[0] + rng.uniform(-amplitude_m, amplitude_m) / lon_m,
            point[1] + rng.uniform(-amplitude_m, amplitude_m) / lat_m)


def _validated_checkpoints(checkpoints: Iterable[Coordinate]) -> tuple[Coordinate, ...]:
    result: list[Coordinate] = []
    for item in checkpoints:
        try:
            lon, lat = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError) as exc:
            raise PlanError("任务打卡点坐标格式无效", code="checkpoint_error") from exc
        if not (math.isfinite(lon) and math.isfinite(lat)
                and -180 <= lon <= 180 and -90 <= lat <= 90):
            raise PlanError("任务打卡点坐标超出合法范围", code="checkpoint_error")
        result.append((lon, lat))
    if not result:
        raise PlanError("任务卡没有可用打卡点", code="checkpoint_error")
    return tuple(result)


def _cadence_bounds(task: TaskCard | None) -> tuple[float, float]:
    lower, upper = 140.0, 200.0
    rules = task.rules if task is not None else None
    if rules is not None:
        if rules.min_cadence is not None:
            lower = max(lower, float(rules.min_cadence))
        if rules.max_cadence is not None:
            upper = min(upper, float(rules.max_cadence))
    return (lower, upper) if lower <= upper else (140.0, 200.0)


def _cadence_values(settings: RunSettings, count: int,
                    bounds: tuple[float, float], rng: random.Random) -> list[float]:
    """固定模式逐点恒定；自动模式在任务允许区间内平滑起伏并保持平均基准。"""
    if settings.cadence_mode == "constant":
        return [float(settings.cadence)] * count
    lower, upper = bounds
    span = upper - lower
    if span < 0.2:
        return [round((lower + upper) / 2.0, 1)] * count
    # 自动模式不固定使用隐藏的基准值：每轮在安全区间内选自己的中心，并做明显但平滑的起伏。
    amplitude = min(6.0, span / 2.0)
    preferred = 170.0 + rng.uniform(-5.5, 5.5)
    center = min(upper - amplitude, max(lower + amplitude, preferred))
    phase = rng.uniform(0.0, 2.0 * math.pi)
    cycles = rng.uniform(1.2, 2.3)
    raw: list[float] = []
    for index in range(count):
        progress = index / (count - 1) if count > 1 else 0.0
        wave = 0.82 * math.sin(2.0 * math.pi * cycles * progress + phase)
        raw.append(wave + rng.uniform(-0.18, 0.18))
    mean = sum(raw) / count
    centered = [value - mean for value in raw]
    peak = max(abs(value) for value in centered) or 1.0
    return [round(min(upper, max(lower, center + amplitude * value / peak)), 1)
            for value in centered]


def _speed_values(base_pace: float, count: int, rng: random.Random) -> list[float]:
    """生成逐点 speed 字段（与旧版一致的配速量纲，min/km）：快跑红→橙过渡→绿色休息。"""
    if count <= 1 or base_pace <= 0:
        return [base_pace] * count
    # 长周期体力曲线：两次明显的「快跑—疲劳减速—走路休息—恢复」。
    # 数值越小越快（红），越大越慢（绿）；归一化后整轮平均配速仍等于目标配速。
    profile = (
        (0.00, 0.95), (0.05, 0.82), (0.14, 0.78), (0.22, 0.87),
        (0.28, 1.02), (0.33, 1.34), (0.41, 1.55), (0.47, 1.32),
        (0.54, 0.98), (0.61, 0.81), (0.69, 0.78), (0.77, 0.88),
        (0.83, 1.04), (0.88, 1.36), (0.94, 1.48), (1.00, 0.90),
    )
    raw: list[float] = []
    for index in range(count):
        progress = index / (count - 1)
        segment = len(profile) - 2
        for position in range(len(profile) - 1):
            if progress <= profile[position + 1][0]:
                segment = position
                break
        start_t, start_value = profile[segment]
        end_t, end_value = profile[segment + 1]
        span = max(1e-9, end_t - start_t)
        local = min(1.0, max(0.0, (progress - start_t) / span))
        eased = 0.5 - 0.5 * math.cos(math.pi * local)
        target = start_value + (end_value - start_value) * eased
        raw.append(target + rng.uniform(-0.012, 0.012))
    mean = sum(raw) / count
    factors = [value / mean for value in raw]
    return [round(base_pace * value, 3) for value in factors]


def generate_points(settings: RunSettings, checkpoints: Iterable[Coordinate], *,
                    seed: int | None = None, now: float | None = None,
                    required_indices: Sequence[int] | None = None,
                    cadence_bounds: tuple[float, float] | None = None,
                    ) -> tuple[tuple[TrackPoint, ...], tuple[int, ...], int]:
    """生成固定轨迹。相同输入与 seed 必定得到相同结果。"""
    cps = _validated_checkpoints(checkpoints)
    required = (select_required_indices(len(cps), settings.marks)
                if required_indices is None
                else validate_required_indices(required_indices, len(cps), settings.marks))
    ordered = [cps[index] for index in required]
    pattern = _route_pattern(ordered, settings.route)
    target_m = settings.dist_km * 1000.0
    dense, cumulative = _build_cycle_dense(pattern, target_m)
    samples = _resample(dense, cumulative, target_m, settings.n_points)
    _snap_required(samples, ordered)

    actual_seed = secrets.randbits(63) if seed is None else int(seed)
    rng = random.Random(actual_seed)
    cadence_rng = random.Random(actual_seed ^ 0x5CAD3)
    cadences = _cadence_values(settings, len(samples),
                               cadence_bounds or _cadence_bounds(None), cadence_rng)
    base_pace = settings.duration_s / (60.0 * settings.dist_km)
    speed_rng = random.Random(actual_seed ^ 0x5EED)
    speeds = _speed_values(base_pace, len(samples), speed_rng)
    start_epoch = int(time.time() if now is None else now) - settings.duration_s
    drift_m = 5.0 if settings.drift else 0.0
    points: list[TrackPoint] = []
    for index, sample in enumerate(samples):
        lon, lat = _drift(sample, drift_m, rng)
        mileage = target_m * index / (settings.n_points - 1)
        run_time = int(round(settings.duration_s * index / (settings.n_points - 1)))
        speed = speeds[index]
        points.append(TrackPoint(
            lon=lon, lat=lat, run_mileage=mileage, run_time=run_time,
            speed=speed, timestamp=start_epoch + run_time, cadence=cadences[index],
        ))
    return tuple(points), required, actual_seed


def build_plan(settings: RunSettings, task: TaskCard, device: DeviceIdentity, *,
               seed: int | None = None, now: float | None = None,
               required_indices: Sequence[int] | None = None) -> RunPlan:
    created_epoch = time.time() if now is None else now
    points, required, actual_seed = generate_points(
        settings, task.checkpoints, seed=seed, now=created_epoch,
        required_indices=required_indices, cadence_bounds=_cadence_bounds(task))
    return RunPlan(
        id=new_id("plan"), created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created_epoch)),
        settings=settings, task=task, device=device,
        required_checkpoints=required, points=points, seed=actual_seed,
    )


def generate_points_from_cycle(settings: RunSettings, checkpoints: Iterable[Coordinate],
                               cycle: Sequence[Coordinate], *, seed: int | None = None,
                               now: float | None = None,
                               required_indices: Sequence[int] | None = None,
                               cadence_bounds: tuple[float, float] | None = None,
                               enforce_checkpoints: bool = True,
                               ) -> tuple[tuple[TrackPoint, ...], tuple[int, ...], int]:
    """沿闭合路网循环（例如高德步行或纯自定义路线），重采样为目标里程与点数。

    enforce_checkpoints=False 时只使用给定的 cycle，不挑选、不追加、不吸附
    任务打卡点；纯自定义路线走这条分支。默认 True 保持自动/补齐路线原行为。
    """
    cps = _validated_checkpoints(checkpoints)
    if enforce_checkpoints:
        required = (select_required_indices(len(cps), settings.marks)
                    if required_indices is None
                    else validate_required_indices(required_indices, len(cps), settings.marks))
        ordered = [cps[index] for index in required]
    else:
        required = ()
        ordered = []
    vertices: list[Coordinate] = []
    for item in cycle:
        lon, lat = float(item[0]), float(item[1])
        if not vertices or haversine_m(vertices[-1], (lon, lat)) > 0.01:
            vertices.append((lon, lat))
    if len(vertices) < 3:
        raise PlanError("高德规划路线点不足", code="amap_failed", status=502)
    if haversine_m(vertices[-1], vertices[0]) > 0.5:
        vertices.append(vertices[0])
    target_m = settings.dist_km * 1000.0
    dense: list[Coordinate] = [vertices[0]]
    cumulative = [0.0]
    while cumulative[-1] < target_m:
        for point in vertices[1:]:
            previous = dense[-1]
            segment = haversine_m(previous, point)
            if segment < 1e-6:
                continue
            cumulative.append(cumulative[-1] + segment)
            dense.append(point)
            if cumulative[-1] >= target_m:
                break
    if len(dense) < 3:
        raise PlanError("高德规划路线过短", code="amap_failed", status=502)
    samples = _resample(dense, cumulative, target_m, settings.n_points)
    if enforce_checkpoints:
        _snap_required(samples, ordered)
    actual_seed = secrets.randbits(63) if seed is None else int(seed)
    rng = random.Random(actual_seed)
    cadence_rng = random.Random(actual_seed ^ 0x5CAD3)
    cadences = _cadence_values(settings, len(samples),
                               cadence_bounds or _cadence_bounds(None), cadence_rng)
    base_pace = settings.duration_s / (60.0 * settings.dist_km)
    speed_rng = random.Random(actual_seed ^ 0x5EED)
    speeds = _speed_values(base_pace, len(samples), speed_rng)
    start_epoch = int(time.time() if now is None else now) - settings.duration_s
    drift_m = 5.0 if settings.drift else 0.0
    points: list[TrackPoint] = []
    for index, sample in enumerate(samples):
        lon, lat = _drift(sample, drift_m, rng)
        mileage = target_m * index / (settings.n_points - 1)
        run_time = int(round(settings.duration_s * index / (settings.n_points - 1)))
        speed = speeds[index]
        points.append(TrackPoint(lon, lat, mileage, run_time, speed,
                                 start_epoch + run_time, cadences[index]))
    return tuple(points), required, actual_seed


def build_plan_cycle(settings: RunSettings, task: TaskCard, device: DeviceIdentity,
                     cycle: Sequence[Coordinate], *, seed: int | None = None,
                     now: float | None = None,
                     required_indices: Sequence[int] | None = None,
                     enforce_checkpoints: bool = True) -> RunPlan:
    created_epoch = time.time() if now is None else now
    points, required, actual_seed = generate_points_from_cycle(
        settings, task.checkpoints, cycle, seed=seed, now=created_epoch,
        required_indices=required_indices, cadence_bounds=_cadence_bounds(task),
        enforce_checkpoints=enforce_checkpoints)
    return RunPlan(
        id=new_id("plan"), created_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(created_epoch)),
        settings=settings, task=task, device=device,
        required_checkpoints=required, points=points, seed=actual_seed,
        checkpoint_policy="required" if enforce_checkpoints else "free",
    )


def build_plan_amap(settings: RunSettings, task: TaskCard, device: DeviceIdentity,
                    cycle: Sequence[Coordinate], *, seed: int | None = None,
                    now: float | None = None,
                    required_indices: Sequence[int] | None = None,
                    enforce_checkpoints: bool = True) -> RunPlan:
    return build_plan_cycle(settings, task, device, cycle, seed=seed, now=now,
                            required_indices=required_indices,
                            enforce_checkpoints=enforce_checkpoints)


def checkpoint_distances(plan: RunPlan, checkpoints: Sequence[Coordinate] | None = None) -> list[float]:
    """诊断/测试用：每个应踩打卡点到计划轨迹最近点的距离（米）。"""
    source = list(plan.task.checkpoints if checkpoints is None else checkpoints)
    return [min(haversine_m(source[index], (p.lon, p.lat)) for p in plan.points)
            for index in plan.required_checkpoints]
