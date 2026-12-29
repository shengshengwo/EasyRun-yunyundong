"""多账号配置存储与顺序批量执行服务。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import AppConfig, ConfigStore
from .errors import AppError, BusyError, ValidationError
from .history import HistoryStore
from .protocol.client import EasyRunClient
from .runner import RunManager
from .schools import find_school


@dataclass(frozen=True, slots=True)
class AccountProfile:
    username: str
    password: str
    school_id: str
    school_name: str
    school_url: str

    def public_dict(self) -> dict[str, Any]:
        return {"username": self.username, "schoolId": self.school_id,
                "schoolName": self.school_name, "hasPassword": bool(self.password)}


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
                self._accounts.append(AccountProfile(
                    username=str(row.get("username") or ""),
                    password=str(row.get("password") or ""),
                    school_id=str(row.get("schoolId") or ""),
                    school_name=str(row.get("schoolName") or ""),
                    school_url=str(row.get("schoolUrl") or ""),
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
                     "schoolName": a.school_name, "schoolUrl": a.school_url}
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
        account = AccountProfile(username, password, school.id, school.name, school.url)
        with self._lock:
            if any(item.username == username for item in self._accounts):
                raise ValidationError("该账号已存在")
            self._accounts.append(account)
            self._save()
        return account

    def remove(self, username: str) -> bool:
        with self._lock:
            before = len(self._accounts)
            self._accounts = [item for item in self._accounts if item.username != username]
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
    def __init__(self, accounts: AccountStore, store: ConfigStore, main_manager: RunManager,
                 history: HistoryStore, *, split_delay: float = 0.4,
                 log: Callable[[str], None] | None = None, job_timeout: float = 180.0) -> None:
        self.accounts = accounts
        self.store = store
        self.main_manager = main_manager
        self.history = history
        self.split_delay = split_delay
        self._log_sink = log or (lambda _message: None)
        self.job_timeout = job_timeout
        self._lock = threading.RLock()
        self.running = False
        self.completed = 0
        self.total = 0
        self.current = None
        self.results: list[dict[str, Any]] = []
        self._thread: threading.Thread | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"running": self.running, "completed": self.completed, "total": self.total,
                    "current": self.current, "results": list(self.results)}

    def start(self, gender: str | None = None) -> dict[str, Any]:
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
                from dataclasses import replace
                base = replace(base, gender=gender)
            self.running = True
            initial = [{"username": profile.username, "status": "already_logged_in",
                        "qualified": None, "message": "已经登录过了，本次跳过"} for profile in skipped]
            self.completed = len(initial)
            self.total = len(profiles) + len(initial)
            self.current = None
            self.results = list(initial)
            self._thread = threading.Thread(target=self._run, args=(base, profiles, initial),
                                            name="batch-runner", daemon=True)
            self._thread.start()
        for profile in skipped:
            self._log_sink(f"[BATCH] 跳过主账号 {profile.username}：已经登录过了")
        return self.status()

    def _run(self, base: AppConfig, profiles: list[AccountProfile],
             initial: list[dict[str, Any]] | None = None) -> None:
        results: list[dict[str, Any]] = list(initial or [])
        skipped_count = len(results)
        try:
            for index, profile in enumerate(profiles, 1):
                with self._lock:
                    self.current = profile.username
                self._log_sink(f"[BATCH {skipped_count + index}/{skipped_count + len(profiles)}] {profile.username} 开始")
                record: dict[str, Any] = {"username": profile.username, "status": "failed",
                                          "qualified": None, "message": ""}
                try:
                    data = base.to_storage_dict()
                    data.update({"username": profile.username, "password": profile.password,
                                 "school_id": profile.school_id, "school_name": profile.school_name,
                                 "school_url": profile.school_url, "auto_random_device": False})
                    memory = MemoryConfigStore(AppConfig.from_mapping(data))
                    client = EasyRunClient(lambda: memory.config)
                    manager = RunManager(memory, client, split_delay=self.split_delay,
                                         history=self.history)
                    manager._log = self._log_sink  # 所有协议/状态日志进入主工作台常驻日志
                    client.set_logger(self._log_sink)
                    plan = manager.ensure_plan()
                    job = manager.start_run(plan.id)
                    outcome = manager.wait_for_job(job.id, timeout=self.job_timeout)
                    record.update({"status": outcome["status"], "qualified": outcome.get("qualified"),
                                   "message": outcome.get("message") or "", "recordId": outcome.get("recordId")})
                except AppError as exc:
                    record["message"] = exc.message
                    self._log_sink(f"[BATCH] {profile.username} 失败：{exc.message}")
                except Exception as exc:
                    record["message"] = str(exc)
                    self._log_sink(f"[BATCH] {profile.username} 异常：{exc}")
                results.append(record)
                with self._lock:
                    self.completed = skipped_count + index
                    self.results = list(results)
        finally:
            passed = sum(1 for item in results if item.get("status") == "succeeded")
            with self._lock:
                self.results = results
                self.completed = len(results)
                self.current = None
                self.running = False
            self._log_sink(f"[BATCH] 队列结束：合格 {passed}/{len(profiles)}"
                           + (f"，跳过主账号 {skipped_count} 个" if skipped_count else ""))
