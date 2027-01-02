"""EasyRun 请求封装：SM4-ECB + Base64 + 可选 gzip，以及响应解码。"""
from __future__ import annotations

import base64
import gzip
import json
from typing import Any

from .sm4 import ecb_decrypt, ecb_encrypt

SM4_KEY = base64.b64decode("JXhWGZjmhhXN+nt8nLpNxA==")
# 协议握手时服务端使用的固定 SM2 封装密文，直接沿用客户端常量。
CIPHER_KEY = (
    "BGfbsG9EkXz5KeCva8E0MisBeS6bhBEDId3VXeIuBoiBMZU0Mosv7PqKsvqxZ3PjkUlsjzh09Se629SWW45XP4"
    "TIUeXoLpYzgk5fAMbg0VNVnXuLH9xVzdHAeM+1qJrgvwwkwio85/DnrP1aArvVQrw3N4xd5tugqQ=="
)
APPSECRET = "0h1UIfMDSc7piesRINRXXfkE"
APP_VERSION = "3.6.7"
IOS_SYS_VERSION = "26.6"
ANDROID_SYS_VERSION = "15"
SYS_VERSION = IOS_SYS_VERSION
USER_AGENT = f"LePao/{APP_VERSION} (iPhone; iOS {IOS_SYS_VERSION}; Scale/3.00)"
ANDROID_USER_AGENT = "okhttp/4.9.1"
SCHOOL_CATALOG_URL = "https://sports.aiyyd.com:9011/api/app"
DEFAULT_MAPI_URL = "http://192.0.2.10:8000/m-api/"


def platform_identity(platform: str) -> tuple[str, str]:
    """返回 (sysVersion, User-Agent)。与 AuroraRun v1.8.0 的 3.6.7 实现保持一致。"""
    if str(platform or "").strip().lower() == "android":
        return ANDROID_SYS_VERSION, ANDROID_USER_AGENT
    return IOS_SYS_VERSION, USER_AGENT


def finish_editions(platform: str) -> tuple[str, str]:
    """完成包里的系统/应用版本字段；服务端按平台记录这些标识。"""
    if str(platform or "").strip().lower() == "android":
        return f"Android_{ANDROID_SYS_VERSION}", APP_VERSION
    return f"iOS_{IOS_SYS_VERSION}", APP_VERSION


def encode_payload(payload: Any, *, gzip_body: bool = False) -> str:
    if payload is None or payload == "":
        return ""
    if isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not raw:
        return ""
    if gzip_body:
        raw = gzip.compress(raw)
    return base64.b64encode(ecb_encrypt(SM4_KEY, raw)).decode("ascii")


def build_envelope(payload: Any, *, gzip_body: bool = False) -> dict[str, str]:
    return {"cipherKey": CIPHER_KEY, "content": encode_payload(payload, gzip_body=gzip_body)}


def _decode_plain(raw: bytes) -> Any:
    text = raw.decode("utf-8", "replace")
    if text.startswith(("{", "[")):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    try:
        candidate = json.loads(text) if text[:1] == '"' else text.strip().strip('"')
    except json.JSONDecodeError:
        candidate = text.strip().strip('"')
    try:
        plain = ecb_decrypt(SM4_KEY, base64.b64decode(candidate))
    except Exception:
        return text[:300]
    for candidate_plain in (plain, None):
        if candidate_plain is None:
            try:
                candidate_plain = gzip.decompress(plain)
            except (OSError, EOFError):
                break
        try:
            return json.loads(candidate_plain.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
    try:
        return plain.decode("utf-8")[:300]
    except UnicodeDecodeError:
        return str(plain[:120])


def decode_response(raw: bytes) -> Any:
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError):
            return {"code": -1, "msg": "响应 gzip 解压失败"}
    return _decode_plain(raw)
