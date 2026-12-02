# HH API Help Bot

Чат-бот для MAX Messenger, который отвечает разработчикам на вопросы об API HeadHunter
(HH.ru) по подготовленной документации. Ответы строятся через RAG: LlamaIndex находит
разделы документации, Yandex Assistant формулирует ответ, а MAX-транспорт доставляет его
пользователю.

Проект состоит из двух модулей:

- `max-bot/` — TypeScript-бот MAX, работает через **long polling**, нормализует update,
  вызывает внутренний API backend и отправляет ответ пользователю.
- `backend/` — Python/FastAPI: оркестратор диалогов, PostgreSQL/SQLAlchemy, RAG-индексация
  и интеграция с Yandex Assistant через `OpenAILike`.

## Возможности

- ответы на вопросы об API HH.ru только по найденным фрагментам документации, без
  обязательного указания источника;
- сохранение пользователей, чатов, диалогов, сообщений и истории в PostgreSQL;
- идемпотентная обработка update: повторная доставка не вызывает модель и не отправляет
  ответ второй раз;
- хранение версий базы знаний: checksum, модель эмбеддингов, размерность, время активации;
- учёт истории диалога: уточнения переформулируются в самостоятельный поисковый запрос, а
  вопросы о переписке отвечаются без RAG;
- long polling MAX без webhook и белого IP;
- транспортная отправка ответа частями до 4000 символов и многострочного кода отдельным
  файлом; backend дополнительно ограничивает обычный сгенерированный ответ 3900 символами;
- команды `/start`, `/help`, `/clear`, `/am_i_admin`;
- административные команды `/sync` и `/sync_status` для пользователя из `ADMIN_ID`;
- автоматическая загрузка актуального OpenAPI HH и фоновое обновление pgvector-индекса.

## Архитектура

```text
MAX API  ◄── long polling ──  max-bot (TypeScript)
                                  │ HTTP + Idempotency-Key
                                  ▼
                            backend (FastAPI)
                             ├── PostgreSQL + pgvector
                             ├── LlamaIndex + PGVectorStore
                             └── Yandex Assistant (OpenAILike)
```

Подробнее: `docs/architecture.md`.

## Быстрый запуск

1. Клонируйте репозиторий на свой компьютер:

   ```bash
   git clone https://github.com/Arthird/hhruapihelp.git
   ```

2. Скопируйте пример окружения, заполните секреты и укажите свой MAX user ID в
   `ADMIN_ID`:

   ```bash
   cp .env.example .env
   ```

3. Соберите и запустите сервисы:

   ```bash
   docker compose up --build -d
   ```

4. Примените миграции (backend делает это автоматически при старте, но команда полезна для
   ручной проверки):

   ```bash
   docker compose exec backend alembic -c /app/backend/alembic.ini upgrade head
   ```

5. Проверьте модель и эмбеддинги (модель должна поддерживать tool calling):

   ```bash
   docker compose exec backend python -m backend.scripts.smoke_llm
   ```

6. Индекс документации скачивается и строится автоматически при старте backend. Проверяйте
   готовность через `/ready`; после первичной индексации сервис станет healthy.

7. Проверьте состояние:

   ```bash
   curl -s http://127.0.0.1:8000/health
   docker compose ps
   docker compose logs
   ```

`max-bot` при старте сам подключается к MAX через long polling. Сообщения из MAX начнут
обрабатываться после того, как backend станет healthy и будет построен индекс знаний.

Перед переключением между ветками сверяйте ревизию PostgreSQL с Alembic-файлами: живая
база может уже содержать миграции, которых нет в текущем checkout. Пошаговая инструкция
для первого запуска и восстановление после ошибки `Can't locate revision identified by`
находятся в [docs/database-migrations.md](docs/database-migrations.md).

## Демонстрационный сценарий

1. Отправьте боту в MAX вопрос: `Как получить список вакансий?`.
2. Бот должен найти раздел `GET /vacancies`, ответить кратко и не выдумывать
   отсутствующие параметры. Указывать источник в ответе не требуется.
3. Если в ответе есть многострочный пример, он приходит отдельным файлом-вложением, а не
   fenced-блоком.
4. Повторите тот же update или перезапустите backend: повторного вызова модели быть не
   должно, а после подтверждения доставки повторный ответ не отправляется.
5. Отправьте `/clear` и затем новый вопрос: старый контекст не должен влиять на ответ.

