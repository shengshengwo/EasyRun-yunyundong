// 纯函数：参数联动与坐标投影。Node 测试可直接 import，不依赖 DOM。

export const FALLBACK_LIMITS = {
  dist_km: { min: 1.5, max: 10.0, step: 0.1 },
  duration_s: { min: 270, max: 3600, step: 10 },
  n_points: { min: 20, max: 500, step: 10 },
  marks: { min: 2, max: 5, step: 1 },
  cadence: { min: 140, max: 200, step: 1 },
};

export function clamp(value, min, max) {
  return Math.min(max, Math.max(min, value));
}

export function round(value, digits = 2) {
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

export function derivePace(distanceKm, durationS) {
  return round(durationS / 60 / distanceKm, 2);
}

export function snapDuration(value, limits = FALLBACK_LIMITS) {
  const { min, max, step } = limits.duration_s || FALLBACK_LIMITS.duration_s;
  const snapped = min + Math.round((Number(value) - min) / step) * step;
  return Math.round(clamp(snapped, min, max));
}

export function durationForPace(pace, distanceKm, limits = FALLBACK_LIMITS) {
  return snapDuration(Number(pace) * 60 * Number(distanceKm), limits);
}

export function withDistance(settings, value, limits = FALLBACK_LIMITS) {
  const spec = limits.dist_km || FALLBACK_LIMITS.dist_km;
  const dist = round(clamp(Number(value), spec.min, spec.max), 1);
  return { ...settings, dist_km: dist, pace: derivePace(dist, settings.duration_s) };
}

export function withDuration(settings, value, limits = FALLBACK_LIMITS) {
  const duration = snapDuration(value, limits);
  return {
    ...settings, duration_s: duration,
    pace: derivePace(settings.dist_km, duration),
  };
}

export function withPace(settings, value, limits = FALLBACK_LIMITS) {
  const duration = durationForPace(value, settings.dist_km, limits);
  return withDuration(settings, duration, limits);
}

export function withIntegerSetting(settings, key, value, limits = FALLBACK_LIMITS) {
  const spec = limits[key] || FALLBACK_LIMITS[key];
  const number = Math.round(clamp(Number(value), spec.min, spec.max));
  return { ...settings, [key]: number };
}

// 「自定义」模式的精确输入：不再按滑块步长取整，但仍限制在合法范围内。
export function withCustomDistance(settings, value, limits = FALLBACK_LIMITS) {
  const spec = limits.dist_km || FALLBACK_LIMITS.dist_km;
  const number = Number(value);
  if (!Number.isFinite(number)) return settings;
  const dist = round(clamp(number, spec.min, spec.max), 2);
  return { ...settings, dist_km: dist, pace: derivePace(dist, settings.duration_s) };
}

export function withCustomDuration(settings, value, limits = FALLBACK_LIMITS) {
  const spec = limits.duration_s || FALLBACK_LIMITS.duration_s;
  const number = Number(value);
  if (!Number.isFinite(number)) return settings;
  const duration = Math.round(clamp(number, spec.min, spec.max));
  return {
    ...settings, duration_s: duration,
    pace: derivePace(settings.dist_km, duration),
  };
}

export function withCustomPace(settings, value, limits = FALLBACK_LIMITS) {
  const spec = limits.duration_s || FALLBACK_LIMITS.duration_s;
  const distance = Number(settings.dist_km);
  const number = Number(value);
  if (!Number.isFinite(number) || !Number.isFinite(distance) || distance <= 0) return settings;
  const duration = Math.round(clamp(number * 60 * distance, spec.min, spec.max));
  return {
    ...settings, duration_s: duration,
    pace: derivePace(distance, duration),
  };
}

export function snapIntegerToStep(settings, key, value, limits = FALLBACK_LIMITS) {
  const spec = limits[key] || FALLBACK_LIMITS[key];
  const number = Number(value);
  if (!Number.isFinite(number)) return settings;
  const clamped = clamp(number, spec.min, spec.max);
  const snapped = spec.min + Math.round((clamped - spec.min) / spec.step) * spec.step;
  return { ...settings, [key]: Math.round(clamp(snapped, spec.min, spec.max)) };
}

export function formatDuration(seconds) {
  const total = Math.max(0, Math.round(seconds));
  return `${Math.floor(total / 60)}:${String(total % 60).padStart(2, '0')}`;
}

function clockMinutes(text) {
  if (!text) return null;
  const parts = String(text).split(':').map(Number);
  if (parts.length < 2 || parts.some((n) => !Number.isFinite(n))) return null;
  return parts[0] * 60 + parts[1];
}

function withinWindow(nowMinutes, start, end) {
  if (start === null || end === null || start === end) return true;
  return start < end ? nowMinutes >= start && nowMinutes <= end : nowMinutes >= start || nowMinutes <= end;
}

export function evaluateRequirements(settings, gender, rules, availableCheckpoints = null,
  taskRules = null, now = null) {
  const genders = (rules && rules.genders) || [];
  const rule = genders.find((item) => item.id === gender);
  if (!rule) return { passed: false, gender, reasons: ['请选择女生或男生达标标准'] };
  const task = taskRules || {};
  const reasons = [];
  const minMarks = Math.max(rule.minMarks || 2, task.minMarks || 0);
  if (settings.marks < minMarks) {
    reasons.push(`打卡点不足：要求不少于 ${minMarks} 个，当前 ${settings.marks} 个`);
  }
  if (availableCheckpoints !== null && availableCheckpoints !== undefined
      && settings.marks > availableCheckpoints) {
    reasons.push(`打卡点设置过多：当前任务只有 ${availableCheckpoints} 个可用打卡点，设置为 ${settings.marks} 个`);
  }
  const minDistance = Math.max(rule.minDistanceKm, task.minDistanceKm || 0);
  if (settings.dist_km + 1e-9 < minDistance) {
    const source = (task.minDistanceKm || 0) > rule.minDistanceKm ? '任务卡' : rule.label;
    reasons.push(`距离不足：${source}要求至少 ${minDistance.toFixed(1)} 公里，当前 ${Number(settings.dist_km).toFixed(1)} 公里`);
  }
  if (task.maxDistanceKm && settings.dist_km - 1e-9 > task.maxDistanceKm) {
    reasons.push(`距离超出任务上限：最多 ${Number(task.maxDistanceKm).toFixed(1)} 公里，当前 ${Number(settings.dist_km).toFixed(1)} 公里`);
  }
  const targetTimeS = settings.duration_s * rule.minDistanceKm / settings.dist_km;
  if (targetTimeS - 1e-9 > rule.maxDurationS) {
    reasons.push(`超时：${rule.label}要求完成 ${rule.minDistanceKm.toFixed(1)} 公里不超过 ${rule.maxMinutes.toFixed(2)} 分钟，按当前配速需要 ${(targetTimeS / 60).toFixed(2)} 分钟`);
  }
  const pace = settings.duration_s / 60 / settings.dist_km;
  const paceMin = Math.max(rule.paceMin, task.minPace || 0);
  const paceMax = task.maxPace ? Math.min(rule.paceMax, task.maxPace) : rule.paceMax;
  if (pace + 1e-9 < paceMin) {
    reasons.push(`配速过快：要求在 ${paceMin.toFixed(1)}–${paceMax.toFixed(1)} min/km 之间，当前 ${pace.toFixed(2)} min/km`);
  } else if (pace - 1e-9 > paceMax) {
    reasons.push(`配速过慢：要求在 ${paceMin.toFixed(1)}–${paceMax.toFixed(1)} min/km 之间，当前 ${pace.toFixed(2)} min/km`);
  }
  const cadenceMin = task.minCadence ?? 0;
  const cadenceMax = task.maxCadence ?? 999;
  if ((settings.cadence_mode || 'variable') === 'constant'
      && (settings.cadence < cadenceMin || settings.cadence > cadenceMax)) {
    reasons.push(`步频不符合任务卡：要求 ${task.minCadence ?? '不限'}–${task.maxCadence ?? '不限'} spm，当前 ${settings.cadence} spm`);
  } else if ((settings.cadence_mode || 'variable') === 'variable') {
    const availableMin = Math.max(140, task.minCadence || 140);
    const availableMax = Math.min(200, task.maxCadence || 200);
    if (availableMin > availableMax) {
      reasons.push(`步频不符合任务卡：自动变化可用 140–200 spm，与任务要求 ${task.minCadence ?? '不限'}–${task.maxCadence ?? '不限'} spm 无交集`);
    }
  }
  const moment = now || new Date();
  const nowMinutes = moment.getHours() * 60 + moment.getMinutes();
  const hardEnd = clockMinutes(rules.latestTime || '22:00') ?? 22 * 60;
  const taskStart = clockMinutes(task.dayStart);
  const taskEnd = clockMinutes(task.dayEnd);
  const dayStart = taskStart === null ? 0 : taskStart;
  const dayEnd = taskEnd === null ? hardEnd : Math.min(taskEnd, hardEnd);
  if (!withinWindow(nowMinutes, dayStart, dayEnd)) {
    const textClock = (m) => `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
    reasons.push(`不在任务有效时段：允许 ${textClock(dayStart)}–${textClock(dayEnd)}，当前 ${String(moment.getHours()).padStart(2, '0')}:${String(moment.getMinutes()).padStart(2, '0')}`);
  }
  return { passed: reasons.length === 0, gender: rule.id, reasons };
}

export const ROUTE_LABELS = {
  loop: '环线',
  outback: '往返',
  eight: '交叉线',
};

export function projectRoute(points, checkpoints = [], width = 800, height = 520, padding = 74) {
  const all = [...points, ...checkpoints];
  if (!all.length) return { path: '', points: [], checkpoints: [] };
  const meanLat = all.reduce((sum, p) => sum + Number(p.lat), 0) / all.length;
  const kx = Math.cos((meanLat * Math.PI) / 180) * 111320;
  const ky = 110540;
  const px = (p) => Number(p.lon) * kx;
  const py = (p) => Number(p.lat) * ky;
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const p of all) {
    const x = px(p), y = py(p);
    minX = Math.min(minX, x); maxX = Math.max(maxX, x);
    minY = Math.min(minY, y); maxY = Math.max(maxY, y);
  }
  const spanX = Math.max(maxX - minX, 1e-6);
  const spanY = Math.max(maxY - minY, 1e-6);
  const scale = Math.min((width - padding * 2) / spanX, (height - padding * 2) / spanY);
  const offsetX = (width - spanX * scale) / 2;
  const offsetY = (height - spanY * scale) / 2;
  const project = (p) => {
    const x = offsetX + (px(p) - minX) * scale;
    const y = height - offsetY - (py(p) - minY) * scale;
    return [round(x, 2), round(y, 2)];
  };
  const projected = points.map((p) => {
    const [x, y] = project(p);
    return { x, y, source: p };
  });
  const path = projected.map((p, index) => `${index ? 'L' : 'M'}${p.x} ${p.y}`).join(' ');
  return {
    path,
    points: projected,
    checkpoints: checkpoints.map((p) => {
      const [x, y] = project(p);
      return { x, y, source: p };
    }),
  };
}

// 高德静态地图（Web 墨卡托）像素 ↔ 经纬度：点击地图加点、把路线和任务点画回底图共用同一套换算。
function mapWorldSize(zoom) {
  return 256 * (2 ** zoom);
}

function projectMercator(lon, lat, zoom) {
  const size = mapWorldSize(zoom);
  const clamped = Math.max(-85.05112878, Math.min(85.05112878, Number(lat)));
  const sin = Math.sin((clamped * Math.PI) / 180);
  const y = 0.5 - Math.log((1 + sin) / (1 - sin)) / (4 * Math.PI);
  return [((Number(lon) + 180) / 360) * size, y * size];
}

export function lngLatToMapPixel(lon, lat, center, zoom, width = 800, height = 600) {
  const [cx, cy] = projectMercator(center.lon, center.lat, zoom);
  const [px, py] = projectMercator(lon, lat, zoom);
  return [round(width / 2 + px - cx, 2), round(height / 2 + py - cy, 2)];
}

export function mapPixelToLngLat(x, y, center, zoom, width = 800, height = 600) {
  const size = mapWorldSize(zoom);
  const [cx, cy] = projectMercator(center.lon, center.lat, zoom);
  const worldX = cx + (Number(x) - width / 2);
  const worldY = cy + (Number(y) - height / 2);
  const lon = (worldX / size) * 360 - 180;
  const lat = (Math.atan(Math.sinh(Math.PI * (1 - (2 * worldY) / size))) * 180) / Math.PI;
  return { lon: round(lon, 6), lat: round(lat, 6) };
}
