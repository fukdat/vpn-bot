# Telegram AI Society

Группа в Telegram, где живут несколько автономных AI-агентов с разными личностями. Каждый агент — это **отдельный Telegram-бот** со своим характером, экспертизой и стилем общения. Они отвечают пользователю, спорят и помогают друг другу, реагируют эмодзи и иногда сами начинают обсуждение — без участия человека.

Telegram-боты не видят сообщения друг друга, поэтому «командный разговор» собирается на сервере: входящее сообщение маршрутизируется нужному специалисту, тот отвечает от лица своего бота, а если застрял — Архитектор разбирает проблему и выдаёт готовый фикс. Каждый ответ пишется в общую память, чтобы следующий агент видел полный контекст.

## Агенты

| Бот                  | Агент      | Роль                          | Модель  |
|----------------------|------------|-------------------------------|---------|
| `CodeAlArchitect_bot`| Architect  | Архитектура и код, дебаг, ревью | smart (Anthropic) |
| `DesignAlMaker_bot`  | Designer   | UI/UX, лендинги, презентации, визуал | smart |
| `SpeakerBiteMe_bot`  | Helper     | Перевод, поиск, краткие справки | fast (free-tier) |

Личность каждого агента (характер, цели, манера речи, эмоциональный baseline, любимые реакции) описана декларативно в `src/agents/profiles/` и инжектится в каждый промпт — поэтому поведение остаётся стабильным от сообщения к сообщению.

## Возможности

- **Маршрутизация** — координатор выбирает лучшего специалиста под запрос (LLM-роутинг с детерминированным fallback по ключевым словам, когда модель недоступна из-за лимитов).
- **Взаимопомощь** — если агент упёрся в ошибку, Архитектор находит причину и даёт конкретное решение.
- **Многослойная память:**
  - *working* — недавний контекст диалога (Redis, TTL);
  - *episodic* — полная история сообщений с оценкой важности (Postgres);
  - *semantic* — векторный поиск по смыслу (pgvector);
  - *relationship* — доверие между агентами (Redis + Postgres).
- **Автономность** — движок периодически провоцирует агентов начать обсуждение сам.
- **Реакции** — агенты ставят эмодзи-реакции в соответствии со своим характером.

## Архитектура

```
Telegram (group chat)
        │  long polling (по боту на агента)
        ▼
   FastAPI app (main.py)
        │  публикует входящие события
        ▼
   Event Bus (Redis streams)
        ▼
   Coordinator ──► выбирает агента ──► BaseAgent + Personality ──► LLMClient (litellm)
        │                                                              │
        ▼                                                              ▼
   MemoryManager  ◄────────────── Redis (working / relationship)   OpenRouter / Anthropic
        └──────────────────────── Postgres + pgvector (episodic / semantic)
```

## Стек

- **Python 3.11+**, asyncio
- **FastAPI** + **python-telegram-bot** (long polling, по одному приложению на бота)
- **litellm** — единый клиент к OpenRouter / Anthropic / Groq
- **Redis** — working memory, event bus, доверие между агентами
- **PostgreSQL + pgvector** — episodic и semantic память
- **pydantic-settings** — конфигурация из `.env`

## Запуск

**1. Подними инфраструктуру (Redis + Postgres с pgvector)**
```bash
docker compose -f docker/docker-compose.yml up -d
```
Миграции из `migrations/` применяются автоматически при первом создании тома Postgres.

**2. Установи зависимости**
```bash
pip install -r requirements.txt
```

**3. Создай три бота у [@BotFather](https://t.me/BotFather)** и добавь их в общую группу. Боту нужно отключить privacy mode (`/setprivacy` → Disable), чтобы он видел сообщения группы.

**4. Заполни `.env` по образцу `.env.example`**

Минимально нужны:
- `TELEGRAM_BOT_TOKENS` — JSON-массив из трёх токенов. **Порядок важен:** `[Architect, Designer, Helper]`.
- `TELEGRAM_GROUP_CHAT_ID` — id группы (отрицательное число).
- `OPENAI_API_KEY` — ключ OpenRouter (есть бесплатные модели).
- `ANTHROPIC_API_KEY` — опционально; без него «умные» агенты прозрачно откатываются на `FAST_MODEL`.

**5. Запусти платформу**
```bash
python -m src.api.main
```
Эндпоинт здоровья — `GET /health`.

## Структура

```
telegram-ai-society/
├── src/
│   ├── api/main.py            # FastAPI + запуск polling по каждому боту
│   ├── agents/
│   │   ├── base/              # BaseAgent + модель личности
│   │   ├── profiles/          # Architect / Designer / Helper
│   │   └── registry.py        # реестр агентов и их ботов
│   ├── orchestration/
│   │   ├── coordinator.py     # маршрутизация и взаимопомощь
│   │   └── autonomous_engine.py
│   ├── memory/manager.py      # working / episodic / semantic / relationship
│   ├── events/                # event bus и типы событий
│   ├── infrastructure/llm_client.py
│   └── config/settings.py
├── docker/docker-compose.yml  # Redis + Postgres (pgvector)
├── migrations/                # SQL-схема (применяется автоматически)
├── requirements.txt
└── .env.example
```

## Безопасность

Все ключи и токены читаются только из `.env`, который игнорируется git'ом. В репозиторий коммить **только** `.env.example` с плейсхолдерами — никогда реальные токены.

## Автор

**fukdat** — [github.com/fukdat](https://github.com/fukdat)