После вопроса об эндпоинте отправьте уточнение без повторения названия метода, например
`Приведи пример ошибки`. Бот должен найти тот же метод по истории, а не произвольный
раздел документации. Затем спросите `Какое моё предыдущее сообщение?`: ответ строится по
истории диалога без поиска.

Проверка через внутренний API без MAX:

```bash
curl -sS -X POST http://127.0.0.1:8000/internal/v1/updates \
  -H "Authorization: Bearer $INTERNAL_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: message_created:1760000000000:message-1' \
  -d '{
    "update_type": "message_created",
    "update_timestamp": 1760000000000,
    "chat": {"id": 1, "type": "dialog", "title": null},
    "user": {"id": 2, "first_name": "Demo", "is_bot": false},
    "message": {"id": "message-1", "text": "Как получить список вакансий?", "timestamp": 1760000000000}
  }'
```

## Видеоотчёт

Демонстрации работы бота записана в папке [video_report/](video_report/).

## Переменные `.env`

Все секреты и настройки передаются через `.env` в корне проекта. Файл `.env` не коммитится;
в git хранится только `.env.example`. Python загружает значения через `load_env()` из
`backend/app/config.py`, TypeScript — через `dotenv` в `max-bot/src/config.ts`.
`docker compose` передаёт один общий `env_file` обоим контейнерам, поэтому `max-bot`
технически получает в окружение и backend-переменные, включая
`YANDEX_CLOUD_API_KEY`; код `max-bot` их не читает. Для меньшей поверхности атаки
можно разделить окружения контейнеров отдельной задачей.

Выбранная модель `MODEL_NAME` **обязана поддерживать tool calling**: RAG-агент вызывает
инструмент `search_hh_docs`, и без этой возможности ответы будут неполными. Проверка
выполняется командой `python -m backend.scripts.smoke_llm`.

