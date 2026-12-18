# HTTP API: интерфейс для интеграции p4

Блок 1 добавляет HTTP-адаптер поверх ядра p3. Доступны только создание Job и чтение сохранённого состояния. Машиночитаемый контракт — [api/openapi.yaml](api/openapi.yaml), фабрика приложения — [api/app.py](../api/app.py).

## Граница с сервисом заданий

Предлагаемый интерфейс для согласования с участником блока 3 находится в [application/contracts.py](../application/contracts.py). Он не зависит от FastAPI, HTTP и БД. Перед объединением PR участникам связанных блоков нужно подтвердить этот интерфейс.

```python
class JobService(Protocol):
    def create_job(
        self, *, repository_url: str, profile: str, idempotency_key: str,
        creation_correlation_id: str | None = None,
    ) -> CreationResult: ...

    def get_job(self, job_id: str) -> JobView: ...
```

Методы синхронные: FastAPI вызывает обработчики в пуле потоков. `create_job` сохраняет задание и организует фоновую обработку; ожидать завершения проверки внутри HTTP-запроса не нужно. Сервис отвечает за устойчивую идемпотентность и безопасную работу с хранилищем из разных потоков.

`CreationResult` содержит `job: JobView` и `created: bool`. Для нового задания `created=True` даёт HTTP 202; для прежнего задания с тем же ключом и параметрами `created=False` даёт HTTP 200. Адаптер не хранит ключи и не определяет равенство параметров. Конфликт другого тела с прежним ключом сервис сообщает через `IdempotencyConflictError`.

`get_job` только читает сохранённые данные и возвращает `JobView`; отсутствие задания обозначается `JobNotFoundError`. Чтение не запускает Dispatcher и не обращается к GitHub.

## Связь запросов и фоновых событий

Сервис генерирует новый ID для каждого HTTP-запроса и возвращает его в заголовке
`X-Correlation-ID`. Записи `http_request` содержат этот ID, код HTTP-ответа и, если
обработчик получил Job, её `job_id`. Входящий заголовок не используется.

Запускайте Uvicorn с `--no-access-log`, чтобы журнал доступа не записывал
исходные URL и параметры запроса. События `http_request` при этом доступны.

Фоновый воркер читает `StoredJob.creation_correlation_id` и пишет его в поле
`correlation_id` события `job_processing`. Этот ID принадлежит первому `POST /jobs`,
создавшему Job, и сохраняется при повторе запроса и переходах состояния. У Job,
созданных до миграции 0002 или вне HTTP, это поле может быть `null`. Запрос
`GET /jobs/{job_id}` получает собственный ID. Общий `job_id` связывает все записи Job.

Для проверки используйте `python -m pytest -q tests/api/test_runtime.py::test_runtime_create_complete_and_restart`
с отдельной PostgreSQL, настроенной через `TEST_DATABASE_URL`.

## Формат JobView

| Поле | Что передаёт сервис |
|---|---|
| `id` | Непустой идентификатор, пригодный для одного сегмента URL |
| `state` | `core.job.JobState` |
| `created_at`, `updated_at` | Сохранённые `datetime` с часовым поясом |
| `report` | Сохранённый отчёт Dispatcher p3 для `done`, иначе `None` |
| `error` | Сохранённая причина отказа с полем `code` для `failed`, иначе `None` |
| `recommendations` | `None` либо объект со статусом `pending`, `ready` или `failed` по OpenAPI |

Сервис возвращает копии сохранённых данных. Адаптер не изменяет Job и не вызывает его переходы. Отчёт из Dispatcher остаётся в прежнем формате: `repository_url`, `profile`, `commit_sha`, `compliant`, `results`. На HTTP-границе он превращается в `job_id`, `repository_url`, `profile`, `commit_sha`, `requirements_met`, `checks`. Пример настоящего отчёта получен через Registry, Dispatcher и оба Tool в фикстуре `done_report` HTTP-тестов.

Поля `created_at` и `updated_at` проверяются типом `AwareDatetime` в `api.models.JobBase` при построении ответа как POST, так и GET. Если сервис передал время без часового пояса, HTTP-адаптер возвращает безопасный `500 internal_error` вместо публикации некорректной даты; подробности ошибки валидации остаются внутри сервиса. Эти случаи проверяет `test_saved_timestamp_without_timezone_returns_safe_500` для обоих полей и обеих операций.

В `created` и `running` нет отчёта и причины отказа. В `done` есть пять уникальных проверок профиля `basic` и отдельное состояние рекомендаций. Найденное нарушение требования остаётся результатом `done` с `requirements_met=false`. В `failed` есть причина технического отказа, отчёта нет. HTTP 200 при чтении `failed` означает успешное чтение состояния, как предусмотрено контрактом p2.

Коды сохранённых отказов: `repository_not_found`, `github_access_denied`, `github_rate_limited`, `github_unavailable`, `interrupted`, `invalid_tool_parameters`, `snapshot_incomplete`, `tool_execution_failed`. Последние четыре добавлены в OpenAPI для отказов ядра p3 и восстановления после перезапуска. Сообщение для клиента выбирает адаптер по коду; исходные тексты исключений, SQL и пути он не возвращает. Неизвестный код или повреждённый отчёт дают безопасный HTTP 500.

Если рекомендаций ещё нет, ответ содержит `{"status": "pending"}`. Их отказ не удаляет формальный отчёт: наружу выдаётся `recommendation_generation_failed` с безопасным сообщением.

## Валидация и ошибки

