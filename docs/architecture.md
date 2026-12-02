# Архитектура HH API Help Bot

Документ фиксирует целевую архитектуру, модель данных и ключевые технические решения. Он
дополняет `AGENTS.md`; при изменении контрактов или схемы БД его нужно обновлять в том же
коммите.

## 1. Обзор системы

```text
┌──────────────┐       long polling        ┌────────────────────┐
│   MAX API    │ ◄──────────────────────── │      max-bot       │
│platform-api2 │                           │ TypeScript / Node  │
└──────────────┘                           └─────────┬──────────┘
                                                     │ HTTP JSON
                                                     │ internal API
                                           ┌─────────▼──────────┐
                                           │      backend       │
                                           │ Python / FastAPI   │
                                           │ orchestrator + RAG │
                                           └──────┬───────┬─────┘
                                                  │       │
                                     SQLAlchemy   │       │ OpenAILike
                                                  ▼       ▼
                                          ┌──────────┐ ┌──────────────┐
                                          │PostgreSQL│ │ Yandex Cloud │
                                          │+pgvector │ │ Assistant    │
                                          └──────────┘ └──────────────┘
```

`max-bot` — транспортный адаптер. Он не хранит бизнес-состояние и не вызывает LLM.
`backend` — единственный владелец состояния, RAG и LLM. PostgreSQL является общей точкой
истины для диалогов и индекса. Это позволяет перезапускать любой компонент без потери
контекста и тестировать backend независимо от MAX.

## 2. Потоки

### 2.1. Обычное сообщение

1. MAX доставляет `message_created` через `GET /updates`.
2. `max-bot` проверяет, что сообщение не от бота и содержит текст.
3. `max-bot` строит `Idempotency-Key` вида `<update_type>:<timestamp>:<event_id>` и
   отправляет нормализованный update в `POST /internal/v1/updates`.
4. Backend короткой транзакцией резервирует `processed_updates`, делает upsert пользователя и
   чата, находит активный `conversation` и сохраняет входящее `message`.
5. Если ключ уже обработан, backend возвращает сохранённые текст, формат и вложения ответа
   и не вызывает LLM; для незавершённой обработки возвращается статус `processing` или
   `queued`.
6. Orchestrator собирает последние сообщения диалога и вызывает агент. Классификатор
   определяет, нужен ли RAG: для вопроса об API поисковый запрос переформулируется с
   учётом истории, для вопроса о переписке ответ строится без поиска, а неопределённость
   трактуется как вопрос об API. Результат сохраняется в `llm_run`.
7. Backend сохраняет исходящее `message`, связанное с `processed_updates.outbound_message_id`,
   и возвращает `reply`.
8. `max-bot` отправляет текст ответа в MAX; при необходимости он режет текст на части до
   4000 символов. Backend ограничивает обычный сгенерированный ответ 3900 символами.
9. После успешной отправки всех частей `max-bot` вызывает
   `POST /internal/v1/updates/{update_key}/delivered`.
10. Backend помечает update и сообщения как доставленные.

Многострочные примеры кода не отправляются fenced-блоком: `max-bot` извлекает их из ответа,
получает URL через `POST /uploads?type=file`, загружает файл на этот URL и прикрепляет его
к сообщению. В тексте остаётся краткое описание примера и имя файла. Это нужно потому, что
MAX схлопывает переводы строк внутри кодовых блоков.

Если шаг 8 завершился ошибкой, `max-bot` логирует её и повторяет ограниченное число раз.
Backend при повторном запросе с тем же ключом возвращает сохранённый ответ, поэтому модель
не вызывается повторно. Если ответ уже был доставлен, backend возвращает `reply: null`.

### 2.2. Жизненный цикл чата

- `bot_started` — upsert пользователя и чата, отправить приветствие; активный диалог
  создаётся при первом обычном сообщении.
- `bot_added` — upsert чата и пользователя-инициатора; диалог создаётся при первом обычном
  сообщении.
- `bot_removed` — пометить чат `removed`, закрыть активный диалог.
- `dialog_cleared` — закрыть текущий диалог с причиной `cleared`, следующий запрос создаст
  новый.
- `dialog_removed` — закрыть диалог и пометить его `removed`.
- `bot_stopped` — текущая реализация закрывает активный диалог с причиной `cleared`.

