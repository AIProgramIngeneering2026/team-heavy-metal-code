class InvalidStateTransition(ValueError):
    """Переход Job запрещён диаграммой состояний."""

    http_status = 409
    code = "invalid_job_transition"

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.details = dict(details or {})


class OperationNotSupported(ValueError):
    """Операция не поддерживается в первой версии."""

    code = "OPERATION_NOT_SUPPORTED"
