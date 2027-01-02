"""本地人脸照片池与刷脸协议辅助。

EasyRun 不包含任何本地人脸识别、活体检测或生成能力：照片只做 Base64 编码后
按学校协议提交，是否录入成功、比对是否通过完全以服务端返回为准。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import random
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .errors import AppError, AuthError, PlanError, ProtocolError, ValidationError

# 学校人脸比对接口实测要求 10 KB ~ 250 KB；上限取十进制 250000 字节，兼容更严格的解释。
FACE_MIN_BYTES = 10 * 1024
FACE_MAX_BYTES = 250_000
FACE_MAX_PHOTOS = 20
FACE_REQUEST_MAX = 3
FACE_RETRY_WAIT_SECONDS = 2.0

_FACE_ID = re.compile(r"[0-9a-f]{64}\.(?:jpg|png)")
_DATA_URI = re.compile(r"^data:[^,]*;base64,", re.IGNORECASE)
_CONTENT_TYPES = {"jpg": "image/jpeg", "png": "image/png"}
_ENROLLMENTS_FILE = "enrollment.json"


def enrollment_scope(school_id: Any, username: Any) -> str:
    """本地登记“最近提交给这个学校/账号的人脸照片”的键。"""
    return f"{str(school_id or '').strip()}:{str(username or '').strip().casefold()}"


def detect_face_image(data: bytes) -> str | None:
    """按文件头判断 JPEG / PNG，不信任扩展名或浏览器声明的 MIME。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    return None


def decode_face_upload(value: Any) -> bytes:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError("请提供照片的 Base64 内容")
    payload = _DATA_URI.sub("", value.strip(), count=1)
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationError("照片内容不是有效的 Base64") from exc
    if not raw:
        raise ValidationError("照片内容为空")
    if len(raw) > FACE_MAX_BYTES:
        raise ValidationError("学校要求人脸照片在 10–250 KB 之间，当前图片超过 250 KB")
    if len(raw) < FACE_MIN_BYTES:
        raise ValidationError("学校要求人脸照片在 10–250 KB 之间，当前图片小于 10 KB")
    return raw


@dataclass(frozen=True, slots=True)
class FacePhoto:
    id: str
    size: int
    sha256: str
    content_type: str
    uploaded_at: str

    @property
    def usable(self) -> bool:
        return FACE_MIN_BYTES <= self.size <= FACE_MAX_BYTES

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "size": self.size, "sha256": self.sha256,
            "contentType": self.content_type, "uploadedAt": self.uploaded_at,
            "usable": self.usable,
        }


