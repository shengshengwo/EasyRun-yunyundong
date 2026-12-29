"""从旧版学校清单生成内置学校目录（仅保留公开的 id/name/url）。

用法：
  python -B tools/extract_legacy_schools.py <旧版学校清单.txt>
输出：
  easyrun/data/schools.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "easyrun" / "data" / "schools.json"
LINE = re.compile(
    r"^\[\d{3}\]\s+school_id=(\d+)\s+\|\s+school_name=(.*?)\s+\|\s+school_url=(\S+)\s*$")


def api_url(url: str) -> str:
    base = url.rstrip("/")
    if "/m-api" not in base:
        base += "/m-api"
    return base + "/"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", help="旧版学校清单文本文件路径")
    args = parser.parse_args()
    source = Path(args.source)
    rows = []
    for raw in source.read_text("utf-8").splitlines():
        match = LINE.match(raw)
        if not match:
            continue
        school_id, name, url = match.groups()
        rows.append({"id": school_id, "name": name.strip(), "url": url.strip(),
                     "apiUrl": api_url(url.strip())})
    if len(rows) != 101:
        print(f"!! 学校数量异常：{len(rows)} != 101", file=sys.stderr)
        return 2
    ids = [row["id"] for row in rows]
    if len(set(ids)) != len(ids):
        print("!! school_id 存在重复", file=sys.stderr)
        return 2
    rows.sort(key=lambda row: int(row["id"]))
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": "legacy-apk-school-catalog",
        "count": len(rows),
        "schools": rows,
    }
    TARGET.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"schools={len(rows)} unique_urls={len({row['url'] for row in rows})} target={TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