| Переменная                            | Обязательна | Назначение                                                                                                        | Пример                                                           |
| ------------------------------------- | ----------: | ----------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------- |
| `MAX_BOT_API_KEY`                     |          да | Токен бота MAX из бизнес-кабинета.                                                                                | `1234567890:AA...`                                               |
| `MAX_API_BASE_URL`                    |          да | Базовый URL MAX Bot API. Разрешён только актуальный `platform-api2`.                                              | `https://platform-api2.max.ru`                                   |
| `MAX_ROOT_CA_PATH`                    |          да | Проверяемый при старте путь к корневому CA Минцифры; значение должно совпадать с файлом из `NODE_EXTRA_CA_CERTS`. | `/app/certs/russian_trusted_root_ca.pem`                         |
| `ADMIN_ID`                            |         нет | MAX user ID единственного администратора для `/sync`, `/sync_status` и knowledge API.                             | `123456789`                                                      |
| `BACKEND_BASE_URL`                    |          да | Адрес backend для `max-bot`; в compose переопределяется на `http://backend:8000`.                                 | `http://backend:8000`                                            |
| `INTERNAL_API_TOKEN`                  |          да | Длинный случайный токен для запросов `max-bot → backend`.                                                         | `change-me-long-random-value`                                    |
| `BACKEND_HTTP_TIMEOUT_SECONDS`        |         нет | Таймаут одной HTTP-попытки `max-bot → backend`, секунды.                                                          | `310`                                                            |
| `BACKEND_RETRY_ATTEMPTS`              |         нет | Число HTTP-попыток для сетевых ошибок, `429` и `5xx`.                                                             | `3`                                                              |
| `BACKEND_STATUS_POLL_TIMEOUT_SECONDS` |         нет | Сколько транспорт ждёт сохранённый результат update в статусе `processing`.                                       | `310`                                                            |
| `LLM_REQUEST_TIMEOUT_SECONDS`         |         нет | Таймаут одного запроса к YandexGPT/embedding endpoint, секунды.                                                   | `120`                                                            |
| `LLM_PIPELINE_TIMEOUT_SECONDS`        |         нет | Общий дедлайн RAG + LLM для одного сообщения, секунды.                                                            | `300`                                                            |
| `UPDATE_PROCESSING_LEASE_SECONDS`     |         нет | Срок аренды processing-update; после него задача может быть восстановлена при повторной доставке.                 | `600`                                                            |
| `UPDATE_PROCESSING_MAX_ATTEMPTS`      |         нет | Максимум захватов одного update при аварийном завершении.                                                         | `3`                                                              |
| `POSTGRES_DB`                         |          да | Имя базы данных.                                                                                                  | `hh_api_help`                                                    |
| `POSTGRES_USER`                       |          да | Пользователь PostgreSQL.                                                                                          | `hh_api_help`                                                    |
| `POSTGRES_PASSWORD`                   |          да | Пароль PostgreSQL.                                                                                                | `change-me`                                                      |
| `POSTGRES_HOST`                       |          да | Хост PostgreSQL; в compose переопределяется на `db`.                                                              | `db`                                                             |
| `POSTGRES_PORT`                       |          да | Порт PostgreSQL.                                                                                                  | `5432`                                                           |
| `DATABASE_URL`                        |         да* | Async SQLAlchemy URL. В compose собирается из `POSTGRES_*`.                                                       | `postgresql+asyncpg://hh_api_help:change-me@db:5432/hh_api_help` |
| `YANDEX_CLOUD_API_KEY`                |          да | API-ключ Yandex Cloud с доступом к Assistant и embeddings.                                                        | `AQVN...`                                                        |
| `YANDEX_CLOUD_BASE_URL`               |          да | OpenAI-совместимый endpoint Yandex Assistant.                                                                     | `https://ai.api.cloud.yandex.net/v1`                             |
| `YANDEX_CLOUD_FOLDER`                 |          да | Идентификатор каталога Yandex Cloud.                                                                              | `b1g...`                                                         |
| `MODEL_NAME`                          |          да | URI модели в формате Yandex, поддерживающей tool calling.                                                         | `gpt://b1g.../yandexgpt/latest`                                  |
| `EMBEDDING_MODEL_NAME`                |          да | Модель эмбеддингов для документов. Для запросов автоматически используется `text-search-query`.                   | `text-search-doc`                                                |
| `EMBEDDING_DIM`                       |          да | Размерность эмбеддингов. Для `text-search-doc/query` — `256`.                                                     | `256`                                                            |
| `EMBEDDING_API_BASE`                  |         нет | OpenAI-совместимый endpoint, если используется не Yandex-модель эмбеддингов.                                      | `https://ai.api.cloud.yandex.net/v1`                             |
| `HH_OPENAPI_URL`                      |         нет | Официальный URL OpenAPI спецификации HH.                                                                          | `https://api.hh.ru/openapi/specification/public`                 |
| `KNOWLEDGE_INPUT_PATH`                |         нет | Runtime-копия скачанного OpenAPI YAML.                                                                            | `/app/runtime/knowledge/openapi.yml`                             |
| `KNOWLEDGE_SOURCE_PATH`               |         нет | Runtime-копия Markdown после Widdershins.                                                                         | `/app/runtime/knowledge/openapi.md`                              |
| `KNOWLEDGE_PATH`                      |         нет | Runtime-копия Markdown, публикуемая после успешной активации версии.                                              | `/app/runtime/knowledge/hh_api.md`                               |
| `WIDDERSHINS_BIN`                     |         нет | Исполняемый файл Widdershins в backend-контейнере.                                                                | `/app/doc_preparing/node_modules/.bin/widdershins`               |
| `ADD_LINKS_SCRIPT`                    |         нет | Скрипт добавления Redoc-ссылок в автоматическом pipeline.                                                         | `/app/doc_preparing/add_links.mjs`                               |
| `KNOWLEDGE_REFRESH_TIMEOUT_SECONDS`   |         нет | Таймаут скачивания и конвертации, секунды.                                                                        | `120`                                                            |
| `PROMPT_PATH`                         |         нет | Начальный системный промпт.                                                                                       | `prompts/initial.md`                                             |
| `RAG_TOP_K`                           |         нет | Сколько чанков передавать модели.                                                                                 | `5`                                                              |
| `RAG_CHUNK_SIZE`                      |         нет | Максимальный размер чанка в символах.                                                                             | `1200`                                                           |
| `RAG_CHUNK_OVERLAP`                   |         нет | Перекрытие соседних чанков.                                                                                       | `150`                                                            |
| `PGVECTOR_ENABLED`                    |         нет | Создавать ли таблицы pgvector автоматически.                                                                      | `true`                                                           |
| `LOG_LEVEL`                           |         нет | Уровень структурированных логов.                                                                                  | `INFO`                                                           |

\* `DATABASE_URL` можно не задавать, если заполнены `POSTGRES_*`; код соберёт URL сам.
Если `DATABASE_URL` задан, он имеет приоритет.

Не логируйте секреты и не передавайте их в аргументах команд. `docker compose config`
показывает раскрытые значения `.env`, поэтому не публикуйте его вывод.

## Индексация документации

