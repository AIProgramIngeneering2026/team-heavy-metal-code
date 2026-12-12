# Проверка содержимого ответа GitHub API

Практика 6, пункт 6.3 «Содержимое и регрессия».

- Задача: [#56](https://github.com/AIProgramIngeneering2026/team-heavy-metal-code/issues/56).
- Исходный коммит: `2467134`.
- Точка расширения согласована в [#51](https://github.com/AIProgramIngeneering2026/team-heavy-metal-code/issues/51).

## Назначение

При получении commit SHA в рамках SC-01 корректные HTTP-статус и заголовки не гарантируют корректность содержимого ответа GitHub API.

Проверка содержимого метаданных выполняется до обращения за коммитом. При нарушении контракта задание завершается технической ошибкой в соответствии с SC-03, AC-08 и ADR-0002.

## Контракт содержимого

Проверяются данные ответа операции получения метаданных репозитория `GET /repos/{owner}/{repo}`, используемые методом `GitHub.resolve()`.

| Элемент | Требование |
|---|---|
| Корневое значение JSON | Объект |
| `private` | Обязательное логическое значение (`true` или `false`) без преобразования других типов |
| `default_branch` | Обязательная строка, не пустая и не состоящая только из пробельных символов |
| Дополнительные поля | Допускаются |

Проверяются только поля, необходимые проекту для определения версии репозитория. Полная схема ответа GitHub API и правила именования веток не валидируются.

Значение `private: true` является корректным с точки зрения формата данных. Ограничение доступа к приватным репозиториям остаётся ответственностью адаптера GitHub.

## Реализация

Валидация реализована в отдельном модуле [`service/github_metadata.py`](../service/github_metadata.py).

Функция `validate_metadata()` проверяет структуру и типы данных без их изменения и при нарушении контракта вызывает `ValueError`.

В тестовой сборке функция передаётся адаптеру GitHub через существующую точку расширения `validate_metadata`. Адаптер преобразует ошибку в предусмотренный код `github_unavailable`.

Доменное ядро, прикладной слой, контракты Repository и Tool, публичный HTTP API и политика сетевых повторов не изменяются.

Подключение валидатора к рабочей сборке приложения относится к пункту 6.6.

## Регрессионный сценарий

Выбран случай, при котором GitHub возвращает корректные HTTP-статус и Content-Type, но поле `private` содержит число `0` вместо логического значения `false`.

Пример ответа:

```http
HTTP/1.1 200 OK
Content-Type: application/json

{"private": 0, "default_branch": "main"}
```

До исправления адаптер интерпретировал число `0` как ложное значение и продолжал получение снимка репозитория. В воспроизведённом сценарии это приводило к состоянию `done` и формированию успешного отчёта.

### Gherkin

```gherkin
# language: ru
Функционал: Проверка содержимого ответа GitHub API

  Сценарий: Некорректный тип поля private
    Дано создано задание проверки репозитория по профилю basic
    И GitHub API возвращает статус 200 OK
    И заголовок Content-Type равен application/json
    И поле private содержит число 0 вместо false
    И остальные ответы GitHub API корректны
    Когда сервис выполняет задание
    Тогда задание переходит из created в failed
    И код ошибки равен github_unavailable
    И commit SHA не зафиксирован
    И отчёт отсутствует
    И дальнейшие запросы к GitHub API не выполняются
```

### Автоматизированная проверка

Регрессионный тест:

[`tests/test_github_metadata.py`](../tests/test_github_metadata.py) — `test_job_when_private_is_integer_fails_without_report`.

В тесте используются настоящие `RepositoryJobService`, `JobWorker`, `Dispatcher`, `Registry`, реализации Tool и `InMemoryJobRepository`. Внешние HTTP-ответы воспроизводятся через `httpx.MockTransport`.

Подставные ответы для получения коммита, дерева файлов и содержимого README корректны. Это позволяет воспроизвести ложное успешное завершение задания на версии без проверки содержимого.

Команда запуска:

```shell
python -m pytest tests/test_github_metadata.py::test_job_when_private_is_integer_fails_without_report -vv --tb=short
```

## Доказательство регрессии

Проверка выполнена локально 12.12.2026 на Python 3.13.1 и pytest 9.2.0.

### RED — версия без проверки содержимого

Дефект первоначально воспроизведён на исходной реализации коммита `2467134`.

Для повторного эксперимента на окончательной версии теста реализация `validate_metadata()` была временно заменена функцией без проверки данных:

```python
def validate_metadata(metadata: object) -> None:
    pass
```

Фрагмент фактического вывода:

```text
tests/test_github_metadata.py::test_job_when_private_is_integer_fails_without_report FAILED [100%]

AssertionError: assert <JobState.DONE: 'done'> is <JobState.FAILED: 'failed'>

1 failed in 0.28s
RED exit code: 1
```

Тест падает из-за нарушения ожидаемого поведения Job, а не из-за ошибки тестового окружения.

### GREEN — версия с проверкой содержимого

После восстановления реализации валидатора тот же тест запущен без изменений.

Фрагмент фактического вывода:

```text
tests/test_github_metadata.py::test_job_when_private_is_integer_fails_without_report PASSED [100%]

1 passed in 0.16s
GREEN exit code: 0
```

Подтверждён переход `created → failed` с кодом `github_unavailable`, без фиксации commit SHA, формирования отчёта и дальнейших обращений к GitHub API.


## Дополнительные проверки

Добавлено 24 тестовых случая:

- один основной регрессионный тест;
- четыре случая корректных метаданных;
- 16 случаев нарушения контракта содержимого;
- три интеграционных случая совместной работы валидатора и политики запросов.

Дополнительно подтверждено, что корректные метаданные публичного репозитория позволяют завершить проверку, приватный репозиторий приводит к `github_access_denied`, а нарушение контракта содержимого не вызывает сетевых повторов.

Запуск тестов блока:

```shell
python -m pytest tests/test_github_metadata.py -q
```

Проверка совместимости с другими блоками:

```shell
python -m pytest tests/test_github_adapter.py tests/test_github_http_contract.py tests/test_github_metadata.py -q
```

Измерение покрытия валидатора:

```shell
python -m pytest tests/test_github_metadata.py -q --cov=service.github_metadata --cov-branch --cov-report=term-missing
```

Полный прогон после настройки отдельной тестовой базы PostgreSQL согласно [документации хранилища](storage.md):

```shell
python -m pytest -q --cov --cov-branch --cov-report=term-missing --cov-fail-under=80
```

## Результаты тестирования

Локальное окружение: Windows, Python 3.13.1, PostgreSQL 17.

| Проверка | Результат |
|---|---|
| Тесты пункта 6.3 | 24 passed |
| Тесты адаптера GitHub и внешней интеграции | 47 passed |
| Быстрый набор без PostgreSQL | 406 passed |
| Тесты миграций | 10 passed |
| Полный набор проекта | 475 passed, 1 warning |
| Покрытие строк и ветвлений валидатора | 100% |
| Совокупное покрытие строк и ветвлений проекта | 94,96% |
| Требуемый порог покрытия | 80%, достигнут |
| Проверка зависимостей (`pip check`) | No broken requirements found |

Фрагмент итогового прогона:

```text
Required test coverage of 80% reached. Total coverage: 94.96%
475 passed, 1 warning in 38.01s
Exit code: 0
```

Предупреждение `StarletteDeprecationWarning` существовало до изменений данного блока.

## Связанные материалы

- [Архитектура проекта](architecture.md).
- [Требования SC-01, SC-03 и AC-08](requirements.md).
- [ADR-0002. Фоновое выполнение Job](adr/0002-background-jobs.md).
- [Стратегия тестирования](testing.md).
- [Документация GitHub REST API](https://docs.github.com/en/rest/repos/repos#get-a-repository).
