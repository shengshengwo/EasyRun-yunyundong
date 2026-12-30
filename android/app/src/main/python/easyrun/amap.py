"""可选高德步行路线服务：只在用户启用并自备 Web 服务 Key 时调用。"""
from __future__ import annotations

import json
import hashlib
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, Sequence

from .errors import PlanError
from .track import haversine_m


def _redact(text: str, *secrets: str) -> str:
    """先替换更长的凭据，避免短 Key 是密钥子串时留下半截明文。"""
    cleaned = text
    for value in sorted((item for item in secrets if item), key=len, reverse=True):
        cleaned = cleaned.replace(value, "***")
    return cleaned


class AmapPlanner:
    ENDPOINT = "https://restapi.amap.com/v3/direction/walking"
    STATIC_ENDPOINT = "https://restapi.amap.com/v3/staticmap"

    def __init__(self, key_provider: Callable[[], str], *,
                 secret_provider: Callable[[], str] | None = None,
                 opener=None, timeout: float = 10.0,
                 request_interval: float | None = None, max_retries: int = 4,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._key_provider = key_provider
        self._secret_provider = secret_provider or (lambda: "")
        self._open = opener or urllib.request.urlopen
        self.timeout = timeout
        # 真实联网默认限速约 3 次/秒；测试注入 fake opener 时默认不等待。
        self.request_interval = max(0.0, float(
            request_interval if request_interval is not None else (0.36 if opener is None else 0.0)))
        self.max_retries = max(0, int(max_retries))
        self._sleep = sleep
        self._clock = clock
        self._throttle_lock = threading.Lock()
        self._last_request_at: float | None = None
        self._cache_lock = threading.Lock()
        self._walking_cache: OrderedDict[tuple[str, str], tuple[tuple[float, float], ...]] = OrderedDict()
        self._map_cache: OrderedDict[tuple[float, float, int, int, int, int], tuple[bytes, str]] = OrderedDict()

    def _cache_get(self, cache, key):
        with self._cache_lock:
            value = cache.get(key)
            if value is not None:
                cache.move_to_end(key)
            return value

    def _cache_put(self, cache, key, value, limit: int) -> None:
        with self._cache_lock:
            cache[key] = value
            cache.move_to_end(key)
            while len(cache) > limit:
                cache.popitem(last=False)

    @staticmethod
    def _hint(raw_info: str) -> str:
        return {
            "INVALID_USER_KEY": "高德 Key 无效，请确认是「Web服务」类型的 Key",
            "USERKEY_PLAT_NOMATCH": "当前 Key 绑定的不是「Web服务」平台；请在高德控制台新建一个服务平台为「Web服务」的 Key（Web端 JS API、Android、iOS 的 Key 都不能用于后端路线）。填写安全密钥不能解决此错误",
            "INVALID_USER_SIGNATURE": "安全密钥不正确或数字签名校验失败",
            "MISSING_USER_SIGNATURE": "该 Key 已启用数字签名，请同时填写高德安全密钥",
            "CUQPS_HAS_EXCEEDED_THE_LIMIT": "高德同一服务请求过于频繁，已自动限速并重试仍未成功，请稍等几秒再点生成",
            "CKQPS_HAS_EXCEEDED_THE_LIMIT": "高德该 Key 的接口请求过于频繁，已自动限速并重试仍未成功，请稍等几秒再试",
            "CQPS_HAS_EXCEEDED_THE_LIMIT": "高德账号接口总请求过于频繁，已自动限速并重试仍未成功，请稍等几秒再试",
            "QPS_HAS_EXCEEDED_THE_LIMIT": "高德接口请求过于频繁，已自动限速并重试仍未成功，请稍等几秒再试",
            "ACCESS_TOO_FREQUENT": "高德接口访问过于频繁，已自动限速并重试仍未成功，请稍等几秒再试",
            "DAILY_QUERY_OVER_LIMIT": "高德今日接口额度已用完，请明天再试或更换更高额度的 Key",
            "USER_DAILY_QUERY_OVER_LIMIT": "该高德账号今日接口额度已用完，请明天再试或更换更高额度的 Key",
        }.get(raw_info, "")

    RATE_LIMIT_CODES = frozenset({
        "CUQPS_HAS_EXCEEDED_THE_LIMIT", "CKQPS_HAS_EXCEEDED_THE_LIMIT",
        "CQPS_HAS_EXCEEDED_THE_LIMIT", "QPS_HAS_EXCEEDED_THE_LIMIT",
        "ACCESS_TOO_FREQUENT",
    })

    def _throttle(self) -> None:
        if self.request_interval <= 0:
            return
        with self._throttle_lock:
            if self._last_request_at is not None:
                wait = self.request_interval - (self._clock() - self._last_request_at)
                if wait > 0:
                    self._sleep(wait)
            self._last_request_at = self._clock()

    def _retry_delay(self, attempt: int) -> float:
        return min(5.0, 0.8 * (2 ** attempt))

    def _credentials(self) -> tuple[str, str]:
        key = str(self._key_provider() or "").strip()
        if not key:
            raise PlanError("尚未配置高德 Web 服务 Key，请先在「定制路线」填写",
                            code="amap_key_missing", status=422)
        return key, str(self._secret_provider() or "").strip()

    @staticmethod
    def _sign(params: dict[str, str], secret: str) -> None:
        if not secret:
            return
        # 高德 Web 服务数字签名：参数按 ASCII 升序拼接后直接追加安全密钥，再 MD5。
        canonical = "&".join(f"{name}={params[name]}" for name in sorted(params))
        params["sig"] = hashlib.md5((canonical + secret).encode("utf-8")).hexdigest()

    def _request(self, url: str, key: str, secret: str, action: str = "路线"):
        request = urllib.request.Request(url, method="GET",
                                         headers={"User-Agent": "EasyRun/1.0.4"})
        try:
            with self._open(request, timeout=self.timeout) as response:
                return response.read()
        except Exception as exc:
            message = _redact(str(exc), key, secret)
            # 不把含 Key/签名的原始 URL 作为异常链带到上层日志。
            raise PlanError(f"高德{action}请求失败：{message}", code="amap_failed", status=502) from None

    def walking(self, origin: tuple[float, float], destination: tuple[float, float]) -> list[tuple[float, float]]:
        key, secret = self._credentials()
        cache_key = (f"{origin[0]:.6f},{origin[1]:.6f}", f"{destination[0]:.6f},{destination[1]:.6f}")
        cached = self._cache_get(self._walking_cache, cache_key)
        if cached is not None:
            return list(cached)
        params = {
            "key": key, "origin": f"{origin[0]:.6f},{origin[1]:.6f}",
            "destination": f"{destination[0]:.6f},{destination[1]:.6f}", "output": "json",
        }
        self._sign(params, secret)
        query = urllib.parse.urlencode(params)
        self._throttle()
        raw = self._request(self.ENDPOINT + "?" + query, key, secret)
        for attempt in range(self.max_retries + 1):
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise PlanError("高德路线响应格式异常", code="amap_failed", status=502) from None
            if str(payload.get("status")) == "1":
                break
            raw_info = str(payload.get("info") or payload.get("infocode") or "未知错误")
            if raw_info in self.RATE_LIMIT_CODES and attempt < self.max_retries:
                self._sleep(self._retry_delay(attempt))
                self._throttle()
                raw = self._request(self.ENDPOINT + "?" + query, key, secret)
                continue
            info = _redact(raw_info, key, secret)
            hint = self._hint(raw_info)
            suffix = f"（{hint}）" if hint else ""
            raise PlanError(f"高德路线规划失败：{info}{suffix}", code="amap_failed", status=502)
        try:
            steps = payload["route"]["paths"][0]["steps"]
            points: list[tuple[float, float]] = []
            for step in steps:
                for pair in str(step.get("polyline") or "").split(";"):
                    if not pair.strip():
                        continue
                    lon, lat = (float(part) for part in pair.split(",", 1))
                    if not points or haversine_m(points[-1], (lon, lat)) > 0.01:
                        points.append((lon, lat))
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise PlanError("高德路线响应格式异常", code="amap_failed", status=502) from exc
        if len(points) < 2:
            raise PlanError("高德未返回可用步行路线", code="amap_failed", status=502)
        self._cache_put(self._walking_cache, cache_key, tuple(points), 512)
        return points

    def static_map(self, center: tuple[float, float], *, zoom: int = 17,
                   width: int = 800, height: int = 600, scale: int = 2) -> tuple[bytes, str]:
        """通过高德 Web 服务 Key 拉取静态地图图片；密钥只保留在本机后端。"""
        if not (1 <= zoom <= 17 and 200 <= width <= 1024 and 200 <= height <= 1024
                and scale in {1, 2}):
            raise PlanError("高德地图显示参数无效", code="amap_map_invalid", status=422)
        key, secret = self._credentials()
        map_key = (round(float(center[0]), 6), round(float(center[1]), 6),
                   int(zoom), int(width), int(height), int(scale))
        cached = self._cache_get(self._map_cache, map_key)
        if cached is not None:
            return cached
        params = {
            "key": key, "location": f"{float(center[0]):.6f},{float(center[1]):.6f}",
            "zoom": str(int(zoom)), "size": f"{int(width)}*{int(height)}", "scale": str(int(scale)),
        }
        self._sign(params, secret)
        url = self.STATIC_ENDPOINT + "?" + urllib.parse.urlencode(params)
        self._throttle()
        raw = self._request(url, key, secret, action="地图")
        for attempt in range(self.max_retries + 1):
            if raw.startswith(b"\x89PNG\r\n\x1a\n"):
                self._cache_put(self._map_cache, map_key, (raw, "image/png"), 24)
                return raw, "image/png"
            if raw.startswith(b"\xff\xd8\xff"):
                self._cache_put(self._map_cache, map_key, (raw, "image/jpeg"), 24)
                return raw, "image/jpeg"
            if raw.startswith((b"GIF87a", b"GIF89a")):
                self._cache_put(self._map_cache, map_key, (raw, "image/gif"), 24)
                return raw, "image/gif"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise PlanError("高德地图返回了无法识别的图片格式", code="amap_failed", status=502) from None
            raw_info = str(payload.get("info") or payload.get("infocode") or "未知错误")
            if raw_info in self.RATE_LIMIT_CODES and attempt < self.max_retries:
                self._sleep(self._retry_delay(attempt))
                self._throttle()
                raw = self._request(url, key, secret, action="地图")
                continue
            info = _redact(raw_info, key, secret)
            hint = self._hint(raw_info)
            suffix = f"（{hint}）" if hint else ""
            raise PlanError(f"高德地图加载失败：{info}{suffix}", code="amap_failed", status=502)
        raise PlanError("高德地图加载失败：请求未能完成", code="amap_failed", status=502)

    def walking_cycle(self, ordered: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
        if len(ordered) < 2:
            raise PlanError("打卡点不足，无法使用高德规划", code="checkpoint_error")
        cycle: list[tuple[float, float]] = []
        for index, start in enumerate(ordered):
            end = ordered[(index + 1) % len(ordered)]
            if haversine_m(start, end) < 0.5:
                continue
            segment = self.walking(start, end)
            if cycle and haversine_m(cycle[-1], segment[0]) < 0.1:
                segment = segment[1:]
            cycle.extend(segment)
        if len(cycle) < 4:
            raise PlanError("高德步行路线长度不足", code="amap_failed", status=502)
        if haversine_m(cycle[-1], cycle[0]) > 0.1:
            cycle.append(cycle[0])
        return cycle
