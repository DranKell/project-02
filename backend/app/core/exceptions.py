"""Domain exceptions and the common error envelope."""
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel


class AppError(Exception):
    status_code = 400
    code = "APP_ERROR"

    def __init__(self, message: str, details: list[Any] | None = None, status_code: int | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or []
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code


class NotFoundError(AppError):
    status_code = 404
    code = "NOT_FOUND"

    def __init__(self, message: str = "Объект не найден"):
        super().__init__(message)


class ForbiddenError(AppError):
    status_code = 403
    code = "FORBIDDEN"

    def __init__(self, message: str = "Недостаточно прав"):
        super().__init__(message)


class UnauthorizedError(AppError):
    status_code = 401
    code = "UNAUTHORIZED"

    def __init__(self, message: str = "Требуется аутентификация"):
        super().__init__(message)


class ConflictError(AppError):
    status_code = 409
    code = "CONFLICT"

    def __init__(self, message: str = "Конфликт данных", details: list[Any] | None = None):
        super().__init__(message, details)


class ValidationError(AppError):
    status_code = 422
    code = "VALIDATION_ERROR"

    def __init__(self, message: str = "Ошибка валидации", details: list[Any] | None = None):
        super().__init__(message, details)


class PayloadTooLargeError(AppError):
    status_code = 413
    code = "PAYLOAD_TOO_LARGE"

    def __init__(self, message: str = "Слишком большой запрос"):
        super().__init__(message)


class RateLimitedError(AppError):
    status_code = 429
    code = "RATE_LIMITED"

    def __init__(self, message: str = "Слишком много запросов. Повторите позже"):
        super().__init__(message)


class SourceAuthError(AppError):
    status_code = 401
    code = "SOURCE_AUTH_FAILED"

    def __init__(self, message: str = "Ошибка аутентификации источника"):
        super().__init__(message)


def error_envelope(code: str, message: str, details: list[Any] | None = None, request_id: str | None = None) -> dict:
    return {"error": {"code": code, "message": message, "details": details or [], "request_id": request_id}}


def error_response(request: Request, status_code: int, code: str, message: str, details: list[Any] | None = None) -> JSONResponse:
    rid = getattr(request.state, "request_id", None)
    return JSONResponse(status_code=status_code, content=error_envelope(code, message, details, rid))


def error_response_spec(description: str) -> dict:
    """OpenAPI response entry for the common error envelope."""
    return {"model": ErrorEnvelope, "description": description, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorEnvelope"}, "example": {"error": {"code": "VALIDATION_ERROR", "message": "Описание ошибки", "details": [], "request_id": "UUID"}}}}}


def standard_error_responses(*codes: int) -> dict[int, dict]:
    base = {
        400: "Некорректный запрос",
        401: "Требуется аутентификация",
        403: "Недостаточно прав",
        404: "Объект не найден",
        405: "Метод не разрешён",
        409: "Конфликт данных или состояния",
        413: "Слишком большой запрос",
        422: "Ошибка валидации (details содержит поля)",
        429: "Превышен лимит запросов",
    }
    return {c: error_response_spec(base.get(c, "Ошибка")) for c in (codes or tuple(base.keys()))}


class ErrorBody(BaseModel):
    code: str
    message: str
    details: list[Any] = []
    request_id: str | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody
