"""Deterministic, local implementation of the AdviceTool contract."""

from application.advice_contracts import AdviceContext


# Stable error codes already used by the GitHub adapter.
GITHUB_ACCESS_ERRORS = frozenset({
    "github_unavailable", "github_access_denied", "github_rate_limited",
    "repository_not_found",
})


class MockAdviceTool:
    """Produce an advisory response using only the supplied facts.

    This tool receives no repository, network client or Job object.
    It cannot save a decision, restart a Job or perform a recommendation.
    """

    def execute(self, context: AdviceContext) -> object:
        if context["state"] == "done":
            compliant = context["compliant"]
            return {
                "action": "review_report",
                "reason": (
                    "Проверка завершена. Сверьте успешный отчёт с требованиями."
                    if compliant else
                    "Проверка завершена с несоответствиями. Изучите отчёт вручную."
                ),
                "evidence": [
                    {"field": "state", "value": "done"},
                    {"field": "compliant", "value": compliant},
                ],
                "confidence": 0.9,
            }

        error_code = context["error_code"]
        if error_code in GITHUB_ACCESS_ERRORS:
            action = "check_github_access"
            reason = "Проверка не завершилась успешно. Перед ручным повтором проверьте доступ к GitHub."
            confidence = 0.8
        else:
            action = "manual_review"
            reason = "Проверка завершилась ошибкой. Разберите сохранённую причину вручную."
            confidence = 0.7
        return {
            "action": action,
            "reason": reason,
            "evidence": [
                {"field": "state", "value": "failed"},
                {"field": "error_code", "value": error_code},
            ],
            "confidence": confidence,
        }
