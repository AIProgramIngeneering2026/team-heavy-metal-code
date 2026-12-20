# Практика 7. Проверка сервиса и перенос Job

## 7.3. Состояние запущенного сервиса

Обе проверки доступны в `service.runtime:app`. Для запуска воркеру нужна БД,
чтобы восстановить прерванные задания.

- `GET /livez` возвращает `200 alive`, пока приложение отвечает. Обращений к БД нет.
- `GET /readyz` через пул приложения выполняет `SHOW transaction_read_only`.
  В режиме только для чтения сервис не может создать Job и возвращает 503.
  В той же транзакции проверяется доступность нужных репозиторию колонок
  `jobs` и `job_history` запросом с `LIMIT 0` без чтения содержимого заданий.
  Успех даёт `200 ready`. При недоступной БД, режиме только для чтения,
  отсутствии нужной колонки или таймауте возвращается HTTP 503
  с кодом `error.code = not_ready`.

Служебные маршруты доступны по HTTP отдельно от публичного OpenAPI-контракта
Job. Они не создают заданий. Проверять можно по коду HTTP. Для Compose
рекомендуется таймаут клиента больше двух секунд. Приложение ждёт ответа
хранилища до 2 с, PostgreSQL ограничивает проверочный запрос 1 с.
Прекращение ожидания HTTP-обработчиком не прерывает синхронное подключение
в потоке. На установку подключения настроен отдельный таймаут 5 с.
Режим транзакции не гарантирует, что роль имеет права INSERT и UPDATE.
Проверка не выполняет пробную запись и не обращается к GitHub.

Для диагностики ответа 503 найдите событие `readiness_failed` по значению
заголовка `X-Correlation-ID`. Оно связано с событием `http_request` по
`correlation_id`. Поле `reason` различает режим только для чтения (`read_only`),
отсутствие таблицы или колонки (`schema_mismatch`), таймаут ожидания ответа
или соединения из пула (`timeout`), отмену запроса PostgreSQL (`query_canceled`)
и прочие ошибки БД (`database_error`). Поле `timeout` отмечает таймаут
на стороне приложения. Код PostgreSQL 57014 сам по себе не указывает причину
отмены. В событие передаётся имя класса ошибки без её текста, SQL и строки
подключения. Во всех случаях клиент получает одинаковый ответ.

~~~json
{"error":{"code":"not_ready","message":"Job storage is not ready.","details":[]}}
~~~

## 7.4. Тестовая запись

Нужны зависимости разработки из [README](../README.md), доступный локально
коммит `9514222` и отдельная пустая база PostgreSQL.
Ниже приведён вариант для PowerShell и Docker Desktop. Выполнять из корня проекта.
Используйте свободные порты и новое имя контейнера. Для повторного прогона нужна
чистая БД. Скрипт не перезаписывает существующие записи.

~~~powershell
$pass = [guid]::NewGuid().ToString("N")
$env:POSTGRES_PASSWORD = $pass
docker run -d --name hmc-p7-demo -p 127.0.0.1:55439:5432 -e POSTGRES_PASSWORD -e POSTGRES_DB=p7 postgres:16
$env:DATABASE_URL = "postgresql+psycopg://postgres:$pass@127.0.0.1:55439/p7"
docker exec hmc-p7-demo pg_isready -U postgres -d p7 -h 127.0.0.1
~~~

Дождаться accepting connections, при необходимости повторить pg_isready.

~~~powershell
python -m alembic upgrade head
python -m alembic current
docker exec hmc-p7-demo psql -U postgres -d p7 -c "SELECT COUNT(*) FROM jobs"
$old = Join-Path $env:TEMP ([guid]::NewGuid().ToString("N"))
git archive --format=zip --output="$old.zip" 9514222
Expand-Archive "$old.zip" -DestinationPath $old
Push-Location $old
try { python -m alembic upgrade head } finally { Pop-Location }
python -m service.p7_transfer seed "$old/jobs.sqlite3"
python -c "import sqlite3, sys; db = sqlite3.connect(sys.argv[1]); print(db.execute('SELECT id, state, error FROM jobs').fetchall()); print(db.execute('SELECT * FROM job_history ORDER BY sequence').fetchall())" "$old/jobs.sqlite3"
python -m service.p7_transfer transfer "$old/jobs.sqlite3"
docker exec hmc-p7-demo psql -U postgres -d p7 -c "SELECT id, state, error, creation_correlation_id FROM jobs WHERE id='p7-sqlite-demo'"
docker exec hmc-p7-demo psql -U postgres -d p7 -c "SELECT * FROM job_history WHERE job_id='p7-sqlite-demo' ORDER BY sequence"
python -m uvicorn service.runtime:app --host 127.0.0.1 --port 18007 --no-access-log
~~~

Старая миграция 0001 создаёт SQLite. Команда seed добавляет одну синтетическую
Job p7-sqlite-demo с заранее заданным исходом failed, чтобы воркер не обращался
к GitHub. Команда transfer читает запись с историей, преобразует даты в UTC
и вставляет их одной транзакцией. В PostgreSQL применены миграции 0001 и 0002.
Идентификатор `p7-sqlite-demo` задан только для воспроизводимой тестовой записи.
Генерация UUID для новых Job через POST не меняется.
Сценарий рассчитан на одну запись из `seed` с кодом `github_unavailable`.
Перед записью проверяются переходы и временные отметки, перед фиксацией
транзакции сравниваются все поля Job и история. В старой схеме нет ID
запроса, поэтому `creation_correlation_id` остаётся `NULL`.
Ожидаемый вывод — `transfer: p7-sqlite-demo, history=2`.

Оставить Uvicorn работающим в первом терминале. Во втором выполнить команды ниже.