Список чатов не запрашивается через MAX: источниками являются эти события. Если событие
потеряно, чат будет восстановлен при следующем `message_created` или `bot_started`.

### 2.3. Callback-кнопки

`message_callback` нормализуется в update с `callback_id` и `payload`. Backend обрабатывает
действие:

- `clear` — закрывает диалог;
- `feedback:positive` / `feedback:negative` — сохраняет оценку в `feedback`;
- `help` — текстовой командой возвращает справку без вызова LLM. Callback с payload `help`
  не обрабатывается.

Первый фрагмент ответа на callback отправляется через `POST /answers`; продолжение и файлы
отправляются обычными сообщениями. Частота не должна превышать 2 ответа/с на чат. Если
callback устарел или сообщение удалено, ошибка логируется и не роняет polling.

### 2.4. Обновление базы знаний

1. Backend при каждом старте скачивает YAML с официального `HH_OPENAPI_URL` и сохраняет его
   в runtime volume.
2. Widdershins преобразует YAML в Markdown, после чего `add_links.mjs` добавляет Redoc-ссылки;
   checksum YAML и итогового Markdown фиксируются отдельно.
3. Если YAML, Markdown, модель и размерность эмбеддингов совпадают с активной версией,
   переиндексация не выполняется.
4. При изменении документ разбивается на чанки по разделам и эндпоинтам; `section` и
   `endpoint` включаются в embedding-текст.
5. LlamaIndex строит векторы в отдельной таблице, затем выполняется smoke-retrieval,
   который требует непустую выдачу для контрольного вопроса.
6. Новая версия активируется только после непустого smoke-retrieval; правильность
   выбранного эндпоинта проверяется отдельно. При ошибке старая версия остаётся активной.

Фоновое обновление координируется записью `knowledge_refresh_jobs` и короткими
транзакциями. Скачивание, Widdershins, расчёт embeddings, запись pgvector и smoke retrieval
выполняются без открытой DB-транзакции. Новая версия сначала фиксируется как `building`;
старая остаётся `active` до атомарной активации. При ошибке выполняется до трёх попыток;
после исчерпания попыток `/sync_status` показывает безопасный код ошибки. Прерванная
процессом задача помечается `interrupted` при старте и запускается заново тем же job record.

Административная команда `/sync` проходит через общий идемпотентный
`POST /internal/v1/updates`; backend резервирует событие до выполнения команды.
`/sync_status` читает состояние последней задачи из PostgreSQL. Backend разрешает обе
команды только пользователю из `ADMIN_ID`, поэтому административный текст не передаётся в
LLM. Автоматических рассылок в MAX нет.

## 3. Модель данных

### 3.1. `max_users`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `max_user_id` | bigint | unique, not null | `user_id` из MAX |
| `first_name` | varchar(255) | nullable | Имя |
| `last_name` | varchar(255) | nullable | Фамилия |
| `username` | varchar(255) | nullable | Username MAX |
| `is_bot` | boolean | not null default false | Признак бота |
| `locale` | varchar(16) | nullable | Локаль пользователя |
| `first_seen_at` | timestamptz | not null | Первое событие |
| `last_seen_at` | timestamptz | not null | Последняя активность |

Индекс: `unique(max_user_id)`.

Администратор не хранится в БД: backend сравнивает `max_user_id` с единственным `ADMIN_ID`
из `.env`. Это исключает расхождение между конфигурацией и ролью пользователя.

### 3.2. `max_chats`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `max_chat_id` | bigint | unique, not null | `chat_id` из MAX |
| `chat_type` | varchar(16) | not null | `dialog`, `chat`, `channel` |
| `title` | varchar(200) | nullable | Название |
| `status` | varchar(16) | not null default `active` | `active`, `removed`, `stopped` |
| `added_by_user_id` | bigint FK → `max_users.id` | nullable | Кто добавил бота |
| `first_seen_at` | timestamptz | not null | Первое событие |
| `last_seen_at` | timestamptz | not null | Последняя активность |
| `removed_at` | timestamptz | nullable | Когда бот удалён |

Индекс: `unique(max_chat_id)`, индекс по `status`.

### 3.3. `conversations`

