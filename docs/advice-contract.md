# P8. Контракт анализа репозитория

[План](p8-plan.md) · [HTTP-схемы](api/openapi.yaml) · [Интерфейсы Python](../application/advice_contracts.py)

## Tool

AdviceTool.execute(context) получает один из двух объектов, собранных
сервисом по разрешённым полям JobView.

- Для done допустимы только `{"state":"done","compliant":true}`, где
  compliant — логическое значение из отчёта, включая false.
- Для failed пример входа — `{"state":"failed","error_code":"github_unavailable"}`.
  error_code берётся из error.code.

Для второго входа корректен такой ответ.

```json
{
  "action": "check_github_access",
  "reason": "GitHub недоступен. Перед повтором проверьте доступ к репозиторию.",
  "evidence": [{"field": "error_code", "value": "github_unavailable"}],
  "confidence": 0.8
}
```

Закрытый список действий включает review_report (проверить отчёт),
check_github_access (проверить доступ к GitHub) и manual_review (ручной разбор).
Сервис вызывает Advice.model_validate для проверки формы ответа и отдельно
сверяет каждый факт с переданным контекстом по имени, типу и значению.
Нужен минимум один факт. reason содержит непробельный символ, confidence —
конечное число в [0, 1]. Любые дополнительные поля запрещены.
Даже при confidence = 1 выбор остаётся за оператором.

## Оператор

| Запрос | Результат |
|---|---|
| POST /jobs/{job_id}/advice без тела | Анализ завершённого Job или прежнее предложение. Неизвестный Job даёт 404, незавершённый 409. Неверный ответ Tool даёт 502, таймаут 504. После отказа разрешён повтор. |
| GET /jobs/{job_id}/advice | Только чтение. Отсутствие Job или предложения даёт 404. |
| POST /proposals/{proposal_id}/decision | JSON `{"choice":"accept","comment":"Сверю доступ вручную"}` или выбор reject. Отсутствие предложения даёт 404, неверные поля 422, изменение выбора или комментария после записи 409. |

Успех во всех случаях — HTTP 200 с job_id, proposal_id, advice и status.
До решения status равен pending, поле decision отсутствует. После записи
status равен accepted или rejected. Отдельный объект decision содержит
choice, непустой comment и серверное decided_at с часовым поясом.
Точный повтор сохраняет время. Старый GET Job не вызывает Tool.

## Подключение

Сервис реализует AdviceService и использует AdviceRepository. Для неизвестного
Job — application.errors.JobNotFoundError, для отсутствующего предложения —
ProposalNotFound. Незавершённый Job даёт JobNotFinished, изменение решения —
DecisionConflict. Ошибки проверки и таймаута — InvalidAdvice и AdviceTimeout.
Хранилище атомарно возвращает победившее предложение из save_once.
При чтении отсутствующей записи репозиторий возвращает None.

В тестах передаём create_app(advice_service=...), при запуске устанавливаем
app.state.advice_service в lifespan. Без подключения маршруты возвращают 503.
Сервис получает correlation_id для анализа и записи решения через именованный
аргумент. Для записи событий использует ID из сохранённого Proposal.
