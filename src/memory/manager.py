from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

from asyncpg import Pool
from redis.asyncio import Redis

from src.config.settings import get_settings
from src.infrastructure.llm_client import LLMClient

logger = logging.getLogger(__name__)
settings = get_settings()


class WorkingMemory:
    """
    Sliding window context for active conversation.
    Stored in Redis as a capped list.
    """

    PREFIX = "working_memory"

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    def _key(self, conversation_id: str) -> str:
        return f"{self.PREFIX}:{conversation_id}"

    async def append(self, conversation_id: str, message: dict[str, Any]) -> None:
        key = self._key(conversation_id)
        pipe = self._redis.pipeline()
        pipe.rpush(key, json.dumps(message, ensure_ascii=False))
        pipe.ltrim(key, -settings.working_memory_max_messages, -1)
        pipe.expire(key, settings.working_memory_ttl_s)
        await pipe.execute()

    async def get_recent(
            self, conversation_id: str, n: int | None = None
    ) -> list[dict[str, Any]]:
        key = self._key(conversation_id)
        limit = -(n or settings.working_memory_max_messages)
        raw = await self._redis.lrange(key, limit, -1)
        return [json.loads(r) for r in raw]

    async def get_agent_perspective(
            self, conversation_id: str, agent_id: str, n: int = 20
    ) -> list[dict[str, Any]]:
        """Return recent messages, highlighting ones relevant to this agent."""
        messages = await self.get_recent(conversation_id, n)
        # Mark messages that mention or reply to this agent
        for msg in messages:
            msg["is_addressed_to_me"] = (
                    agent_id in msg.get("mentions", [])
                    or msg.get("reply_to_agent") == agent_id
            )
        return messages


class EpisodicMemory:
    """
    Full conversation history in PostgreSQL.
    Append-only, queryable by conversation, agent, time range.
    """

    def __init__(self, pool: Pool) -> None:
        self._pool = pool

    async def store_message(
            self,
            conversation_id: str,
            message_id: int,
            sender_type: str,  # "user" | "agent"
            sender_id: str,
            content: str,
            metadata: dict[str, Any] | None = None,
            importance_score: float = 0.5,
    ) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO episodic_memory
                    (conversation_id, message_id, sender_type, sender_id,
                     content, metadata, importance_score, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                ON CONFLICT (conversation_id, message_id) DO NOTHING
                """,
                conversation_id,
                message_id,
                sender_type,
                sender_id,
                content,
                json.dumps(metadata or {}),
                importance_score,
            )

    async def get_conversation_summary_window(
            self, conversation_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT sender_type, sender_id, content, importance_score, created_at
                FROM episodic_memory
                WHERE conversation_id = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                conversation_id,
                limit,
            )
            return [dict(r) for r in reversed(rows)]

    async def get_high_importance_events(
            self, conversation_id: str, threshold: float = 0.75
    ) -> list[dict[str, Any]]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT sender_type, sender_id, content, importance_score, created_at
                FROM episodic_memory
                WHERE conversation_id = $1 AND importance_score >= $2
                ORDER BY created_at DESC
                LIMIT 30
                """,
                conversation_id,
                threshold,
            )
            return [dict(r) for r in rows]


def _to_pgvector(embedding: list[float]) -> str:
    """asyncpg has no native codec for pgvector, so send the embedding as the
    text literal ``[v1,v2,...]`` and let an explicit ``::vector`` cast parse it."""
    return "[" + ",".join(repr(float(x)) for x in embedding) + "]"


class SemanticMemory:
    """
    pgvector-backed semantic search.
    Stores embedded knowledge chunks with metadata.
    """

    def __init__(self, pool: Pool, llm_client: LLMClient) -> None:
        self._pool = pool
        self._llm = llm_client

    async def store(
            self,
            content: str,
            source: str,
            agent_id: str | None,
            conversation_id: str | None,
            metadata: dict[str, Any] | None = None,
    ) -> str:
        embedding = await self._llm.embed(content)
        content_hash = hashlib.sha256(content.encode()).hexdigest()

        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO semantic_memory
                    (content, embedding, source, agent_id,
                     conversation_id, metadata, content_hash, created_at)
                VALUES ($1, $2::vector, $3, $4, $5, $6, $7, NOW())
                ON CONFLICT (content_hash) DO UPDATE
                    SET created_at = NOW()
                RETURNING id
                """,
                content,
                _to_pgvector(embedding),
                source,
                agent_id,
                conversation_id,
                json.dumps(metadata or {}),
                content_hash,
            )
            return str(row["id"])

    async def search(
            self,
            query: str,
            top_k: int | None = None,
            agent_id: str | None = None,
            conversation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        k = top_k or settings.semantic_retrieval_top_k
        query_embedding = await self._llm.embed(query)

        filters = []
        args: list[Any] = [_to_pgvector(query_embedding), k]

        if agent_id:
            filters.append(f"agent_id = ${len(args) + 1}")
            args.append(agent_id)
        if conversation_id:
            filters.append(f"conversation_id = ${len(args) + 1}")
            args.append(conversation_id)

        where_clause = f"WHERE {' AND '.join(filters)}" if filters else ""

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT
                    id, content, source, agent_id, conversation_id,
                    metadata, created_at,
                    1 - (embedding <=> $1::vector) AS similarity
                FROM semantic_memory
                {where_clause}
                ORDER BY embedding <=> $1::vector
                LIMIT $2
                """,
                *args,
            )
            return [
                {**dict(r), "metadata": json.loads(r["metadata"])}
                for r in rows
                if r["similarity"] >= 0.5
            ]