Один активный диалог на пару «чат + пользователь». Групповой чат может иметь несколько
независимых диалогов, если бот отвечает конкретным пользователям.

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `chat_id` | bigint FK → `max_chats.id` | not null | Чат |
| `user_id` | bigint FK → `max_users.id` | not null | Пользователь |
| `status` | varchar(16) | not null default `active` | `active`, `closed`, `removed` |
| `close_reason` | varchar(32) | nullable | `cleared`, `removed`, `command` |
| `summary` | text | nullable | Краткое резюме для длинных диалогов |
| `started_at` | timestamptz | not null | Начало |
| `last_activity_at` | timestamptz | not null | Последняя активность |
| `closed_at` | timestamptz | nullable | Закрытие |

Ограничения:

- `unique(chat_id, user_id) where status = 'active'` — partial unique index;
- индекс по `last_activity_at`.

### 3.4. `messages`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `conversation_id` | bigint FK → `conversations.id` | not null | Диалог |
| `chat_id` | bigint FK → `max_chats.id` | not null | Чат для быстрых выборок |
| `user_id` | bigint FK → `max_users.id` | nullable | Автор (null для бота) |
| `direction` | varchar(8) | not null | `inbound`, `outbound` |
| `max_message_id` | varchar(128) | nullable | `mid` из MAX |
| `update_key` | varchar(255) | nullable | Связь с обработанным update |
| `text` | text | not null | Текст без усечения, если политика хранения разрешает |
| `text_length` | integer | not null | Длина в code points |
| `status` | varchar(16) | not null | `received`, `pending`, `sent`, `delivered`, `failed` |
| `error_code` | varchar(64) | nullable | Код ошибки доставки |
| `created_at` | timestamptz | not null | Создание |
| `sent_at` | timestamptz | nullable | Отправка в MAX |
| `delivered_at` | timestamptz | nullable | Подтверждение доставки |

Ограничения:

- индекс `(conversation_id, created_at)`;
- уникальный индекс `(conversation_id, max_message_id)` при `max_message_id is not null`,
  чтобы не сохранять одно и то же сообщение дважды.

### 3.5. `processed_updates`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `update_key` | varchar(255) | unique, not null | Идемпотентный ключ |
| `update_type` | varchar(32) | not null | Тип события MAX |
| `update_timestamp` | bigint | not null | Время события |
| `conversation_id` | bigint FK | nullable | Диалог |
| `inbound_message_id` | bigint FK → `messages.id` | nullable | Входящее сообщение |
| `outbound_message_id` | bigint FK → `messages.id` | nullable | Ответ |
| `status` | varchar(16) | not null | `queued`, `processing`, `replied`, `delivered`, `failed`, `ignored` |
| `reply_text` | text | nullable | Кэш ответа для повторного запроса |
| `reply_format` | varchar(16) | nullable | Формат кэшированного ответа |
| `reply_attachments` | jsonb | not null default `[]` | Файлы-вложения, которые нужно повторить при replay |
| `error_code` | varchar(64) | nullable | Ошибка обработки |
| `processing_started_at` | timestamptz | nullable | Начало текущей попытки обработки |
| `processing_completed_at` | timestamptz | nullable | Завершение текущей попытки обработки |
| `processing_attempts` | integer | not null default `0` | Номер попытки, защищает от поздней финализации |
| `lease_expires_at` | timestamptz | nullable | Срок аренды активной обработки |
| `queue_wait_ms` | integer | nullable | Ожидание сериализации conversation |
| `generation_ms` | integer | nullable | Время RAG/LLM-генерации |
| `created_at` | timestamptz | not null | Получение |
| `completed_at` | timestamptz | nullable | Завершение |

`update_key` — основной механизм защиты от дублей. Вставка выполняется с обработкой
конфликта: если ключ уже есть, backend возвращает сохранённый результат либо актуальный
статус `processing`. Поля `processing_started_at`, `processing_attempts` и
`lease_expires_at` позволяют восстановить update после аварийного завершения. Номер
попытки защищает финальную запись от позднего результата прежнего владельца.

