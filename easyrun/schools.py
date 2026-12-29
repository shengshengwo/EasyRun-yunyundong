"""内置学校目录：来自旧版逆向资料中的公开 school_id / school_name / school_url。"""
from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

CATALOG_PATH = Path(__file__).resolve().parent / "data" / "schools.json"


@dataclass(frozen=True, slots=True)
class SchoolOption:
    id: str
    name: str
    url: str
    api_url: str


def normalize_api_url(url: str) -> str:
    """旧客户端规则：根地址补 /m-api/；已带 /m-api 的保持原样。"""
    base = str(url).strip().rstrip("/")
    if not base:
        return ""
    if not base.lower().startswith(("http://", "https://")):
        base = "http://" + base
    if "/m-api" not in base:
        base += "/m-api"
    return base + "/"


def endpoint_candidates(url: str) -> tuple[str, ...]:
    """先按目录原始地址请求，不合协议再尝试补 /m-api 的兼容地址。"""
    raw = str(url).strip()
    if not raw:
        return ()
    if not raw.lower().startswith(("http://", "https://")):
        raw = "http://" + raw
    primary = raw.rstrip("/") + "/"
    normalized = normalize_api_url(raw)
    if normalized.rstrip("/") == primary.rstrip("/"):
        return (primary,)
    return (primary, normalized)


def _is_private(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
        address = ipaddress.ip_address(host)
        return address.is_private or address.is_loopback or address.is_link_local
    except ValueError:
        return False


@lru_cache(maxsize=1)
def school_catalog() -> tuple[SchoolOption, ...]:
    raw = json.loads(CATALOG_PATH.read_text("utf-8"))
    rows = raw.get("schools") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or len(rows) != 101:
        raise RuntimeError("内置学校目录损坏：学校数量不是 101")
    result: list[SchoolOption] = []
    seen: set[str] = set()
    for row in rows:
        school_id = str(row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        url = str(row.get("url") or "").strip()
        if not school_id.isdigit() or not name or not url.startswith(("http://", "https://")):
            raise RuntimeError("内置学校目录存在无效记录")
        if school_id in seen:
            raise RuntimeError(f"内置学校目录存在重复 ID：{school_id}")
        seen.add(school_id)
        result.append(SchoolOption(id=school_id, name=name, url=url,
                                   api_url=normalize_api_url(url)))
    return tuple(result)


def public_catalog() -> list[dict]:
    return [
        {"id": school.id, "name": school.name, "url": school.url,
         "apiUrl": school.api_url, "privateNetwork": _is_private(school.url)}
        for school in school_catalog()
    ]


def find_school(identifier: str) -> SchoolOption | None:
    key = str(identifier or "").strip()
    if not key:
        return None
    for school in school_catalog():
        if school.id == key or school.name == key:
            return school
    return None
