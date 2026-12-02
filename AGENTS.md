# AGENTS.md — HH API Help Bot development rules

##1. Project appointment

You need to make a MAX chatbot that answers developers to questions about the HeadHunter API
(HH.ru): explains the methods, parameters, errors, helps with examples of code and navigation on
Documentation. The bot does not replace the official documentation and should not come up with endpoints,
fields or error codes.

Key properties of the system:

- answers should be based on the prepared knowledge base HH.ru; specify the section
  documentation in the response is not necessary;
- the bot should be fast, expandable and updated when changing the API;
- the entire secret configuration is transmitted through `.env`;
- the working status of the dialogues and service data are stored in PostgreSQL;
- integration with MAX works through long polling, not through webhooks.

Source documentation HH.ru: <https://api.hh.ru/openapi/specification/public>; repository
documentation: <https://github.com/hhru/api>, folder `docs`.
Initial system prompt: `prompts/initial.md`.

## 2. Mandatory architecture

```text
MAX customers
     │
     ▼
max-bot (TypeScript)
  • long polling MAX Bot API
  • checking TLS through CA Minfigures
  • normalization of update
  • sending a response to MAX
     │ HTTP JSON, internal API
     ▼
backend (Python / FastAPI)
  • API and orchestrator
  • SQLAlchemy + PostgreSQL
  • LlamaIndex + Yandex Assistant via OpenAILike
     ├─────────────▀► PostgreSQL (+ pgvector)
     └────────────►►►► Yandex Cloud API
```

Limits of responsibility:

- `max-bot` is the only component that knows the MAX token and calls the MAX Bot API.
  It does not contain RAG business logic and does not work with PostgreSQL directly.
- `backend` — owner of PostgreSQL, dialogue history, prop, RAG index, and model call.
  Backend does not subscribe to MAX or send messages to MAX in the main script.
- `PostgreSQL` — operating state and vector index. Source text of documentation
  stored in a repository, and not the only copy in the database.

Target structure of the repository:

```text
max-bot/ # TypeScript module MAX
  src/
backend/
  app/
    api/ # HTTP contract with max-bot
    config.py # load_env() and Settings
    db/ # SQLAlchemy models, sessions, repositories
    llm/ # Yandex/OpenAILike
    rag/ # indexing and retrieval
    orchestrator/ # one query response scenario
    knowledge/ # automatic OpenAPI -> Markdown -> pgvector refresh
  migrations/ # Alembic
  tests/
prompts/initial.md
docs/architecture.md
docker-compose.yml
requirements.txt # single list of Python addictions
.env.example
README.md
```

##3. Why the project database

MAX is not a bot state repository:

- the server-side `GET /chats` method is no longer available, so the chat list cannot be
  obtained by request; the SDK may still expose a stale `getAllChats` method;
- built-in SDK sessions by default live only in memory and are lost during restart;
- long polling can re-deliver update, and the handler may fall after receiving
  messages, but before sending the answer;
- for a qualitative response, a context of dialogue is needed that should not depend on life
  process;
- need audit, model error diagnosis and answer quality analysis.

Therefore, PostgreSQL stores at least:

| Table | Appointment |
|--------|
| `max_users` | MAX users, their profile and the time of the latest activity. |
| `max_chats` | Dialogues, groups, and channels in which the bot is installed; status and life cycle. |
| `conversations` | Active communication context for the chat + user pair, summary and last activity. |
| `messages` | Incoming and outgoing messages, communication with `mid` MAX, processing status and errors. |
| `processed_updates` | Update and processing key; re-answer protection. |
| `llm_runs` | Model call options, used sources, latency, tokens and errors. |
| `feedback` | User estimates and comments if feedback buttons are enabled in the script. |
| `knowledge_versions` | Source document version, checksum, embedding model and indexing time. |

Vector chanks are stored in PostgreSQL via `pgvector` and `PGVectorStore` LlamaIndex.
Business scheme and migration should be managed by SQLAlchemy 2.x and Alemmic; not create
business tables manually through `CREATE TABLE` in application code.

The database should not contain secrets, tokens, full Yandex responses with closed
headlines or raw personal data beyond the necessary. Storage Policy
and cleaning should be described in README and implemented by a separate task.

## 4. Mandatory integration rules with MAX

The source of truth by max-bot API is skill `.agents/skills/max-messenger/` and official documentation
MAX. When you diverge with this file, follow the current documentation and record the change
in `docs/architecture.md`.
