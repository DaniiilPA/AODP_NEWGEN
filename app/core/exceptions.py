"""Domain exception hierarchy mapped consistently by the API layer."""


class AppException(Exception):
    """Base application exception with HTTP-friendly metadata."""

    status_code: int = 500
    code: str = "INTERNAL_ERROR"

    def __init__(self, message: str, *, code: str | None = None, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code


class ValidationError(AppException):
    """Raised when incoming domain data fails business validation."""

    status_code = 422
    code = "VALIDATION_ERROR"


class UnauthorizedIngestError(AppException):
    """Raised when a private ingest request has an invalid secret prefix."""

    status_code = 403
    code = "UNAUTHORIZED_INGEST"


class NotFoundError(AppException):
    """Raised when a requested domain entity does not exist."""

    status_code = 404
    code = "NOT_FOUND"


class ConflictError(AppException):
    """Raised when an operation violates a uniqueness or state constraint."""

    status_code = 409
    code = "CONFLICT"


class UpstreamServiceError(AppException):
    """Raised when an upstream HTTP dependency (e.g., AODP REST API) fails."""

    status_code = 502
    code = "UPSTREAM_ERROR"


class UnauthorizedError(AppException):
    """Raised when authentication credentials or tokens are missing, invalid, or expired."""

    status_code = 401
    code = "UNAUTHORIZED"


class ForbiddenError(AppException):
    """Raised when an authenticated request fails authorization or CSRF validation."""

    status_code = 403
    code = "FORBIDDEN"


class RateLimitError(AppException):
    """Raised when a client exceeds a sliding-window rate limit."""

    status_code = 429
    code = "RATE_LIMITED"
