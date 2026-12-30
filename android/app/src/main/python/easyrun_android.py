"""Android 原生外壳与 EasyRun 后端之间的桥接层。

业务代码直接复用 EasyRun_github 中的 easyrun 包，这里只负责：
1. 在应用私有目录初始化配置和 data；
2. 在回环地址启动原有 HTTP 工作台并返回实际端口；
3. 向 Android 前台服务报告是否正在执行跑步任务（用于按需持有唤醒锁）。
"""
from __future__ import annotations

import threading
import traceback
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_SERVER: Any = None
_THREAD: threading.Thread | None = None
_WORKBENCH: Any = None
_PORT: int | None = None


def start(home_dir: str, port: int = 17800) -> int:
    """启动本地工作台并立即返回监听端口；重复调用复用同一服务。"""
    global _SERVER, _THREAD, _WORKBENCH, _PORT
    with _LOCK:
        if _SERVER is not None and _THREAD is not None and _THREAD.is_alive():
            return int(_PORT or 0)

        root = Path(home_dir).resolve()
        root.mkdir(parents=True, exist_ok=True)
        (root / "data").mkdir(parents=True, exist_ok=True)
        config_path = root / "config.json"

        from easyrun.config import AppConfig, save_config
        if not config_path.exists():
            save_config(AppConfig(), config_path)

        from easyrun.app import create_server, create_workbench

        workbench = create_workbench(
            config_path,
            split_delay=0.8,
            start_scheduler=True,
            scheduler_interval=15.0,
        )
        server = None
        actual_port = 0
        last_error: OSError | None = None
        for candidate in range(port, port + 32):
            try:
                server, actual_port = create_server(workbench, "127.0.0.1", candidate)
                break
            except OSError as exc:
                last_error = exc
        if server is None:
            raise OSError(f"端口 {port}–{port + 31} 均无法监听：{last_error}")

        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="easyrun-http",
            daemon=True,
        )
        try:
            thread.start()
        except BaseException:
            server.server_close()
            raise

        _SERVER = server
        _THREAD = thread
        _WORKBENCH = workbench
        _PORT = actual_port
        print(f"EasyRun Android backend ready: http://127.0.0.1:{actual_port}/ (data: {root})", flush=True)
        return actual_port


def is_busy() -> bool:
    """当前是否有正在执行的普通跑步、历史复现或批量任务。"""
    workbench = _WORKBENCH
    if workbench is None:
        return False
    try:
        if workbench.manager.is_running:
            return True
        return bool(workbench.batch is not None and workbench.batch.running)
    except Exception:
        # 状态查询永远不能影响 Android 前台服务或真正的跑步任务。
        traceback.print_exc()
        return False


def stop() -> None:
    """停止本地服务（主要供桌面离线测试与优雅退出使用）。"""
    global _SERVER, _THREAD, _WORKBENCH, _PORT
    with _LOCK:
        server, thread, workbench = _SERVER, _THREAD, _WORKBENCH
        _SERVER = _THREAD = _WORKBENCH = None
        _PORT = None
    if server is not None:
        server.shutdown()
        server.server_close()
    if thread is not None and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=3)
    if workbench is not None:
        try:
            workbench.scheduler.stop()
        except Exception:
            traceback.print_exc()