class RelationshipMemory:
    """
    Tracks trust, reputation, and interaction dynamics between agents.
    Redis sorted sets for fast reputation queries + PostgreSQL for history.
    """

    TRUST_KEY = "agent_trust"
    INTERACTION_PREFIX = "agent_interactions"

    def __init__(self, redis: Redis, pool: Pool) -> None:
        self._redis = redis
        self._pool = pool

    async def update_trust(
            self,
            source_agent: str,
            target_agent: str,
            delta: float,
            reason: str,
    ) -> float:
        key = f"{self.TRUST_KEY}:{source_agent}"
        new_score = await self._redis.zadd(
            key, {target_agent: delta}, incr=True
        )
        # Clamp to [-100, 100]
        clamped = max(-100.0, min(100.0, new_score))
        if clamped != new_score:
            await self._redis.zadd(key, {target_agent: clamped})

        # Persist event
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO trust_events
                    (source_agent, target_agent, delta, reason, new_score, created_at)
                VALUES ($1, $2, $3, $4, $5, NOW())
                """,
                source_agent, target_agent, delta, reason, clamped,
            )
        return clamped

    async def get_trust(self, source_agent: str, target_agent: str) -> float:
        key = f"{self.TRUST_KEY}:{source_agent}"
        score = await self._redis.zscore(key, target_agent)
        return float(score) if score is not None else 50.0  # neutral default

    async def get_all_trust_scores(self, agent_id: str) -> dict[str, float]:
        key = f"{self.TRUST_KEY}:{agent_id}"
        members = await self._redis.zrange(key, 0, -1, withscores=True)
        return {m.decode(): s for m, s in members}

    async def record_interaction(
            self,
            source_agent: str,
            target_agent: str,
            interaction_type: str,  # "agreement", "disagreement", "help", "criticism"
            conversation_id: str,
            message_id: int,
    ) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO agent_interactions
                    (source_agent, target_agent, interaction_type,
                     conversation_id, message_id, created_at)
                VALUES ($1, $2, $3, $4, $5, NOW())
                """,
                source_agent, target_agent, interaction_type,
                conversation_id, message_id,
            )


class MemoryManager:
    """
    Unified facade for all memory subsystems.
    Single point of access for agents.
    """

    def __init__(
            self,
            working: WorkingMemory,
            episodic: EpisodicMemory,
            semantic: SemanticMemory,
            relationships: RelationshipMemory,
            llm_client: LLMClient,
    ) -> None:
        self.working = working
        self.episodic = episodic
        self.semantic = semantic
        self.relationships = relationships
        self._llm = llm_client

    async def score_importance(self, content: str) -> float:
        """
        Uses fast model to score memory importance 0.0–1.0.
        Cached by content hash.
        """
        prompt = (
            "Score the importance of this message for long-term memory on a scale "
            "from 0.0 to 1.0. Consider: novel information, key decisions, emotional "
            "significance, technical depth. Respond with ONLY a float number.\n\n"
            f"Message: {content[:500]}"
        )
        result = await self._llm.complete_fast(prompt)
        try:
            return float(result.strip())
        except ValueError:
            return 0.5

    async def build_agent_context(
            self,
            agent_id: str,
            conversation_id: str,
            current_query: str,
    ) -> dict[str, Any]:
        """
        Assembles full context for an agent to make a decision.
        Balances recency (working memory) + relevance (semantic) + importance (episodic).
        """
        recent_messages = await self.working.get_agent_perspective(
            conversation_id, agent_id, n=25
        )
        semantic_hits = await self.semantic.search(
            query=current_query,
            top_k=6,
            conversation_id=conversation_id,
        )
        high_importance = await self.episodic.get_high_importance_events(
            conversation_id, threshold=0.75
        )
        trust_map = await self.relationships.get_all_trust_scores(agent_id)

        return {
            "recent_messages": recent_messages,
            "semantic_context": semantic_hits,
            "important_events": high_importance,
            "trust_scores": trust_map,
            "agent_id": agent_id,
            "conversation_id": conversation_id,
        }