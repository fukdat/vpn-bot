from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class EventType(StrEnum):
    # Telegram-sourced
    MESSAGE_INCOMING = "message.incoming"
    MESSAGE_EDITED = "message.edited"
    REACTION_ADDED = "reaction.added"

    # Agent actions
    AGENT_RESPONSE_QUEUED = "agent.response.queued"
    AGENT_RESPONSE_SENT = "agent.response.sent"
    AGENT_REACTION_QUEUED = "agent.reaction.queued"
    AGENT_THINKING_START = "agent.thinking.start"
    AGENT_THINKING_END = "agent.thinking.end"

    # Orchestration
    TURN_ASSIGNED = "orchestration.turn_assigned"
    DEBATE_STARTED = "orchestration.debate_started"
    DEBATE_ROUND = "orchestration.debate_round"
    DEBATE_CONCLUDED = "orchestration.debate_concluded"
    CONSENSUS_REACHED = "orchestration.consensus_reached"

    # Memory
    MEMORY_UPDATED = "memory.updated"
    MEMORY_RETRIEVED = "memory.retrieved"

    # Autonomous
    AUTONOMOUS_TRIGGER = "autonomous.trigger"
    PROACTIVE_MESSAGE = "autonomous.proactive_message"

    # System
    SYSTEM_AGENT_REGISTERED = "system.agent_registered"
    SYSTEM_ERROR = "system.error"


class TelegramMessage(BaseModel):
    message_id: int
    chat_id: int
    sender_id: int
    sender_name: str
    text: str | None
    reply_to_message_id: int | None = None
    timestamp: datetime
    is_from_agent: bool = False
    agent_id: str | None = None


class AgentResponsePayload(BaseModel):
    agent_id: str
    conversation_id: str
    reply_to_message_id: int | None
    content: str
    reasoning_trace: list[str] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TurnAssignment(BaseModel):
    conversation_id: str
    trigger_message_id: int
    assigned_agents: list[str]  # ordered by priority
    reason: str
    debate_mode: bool = False


class Event(BaseModel):
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    event_type: EventType
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
    payload: Any
    source: str = "system"
    correlation_id: str | None = None

    def to_stream_fields(self) -> dict[str, str]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "timestamp": self.timestamp.isoformat(),
            "payload": self.model_dump_json(),
            "source": self.source,
            "correlation_id": self.correlation_id or "",
        }