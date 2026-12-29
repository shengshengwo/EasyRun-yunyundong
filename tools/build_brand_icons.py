"""把应用主图标生成浏览器/桌面快捷方式所需的多尺寸资源。

用法（需要 Pillow，仅构建图标时使用，运行工作台不依赖它）：
    python tools/build_brand_icons.py path/to/neon-logo.png
"""
from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "easyrun" / "web" / "static" / "assets"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path, help="正方形源图（PNG/JPG/WebP）")
    parser.add_argument("--out", type=Path, default=ASSETS)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with Image.open(args.source) as opened:
        image = opened.convert("RGBA")
    width, height = image.size
    if width != height:
        raise SystemExit(f"图标源图必须是正方形，当前为 {width}x{height}")
    # 所有尺寸都从原图直接高质量缩放，避免多次缩放累积模糊。
    for name, size in (("app-icon.png", 512), ("icon-192.png", 192),
                       ("apple-touch-icon.png", 180), ("app-icon-128.png", 128),
                       ("favicon-32.png", 32), ("favicon-16.png", 16)):
        resized = image.resize((size, size), Image.Resampling.LANCZOS)
        resized.save(args.out / name, format="PNG", optimize=True)
    image.save(args.out / "favicon.ico", format="ICO",
               sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
    print(f"Generated brand icons in {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
