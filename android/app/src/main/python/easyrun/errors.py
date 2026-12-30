"""应用内异常。Web 层只根据这里的 code/status 转换为稳定的接口错误。"""
from __future__ import annotations


class AppError(Exception):
    def __init__(self, message: str, *, code: str = "error", status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


class ValidationError(AppError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="invalid_request", status=422)


class ConfigError(AppError):
    def __init__(self, message: str) -> None:
        super().__init__(message, code="config_error", status=500)


class ProtocolError(AppError):
    def __init__(self, message: str, *, code: str = "protocol_error", status: int = 502) -> None:
        super().__init__(message, code=code, status=status)


class AuthError(ProtocolError):
    def __init__(self, message: str = "登录失败，请检查账号、密码和学校设置") -> None:
        super().__init__(message, code="auth_failed", status=401)


class PlanError(AppError):
    def __init__(self, message: str, *, code: str = "plan_error", status: int = 409) -> None:
        super().__init__(message, code=code, status=status)


class BusyError(AppError):
    def __init__(self) -> None:
        super().__init__("已有任务在执行，请等待结束", code="busy", status=409)
