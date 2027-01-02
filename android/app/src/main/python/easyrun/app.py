"""应用装配与服务器启动入口。"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import webbrowser
from dataclasses import dataclass
from pathlib import Path

from .accounts import AccountStore, BatchService
from .amap import AmapPlanner
from .api import WorkbenchAPI
from .config import ConfigStore
from .faces import FaceStore
from .history import HistoryStore
from .protocol.client import EasyRunClient
from .runner import RunManager
from .run_history import RunHistoryService
from .scheduler import SchedulerService
from .web.server import STATIC_DIR, WorkbenchHTTPServer


@dataclass(slots=True)
class Workbench:
    store: ConfigStore
    client: EasyRunClient
    manager: RunManager
    api: WorkbenchAPI
    history: HistoryStore
    accounts: AccountStore
    batch: BatchService
    scheduler: SchedulerService
    amap: AmapPlanner
    run_history: RunHistoryService
    face_store: FaceStore


def create_workbench(config_path: str | Path, *, split_delay: float = 0.8,
                     start_scheduler: bool = False, scheduler_interval: float = 15.0,
                     amap_opener=None) -> Workbench:
    store = ConfigStore(Path(config_path))
    data_dir = Path(config_path).resolve().parent / "data"
    history = HistoryStore(data_dir / "history.db")
    accounts = AccountStore(data_dir / "accounts.json")
    client = EasyRunClient(lambda: store.config)
    run_history = RunHistoryService(client, snapshot_path=data_dir / "remote-history.json")
    amap = AmapPlanner(lambda: store.config.amap_key,
                       secret_provider=lambda: store.config.amap_secret,
                       opener=amap_opener)
    face_store = FaceStore(data_dir / "faces")
    manager = RunManager(store, client, split_delay=split_delay, history=history, amap=amap,
                         run_history=run_history, face_store=face_store)
    batch = BatchService(accounts, store, manager, history, split_delay=split_delay,
                         log=manager.log_event, face_store=face_store)
    scheduler = SchedulerService(store, manager, history, batch,
                                 tick_interval=scheduler_interval,
                                 state_path=data_dir / "scheduler.json")
    api = WorkbenchAPI(store, client, manager, history=history, accounts=accounts,
                       batch=batch, scheduler=scheduler, amap=amap, run_history=run_history,
                       face_store=face_store)
    if start_scheduler:
        scheduler.start()
    return Workbench(store=store, client=client, manager=manager, api=api,
                     history=history, accounts=accounts, batch=batch,
                     scheduler=scheduler, amap=amap, run_history=run_history,
                     face_store=face_store)


def create_server(workbench: Workbench, host: str = "127.0.0.1", port: int = 17800,
                  *, static_dir: Path = STATIC_DIR) -> tuple[WorkbenchHTTPServer, int]:
    server = WorkbenchHTTPServer((host, port), workbench.api, static_dir)
    return server, int(server.server_address[1])


def _launch_browser(url: str) -> bool:
    """Windows 下直接拉起已安装的浏览器进程，避免系统关联返回成功但实际没有窗口。"""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.join(local, r"Google\Chrome\Application\chrome.exe") if local else "",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            os.path.join(local, r"Microsoft\Edge\Application\msedge.exe") if local else "",
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
        ]
        for candidate in candidates:
            if not candidate:
                continue
            if Path(candidate).is_file():
                try:
                    name = Path(candidate).name.lower()
                    browser_args = [url] if name == "firefox.exe" else ["--new-window", url]
                    # 通过 Windows Shell 的 start 拉起浏览器，等价于从桌面运行浏览器快捷方式；
                    # 在打包后的便携 exe 中比直接 CreateProcess 更稳定。
                    args = ["cmd.exe", "/d", "/c", "start", "", candidate, *browser_args]
                    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.Popen(
                        args, close_fds=True, creationflags=flags,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    print(f"Browser launch requested: {Path(candidate).name} -> {url}", flush=True)
                    return True
                except OSError:
                    continue
        try:
            os.startfile(url)
            return True
        except OSError:
            pass
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def run_workbench(workbench: Workbench, *, host: str = "127.0.0.1", port: int = 17800,
                  open_browser: bool = True) -> None:
    last_error: OSError | None = None
    server: WorkbenchHTTPServer | None = None
    actual_port = port
    for candidate in range(port, port + 17):
        try:
            server, actual_port = create_server(workbench, host, candidate)
            break
        except OSError as exc:
            last_error = exc
    if server is None:
        raise OSError(f"端口 {port}–{port + 16} 均不可用：{last_error}")
    url = f"http://{host}:{actual_port}/"
    print(f"EasyRun 工作台：{url}", flush=True)
    print(f"EasyRun: {url}", flush=True)
    print("按 Ctrl+C 停止", flush=True)
    if open_browser:
        def open_browser_window() -> None:
            if not _launch_browser(url):
                print(f"未能自动打开浏览器，请手动在浏览器访问：{url}", flush=True)

        threading.Timer(0.8, open_browser_window).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