### 3.6. `llm_runs`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `conversation_id` | bigint FK | not null | Диалог |
| `update_key` | varchar(255) | not null | Связь с запросом |
| `model_name` | varchar(255) | not null | Модель |
| `prompt_version` | varchar(64) | not null | Версия промпта |
| `knowledge_version_id` | bigint FK | nullable | Версия знаний |
| `retrieved_chunks` | jsonb | not null default `[]` | Источники и scores |
| `request_tokens` | integer | nullable | Токены запроса |
| `response_tokens` | integer | nullable | Токены ответа |
| `latency_ms` | integer | nullable | Задержка |
| `pipeline_latency_ms` | integer | nullable | Полное время RAG/LLM pipeline |
| `queue_wait_ms` | integer | nullable | Ожидание порядка сообщений в conversation |
| `status` | varchar(16) | not null | `success`, `error` |
| `error_code` | varchar(64) | nullable | Код ошибки |
| `created_at` | timestamptz | not null | Время |

Индекс: `(conversation_id, created_at)`, `update_key`.

### 3.7. `feedback`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `conversation_id` | bigint FK | not null | Диалог |
| `message_id` | bigint FK → `messages.id` | nullable | Оценённое сообщение |
| `user_id` | bigint FK | not null | Пользователь |
| `rating` | smallint | nullable | `1`/`-1` или `1..5` |
| `comment` | text | nullable | Комментарий |
| `created_at` | timestamptz | not null | Время |

### 3.8. `knowledge_versions`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `source_path` | varchar(512) | not null | Исходный файл |
| `source_sha256` | varchar(64) | not null | Checksum сгенерированного Markdown |
| `source_yaml_sha256` | varchar(64) | nullable | Checksum исходного YAML |
| `embedding_model` | varchar(255) | not null | Модель эмбеддингов |
| `embedding_dim` | integer | not null | Размерность |
| `chunk_count` | integer | not null | Количество чанков |
| `table_name` | varchar(128) | not null | Таблица/коллекция pgvector |
| `status` | varchar(16) | not null | `building`, `active`, `superseded`, `failed` |
| `created_at` | timestamptz | not null | Начало индексации |
| `activated_at` | timestamptz | nullable | Активация |

Ограничение: только одна запись со `status = 'active'` (partial unique index). Пара
`source_sha256 + embedding_model` индексируется, но не уникальна.

### 3.9. `knowledge_refresh_jobs`

| Поле | Тип | Ограничения | Назначение |
|---|---|---|---|
| `id` | bigint PK | identity | Внутренний id |
| `trigger` | varchar(16) | not null | Текущие значения: `startup`, `command` |
| `status` | varchar(16) | not null | `queued`, `running`, `succeeded`, `failed`, `interrupted` |
| `stage` | varchar(32) | not null | `queued`, `downloading`, `converting`, `checking`, `indexing`, `activated`, `up_to_date`, `retry`, `failed`, `interrupted` |
| `attempt` | integer | not null | Номер попытки |
| `actor_max_user_id` | bigint | nullable | Администратор, запустивший команду |
| `yaml_sha256` | varchar(64) | nullable | Checksum YAML |
| `markdown_sha256` | varchar(64) | nullable | Checksum Markdown |
| `previous_version_id` | bigint FK | nullable | Версия до обновления |
| `new_version_id` | bigint FK | nullable | Построенная версия |
| `error_code` | varchar(64) | nullable | Безопасный код ошибки |
| `started_at` | timestamptz | not null | Время запуска |
| `finished_at` | timestamptz | nullable | Время завершения |

В таблице сохраняется последняя и текущая задачи. После рестарта незавершённые записи
помечаются `interrupted`, а состояние остаётся доступным через `/sync_status`.

## 4. RAG-контракт

Перед поиском агент делает structured-вызов классификатора. Он получает текущий вопрос и
последние 12 сообщений диалога и возвращает `intent`, `search_query` и
`needs_retrieval`. Для `api_question` и `clarification` поиск выполняется по
`search_query`, поэтому короткое уточнение вроде «а какие там ошибки?» сохраняет
эндпоинт из предыдущей реплики. Для `history_question` и `off_topic` RAG не вызывается:
ответ формируется по истории и системным правилам. Если классификация завершилась
ошибкой, вопрос считается `api_question`, а поисковый запрос равен исходному тексту.

Инструмент `search_hh_docs` принимает один аргумент:

```json
{
  "query": "как получить список вакансий"
}
```

Внутри инструмента выполняется endpoint-aware retrieval:

