class DomainError(Exception):
    """Business-rule violation; mapped to HTTP 409 (or the given status).

    `code` (machine-readable) and `meta` (extra JSON) are optional and are emitted in the error
    body ONLY when set, so every pre-existing error keeps its exact `{"detail": ...}` body.
    """

    def __init__(self, message: str, status_code: int = 409, code: str | None = None, meta: dict | None = None):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.meta = meta

    def body(self) -> dict:
        body: dict = {"detail": self.message}
        if self.code is not None:
            body["code"] = self.code
        if self.meta is not None:
            body["meta"] = self.meta
        return body


class NotFound(DomainError):
    def __init__(self, what: str = "Resource"):
        super().__init__(f"{what} not found", 404)


class IdempotencyConflict(DomainError):
    """Same Idempotency-Key, different request payload (HTTP 409). Nothing is created."""

    def __init__(self, order_id: int, number: int):
        super().__init__(
            "Idempotency-Key already used for a different order request",
            409,
            code="idempotency_conflict",
            meta={"order_id": order_id, "number": number},
        )


class IdempotencyRetry(DomainError):
    """The winner's row vanished repeatedly while resolving a lost claim (practically impossible)."""

    def __init__(self):
        super().__init__("Idempotency-Key is being resolved concurrently; retry with the same key", 409, code="idempotency_retry")


class InvalidIdempotencyKey(DomainError):
    def __init__(self):
        super().__init__(
            "Invalid Idempotency-Key: expected tg:{chat_id}:{message_id} (e.g. tg:-1001234567890:4567)",
            422,
            code="invalid_idempotency_key",
        )
