from __future__ import annotations  # СТРОГО НА ПЕРВОЙ СТРОКЕ

import asyncio
import sys

if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import logging
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import redis.asyncio as aioredis
import uvicorn
from fastapi import FastAPI
from telegram import Bot, Update
from telegram.ext import Application, MessageHandler, filters

from src.agents.profiles.architect import ARCHITECT_PERSONALITY
from src.agents.profiles.designer import DESIGNER_PERSONALITY
from src.agents.profiles.helper import HELPER_PERSONALITY
from src.agents.registry import AgentRegistry
from src.agents.base.agent import BaseAgent
from src.config.settings import get_settings
from src.events.bus import EventBus
from src.events.types import Event, EventType, TelegramMessage
from src.infrastructure.llm_client import LLMClient
from src.memory.manager import (
    EpisodicMemory,
    MemoryManager,
    RelationshipMemory,
    SemanticMemory,
    WorkingMemory,
)
from src.orchestration.autonomous_engine import AutonomousEngine
from src.orchestration.coordinator import Coordinator
from src.telegram.sender import TelegramSender

logger = logging.getLogger(__name__)
settings = get_settings()

_state: dict[str, Any] = {}


def _make_message_handler(agent_id: str, event_bus: EventBus):
    async def handle_message(update: Update, context: Any) -> None:
        if not update.message or not update.message.text:
            return
        msg_event = Event(
            event_type=EventType.MESSAGE_INCOMING,
            payload={
                "message_id": update.message.message_id,
                "chat_id": update.message.chat_id,
                "sender_id": update.message.from_user.id if update.message.from_user else 0,
                "sender_name": update.message.from_user.full_name if update.message.from_user else "Unknown",
                "text": update.message.text,
                "is_from_agent": bool(update.message.from_user and update.message.from_user.is_bot),
                "agent_id": agent_id,
                "timestamp": update.message.date.isoformat(),
            }
        )
        await event_bus.publish(msg_event)
        logger.info("Message from %s to agent %s: %s", update.message.from_user, agent_id, update.message.text)
    return handle_message


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting AI Society platform...")

    redis = aioredis.from_url(
        str(settings.redis_url),
        encoding="utf-8",
        decode_responses=False,
    )
    pg_pool = await asyncpg.create_pool(
        str(settings.postgres_dsn).replace("+asyncpg", ""),
        min_size=5,
        max_size=20,
    )
    llm_client = LLMClient(settings)
    await llm_client.initialize()

    working_mem = WorkingMemory(redis)
    episodic_mem = EpisodicMemory(pg_pool)
    semantic_mem = SemanticMemory(pg_pool, llm_client)
    relationship_mem = RelationshipMemory(redis, pg_pool)
    memory_manager = MemoryManager(
        working=working_mem,
        episodic=episodic_mem,
        semantic=semantic_mem,
        relationships=relationship_mem,
        llm_client=llm_client,
    )

    event_bus = EventBus(redis)
    await event_bus.initialize(consumer_name="main_worker")

    agent_registry = AgentRegistry(redis)

    # Token order MUST match bot identity:
    #   token[0] = CodeAlArchitect_bot -> Architect
    #   token[1] = DesignAlMaker_bot   -> Designer
    #   token[2] = SpeakerBiteMe_bot   -> Helper
    # Registration order also sets each agent's bot_index in the registry.
    bots_and_profiles = [
        (settings.telegram_bot_tokens[0], ARCHITECT_PERSONALITY),
        (settings.telegram_bot_tokens[1], DESIGNER_PERSONALITY),
        (settings.telegram_bot_tokens[2], HELPER_PERSONALITY),
    ]

    for token, profile in bots_and_profiles:
        bot = Bot(token=token.get_secret_value())
        sender = TelegramSender()
        agent = BaseAgent(
            personality=profile,
            memory_manager=memory_manager,
            llm_client=llm_client,
        )
        agent_registry.register(agent, sender, bot)

    coordinator = Coordinator(agent_registry, llm_client, memory_manager)
    autonomous_engine = AutonomousEngine(
        event_bus, agent_registry, memory_manager, redis
    )

    _wire_event_handlers(
        event_bus=event_bus,
        coordinator=coordinator,
        memory_manager=memory_manager,
        agent_registry=agent_registry,
    )

    _state.update(
        redis=redis,
        pg_pool=pg_pool,
        event_bus=event_bus,
        agent_registry=agent_registry,
        autonomous_engine=autonomous_engine,
        memory_manager=memory_manager,
    )

    # Build polling applications for each bot
    polling_apps: list[Application] = []
    bots_dict = agent_registry.get_bots()
    for agent_id, bot_entry in bots_dict.items():
        bot = bot_entry[-1] if isinstance(bot_entry, (tuple, list)) else bot_entry
        # Delete any existing webhook
        await bot.delete_webhook(drop_pending_updates=True)
        ptb_app = Application.builder().token(bot.token).build()
        ptb_app.add_handler(MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            _make_message_handler(agent_id, event_bus)
        ))
        await ptb_app.initialize()
        await ptb_app.start()
        await ptb_app.updater.start_polling(drop_pending_updates=True)
        polling_apps.append(ptb_app)
        logger.info("Polling started for agent %s", agent_id)

    _state["polling_apps"] = polling_apps

    tasks = [
        asyncio.create_task(event_bus.start_consuming()),
        asyncio.create_task(autonomous_engine.run()),
    ]

    logger.info("AI Society platform started. %d agents online.", len(bots_and_profiles))

    yield

    logger.info("Shutting down...")
    for ptb_app in polling_apps:
        await ptb_app.updater.stop()
        await ptb_app.stop()
        await ptb_app.shutdown()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await redis.aclose()
    await pg_pool.close()


def _wire_event_handlers(
        event_bus: EventBus,
        coordinator: Coordinator,
        memory_manager: MemoryManager,
        agent_registry: AgentRegistry,
) -> None:
    @event_bus.subscribe(EventType.MESSAGE_INCOMING)
    async def on_message_incoming(event: Event) -> None:
        msg: TelegramMessage = TelegramMessage.model_validate(event.payload)
        conversation_id = str(msg.chat_id)

        await memory_manager.working.append(
            conversation_id,
            {
                "message_id": msg.message_id,
                "sender_id": msg.sender_id,
                "sender_name": msg.sender_name,
                "content": msg.text or "",
                "agent_id": msg.agent_id,
                "is_from_agent": msg.is_from_agent,
                "timestamp": msg.timestamp.isoformat(),
            },
        )

        importance = await memory_manager.score_importance(msg.text or "")
        await memory_manager.episodic.store_message(
            conversation_id=conversation_id,
            message_id=msg.message_id,
            sender_type="agent" if msg.is_from_agent else "user",
            sender_id=msg.agent_id or str(msg.sender_id),
            content=msg.text or "",
            importance_score=importance,
        )

        if importance >= settings.memory_importance_threshold:
            await memory_manager.semantic.store(
                content=msg.text or "",
                source="telegram",
                agent_id=msg.agent_id,
                conversation_id=conversation_id,
            )

        # Don't let agents react to their own outgoing messages.
        if msg.is_from_agent:
            return

        asyncio.create_task(
            coordinator.handle(msg, conversation_id)
        )


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    config = uvicorn.Config(app, host="0.0.0.0", port=8000, log_level="info")
    server = uvicorn.Server(config)

    async def main_run():
        await server.serve()

    asyncio.run(main_run())