JSON-тело должно быть объектом только с полями `repository_url` и `profile`. URL — HTTPS-ссылка вида `https://github.com/owner/repository`, без query, фрагмента и учётных данных; допустим завершающий `/`. Существование и публичность проверяются адаптером GitHub, а не регулярным выражением. Поддерживается профиль `basic`. Заголовок `Idempotency-Key` обязателен и не может состоять только из пробелов.

Лимиты из OpenAPI: URL — 2048 символов, профиль — 64, ключ — 128, тело — 65536 байт. Размер тела проверяется по реально полученным байтам, включая потоковый запрос без `Content-Length`. Неизвестные поля, в том числе `status`, `id` и `report`, отклоняются до вызова сервиса. Некорректный JSON, включая `NaN` и `Infinity`, не принимается.

У ошибок одно тело:

```json
{"error": {"code": "validation_error", "message": "Request validation failed.", "details": [{"field": "profile", "issue": "Only the basic profile is supported."}]}}
```

| Причина | HTTP | `error.code` |
|---|---|---|
| Некорректный JSON | 400 | `invalid_json` |
| Прежний ключ с другими параметрами | 409 | `idempotency_key_conflict` |
| `InvalidStateTransition` при создании | 409 | `invalid_state_transition` |
| `OperationNotSupported` при создании | 409 | `operation_not_supported` |
| Слишком большое тело | 413 | `payload_too_large` |
| Content-Type отличается от application/json | 415 | `unsupported_media_type` |
| Неверные поля или отсутствующий ключ | 422 | `validation_error` |
| Превышен лимит поля | 422 | `field_too_long` |
| `UnknownOperationError` при создании | 422 | `unknown_operation` |
| `InvalidJobParametersError` при создании | 422 | `invalid_tool_parameters` |
| `JobNotFoundError` при чтении | 404 | `job_not_found` |
| Неизвестный маршрут / неподдерживаемый метод | 404 / 405 | `route_not_found` / `method_not_allowed` |
| Неожиданный отказ сервиса, БД или неверный сохранённый ответ | 500 | `internal_error` |

Ошибки `InvalidJobParametersError` и `IdempotencyConflictError` из [application/errors.py](../application/errors.py) принимают кортеж имён полей `fields`. HTTP-слой выдаёт только известные публичные имена полей. Сырые сообщения исключений не включаются в ответ. Ошибки выполнения Tool, сохранённые в `Job.failed`, читаются как состояние задания; таблица выше описывает ошибки обработки самого HTTP-запроса.

## Подключение и запуск

Рабочая точка сборки — [`service/runtime.py`](../service/runtime.py). Подготовьте PostgreSQL, задайте `DATABASE_URL` согласно [инструкции хранилища](storage.md) и выполните из корня проекта:

```shell
python -m alembic upgrade head
python -m uvicorn service.runtime:app --host 127.0.0.1 --port 8000 --no-access-log
```

Swagger доступен по `/docs`, схема — по `/openapi.json`. `api.app:app` остаётся изолированной фабрикой без настроенного сервиса: корректные операции с Job в ней возвращают `500 internal_error`.

### Жизненный цикл worker и ресурсов

Фабрика `create_app(service=None, *, lifespan=None)` получает прикладной сервис через `app.state.job_service`. Методы управления Worker не входят в протокол `JobService`.

Функция `create_runtime_app()` связывает `PostgresJobRepository`, `GitHub`, `Registry` с двумя Tool и профилем `basic`, `Dispatcher`, `RepositoryJobService` и `JobWorker`. При старте проверяется наличие `DATABASE_URL` и драйвер `postgresql+psycopg`. Миграции выполняются отдельной командой, не при старте HTTP.

`JobWorker.start()` восстанавливает прерванные задания и запускает фоновый поток до приёма запросов. При завершении lifespan сервис отключается от HTTP, Worker прекращает опрос и ожидает завершения текущего задания. Затем закрываются HTTP-клиент и SQLAlchemy Engine. `ExitStack` обеспечивает освобождение уже открытых ресурсов при ошибке старта. Поддерживается один активный экземпляр приложения с одним Worker согласно ADR-0002.

[`test_lifespan.py`](../tests/api/test_lifespan.py) проверяет интеграционный интерфейс HTTP-фабрики. [`test_runtime.py`](../tests/api/test_runtime.py) запускает настоящую точку сборки с PostgreSQL, подменяя только HTTP-ответы GitHub через `httpx.MockTransport`. Проверяются создание Job, фоновое выполнение двух Tool, пять результатов формального отчёта, сохранение отчёта и идемпотентность после пересоздания приложения, отсутствие повторных обращений к GitHub и отказ старта без `DATABASE_URL`.

## Проверки и доказательства для общего отчёта

Общая команда: `python -m pytest -q`. HTTP-тесты: `python -m pytest tests/api -q` (для интеграционных тестов требуется отдельная тестовая PostgreSQL).

- [test_http.py](../tests/api/test_http.py) проверяет создание, все состояния, преобразование реального отчёта Dispatcher, ошибки, отклонение недопустимых полей, ограничения размера и отсутствие внутренних сведений.
- [test_contract.py](../tests/api/test_contract.py) проверяет фактические ответы всех заявленных HTTP-статусов по OpenAPI, примеры в контракте, набор операций и ограничения входных полей.

Для раздела «Наш API против нарушений» сейчас есть доказательства по Н41 (поля состояния и результата отклоняются, маршрута смены состояния нет) и Н45 (нарушения ограничений входных данных отклоняются до сервиса). Проверки отсутствия внутренней трассы и SQL также находятся в HTTP-тестах. Итоговую таблицу Н40–Н49 нужно составлять по интегрированному сервису: HTTP-тест с подставным сервисом не доказывает устойчивую идемпотентность, права доступа или атомарность транзакций.
