class DomainError(Exception):
    """Business-rule violation; mapped to HTTP 409 (or the given status)."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class NotFound(DomainError):
    def __init__(self, what: str = "Resource"):
        super().__init__(f"{what} not found", 404)
