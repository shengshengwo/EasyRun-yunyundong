"""多账号配置存储与顺序批量执行服务。"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig, ConfigStore
from .devices import DEVICES, DeviceIdentity
from .errors import AppError, BusyError, PlanError, ValidationError
from .faces import AssignedFacePool, FaceStore
from .history import HistoryStore
from .protocol.client import EasyRunClient
from .runner import RunManager
from .schools import find_school


def _fallback_device(school_id: str, username: str) -> DeviceIdentity:
    """旧账号没有保存设备时，按学校与账号生成稳定且彼此不同的默认设备。"""
    digest = hashlib.sha256(f"{school_id}:{username.casefold()}".encode("utf-8")).digest()
    return DEVICES[int.from_bytes(digest[:2], "big") % len(DEVICES)]


@dataclass(frozen=True, slots=True)
class AccountProfile:
    username: str
    password: str
    school_id: str
    school_name: str
    school_url: str
    face_photo_id: str | None
    device_id: str
    device_name: str

    def public_dict(self) -> dict[str, Any]:
        return {"username": self.username, "schoolId": self.school_id,
                "schoolName": self.school_name, "hasPassword": bool(self.password),
                "facePhotoId": self.face_photo_id, "deviceName": self.device_name}


class AccountStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._accounts: list[AccountProfile] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text("utf-8"))
            rows = raw.get("accounts") if isinstance(raw, dict) else None
            if not isinstance(rows, list):
                raise ValueError("accounts 必须是列表")
            for row in rows:
                username = str(row.get("username") or "")
                school_id = str(row.get("schoolId") or "")
                device_id = str(row.get("deviceId") or "").strip()
                device_name = str(row.get("deviceName") or "").strip()
                if not device_id or not device_name:
                    fallback = _fallback_device(school_id, username)
                    device_id = device_id or fallback.id
                    device_name = device_name or fallback.name
                face_photo_id = row.get("facePhotoId")
                self._accounts.append(AccountProfile(
                    username=username,
                    password=str(row.get("password") or ""),
                    school_id=school_id,
                    school_name=str(row.get("schoolName") or ""),
                    school_url=str(row.get("schoolUrl") or ""),
                    face_photo_id=face_photo_id if isinstance(face_photo_id, str) and face_photo_id else None,
                    device_id=device_id, device_name=device_name,
                ))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise ValidationError(f"账号列表文件损坏：{exc}") from exc

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp",
                                        dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump({"accounts": [
                    {"username": a.username, "password": a.password, "schoolId": a.school_id,
                     "schoolName": a.school_name, "schoolUrl": a.school_url,
                     "facePhotoId": a.face_photo_id, "deviceId": a.device_id,
                     "deviceName": a.device_name}
                    for a in self._accounts]}, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
                stream.flush()
            os.replace(tmp_name, self.path)
        except Exception:
            try: os.unlink(tmp_name)
            except OSError: pass
            raise

    def list(self) -> list[AccountProfile]:
        with self._lock:
            return list(self._accounts)

    def find(self, username: str) -> AccountProfile | None:
        key = str(username or "").strip().casefold()
        with self._lock:
            return next((item for item in self._accounts
                         if item.username.strip().casefold() == key), None)

    def add(self, body: dict[str, Any], default: AppConfig) -> AccountProfile:
        username = str(body.get("username") or "").strip()
        password = str(body.get("password") or "")
        if not username:
            raise ValidationError("账号不能为空")
        if not password:
            raise ValidationError("密码不能为空")
        main_username = str(default.username or "").strip()
        if main_username and username.casefold() == main_username.casefold():
            raise AppError("这是当前登录的主账号，已经登录过了，不能加入批量账号",
                           code="own_account_in_batch", status=409)
        school_id = str(body.get("school_id") or default.school_id).strip()
        school = find_school(school_id)
        if school is None:
            raise ValidationError("请从内置学校目录选择账号所属学校")
        with self._lock:
            if any(item.username.strip().casefold() == username.casefold()
                   for item in self._accounts):
                raise ValidationError("该账号已存在")
            # 新账号既不与批量名单里的其他人共用设备，也不沿用当前主账号的设备指纹。
            used = {item.device_id for item in self._accounts} | {default.deviceid}
            available = [item for item in DEVICES if item.id not in used]
            device = secrets.choice(available or list(DEVICES))
            account = AccountProfile(username, password, school.id, school.name, school.url,
                                     None, device.id, device.name)
            self._accounts.append(account)
            self._save()
        return account

    def set_face_photo(self, username: str, photo_id: str | None) -> AccountProfile:
        """为批量账号指定唯一可用照片；photo_id 为空表示取消指定。"""
        with self._lock:
            for index, item in enumerate(self._accounts):
                if item.username.strip().casefold() != str(username or "").strip().casefold():
                    continue
                updated = replace(item, face_photo_id=photo_id or None)
                self._accounts[index] = updated
                self._save()
                return updated
        raise AppError("账号不存在", code="account_not_found", status=404)

    def accounts_using_photo(self, photo_id: str) -> list[str]:
        with self._lock:
            return [item.username for item in self._accounts if item.face_photo_id == photo_id]

    def remove(self, username: str) -> bool:
        key = str(username or "").strip().casefold()
        with self._lock:
            before = len(self._accounts)
            self._accounts = [item for item in self._accounts
                              if item.username.strip().casefold() != key]
            if len(self._accounts) == before:
                return False
            self._save()
            return True


class MemoryConfigStore(ConfigStore):
    """批量任务的账号隔离配置：只存在内存，不覆盖本机主配置。"""
    def __init__(self, config: AppConfig) -> None:  # noqa: D107
        self.path = None  # type: ignore[assignment]
        self._lock = threading.RLock()
        self._config = config

    def _commit(self, candidate: AppConfig) -> AppConfig:
        self._config = candidate
        return candidate


class BatchService:
    """按顺序执行批量账号，每个账号独占配置、客户端、设备和人脸照片范围。"""
    def __init__(self, accounts: AccountStore, store: ConfigStore, main_manager: RunManager,
                 history: HistoryStore, *, split_delay: float = 0.4,
                 log: Callable[[str], None] | None = None, face_store: FaceStore | None = None,
                 manager_factory: Callable[..., RunManager] | None = None,
                 client_factory: Callable[..., EasyRunClient] | None = None) -> None:
        self.accounts = accounts
        self.store = store
        self.main_manager = main_manager
        self.history = history
        self.face_store = face_store
        self.split_delay = split_delay
        self._log_sink = log or (lambda _message: None)
        self._manager_factory = manager_factory or RunManager
        self._client_factory = client_factory or EasyRunClient
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.running = False
        self.completed = 0
        self.total = 0
        self.current = None
        self.results: list[dict[str, Any]] = []
        self._thread: threading.Thread | None = None
        self._current_manager: RunManager | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            manager = self._current_manager
            running = self.running
            snapshot = list(self.results)
            result = {
                "running": running, "stopping": bool(running and self._stop_event.is_set()),
                "completed": self.completed, "total": self.total,
                "queued": max(0, self.total - self.completed), "current": self.current,
                "results": [dict(item) for item in snapshot],
            }
        current_job = None
        if running and manager is not None:
            getter = getattr(manager, "current_job", None)
            if callable(getter):
                try:
                    current_job = getter()
                except Exception:
                    current_job = None
        result["currentJob"] = current_job
        return result

    def config_for_profile(self, base: AppConfig, profile: AccountProfile, *,
                           allow_face_enroll: bool = False) -> AppConfig:
        """构造只属于该账号的运行配置；不写入主配置，也不继承主账号的自动录入。"""
        data = base.to_storage_dict()
        data.update({
            "username": profile.username, "password": profile.password,
            "school_id": profile.school_id, "school_name": profile.school_name,
            "school_url": profile.school_url,
            "deviceid": profile.device_id, "devicename": profile.device_name,
            "auto_random_device": False,
            "face_auto_enroll": bool(allow_face_enroll),
        })
        return AppConfig.from_mapping(data)

    def start(self, gender: str | None = None, *, allow_face_enroll: bool = False) -> dict[str, Any]:
        all_profiles = self.accounts.list()
        if not all_profiles:
            raise ValidationError("请先添加批量账号")
        own = str(self.store.config.username or "").strip().casefold()
        skipped = [profile for profile in all_profiles
                   if own and profile.username.strip().casefold() == own]
        profiles = [profile for profile in all_profiles if profile not in skipped]
        if not profiles:
            raise AppError("批量列表里只有当前登录的主账号，已经登录过了；请添加其他人的账号",
                           code="own_account_in_batch", status=409)
        with self._lock:
            if self.running or self.main_manager.is_running:
                raise BusyError()
            base = self.store.config
            if gender in {"female", "male"} and gender != base.gender:
                base = replace(base, gender=gender)
            self._stop_event.clear()
            self.running = True
            initial = [{"username": profile.username, "status": "already_logged_in",
                        "qualified": None, "message": "已经登录过了，本次跳过"} for profile in skipped]
            self.completed = len(initial)
            self.total = len(profiles) + len(initial)
            self.current = None
            self.results = list(initial)
            self._current_manager = None
            self._thread = threading.Thread(
                target=self._run,
                args=(base, profiles, initial, bool(allow_face_enroll)),
                name="batch-runner", daemon=True)
            self._thread.start()
        for profile in skipped:
            self._log_sink(f"[BATCH] 跳过主账号 {profile.username}：已经登录过了")
        return self.status()

    def stop_after_current(self) -> dict[str, Any]:
        """不打断正在上报的账号，只停止开始后续账号，避免留下半途记录。"""
        with self._lock:
            if not self.running:
                return self.status()
            self._stop_event.set()
        self._log_sink("[BATCH] 已请求停止：当前账号继续执行到结束，后续账号不再开始")
        return self.status()

    def _run(self, base: AppConfig, profiles: list[AccountProfile],
             initial: list[dict[str, Any]] | None = None,
             allow_face_enroll: bool = False) -> None:
        results: list[dict[str, Any]] = list(initial or [])
        skipped_count = len(results)
        try:
            for index, profile in enumerate(profiles, 1):
                if self._stop_event.is_set():
                    for remaining in profiles[index - 1:]:
                        results.append({
                            "username": remaining.username, "status": "stopped",
                            "qualified": None, "message": "已按要求停止，未开始此账号",
                        })
                    break
                with self._lock:
                    self.current = profile.username
                position = skipped_count + index
                self._log_sink(
                    f"[BATCH] 第 {position}/{self.total} 个账号 {profile.username} 开始执行")
                record: dict[str, Any] = {"username": profile.username, "status": "failed",
                                          "qualified": None, "message": ""}
                try:
                    memory = MemoryConfigStore(self.config_for_profile(
                        base, profile, allow_face_enroll=allow_face_enroll))
                    client = self._client_factory(lambda: memory.config)
                    pool = AssignedFacePool(self.face_store, profile.face_photo_id,
                                            label=f"批量账号 {profile.username} ")
                    manager = self._manager_factory(
                        memory, client, split_delay=self.split_delay,
                        history=self.history, face_store=pool)
                    manager._log = self._log_sink
                    client.set_logger(self._log_sink)
                    with self._lock:
                        self._current_manager = manager
                    plan = manager.ensure_plan()
                    if plan.task.run_face_status == "Y":
                        photos = pool.list()
                        if not photos:
                            raise PlanError(
                                f"批量账号 {profile.username} 的当前跑区需要人脸核验，"
                                "但尚未指定可用照片；请先在「批量账号」为它指定一张本人照片",
                                code="face_photo_required", status=422)
                        if not photos[0].usable:
                            raise PlanError(
                                f"批量账号 {profile.username} 指定的人脸照片不符合学校要求的 "
                                "10–250 KB；请先在「人脸核验」压缩该照片",
                                code="face_photo_size_invalid", status=422)
                    job = manager.start_run(plan.id)
                    # 不得设置等待上限：真实刷脸任务可能持续数十分钟，账号切换必须等它真正结束。
                    outcome = manager.wait_for_job(job.id)
                    record.update({"status": str(outcome.get("status") or "failed"),
                                   "qualified": outcome.get("qualified"),
                                   "message": outcome.get("message") or "",
                                   "recordId": outcome.get("recordId")})
                except AppError as exc:
                    record["message"] = exc.message
                    self._log_sink(f"[BATCH] {profile.username} 失败：{exc.message}")
                except Exception as exc:
                    record["message"] = f"执行异常：{exc}"
                    self._log_sink(f"[BATCH] {profile.username} 执行异常：{exc}")
                results.append(record)
                with self._lock:
                    self.completed = skipped_count + index
                    self.results = list(results)
        finally:
            passed = sum(1 for item in results if item.get("status") == "succeeded")
            qualified = sum(1 for item in results
                            if item.get("status") == "succeeded" and item.get("qualified") is True)
            unqualified = sum(1 for item in results if item.get("status") == "unqualified")
            failed = sum(1 for item in results if item.get("status") == "failed")
            stopped = sum(1 for item in results if item.get("status") == "stopped")
            with self._lock:
                self.results = results
                self.completed = len(results)
                self.current = None
                self.running = False
                self._current_manager = None
            summary = f"[BATCH] 队列结束：完成 {passed}/{len(profiles)}，确认合格 {qualified}"
            details = []
            if unqualified:
                details.append(f"未合格 {unqualified}")
            if failed:
                details.append(f"失败 {failed}")
            if stopped:
                details.append(f"已停止未执行 {stopped}")
            if skipped_count:
                details.append(f"跳过主账号 {skipped_count}")
            self._log_sink(summary + (("；" + "，".join(details)) if details else ""))
