from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

import redis.asyncio as aioredis
from redis.asyncio.client import Redis

from src.config.settings import get_settings
from src.events.types import Event, EventType

logger = logging.getLogger(__name__)

HandlerFunc = Callable[[Event], Coroutine[Any, Any, None]]

STREAM_KEY = "ai_society:events"
CONSUMER_GROUP = "ai_society_workers"


class EventBus:
    """
    Redis Streams-backed event bus.

    Design decisions:
    - Redis Streams over Pub/Sub: persistent, replayable, consumer groups
    - Single stream with event_type field for routing (simpler ops than multiple streams)
    - Consumer groups for competing consumers (scale horizontally)
    - Dead letter via separate stream after max retries
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._handlers: dict[EventType, list[HandlerFunc]] = {}
        self._running = False
        self._consumer_name: str | None = None

    async def initialize(self, consumer_name: str) -> None:
        self._consumer_name = consumer_name
        try:
            await self._redis.xgroup_create(
                STREAM_KEY, CONSUMER_GROUP, id="0", mkstream=True
            )
            logger.info("Created consumer group %s", CONSUMER_GROUP)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
            logger.debug("Consumer group already exists")

    def subscribe(self, event_type: EventType) -> Callable[[HandlerFunc], HandlerFunc]:
        def decorator(fn: HandlerFunc) -> HandlerFunc:
            self._handlers.setdefault(event_type, []).append(fn)
            return fn

        return decorator

    def subscribe_many(self, *event_types: EventType) -> Callable[[HandlerFunc], HandlerFunc]:
        def decorator(fn: HandlerFunc) -> HandlerFunc:
            for et in event_types:
                self._handlers.setdefault(et, []).append(fn)
            return fn

        return decorator

    async def publish(self, event: Event) -> str:
        """Publish event to stream. Returns stream entry ID."""
        entry_id = await self._redis.xadd(
            STREAM_KEY,
            event.to_stream_fields(),
            maxlen=10_000,
            approximate=True,
        )
        logger.debug("Published %s id=%s", event.event_type, entry_id)
        return entry_id

    async def consume(self) -> AsyncIterator[tuple[str, Event]]:
        """Yields (entry_id, event) for processing with consumer group semantics."""
        assert self._consumer_name, "Call initialize() first"
        while self._running:
            try:
                results = await self._redis.xreadgroup(
                    groupname=CONSUMER_GROUP,
                    consumername=self._consumer_name,
                    streams={STREAM_KEY: ">"},
                    count=10,
                    block=1000,  # 1s block
                )
                if not results:
                    continue
                for _stream, messages in results:
                    for entry_id, fields in messages:
                        try:
                            event = Event.model_validate_json(fields[b"payload"])
                            yield entry_id, event
                        except Exception as exc:
                            logger.error(
                                "Failed to deserialize event entry_id=%s: %s",
                                entry_id,
                                exc,
                            )
                            await self._ack(entry_id)
            except aioredis.ConnectionError:
                logger.warning("Redis connection lost, retrying in 2s")
                await asyncio.sleep(2)
            except Exception as exc:
                logger.error("Event bus consume error: %s", exc, exc_info=True)
                await asyncio.sleep(0.5)

    async def ack(self, entry_id: str) -> None:
        await self._redis.xack(STREAM_KEY, CONSUMER_GROUP, entry_id)

    async def _ack(self, entry_id: str) -> None:
        await self.ack(entry_id)

    async def dispatch(self, event: Event) -> None:
        handlers = self._handlers.get(event.event_type, [])
        if not handlers:
            return
        await asyncio.gather(
            *[h(event) for h in handlers],
            return_exceptions=True,
        )

    async def start_consuming(self) -> None:
        self._running = True
        async for entry_id, event in self.consume():
            try:
                await self.dispatch(event)
                await self.ack(entry_id)
            except Exception as exc:
                logger.error("Handler failed for %s: %s", event.event_type, exc)
                # TODO: move to DLQ after max retries

    def stop(self) -> None:
        self._running = False