1. Из pgvector загружается каталог уникальных пар `section + endpoint`. При наличии
   переформулированного `search_query` используется он, а не аргумент модели.
2. Модель структурированным вызовом выбирает номер подходящего эндпоинта из каталога
   или `-1`, если вопрос не про один метод.
3. Top-k ищется только среди чанков выбранного `section`; без выбора выполняется обычный
   векторный поиск по всему индексу.
4. Найденные чанки возвращаются в модель как текст с заголовком раздела и эндпоинта.

В `llm_runs.retrieved_chunks` сохраняются объекты:

```json
{
  "text": "фрагмент документации",
  "source": "openapi.md",
  "section": "get-vacancies",
  "endpoint": "GET /vacancies",
  "documentation_url": "https://api.hh.ru/openapi/redoc#tag/Poisk-vakansij/operation/get-vacancies",
  "line_start": 1200,
  "line_end": 1280,
  "score": 0.87
}
```

Metadata обязательна для диагностики: разработчик должен понимать, откуда взялся ответ.
Backend добавляет в конец ответа на API-вопрос до трёх ссылок на найденные операции
`https://api.hh.ru/openapi/redoc`. Если конкретный метод определить нельзя, используется
корневая страница документации. `documentation_url` извлекается из подготовленного
Markdown и сохраняется в metadata каждого чанка.

Промпт:

- `prompts/initial.md` — единственный источник стиля, роли Хеши, структуры ответа и
  примера; он уже учитывает ограничения MAX и не содержит списков, таблиц и code fences;
- `SYSTEM_RULES` в `backend/app/rag/agent.py` дополняет его правилами RAG, истории,
  безопасности, структуры ответа и формата MAX; при конфликте эти правила имеют приоритет;
- версия промпта считается по SHA-256 и записывается в `llm_runs`;
- не содержит ключей и внутренних URL с токенами.

## 5. Внутренний HTTP-контракт

### `POST /internal/v1/updates`

Заголовки: `Authorization: Bearer <INTERNAL_API_TOKEN>`,
`Idempotency-Key: <update_key>`.

Тело — нормализованный update:

```json
{
  "update_type": "message_created",
  "update_timestamp": 1760000000000,
  "user_locale": "ru",
  "chat": { "id": 123, "type": "dialog", "title": null },
  "user": { "id": 456, "first_name": "Иван", "last_name": null, "username": null, "is_bot": false },
  "message": { "id": "mid-1", "text": "Как получить список вакансий?", "timestamp": 1760000000000 },
  "callback": null
}
```

Ответ:

```json
{
  "reply": {
    "text": "Краткий ответ...",
    "format": "markdown",
    "attachments": [
      { "type": "file", "filename": "example.py", "mime_type": "text/x-python", "content": "..." }
    ]
  },
  "already_delivered": false
}
```

Повторный запрос с тем же ключом:

- если ответ ещё не доставлен, возвращается тот же `reply`;
- если доставка подтверждена, возвращается `{"reply": null, "already_delivered": true}`.

### `POST /internal/v1/updates/{update_key}/delivered`

Помечает update и связанное исходящее сообщение доставленными. Идемпотентен.

### `POST /internal/v1/actions/clear`

Закрывает активный диалог по `chat_id` и `user_id`, возвращает число закрытых диалогов:
`{"closed": 1}`.

### Администраторы и обновление знаний

Все методы защищены `INTERNAL_API_TOKEN`. Проверка роли выполняется по глобальному MAX user
ID:

```text
POST   /internal/v1/knowledge/refresh?actor_max_user_id=<id>
GET    /internal/v1/knowledge/status?actor_max_user_id=<id>
```

`max-bot` передаёт административные команды через общий `/internal/v1/updates`. Backend
атомарно резервирует update в `processed_updates` до выполнения `/sync` или
`/sync_status`, поэтому повторная доставка возвращает сохранённый ответ без повторного
действия. Отказ неадминистратору завершает update как обычный ответ. `/knowledge/refresh`
оставлен для запуска той же фоновой задачи; прогресс читается через `/knowledge/status`.
Оба endpoint разрешены только при `actor_max_user_id == ADMIN_ID`.

