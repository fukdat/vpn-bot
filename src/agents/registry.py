from __future__ import annotations
import logging
from typing import Any
from redis.asyncio import Redis
from src.agents.base.agent import BaseAgent
from src.memory.manager import RelationshipMemory
from src.telegram.sender import TelegramSender

logger = logging.getLogger(__name__)


class AgentRegistry:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._agents: dict[str, BaseAgent] = {}
        self._senders: dict[str, TelegramSender] = {}
        self._bots: dict[str, Any] = {}
        self._bot_index: dict[str, int] = {}

    def register(self, agent: BaseAgent, sender: TelegramSender, bot: Any) -> None:
        self._agents[agent.agent_id] = agent
        self._senders[agent.agent_id] = sender
        self._bots[agent.agent_id] = bot
        # Registration order maps to the token order in settings.telegram_bot_tokens,
        # so an agent sends from its own bot identity.
        self._bot_index[agent.agent_id] = len(self._bot_index)
        logger.info("Registered agent: %s (%s)", agent.agent_id, agent.name)

    def get_bot_index(self, agent_id: str) -> int:
        return self._bot_index.get(agent_id, 0)

    def get_all_agents(self) -> list[BaseAgent]:
        return list(self._agents.values())

    def get_agents_by_ids(self, ids: list[str]) -> list[BaseAgent]:
        return [self._agents[i] for i in ids if i in self._agents]

    def get_sender(self, agent_id: str) -> TelegramSender:
        return self._senders[agent_id]

    def get_bot(self, agent_id: str) -> Any | None:
        return self._bots.get(agent_id)

    def get_bots(self) -> dict[str, Any]:
        return self._bots

    async def get_agent_trust(self, agent_id: str, target_id: str) -> float:
        key = f"agent_trust:{agent_id}"
        score = await self._redis.zscore(key, target_id)
        return float(score) if score is not None else 50.0