class FaceStore:
    """内容寻址的本地照片池。

    文件名只使用 SHA-256 与真实图片类型，因此上传时的任意原始文件名不会参与
    路径计算，也不需要额外的元数据索引。相同照片只保存一份。
    """

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.RLock()

    def _photo_for(self, path: Path) -> FacePhoto:
        info = path.stat()
        digest, extension = path.name.rsplit(".", 1)
        return FacePhoto(
            id=path.name, size=info.st_size, sha256=digest,
            content_type=_CONTENT_TYPES[extension],
            uploaded_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(info.st_mtime)),
        )

    def _entries_unlocked(self) -> list[tuple[FacePhoto, int]]:
        if not self.directory.is_dir():
            return []
        entries: list[tuple[FacePhoto, int]] = []
        for path in self.directory.iterdir():
            if not _FACE_ID.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            try:
                entries.append((self._photo_for(path), path.stat().st_mtime_ns))
            except OSError:
                continue
        entries.sort(key=lambda item: (-item[1], item[0].id))
        return entries

    def list(self) -> list[FacePhoto]:
        with self._lock:
            return [photo for photo, _mtime in self._entries_unlocked()]

    def add(self, base64_data: Any) -> tuple[FacePhoto, bool]:
        """保存一张照片，返回 (照片, 是否新建)。重复内容直接复用已有文件。"""
        raw = decode_face_upload(base64_data)
        extension = detect_face_image(raw)
        if extension is None:
            raise ValidationError("仅支持真实的 JPEG 或 PNG 图片")
        digest = hashlib.sha256(raw).hexdigest()
        photo_id = f"{digest}.{extension}"
        target = self.directory / photo_id
        with self._lock:
            if target.exists():
                if target.is_symlink() or not target.is_file():
                    raise AppError("人脸照片存储异常，请检查 data/faces", code="face_store_error", status=500)
                return self._photo_for(target), False
            self.directory.mkdir(parents=True, exist_ok=True)
            if len(self._entries_unlocked()) >= FACE_MAX_PHOTOS:
                raise ValidationError(f"最多保存 {FACE_MAX_PHOTOS} 张人脸照片，请先删除不再使用的照片")
            fd, temporary = tempfile.mkstemp(prefix=".face-", suffix=".tmp",
                                             dir=str(self.directory))
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            except Exception:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
            return self._photo_for(target), True

    def read(self, photo_id: Any) -> tuple[bytes, str]:
        if not isinstance(photo_id, str) or not _FACE_ID.fullmatch(photo_id):
            raise AppError("人脸照片不存在", code="face_not_found", status=404)
        path = self.directory / photo_id
        if path.is_symlink() or not path.is_file():
            raise AppError("人脸照片不存在", code="face_not_found", status=404)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise AppError("人脸照片读取失败", code="face_not_found", status=404) from exc
        extension = photo_id.rsplit(".", 1)[1]
        return raw, _CONTENT_TYPES[extension]

    def _enrollments_unlocked(self) -> dict[str, Any]:
        path = self.directory / _ENROLLMENTS_FILE
        try:
            raw = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def mark_enrolled(self, scope: str, photo_id: str) -> None:
        """记录最近一次提交录入所用的照片；用于发现“本机换了图但学校底照没换”。"""
        if not scope or not isinstance(photo_id, str) or not _FACE_ID.fullmatch(photo_id):
            raise ValueError("invalid face enrollment record")
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            data = self._enrollments_unlocked()
            data[scope] = {"photo": photo_id,
                           "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
            fd, temporary = tempfile.mkstemp(prefix=".enrollment-", suffix=".tmp",
                                             dir=str(self.directory))
            target = self.directory / _ENROLLMENTS_FILE
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                    json.dump(data, stream, ensure_ascii=False, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            except Exception:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise

    def enrolled_photo(self, scope: str) -> str | None:
        with self._lock:
            entry = self._enrollments_unlocked().get(scope)
        if not isinstance(entry, dict):
            return None
        photo_id = entry.get("photo")
        return photo_id if isinstance(photo_id, str) and _FACE_ID.fullmatch(photo_id) else None

    def payload(self, photo_id: Any) -> tuple[FacePhoto, str]:
        with self._lock:
            raw, _content_type = self.read(photo_id)
            photo = self._photo_for(self.directory / photo_id)
        return photo, base64.b64encode(raw).decode("ascii")

    def choose(self, rng: Any = None) -> FacePhoto:
        photos = self.list()
        if not photos:
            raise PlanError("当前跑区需要人脸核验，请先在「人脸核验」上传至少一张照片",
                            code="face_photo_required", status=422)
        photos = [photo for photo in photos if photo.usable]
        if not photos:
            raise PlanError(
                "本机人脸照片都不符合学校要求的 10–250 KB；请在「人脸核验」页点击“自动压缩这些照片”",
                code="face_photo_size_invalid", status=422)
        chooser = rng.choice if rng is not None else secrets.choice
        return chooser(photos)

    def remove(self, photo_id: Any) -> bool:
        if not isinstance(photo_id, str) or not _FACE_ID.fullmatch(photo_id):
            return False
        with self._lock:
            path = self.directory / photo_id
            if path.is_symlink() or not path.is_file():
                return False
            try:
                path.unlink()
            except FileNotFoundError:
                return False
        return True


class AssignedFacePool:
    """把批量账号的可用照片限制为明确指定的一张，避免串用主账号照片。

    底层仍是同一个内容寻址照片池；这里只做可见范围和录入登记的隔离。
    主账号继续直接使用 FaceStore，行为不变。
    """

    def __init__(self, store: FaceStore | None, photo_id: str | None, *,
                 label: str = "该账号") -> None:
        self.store = store
        self.photo_id = photo_id if isinstance(photo_id, str) and photo_id else None
        self.label = label

    def list(self) -> list[FacePhoto]:
        if self.store is None or not self.photo_id:
            return []
        return [photo for photo in self.store.list() if photo.id == self.photo_id]

    def choose(self, rng: Any = None) -> FacePhoto:
        photos = self.list()
        if not photos:
            raise PlanError(
                f"{self.label}尚未指定可用的人脸照片；请先在「批量账号」为它指定一张本人照片",
                code="face_photo_required", status=422)
        usable = [photo for photo in photos if photo.usable]
        if not usable:
            raise PlanError(
                f"{self.label}指定的人脸照片不符合学校要求的 10–250 KB；"
                "请先在「人脸核验」压缩该照片或重新指定",
                code="face_photo_size_invalid", status=422)
        chooser = rng.choice if rng is not None else secrets.choice
        return chooser(usable)

    def payload(self, photo_id: Any) -> tuple[FacePhoto, str]:
        if self.store is None or photo_id != self.photo_id:
            raise AppError(f"{self.label}指定的人脸照片不存在或已被删除",
                           code="face_not_found", status=404)
        return self.store.payload(photo_id)

    def enrolled_photo(self, scope: str) -> str | None:
        return self.store.enrolled_photo(scope) if self.store is not None else None

    def mark_enrolled(self, scope: str, photo_id: str) -> None:
        if self.store is None or photo_id != self.photo_id:
            raise ValueError("invalid assigned face enrollment record")
        self.store.mark_enrolled(scope, photo_id)


def parse_face_time(raw: Any) -> float:
    """解析 run/start 下发的识别窗口秒数；0 表示服务端未提供窗口。"""
    if raw in (None, ""):
        return 0.0
    if isinstance(raw, bool):
        raise ProtocolError("run/start 返回的 faceTime 格式异常", code="bad_response")
    try:
        seconds = float(raw)
    except (TypeError, ValueError) as exc:
        raise ProtocolError("run/start 返回的 faceTime 格式异常", code="bad_response") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise ProtocolError("run/start 返回的 faceTime 格式异常", code="bad_response")
    return seconds


def parse_random_checks(raw: Any) -> tuple[float, ...]:
    """解析抽查点（单位公里），返回去重后的升序阈值。"""
    if raw in (None, ""):
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        if text.startswith("["):
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ProtocolError("run/start 返回的 randomList 格式异常",
                                    code="bad_response") from exc
        else:
            raw = [piece.strip() for piece in text.split(",") if piece.strip()]
    if isinstance(raw, (bytes, bytearray)) or isinstance(raw, Mapping) \
            or not isinstance(raw, (list, tuple)):
        raise ProtocolError("run/start 返回的 randomList 格式异常", code="bad_response")
    values: list[float] = []
    for item in raw:
        if isinstance(item, bool) or item is None:
            raise ProtocolError("run/start 返回的 randomList 格式异常", code="bad_response")
        try:
            number = float(item)
        except (TypeError, ValueError) as exc:
            raise ProtocolError("run/start 返回的 randomList 格式异常",
                                code="bad_response") from exc
        if not math.isfinite(number) or number <= 0:
            raise ProtocolError("run/start 返回的 randomList 抽查点必须大于 0",
                                code="bad_response")
        values.append(number)
    return tuple(sorted(set(values)))


def face_capture_seconds(face_time: float, rng: Any = None) -> float:
    """真机在抽查点会停留在刷脸界面一小段时间；窗口异常大时封顶 8 秒。"""
    if face_time <= 0:
        return 0.0
    low = min(3.0, face_time * 0.5)
    high = max(low, min(8.0, face_time * 0.2))
    picker = rng if rng is not None else random
    return round(picker.uniform(low, high), 1)


@dataclass(frozen=True, slots=True)
class FaceCompareResult:
    passed: bool
    status: str
    code: int | None
    message: str
    attempts: int
    transient_exhausted: bool = False


def _response_code(response: Mapping[str, Any]) -> int | None:
    try:
        return int(response.get("code"))
    except (TypeError, ValueError):
        return None


def compare_face_with_retry(
    request: Callable[[], Any],
    *,
    face_time: float = 0.0,
    started_at: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FaceCompareResult:
    """执行一次抽查比对；只在“未返回 code=200”时重试。

    - code=200 且 data.status=Y：通过。
    - code=200 但 status 不是 Y：这是服务端的明确结论，立即返回失败，绝不补发。
    - 非 200、网络错误或响应畸形：最多请求 3 次，间隔 2 秒；若提供了
      face_time，则下一次请求必须仍落在识别窗口内。
    """
    last_code: int | None = None
    last_status = ""
    last_message = "比对接口异常"
    started = clock() if started_at is None else started_at
    deadline = started + face_time if face_time > 0 else None

    def expired() -> bool:
        return deadline is not None and clock() >= deadline

    if expired():
        return FaceCompareResult(
            passed=False, status="EXPIRED", code=None, message="识别窗口已结束，未再发起比对",
            attempts=0, transient_exhausted=True,
        )
    for attempt in range(1, FACE_REQUEST_MAX + 1):
        # 上一次等待或请求本身可能已经耗尽了识别窗口；打开新连接前再确认一次。
        if attempt > 1 and expired():
            break
        try:
            response = request()
        except AuthError:
            raise
        except ProtocolError as exc:
            if exc.code in {"auth_failed", "bad_endpoint"}:
                raise
            last_code, last_status, last_message = None, "", exc.message
        else:
            if not isinstance(response, Mapping):
                last_code, last_status, last_message = None, "", "服务端响应格式异常"
            else:
                code = _response_code(response)
                data = response.get("data")
                status = (str(data.get("status") or "").strip().upper()
                          if isinstance(data, Mapping) else "")
                # 真正的原因常在 data.msg 里；顶层 msg 往往只是“操作成功”。
                detail_message = (str(data.get("msg") or "").strip()
                                  if isinstance(data, Mapping) else "")
                top_message = str(response.get("msg") or response.get("message") or "").strip()
                message = detail_message or top_message
                if code == 200:
                    if status == "Y" and expired():
                        # 与参考实现一致：经过服务端识别窗口后才返回的“通过”不采信。
                        return FaceCompareResult(
                            passed=False, status="EXPIRED", code=200,
                            message="识别窗口已结束，迟到的通过结果未采信",
                            attempts=attempt, transient_exhausted=True,
                        )
                    return FaceCompareResult(
                        passed=status == "Y", status=status or "UNKNOWN", code=200,
                        message=message or ("比对通过" if status == "Y" else "服务端未返回通过标记"),
                        attempts=attempt,
                    )
                last_code, last_status = code, status
                last_message = message or "比对接口返回异常"
        if attempt >= FACE_REQUEST_MAX:
            break
        if face_time > 0 and (clock() - started) + FACE_RETRY_WAIT_SECONDS >= face_time:
            break
        sleep(FACE_RETRY_WAIT_SECONDS)
    if expired():
        last_message = "识别窗口已结束，未取得有效的比对结果"
    return FaceCompareResult(
        passed=False, status=last_status or "UNKNOWN", code=last_code,
        message=last_message, attempts=attempt, transient_exhausted=True,
    )


__all__ = [
    "FACE_MAX_BYTES", "FACE_MIN_BYTES", "FACE_MAX_PHOTOS", "AssignedFacePool",
    "FaceCompareResult", "FacePhoto", "FaceStore",
    "compare_face_with_retry", "decode_face_upload", "detect_face_image",
    "enrollment_scope", "face_capture_seconds", "parse_face_time", "parse_random_checks",
]