~~~powershell
function Test-P7Health {
    curl.exe -i http://127.0.0.1:18007/readyz
    curl.exe -i http://127.0.0.1:18007/livez
}
Test-P7Health
curl.exe -i http://127.0.0.1:18007/jobs/p7-sqlite-demo
Get-NetTCPConnection -LocalPort 18007 -State Listen | Select-Object OwningProcess
docker stop hmc-p7-demo
Test-P7Health
docker start hmc-p7-demo
docker exec hmc-p7-demo pg_isready -U postgres -d p7 -h 127.0.0.1
# Дождитесь accepting connections. Если БД ещё запускается, повторите pg_isready.
Test-P7Health
curl.exe -i http://127.0.0.1:18007/jobs/p7-sqlite-demo
Get-NetTCPConnection -LocalPort 18007 -State Listen | Select-Object OwningProcess
~~~

## Автоматические тесты

В первом терминале остановить Uvicorn через Ctrl+C. Сохранить сеанс PowerShell
с переменной $pass. Для тестов нужна отдельная пустая база p7_test.
Команду createdb выполнить один раз.

~~~powershell
docker exec hmc-p7-demo createdb -U postgres p7_test
$env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:$pass@127.0.0.1:55439/p7_test"
python -m pytest tests/test_postgres_p7.py -v
python -m pytest -q
~~~

Автотесты используют отдельную PostgreSQL и минимальную схему SQLite.
Проверяются ответы и безопасная диагностика при сбое подключения, задержке,
режиме только для чтения и отсутствии колонки. Отдельный тест через
`pg_terminate_backend(pid, 5000)` завершает только собственное простаивающее
соединение в тестовой БД (PostgreSQL 14+). Фоновый опрос в этом тесте отключён,
чтобы следующее обращение к пулу выполнил именно `/readyz`. Проверяются
успех первого запроса и замена соединения по PID серверного процесса.

Для переноса проверяются чтение через API, пересчёт времени Job и истории
из +05:00 в UTC, откат при ошибке вставки истории и при расхождении
контрольного чтения, отказ при несогласованных переходах.
В ручной проверке использованы историческая миграция и остановка контейнера.

После тестов контейнер можно остановить командой `docker stop hmc-p7-demo`.

## Ручная проверка в Windows до уточнения readiness, 19 декабря 2026 года

Windows PowerShell 5.1, Python 3.13.1, pytest 9.2.0, Docker, образ postgres:16.
Ветка создана от c2f8daf. В PostgreSQL применена миграция 0002 (head).
До переноса `SELECT COUNT(*) FROM jobs;` вернул 0. Команды seed и transfer
вывели идентификатор p7-sqlite-demo и history=2.

До остановки PostgreSQL и после её запуска порт 18007 слушал один и тот же
процесс Uvicorn (PID 14000). Приложение работало непрерывно.

| Состояние PostgreSQL | /readyz | /livez |
| --- | --- | --- |
| Доступна | 200 ready | 200 alive |
| Остановлена | 503 not_ready | 200 alive |
| Снова доступна | 200 ready | 200 alive |

В PostgreSQL запрос `SELECT * FROM job_history ORDER BY sequence` вернул для
p7-sqlite-demo две записи. Первая имеет sequence 0 и переход NULL → created,
вторая — sequence 1 и переход created → failed. До остановки и после запуска БД
`GET /jobs/p7-sqlite-demo` вернул HTTP 200 и сохранённый результат.

~~~json
{"id":"p7-sqlite-demo","created_at":"2026-12-19T10:00:00Z","updated_at":"2026-12-19T10:00:01Z","status":"failed","failure":{"code":"github_unavailable","message":"GitHub API is unavailable."}}
~~~

При первоначальной проверке код `not_ready` был в поле `status`.
После ревью он передаётся в `error.code` по правилам HTTP-адаптера.

## Повторная проверка после ревью

На отдельном экземпляре PostgreSQL остановка и повторный запуск через
`pg_ctl stop -m fast` и `pg_ctl start` дали те же коды HTTP, Uvicorn сохранил
PID 59. На время отсутствия колонки `jobs.creation_correlation_id` readiness
вернула 503, после восстановления — 200. Liveness осталась доступной.
При принудительном отказе вставки второй записи истории обе таблицы
остались пустыми.

В Linux с Python 3.13.5 и PostgreSQL 16.2 команда
`python -m pytest -q --cov --cov-report=term-missing --cov-report=xml --cov-fail-under=80`
завершилась успешно. Прошли все 486 тестов, совокупное покрытие составило 94,74%.
Быстрый набор из README без PostgreSQL прошёл все 408 тестов.

## Проверка после замечаний к PR №66, 20 декабря 2026 года

На локальном стенде Linux с Python 3.13.5 и PostgreSQL 16.2 повторили
перенос из SQLite по миграции `9514222` в PostgreSQL `0002`. До и после
перезапуска БД `GET /jobs/p7-sqlite-demo` вернул HTTP 200 и исходный
результат `failed` с кодом `github_unavailable`. Сохранились обе записи истории.

Для остановки и запуска отдельного тестового экземпляра PostgreSQL применили
`pg_ctl -D "$PGDATA" -m fast -w stop` и `pg_ctl -D "$PGDATA" -w start`
с прежними параметрами сервера. Проверки на порту 18266 дали 200 → 503 → 200
для `/readyz` и 200 во всех трёх случаях для `/livez`. PID Uvicorn оставался 48.
При остановленной БД в журнале было событие `readiness_failed` с причиной
`database_error` и типом `OperationalError`.

Команда `python -m pytest -q tests/test_postgres_p7.py` прошла все 10 тестов.
Полный прогон с покрытием по команде выше дал 490 пройденных тестов,
одно предупреждение Starlette и покрытие 94,88%.