Backend скачивает актуальный YAML с `HH_OPENAPI_URL` при каждом старте, конвертирует его
Widdershins в Markdown, добавляет Redoc-ссылки через `doc_preparing/add_links.mjs` и хранит
runtime-копии в Docker volume `knowledge_runtime`. Если изменились checksum YAML или
Markdown либо настройки эмбеддингов, новая версия строится в отдельной pgvector-таблице и
активируется только после непустого smoke retrieval. Подробности импорта:
`docs/doc_import_explanation.md`.

Команда администратора `/sync` запускает тот же конвейер в фоне, `/sync_status` показывает
этап, checksum и версию знаний. Администратор задаётся единственным `ADMIN_ID` в `.env`.

Первичная индексация запускается автоматически при старте backend. Ручной запуск того же
процесса доступен через административную команду `/sync`. Команда ожидает только запуска
фоновой задачи; результат проверяется через `/sync_status`.

Принудительная переиндексация при неизменных YAML, Markdown, модели и размерности
эмбеддингов в текущем API не выполняется: новая версия создаётся при изменении любого из
этих параметров. При успешной активации предыдущая версия получает статус `superseded`.

Первичная индексация нескольких тысяч чанков занимает несколько минут: embeddings
вызываются последовательно с ограничением около 8 запросов/с и retry на
`RESOURCE_EXHAUSTED`.
Прогресс виден в логах контейнера; backend остаётся доступным и продолжает отвечать по
текущей активной версии, пока новая версия строится.

Retrieval двухступенчатый. Сначала агент выбирает точный эндпоинт из каталога разделов,
затем ищет top-k чанков только в выбранном разделе. Значения `section` и `endpoint`
включаются в embedding-текст чанка, поэтому поиск различает похожие методы вроде
`GET /vacancies` и `GET /vacancies/{vacancy_id}`.

Backend после Widdershins запускает `doc_preparing/add_links.mjs`, который добавляет к
каждой операции ссылку вида
`https://api.hh.ru/openapi/redoc#tag/<tag-slug>/operation/<operationId>`. Тег берётся из
раздела операции в Markdown, а slug строится по правилам Redoc. При ответе на API-вопрос
backend добавляет последними строками до трёх уникальных ссылок на найденные методы.
Если конкретный метод определить нельзя, используется корневая страница документации.
Ссылки сохраняются в `llm_runs.retrieved_chunks`.

## Внутренний API

`max-bot` вызывает backend с заголовками:

```http
POST /internal/v1/updates
Authorization: Bearer <INTERNAL_API_TOKEN>
Idempotency-Key: message_created:<timestamp>:<message_id>
```

Backend возвращает готовый ответ, но сам в MAX ничего не отправляет:

```json
{
  "reply": {
    "text": "Краткий ответ...",
    "format": "markdown",
    "attachments": []
  },
  "already_delivered": false
}
```

Пока генерация выполняется, повторный `POST` с тем же ключом возвращает
`status: "processing"` и `reply: null`, не запуская модель второй раз. `max-bot` ограниченно
опрашивает `GET /internal/v1/updates/<url-encoded-key>/status`; готовый сохранённый ответ
затем отправляется один раз. Полноценная очередь с отдельным worker относится к следующему
этапу, поэтому текущий HTTP-запрос может оставаться открытым до завершения генерации.

### Транзакции и таймауты

`UpdateService` разделяет обработку на три фазы: короткая фиксация входящего сообщения,
генерация без открытой ORM-транзакции и отдельная короткая фиксация результата. Блокировка
диалога держит порядок ответов одного conversation, но не блокирует сохранение входящих
сообщений, включая второе сообщение того же пользователя. Ошибка или таймаут LLM
сохраняются как понятный ответ и один `llm_runs`, а не оставляют update в вечном
`processing`.

После успешной отправки транспорт подтверждает доставку:

```http
POST /internal/v1/updates/<url-encoded-key>/delivered
```

Повторный update с тем же ключом возвращает сохранённый ответ, включая `attachments`,
пока доставка не подтверждена, и `reply: null` после подтверждения. Модель повторно не
вызывается.

Административные методы требуют `INTERNAL_API_TOKEN` и `actor_max_user_id`, равный
`ADMIN_ID`:

```http
POST   /internal/v1/knowledge/refresh?actor_max_user_id=<id>
GET    /internal/v1/knowledge/status?actor_max_user_id=<id>
```

`max-bot` передаёт `/sync` и `/sync_status` через общий `POST /internal/v1/updates`. Ключ
события резервируется в `processed_updates` до выполнения команды; повторная доставка
возвращает сохранённый ответ, а отказ неадминистратору также завершает update.