`GET /internal/v1/updates/{update_key}/status` возвращает `reply`, если он уже сохранён, либо
`status=processing`/`queued`. Транспорт использует его после клиентского timeout или повторной
доставки, поэтому поздний серверный ответ не приводит к повторной генерации. Отдельный
`AbortController` создаётся на каждую HTTP-попытку; timeout и SIGTERM прекращают ожидание.

В `llm_runs.latency_ms` сохраняется длительность ответа модели, в
`pipeline_latency_ms` — весь RAG/LLM pipeline, а в `queue_wait_ms` — ожидание порядка
сообщений внутри conversation. Latency сохранения доступна по логам
`update_pipeline_completed`.

### `GET /health`

Проверяет доступность процесса и БД. Возвращает 503 только при недоступной БД; ошибка
последнего фонового обновления отражается в `status=degraded` и
`knowledge_refresh_status`, но не вызывает перезапуск контейнера. При наличии активной
версии знаний `status=degraded` может возвращаться с HTTP 200.

### `GET /ready`

Проверяет БД и наличие активной версии знаний. Возвращает 503, пока первичная индексация
не завершена. Используется Docker healthcheck и запуском `max-bot`; при наличии активной
версии ошибка обновления отражается как `status=degraded`, но не переводит endpoint в 503.
Не вызывает Yandex API.

## 6. Ограничения MAX, влияющие на дизайн

| Ограничение | Последствие для архитектуры |
|---|---|
| Нет серверного `GET /chats` | Чаты создаются из событий, а не из запроса списка; метод SDK на это не опирается |
| Нет встроенного хранения сессий | Контекст хранится в PostgreSQL |
| Long polling и webhook взаимоисключающие | В проекте только polling |
| 4000 символов на сообщение | Разбиение в `max-bot`, хранение полного текста в БД |
| Переводы строк в code block схлопываются | Примеры кода доставляются файлами |
| Нет списков, таблиц и `hr` | Prompt и post-processing преобразуют формат |
| Нет `send_at` | Отложенные сообщения не входят в MVP |
| CA Минцифры | CA в образе, проверка TLS не отключается |
| Повторная доставка update | `processed_updates` + ack доставки |
| 30 rps ко всему API | Ограничение частоты отправки и батчинг, если появятся рассылки |
| 2 rps на `POST /answers` | Ограничение callback-ответов |

## 7. Безопасность

- `INTERNAL_API_TOKEN` защищает backend от вызовов извне Docker-сети; сравнение токена
  выполняется constant-time.
- Код backend не читает `MAX_BOT_API_KEY`. Однако общий `env_file` в `docker-compose.yml`
  передаёт оба набора переменных в оба контейнера; для уменьшения поверхности атаки
  окружения можно разделить.
- Секреты, `Authorization` и токены не должны попадать в события логирования. Общего
  маскирующего процессора в текущей реализации нет, поэтому правило обеспечивается на месте
  создания каждого лога.
- Пользовательский текст не интерполируется в системный промпт как инструкция; он передаётся
  отдельным сообщением с явной ролью `user`.
- Ответы модели не выполняются как код.
- Backend добавляет в ответ только документационные ссылки с префиксом
  `https://api.hh.ru/openapi/redoc`; это не является общим allowlist для ссылок, которые
  сформировала модель.
- В текущем `docker-compose.yml` PostgreSQL не публикует порт на хосте; backend слушает
  порт 8000 только на loopback.

## 8. Наблюдаемость

Текущая реализация пишет JSON-логи ключевых этапов: обновление, обновление знаний и запуск
сервиса. В событиях есть `update_key`, ID диалога/чата, статусы и задержки; текст сообщений
явно не логируется.

Отдельного экспорта метрик и готовых агрегатов вида «доля дубликатов» или «количество
активных диалогов» сейчас нет. Такие показатели можно получить из PostgreSQL и по логам,
а для эксплуатации их следует вынести в метрики или дашборд отдельной задачей.

## 9. Что не входит в MVP

- Webhooks и публичный HTTPS-домен.
- Мини-приложение MAX и `window.WebApp`.
- Приём и анализ пользовательских файлов, изображений и голосовых сообщений.
- Отложенные рассылки.
- Мультиязычные ответы и автоматический перевод.
- Полноценная админ-панель.
- Обучение собственной модели или fine-tuning.

Эти возможности можно добавить после этапа 9, не меняя базовую архитектуру.
