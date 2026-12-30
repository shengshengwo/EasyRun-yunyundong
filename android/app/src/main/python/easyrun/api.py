"""工作台应用接口：组合 ConfigStore、协议客户端和 RunManager，不包含 HTTP 细节。"""
from __future__ import annotations

import base64
import math
from typing import Any, Mapping

from .config import ConfigStore, PROFILE_FIELDS
from .errors import AppError, BusyError, PlanError, ValidationError
from .models import RUN_LIMITS
from .protocol.client import EasyRunClient
from .rules import evaluate_requirements, rules_public
from .runner import RunManager
from .schools import find_school, public_catalog


class WorkbenchAPI:
    def __init__(self, store: ConfigStore, client: EasyRunClient, manager: RunManager, *,
                 history=None, accounts=None, batch=None, scheduler=None, amap=None,
                 run_history=None) -> None:
        self.store = store
        self.client = client
        self.manager = manager
        self.history, self.accounts, self.batch = history, accounts, batch
        self.scheduler, self.amap = scheduler, amap
        self.run_history = run_history or manager.run_history

    def config_view(self) -> dict[str, Any]:
        data = self.store.config.public_dict()
        data["loggedIn"] = self.client.logged_in
        matched = find_school(self.store.config.school_id)
        current_url = self.store.config.school_url.rstrip("/")
        data["schoolMatched"] = bool(
            matched and matched.name == self.store.config.school_name
            and current_url in {matched.url.rstrip("/"), matched.api_url.rstrip("/")})
        data["catalogCount"] = 101
        task_rules = self.manager.cached_task_rules()
        data["rules"] = rules_public()
        data["taskRules"] = task_rules.public_dict() if task_rules else None
        data["check"] = evaluate_requirements(
            self.store.config.run, self.store.config.gender,
            self.manager.available_checkpoint_count(), task_rules).public_dict()
        data["limits"] = {
            key: {field: value[field] for field in ("min", "max", "step")}
            for key, value in RUN_LIMITS.items()
        }
        return data

    def state(self, logs_after: int = 0) -> dict[str, Any]:
        data = self.manager.public_state(logs_after)
        data["config"] = self.config_view()
        if self.history is not None:
            data["historyStats"] = self.history.stats()
        if self.batch is not None:
            data["batch"] = self.batch.status()
        if self.accounts is not None:
            data["accountsCount"] = len(self.accounts.list())
        if self.scheduler is not None:
            data["scheduler"] = self.scheduler.status()
        return data

    def update_run(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self.store.update_run(body)
        self.manager.invalidate_plan()
        return {"config": self.config_view(), "plan": None}

    def login(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        username_raw = body.get("username")
        password_raw = body.get("password")
        if username_raw is not None and not isinstance(username_raw, str):
            raise ValidationError("username 必须是字符串")
        if password_raw is not None and not isinstance(password_raw, str):
            raise ValidationError("password 必须是字符串")
        stored = self.store.config
        username = (username_raw if username_raw is not None else stored.username).strip()
        if not username:
            raise ValidationError("账号不能为空")
        password = password_raw if password_raw is not None else ""
        if not password:
            if username != stored.username.strip():
                raise ValidationError("新账号请输入密码")
            password = stored.password
        if not password:
            raise ValidationError("密码不能为空")
        profile: dict[str, Any] = {"username": username, "password": password}
        for key in ("school_id", "school_name", "school_url", "platform"):
            if key in body:
                profile[key] = body[key]
        candidate = stored.with_profile_patch(profile)
        # 先把候选账号/学校写入，若登录失败完整回滚，避免把可用密码覆盖成错误密码。
        self.store.replace(candidate)
        try:
            self.client.login(username, password)
        except Exception:
            self.store.replace(stored)
            self.client.clear_session()
            raise
        self.manager.reset_for_new_session(clear_auth=False)
        return {"loggedIn": True, "username": username, "config": self.config_view()}

    def logout(self) -> dict[str, Any]:
        self._ensure_idle()
        self.client.clear_session()
        return {"loggedIn": False}

    def update_profile(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        patch = {key: body[key] for key in PROFILE_FIELDS if key in body}
        before = self.store.config
        after = self.store.update_profile(patch)
        sensitive = ("username", "password", "school_id", "school_url", "platform")
        if any(getattr(before, key) != getattr(after, key) for key in sensitive):
            self.manager.reset_for_new_session(clear_auth=True)
        return {"config": self.config_view()}

    def _ensure_idle(self) -> None:
        if self.manager.is_running:
            raise BusyError()

    def schools(self) -> dict[str, Any]:
        catalog = public_catalog()
        return {"schools": catalog, "count": len(catalog),
                "matched": self.config_view()["schoolMatched"]}

    def select_school(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        identifier = body.get("school_id")
        if not isinstance(identifier, (str, int)) or isinstance(identifier, bool):
            raise ValidationError("school_id 必须是学校编号")
        school = find_school(str(identifier))
        if school is None:
            raise AppError("内置学校目录中未找到该学校", code="school_not_found", status=404)
        before = self.store.config
        after = self.store.update_school(
            school_id=school.id, school_name=school.name, school_url=school.url)
        old_url = before.school_url.rstrip("/")
        changed = (before.school_id != after.school_id
                   or before.school_name != after.school_name
                   or old_url not in {school.url.rstrip("/"), school.api_url.rstrip("/")})
        if changed:
            self.manager.reset_for_new_session(clear_auth=True)
        return {"school": {"id": school.id, "name": school.name, "url": school.url,
                           "apiUrl": school.api_url},
                "config": self.config_view(), "plan": None, "changed": changed}

    def randomize_device(self) -> dict[str, Any]:
        device = self.manager.randomize_device()
        return {"device": device.to_dict(), "config": self.config_view(), "plan": None}

    def set_auto_random_device(self, body: Mapping[str, Any]) -> dict[str, Any]:
        enabled = body.get("enabled")
        self.store.update_auto_random_device(enabled)
        self.manager.auto_random_changed()
        return {"config": self.config_view(), "plan": None}

    def set_gender(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        self.store.update_gender(body.get("gender"))
        self.manager.invalidate_plan()
        return {"config": self.config_view(), "plan": None}

    def set_amap_key(self, body: Mapping[str, Any]) -> dict[str, Any]:
        key = body.get("key") if "key" in body else None
        secret = body.get("secret") if "secret" in body else None
        if key is None and secret is None:
            raise ValidationError("缺少高德 Key 或安全密钥")
        self.store.update_amap_credentials(key=key, secret=secret)
        self.manager.invalidate_plan()
        return {"config": self.config_view(), "plan": None}

    def set_route_source(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        source = body.get("source")
        previous = self.store.config
        self.store.update_route_source(source)
        try:
            if source == "amap":
                self.manager.invalidate_plan()
                plan = self.manager.ensure_plan()  # 立即验证 Key 与高德路线
                return {"config": self.config_view(), "plan": plan.public_dict()}
            self.manager.invalidate_plan()
            return {"config": self.config_view(), "plan": None}
        except Exception:
            self.store.replace(previous)
            self.manager.invalidate_plan()
            raise

    def update_schedule(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self.store.update_schedule(body)
        return {"config": self.config_view(),
                "scheduler": self.scheduler.status() if self.scheduler else None}

    def history_data(self, query: Mapping[str, list[str]]) -> dict[str, Any]:
        if self.history is None:
            return {"records": [], "stats": {}}
        try:
            limit = int((query.get("limit") or ["100"])[0])
        except (TypeError, ValueError):
            limit = 100
        return {"records": self.history.list(limit), "stats": self.history.stats()}

    def apply_history_settings(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        if self.history is None:
            raise AppError("历史记录未启用", code="history_error", status=500)
        record_id = str(body.get("id") or "")
        record = self.history.get(record_id)
        if record is None or not record.get("settings"):
            raise AppError("历史记录不存在", code="history_not_found", status=404)
        gender = record.get("gender") if record.get("gender") in {"female", "male"} else "male"
        self.store.apply_gender_settings(gender, record["settings"])
        self.manager.invalidate_plan()
        return {"config": self.config_view(), "plan": None,
                "applied": {"gender": gender, "settings": record["settings"]}}

    def remote_history(self) -> dict[str, Any]:
        return self.run_history.list()

    def remote_history_detail(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self.run_history.detail(body.get("id"))

    def replay_history(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        if self.batch is not None and self.batch.running:
            raise BusyError()
        job = self.manager.start_replay(body.get("id"))
        return {"job": job.public_dict()}

    def apply_custom_route(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_idle()
        if self.batch is not None and self.batch.running:
            raise BusyError()
        if "waypoints" in body:
            waypoints = body.get("waypoints")
            if not isinstance(waypoints, list):
                raise ValidationError("地图途经点必须是坐标列表")
            source = body.get("source", "amap")
            if source not in {"local", "amap"}:
                raise ValidationError("地图选点路线来源仅支持 local / amap")
            include_checkpoints = body.get("include_task_checkpoints", False)
            if not isinstance(include_checkpoints, bool):
                raise ValidationError("include_task_checkpoints 必须是布尔值")
            plan = self.manager.apply_waypoints(
                waypoints, source=source, include_task_checkpoints=include_checkpoints)
            return {"config": self.config_view(), "plan": plan.public_dict()}
        indices = body.get("indices")
        if not isinstance(indices, list):
            raise ValidationError("请提交打卡点顺序列表")
        plan = self.manager.apply_custom_route(
            source=body.get("source"), route=body.get("route"), indices=indices)
        return {"config": self.config_view(), "plan": plan.public_dict()}

    def amap_map(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if self.amap is None:
            raise AppError("高德地图服务未初始化", code="amap_failed", status=502)
        task = self.manager.cached_task()
        if task is not None and task.checkpoints:
            default_center = (
                sum(point[0] for point in task.checkpoints) / len(task.checkpoints),
                sum(point[1] for point in task.checkpoints) / len(task.checkpoints),
            )
        else:
            default_center = None
        center: tuple[float, float] | None = None
        raw_center = body.get("center")
        if raw_center is not None:
            if isinstance(raw_center, Mapping):
                raw_lon, raw_lat = raw_center.get("lon"), raw_center.get("lat")
            elif isinstance(raw_center, (list, tuple)) and len(raw_center) == 2:
                raw_lon, raw_lat = raw_center
            else:
                raise ValidationError("地图中心点格式无效")
            try:
                lon, lat = float(raw_lon), float(raw_lat)
            except (TypeError, ValueError) as exc:
                raise ValidationError("地图中心点必须是数字") from exc
            if not (math.isfinite(lon) and math.isfinite(lat)
                    and -180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValidationError("地图中心点超出合法范围")
            center = (lon, lat)
        if center is None:
            if default_center is None:
                raise PlanError("请先登录并同步任务卡，再加载高德地图", code="map_center_missing", status=409)
            center = default_center
        zoom = body.get("zoom", 17)
        if isinstance(zoom, bool) or not isinstance(zoom, int) or not 1 <= zoom <= 17:
            raise ValidationError("地图缩放级别需在 1–17 之间")
        raw, content_type = self.amap.static_map(center, zoom=zoom)
        if len(raw) > 6_000_000:
            raise AppError("高德地图返回图片过大", code="amap_failed", status=502)
        return {
            "image": f"data:{content_type};base64,{base64.b64encode(raw).decode('ascii')}",
            "contentType": content_type, "center": {"lon": center[0], "lat": center[1]},
            "zoom": zoom, "width": 800, "height": 600, "scale": 2,
        }

    def accounts_view(self) -> dict[str, Any]:
        profiles = self.accounts.list() if self.accounts is not None else []
        own = str(self.store.config.username or "").strip().casefold()
        accounts = []
        for item in profiles:
            public = item.public_dict()
            public["isMainAccount"] = bool(own and item.username.strip().casefold() == own)
            accounts.append(public)
        return {"accounts": accounts,
                "batch": self.batch.status() if self.batch is not None else None}

    def add_account(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if self.accounts is None:
            raise AppError("批量账号未启用", code="accounts_error", status=500)
        if self.batch is not None and self.batch.running:
            raise BusyError()
        self.accounts.add(dict(body), self.store.config)
        return self.accounts_view()

    def delete_account(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if self.accounts is None:
            raise AppError("批量账号未启用", code="accounts_error", status=500)
        if self.batch is not None and self.batch.running:
            raise BusyError()
        if not self.accounts.remove(str(body.get("username") or "")):
            raise AppError("账号不存在", code="account_not_found", status=404)
        return self.accounts_view()

    def start_batch(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if self.batch is None:
            raise AppError("批量任务未启用", code="batch_error", status=500)
        gender = body.get("gender")
        if gender not in (None, "female", "male"):
            raise ValidationError("gender 仅支持 female / male")
        return {"batch": self.batch.start(gender)}

    def plan(self, body: Mapping[str, Any]) -> dict[str, Any]:
        refresh_task = body.get("refresh_task", False)
        if not isinstance(refresh_task, bool):
            raise ValidationError("refresh_task 必须是布尔值")
        plan = self.manager.ensure_plan(refresh_task=refresh_task)
        return {"plan": plan.public_dict(), "config": self.config_view()}

    def start_run(self, body: Mapping[str, Any]) -> dict[str, Any]:
        plan_id = body.get("plan_id")
        if plan_id is not None and not isinstance(plan_id, str):
            raise ValidationError("plan_id 必须是字符串")
        if self.batch is not None and self.batch.running:
            raise BusyError()
        job = self.manager.start_run(plan_id or None)
        return {"job": job.public_dict()}

    def handle(self, method: str, path: str, query: Mapping[str, list[str]],
               body: Any = None) -> dict[str, Any]:
        if body is None:
            body = {}
        if not isinstance(body, Mapping):
            raise ValidationError("请求体必须是 JSON 对象")
        if method == "GET" and path == "/api/health":
            return {"status": "ok"}
        if method == "GET" and path == "/api/schools":
            return self.schools()
        if method == "GET" and path == "/api/history":
            return self.history_data(query)
        if method == "GET" and path == "/api/remote-history":
            return self.remote_history()
        if method == "GET" and path == "/api/accounts":
            return self.accounts_view()
        if method == "GET" and path == "/api/state":
            try:
                after = int((query.get("after") or ["0"])[0])
            except (TypeError, ValueError):
                after = 0
            return self.state(after)
        routes = {
            ("POST", "/api/config"): self.update_run,
            ("POST", "/api/school"): self.select_school,
            ("POST", "/api/login"): self.login,
            ("POST", "/api/logout"): lambda _body: self.logout(),
            ("POST", "/api/profile"): self.update_profile,
            ("POST", "/api/plan"): self.plan,
            ("POST", "/api/run"): self.start_run,
            ("POST", "/api/device/random"): lambda _body: self.randomize_device(),
            ("POST", "/api/device/auto"): self.set_auto_random_device,
            ("POST", "/api/gender"): self.set_gender,
            ("POST", "/api/amap/key"): self.set_amap_key,
            ("POST", "/api/route/source"): self.set_route_source,
            ("POST", "/api/schedule"): self.update_schedule,
            ("POST", "/api/history/apply"): self.apply_history_settings,
            ("POST", "/api/remote-history/detail"): self.remote_history_detail,
            ("POST", "/api/replay"): self.replay_history,
            ("POST", "/api/custom-route"): self.apply_custom_route,
            ("POST", "/api/amap/map"): self.amap_map,
            ("POST", "/api/accounts/add"): self.add_account,
            ("POST", "/api/accounts/delete"): self.delete_account,
            ("POST", "/api/batch/start"): self.start_batch,
        }
        handler = routes.get((method, path))
        if handler is None:
            raise AppError("接口不存在", code="not_found", status=404)
        return handler(body)


__all__ = ["WorkbenchAPI"]
