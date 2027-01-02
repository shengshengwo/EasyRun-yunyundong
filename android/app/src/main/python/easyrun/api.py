"""工作台应用接口：组合 ConfigStore、协议客户端和 RunManager，不包含 HTTP 细节。"""
from __future__ import annotations

import base64
import math
from typing import Any, Mapping

from . import __version__
from .config import ConfigStore, PROFILE_FIELDS, SCHEDULE_HISTORY_LIMIT
from .errors import AppError, BusyError, PlanError, ValidationError
from .faces import FACE_MAX_BYTES, FACE_MAX_PHOTOS, FACE_MIN_BYTES, enrollment_scope
from .models import RUN_LIMITS
from .protocol.client import EasyRunClient
from .rules import evaluate_requirements, rules_public
from .runner import RunManager
from .schools import find_school, public_catalog


class WorkbenchAPI:
    def __init__(self, store: ConfigStore, client: EasyRunClient, manager: RunManager, *,
                 history=None, accounts=None, batch=None, scheduler=None, amap=None,
                 run_history=None, face_store=None) -> None:
        self.store = store
        self.client = client
        self.manager = manager
        self.history, self.accounts, self.batch = history, accounts, batch
        self.scheduler, self.amap = scheduler, amap
        self.run_history = run_history or manager.run_history
        self.face_store = face_store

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
        photos = self.face_store.list() if self.face_store is not None else []
        data["faceCount"] = len(photos)
        data["faceUsableCount"] = sum(1 for photo in photos if photo.usable)
        stale = False
        if self.face_store is not None:
            scope = enrollment_scope(self.store.config.school_id, self.store.config.username)
            enrolled = self.face_store.enrolled_photo(scope)
            stale = bool(enrolled and enrolled not in {photo.id for photo in photos})
        data["faceEnrollmentStale"] = stale
        data["faceLimit"] = FACE_MAX_PHOTOS
        data["faceMinBytes"] = FACE_MIN_BYTES
        data["faceMaxBytes"] = FACE_MAX_BYTES
        data["appVersion"] = __version__
        return data

    # ── 本地人脸照片池与学校刷脸接口 ─────────────────────────────
    def _faces_view(self) -> dict[str, Any]:
        photos = self.face_store.list() if self.face_store is not None else []
        return {"faces": [photo.public_dict() for photo in photos],
                "count": len(photos), "limit": FACE_MAX_PHOTOS,
                "usableCount": sum(1 for photo in photos if photo.usable),
                "minBytes": FACE_MIN_BYTES, "maxBytes": FACE_MAX_BYTES}

    def _ensure_face_idle(self) -> None:
        self._ensure_idle()
        if self.batch is not None and self.batch.running:
            raise BusyError()

    def _require_face_store(self):
        if self.face_store is None:
            raise AppError("本地人脸照片池未启用", code="face_store_unavailable", status=503)
        return self.face_store

    def faces_view(self) -> dict[str, Any]:
        return self._faces_view()

    def add_face(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_face_idle()
        store = self._require_face_store()
        photo, added = store.add(body.get("data"))
        return {**self._faces_view(), "added": added, "photo": photo.public_dict()}

    def delete_face(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_face_idle()
        store = self._require_face_store()
        photo_id = body.get("id")
        if self.accounts is not None and isinstance(photo_id, str):
            assigned = self.accounts.accounts_using_photo(photo_id)
            if assigned:
                raise AppError(
                    "这张照片已指定给批量账号 " + "、".join(assigned)
                    + "；请先在「批量账号」取消指定后再删除",
                    code="face_assigned_to_accounts", status=409)
        if not store.remove(body.get("id")):
            raise AppError("人脸照片不存在", code="face_not_found", status=404)
        return {**self._faces_view(), "deleted": True}

    def set_face_settings(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_face_idle()
        if "autoEnroll" not in body:
            raise ValidationError("缺少 autoEnroll 设置")
        self.store.update_face_auto_enroll(body.get("autoEnroll"))
        return {"config": self.config_view(), "faces": self._faces_view()}

    def face_status(self) -> dict[str, Any]:
        task = self.manager.current_task()
        summary: dict[str, Any] = {
            "required": task.run_face_status == "Y", "status": None,
            "taskName": task.name, "runArea": task.run_area,
        }
        if not summary["required"]:
            return summary
        summary["status"] = self.client.face_status(task.run_area)
        return summary

    def enroll_face(self, body: Mapping[str, Any]) -> dict[str, Any]:
        self._ensure_face_idle()
        store = self._require_face_store()
        photo_id = body.get("id")
        if photo_id is not None and not isinstance(photo_id, str):
            raise ValidationError("照片 id 必须是字符串")
        if photo_id is None:
            photo_id = store.choose().id
        photo, face_b64 = store.payload(photo_id)
        if not photo.usable:
            raise PlanError("这张照片不在学校要求的 10–250 KB 范围内；请先自动压缩或更换照片",
                            code="face_photo_size_invalid", status=422)
        self.client.face_enroll(face_b64)
        try:
            store.mark_enrolled(
                enrollment_scope(self.store.config.school_id, self.store.config.username),
                photo.id)
        except Exception as exc:
            self.manager.log_event(f"[WARN] 本机人脸录入登记写入失败：{exc}")
        self.manager.log_event(f"[FACE] 已手动提交照片 #{photo.id[:8]} 的人脸录入")
        return {"submitted": True, "photo": photo.public_dict(),
                "message": "已提交人脸录入，结果以学校服务端为准"}

    def face_image(self, photo_id: str) -> tuple[bytes, str]:
        return self._require_face_store().read(photo_id)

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
        patch = dict(body)
        current = self.store.config
        mode_raw = patch.get("mode", current.schedule_mode)
        mode = str(mode_raw or "").strip().lower()
        if mode == "history":
            raw_items = patch.get("historyItems", patch.get("historyIds"))
            if raw_items is None:
                if "historyId" in patch:
                    legacy_id = str(patch.get("historyId") or "").strip()
                    raw_items = [{"id": legacy_id, "title": str(patch.get("historyTitle") or "")}] if legacy_id else []
                else:
                    raw_items = [{"id": record_id, "title": title}
                                 for record_id, title in current.schedule_history_items]
                    if not raw_items and current.schedule_history_id:
                        raw_items = [{"id": current.schedule_history_id,
                                      "title": current.schedule_history_title}]
            if not isinstance(raw_items, (list, tuple)):
                raise ValidationError("historyItems 必须是历史成绩列表")
            normalized: list[tuple[str, str]] = []
            seen: set[str] = set()
            for item in raw_items:
                if isinstance(item, Mapping):
                    record_id = str(item.get("id") or "").strip()
                    old_title = str(item.get("title") or "").strip()
                elif isinstance(item, str):
                    record_id, old_title = item.strip(), ""
                else:
                    raise ValidationError("历史成绩条目格式不正确")
                if not record_id or record_id in seen:
                    continue
                seen.add(record_id)
                normalized.append((record_id, old_title))
            if not normalized:
                raise ValidationError("请至少选择一条可复现的历史成绩")
            if len(normalized) > SCHEDULE_HISTORY_LIMIT:
                raise ValidationError(f"定时复现最多同时选择 {SCHEDULE_HISTORY_LIMIT} 条历史成绩")
            canonical = []
            for record_id, old_title in normalized:
                try:
                    detail = self.run_history.require_replayable(record_id)
                except AppError as exc:
                    raise AppError(f"历史成绩《{old_title or '所选记录'}》不能用于定时复现：{exc.message}",
                                   code=exc.code, status=exc.status) from exc
                canonical.append({"id": str(detail["id"]),
                                  "title": str(detail.get("taskName") or old_title or "历史跑步记录")})
            # 每次从界面保存都按当前账号重新核验全部所选记录并记录归属，账号切换后不能沿用旧账号计划。
            patch.pop("historyIds", None)
            patch["mode"] = "history"
            patch["historyItems"] = canonical
            patch["historyId"] = canonical[0]["id"]
            patch["historyTitle"] = canonical[0]["title"]
            patch["historyOwner"] = current.schedule_owner
        self.store.update_schedule(patch)
        scheduler_status = None
        if self.scheduler is not None:
            scheduler_status = self.scheduler.reschedule()
        return {"config": self.config_view(),
                "scheduler": scheduler_status}

    def run_schedule_now(self, _body: Mapping[str, Any]) -> dict[str, Any]:
        if self.scheduler is None:
            raise AppError("定时任务未启用", code="scheduler_error", status=500)
        if self.batch is not None and self.batch.running:
            raise BusyError()
        job = self.scheduler.run_now()
        return {"job": job, "scheduler": self.scheduler.status()}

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
            include_checkpoints = body.get("include_task_checkpoints", True)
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
        photos = {photo.id: photo for photo in self.face_store.list()} if self.face_store is not None else {}
        accounts = []
        for item in profiles:
            public = item.public_dict()
            public["isMainAccount"] = bool(own and item.username.strip().casefold() == own)
            assigned = photos.get(item.face_photo_id) if item.face_photo_id else None
            public["facePhotoAvailable"] = assigned is not None
            public["facePhotoUsable"] = bool(assigned and assigned.usable)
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
        allow_face_enroll = body.get("allowFaceEnroll", False)
        if not isinstance(allow_face_enroll, bool):
            raise ValidationError("allowFaceEnroll 必须是布尔值")
        return {"batch": self.batch.start(gender, allow_face_enroll=allow_face_enroll)}

    def stop_batch(self, _body: Mapping[str, Any]) -> dict[str, Any]:
        if self.batch is None:
            raise AppError("批量任务未启用", code="batch_error", status=500)
        return {"batch": self.batch.stop_after_current()}

    def assign_account_face(self, body: Mapping[str, Any]) -> dict[str, Any]:
        if self.accounts is None:
            raise AppError("批量账号未启用", code="accounts_error", status=500)
        if self.batch is not None and self.batch.running:
            raise BusyError()
        username = str(body.get("username") or "").strip()
        if not username:
            raise ValidationError("账号不能为空")
        raw_photo_id = body.get("photoId")
        if raw_photo_id is not None and not isinstance(raw_photo_id, str):
            raise ValidationError("照片 id 必须是字符串")
        photo_id = raw_photo_id or None
        if photo_id is not None:
            store = self._require_face_store()
            photo = next((item for item in store.list() if item.id == photo_id), None)
            if photo is None:
                raise AppError("所选照片不存在或已被删除", code="face_not_found", status=404)
            if not photo.usable:
                raise PlanError("这张照片不在学校要求的 10–250 KB 范围内；请先压缩或更换照片",
                                code="face_photo_size_invalid", status=422)
        profile = self.accounts.set_face_photo(username, photo_id)
        if photo_id:
            self.manager.log_event(
                f"[FACE] 已为批量账号 {profile.username} 指定照片 #{photo_id[:8]}，仅该账号可使用")
        else:
            self.manager.log_event(f"[FACE] 已取消批量账号 {profile.username} 的人脸照片指定")
        return self.accounts_view()

    def enroll_account_face(self, body: Mapping[str, Any]) -> dict[str, Any]:
        """仅按用户点击，为某个批量账号提交它自己指定的照片；不自动轮询开跑。"""
        if self.accounts is None or self.batch is None:
            raise AppError("批量账号未启用", code="accounts_error", status=500)
        self._ensure_face_idle()
        username = str(body.get("username") or "").strip()
        profile = self.accounts.find(username)
        if profile is None:
            raise AppError("账号不存在", code="account_not_found", status=404)
        store = self._require_face_store()
        if not profile.face_photo_id:
            raise PlanError(
                f"批量账号 {profile.username} 尚未指定照片；请先从本机照片池为它指定一张本人照片",
                code="face_photo_required", status=422)
        photo = next((item for item in store.list() if item.id == profile.face_photo_id), None)
        if photo is None:
            raise PlanError(
                f"批量账号 {profile.username} 指定的照片已不在本机；请重新指定一张本人照片",
                code="face_photo_required", status=422)
        if not photo.usable:
            raise PlanError("这张照片不在学校要求的 10–250 KB 范围内；请先压缩或更换照片",
                            code="face_photo_size_invalid", status=422)
        _loaded, face_b64 = store.payload(photo.id)
        isolated = self.batch.config_for_profile(
            self.store.config, profile, allow_face_enroll=False)
        client = EasyRunClient(lambda: isolated)
        client.set_logger(self.manager.log_event)
        client.face_enroll(face_b64, device_id=profile.device_id,
                           device_name=profile.device_name)
        try:
            store.mark_enrolled(enrollment_scope(profile.school_id, profile.username), photo.id)
        except Exception as exc:
            self.manager.log_event(f"[WARN] 批量账号人脸录入登记写入失败：{exc}")
        self.manager.log_event(
            f"[FACE] 已手动为批量账号 {profile.username} 提交照片 #{photo.id[:8]} 的录入")
        return {"submitted": True, "username": profile.username,
                "photo": photo.public_dict(),
                "message": "已提交该账号指定照片的录入，是否通过以学校服务端为准"}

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
        if method == "GET" and path == "/api/faces":
            return self.faces_view()
        if method == "GET" and path == "/api/faces/status":
            return self.face_status()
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
            ("POST", "/api/schedule/run-now"): self.run_schedule_now,
            ("POST", "/api/history/apply"): self.apply_history_settings,
            ("POST", "/api/remote-history/detail"): self.remote_history_detail,
            ("POST", "/api/replay"): self.replay_history,
            ("POST", "/api/custom-route"): self.apply_custom_route,
            ("POST", "/api/amap/map"): self.amap_map,
            ("POST", "/api/accounts/add"): self.add_account,
            ("POST", "/api/accounts/delete"): self.delete_account,
            ("POST", "/api/accounts/face"): self.assign_account_face,
            ("POST", "/api/accounts/face/enroll"): self.enroll_account_face,
            ("POST", "/api/batch/start"): self.start_batch,
            ("POST", "/api/batch/stop"): self.stop_batch,
            ("POST", "/api/faces"): self.add_face,
            ("POST", "/api/faces/delete"): self.delete_face,
            ("POST", "/api/faces/settings"): self.set_face_settings,
            ("POST", "/api/faces/enroll"): self.enroll_face,
        }
        handler = routes.get((method, path))
        if handler is None:
            raise AppError("接口不存在", code="not_found", status=404)
        return handler(body)


__all__ = ["WorkbenchAPI"]
