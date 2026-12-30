"""命令行入口：python main.py 或 python -m easyrun。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .app import create_workbench, run_workbench
from .errors import ConfigError

if getattr(sys, "frozen", False):
    # PyInstaller 单文件运行时，配置和数据必须放在 exe 所在目录，而不是临时解包目录。
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parents[1]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="EasyRun 工作台")
    parser.add_argument("--config", default=str(PROJECT_ROOT / "config.json"),
                        help="配置文件路径（默认项目目录下 config.json）")
    parser.add_argument("--port", type=int, default=17800, help="本地监听端口，默认 17800")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--split-delay", type=float, default=0.8,
                        help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not 1 <= args.port <= 65535:
        print("!! 端口必须在 1–65535 之间", file=sys.stderr)
        return 2
    try:
        workbench = create_workbench(args.config, split_delay=args.split_delay,
                                     start_scheduler=True)
    except ConfigError as exc:
        print(f"!! {exc.message}", file=sys.stderr)
        return 2
    try:
        run_workbench(workbench, port=args.port, open_browser=not args.no_browser)
    except OSError as exc:
        print(f"!! 无法启动服务：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