Если после обновления меняются backend-код или Dockerfile, пересоберите образы и пересоздайте
контейнеры:

```bash
docker compose build backend max-bot
docker compose up -d --force-recreate backend max-bot
```

Миграция `0006_single_running_refresh` применяется автоматически при старте backend и
разрешает не более одного задания `queued`/`running` одновременно.
Миграция `0007_update_processing_lease` добавляет lease обработки update и уникальные
индексы для входящего сообщения и `llm_runs`; повторная обработка не создаёт дубликаты.
Перед миграцией удалите старые дубли `messages.update_key` и `llm_runs.update_key`, если
они есть: новые уникальные индексы намеренно не скрывают нарушение инварианта.

## Ограничения MAX и принятые меры

- **Long polling, не webhook.** У проекта нет белого IP и HTTPS-домена на порту 443,
  поэтому используется `bot.start({ mode: "polling" })`. Webhook-код отсутствует.
- **CA Минцифры.** `platform-api2.max.ru` не доверяется стандартным хранилищам Node.
  Корневой сертификат лежит в `max-bot/certs/russian_trusted_root_ca.pem`. Образ задаёт
  `NODE_EXTRA_CA_CERTS`; при локальном запуске вне образа задайте эту переменную сам.
  Проверка TLS не отключается.
- **4000 символов.** `max-bot` режет текст по code points, сначала по переводу строки, затем
  по пробелу. Разделитель переносится в следующую часть, поэтому при обратной склейке части
  образуют исходный текст.
- **Нет markdown-таблиц и списков.** Промпт требует обычные абзацы; backend дополнительно
  разворачивает маркированные и нумерованные пункты в обычные строки.
- **Два уровня промпта.** `prompts/initial.md` задаёт роль, стиль и пример ответа, а
  `SYSTEM_RULES` в `backend/app/rag/agent.py` добавляет RAG, историю, безопасность,
  структуру ответа и ограничения формата MAX с более высоким приоритетом.
- **Многострочный код.** MAX схлопывает переводы строк в блоках кода, поэтому backend
  выносит его в файл-вложение, а транспорт загружает файл в MAX.
- **Нет серверного `GET /chats`.** Чаты сохраняются из update `bot_added`, `bot_started` и
  помечаются удалёнными при `bot_removed`, `dialog_removed`; наличие `getAllChats` в SDK не
  означает доступность серверного списка.
- **Callback-кнопки.** Ответ на callback отправляется через `POST /answers`; лимит — не более
  2 ответов в секунду на чат. Backend обрабатывает callback `clear` и `feedback:*`; справка
  `/help` доступна текстовой командой.

## Разработка и проверки

Backend:

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/ruff check backend
.venv/bin/ruff format --check backend/app backend/scripts backend/tests
.venv/bin/mypy backend/app backend/scripts
.venv/bin/pytest backend/tests
```

Интеграционные тесты требуют PostgreSQL с pgvector и переменную `TEST_DATABASE_URL`.
Тесты, которым нужна БД, пропускаются, если переменная не задана.

TypeScript:

```bash
cd max-bot
npm ci
npm test
npm run typecheck
npm run lint
npm run build
```

Проверка конфигурации Docker Compose:

```bash
docker compose config --quiet
```

В CI или перед релизом дополнительно выполните проверку на чистой PostgreSQL с pgvector:
`alembic upgrade head`, интеграционные тесты с `TEST_DATABASE_URL`, `smoke_llm` с реальными
ключами Yandex Cloud и контрольные вопросы к работающему боту. Эти проверки требуют внешней
БД и секретов, поэтому не выполняются обычным unit-прогоном.

## Структура репозитория

```text
backend/          FastAPI, SQLAlchemy, Alembic, RAG и скрипты
max-bot/          TypeScript-бот MAX и сертификат CA
prompts/          системный промпт
doc_preparing/    подготовка OpenAPI HH.ru в Markdown
docs/             архитектура
docker-compose.yml
requirements.txt
.env.example
```

## Политика хранения данных

В PostgreSQL сохраняются идентификаторы MAX, имена/username, тексты диалогов, источники
ответов, latency и ошибки обработки — в объёме, необходимом для контекста и диагностики.
Секреты, токены и полные служебные заголовки в БД не сохраняются. Для промышленной
эксплуатации нужно добавить задачу очистки истории по сроку хранения и удаление данных по
запросу пользователя.
