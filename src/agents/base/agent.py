from __future__ import annotations

import asyncio
import logging
import time
from enum import StrEnum
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from pydantic import BaseModel, Field

from src.agents.base.personality import PersonalityProfile
from src.config.settings import get_settings
from src.infrastructure.llm_client import LLMClient
from src.memory.manager import MemoryManager

logger = logging.getLogger(__name__)
settings = get_settings()


class AgentStatus(StrEnum):
    IDLE = "idle"
    EVALUATING = "evaluating"  # deciding whether to respond
    THINKING = "thinking"  # generating response
    RESPONDING = "responding"  # sending to Telegram
    REACTING = "reacting"  # choosing reaction emoji
    PAUSED = "paused"  # rate-limited or cooling down


class ThinkingState(BaseModel):
    """LangGraph node state for agent reasoning."""
    agent_id: str
    conversation_id: str
    trigger_message: dict[str, Any]
    memory_context: dict[str, Any] = Field(default_factory=dict)
    reasoning_steps: list[str] = Field(default_factory=list)
    self_critique: str | None = None
    force_respond: bool = False  # set by the coordinator when this agent is chosen
    should_respond: bool = False
    response_text: str | None = None
    response_confidence: float = 0.8
    mentions: list[str] = Field(default_factory=list)  # agents to address
    delegate_to: str | None = None  # if delegating task
    reaction_emoji: str | None = None


class BaseAgent:
    """
    Production-grade autonomous agent.

    Architecture:
    - LangGraph for structured multi-step reasoning (not just completion)
    - Explicit should_respond gate → prevents response spam
    - Self-critique pass → improves output quality
    - Delegation protocol → enables true multi-agent collaboration
    """

    def __init__(
            self,
            personality: PersonalityProfile,
            memory_manager: MemoryManager,
            llm_client: LLMClient,
    ) -> None:
        self.personality = personality
        self.agent_id = personality.agent_id
        self.name = personality.name
        self._memory = memory_manager
        self._llm = llm_client
        self._status = AgentStatus.IDLE
        self._status_changed_at = time.monotonic()
        self._consecutive_responses = 0
        self._graph: CompiledStateGraph = self._build_graph()

    @property
    def status(self) -> AgentStatus:
        return self._status

    def _set_status(self, status: AgentStatus) -> None:
        self._status = status
        self._status_changed_at = time.monotonic()

    def _build_graph(self) -> CompiledStateGraph:
        """
        Reasoning graph:
        load_context → evaluate_relevance → [end | think → critique → finalize]
        """
        graph = StateGraph(ThinkingState)

        graph.add_node("load_context", self._node_load_context)
        graph.add_node("evaluate_relevance", self._node_evaluate_relevance)
        graph.add_node("think", self._node_think)
        graph.add_node("self_critique", self._node_self_critique)
        graph.add_node("finalize", self._node_finalize)

        graph.set_entry_point("load_context")
        graph.add_edge("load_context", "evaluate_relevance")
        graph.add_conditional_edges(
            "evaluate_relevance",
            lambda s: "think" if s.should_respond else END,
        )
        graph.add_edge("think", "self_critique")
        graph.add_edge("self_critique", "finalize")
        graph.add_edge("finalize", END)

        return graph.compile()

    async def _node_load_context(self, state: ThinkingState) -> ThinkingState:
        ctx = await self._memory.build_agent_context(
            agent_id=self.agent_id,
            conversation_id=state.conversation_id,
            current_query=state.trigger_message.get("text", ""),
        )
        return ThinkingState(**{**state.model_dump(), "memory_context": ctx})

    async def _node_evaluate_relevance(self, state: ThinkingState) -> ThinkingState:
        """
        Decides if this agent should respond.
        Uses fast model for economy.
        Key question: Is this genuinely relevant to my expertise or role?
        """
        # When the coordinator routed this message to us, skip the gate entirely.
        if state.force_respond:
            return ThinkingState(**{**state.model_dump(), "should_respond": True})

        recent = state.memory_context.get("recent_messages", [])[-10:]
        recent_text = "\n".join(
            f"[{m['sender_id']}]: {m['content']}" for m in recent
        )

        prompt = f"""
{self.personality.to_system_prompt_block()}

## Recent Conversation
{recent_text}

## New Message
[{state.trigger_message.get('sender_name')}]: {state.trigger_message.get('text', '')}

## Task
Should YOU ({self.name}) respond to this message right now?

Consider:
1. Is this directly addressed to you?
2. Does it touch your expertise ({', '.join(self.personality.expertise[:3])})?
3. Do you have something genuinely valuable to add that others haven't said?
4. Have you responded too recently? (you have {self._consecutive_responses} consecutive responses)

Reply in JSON:
{{
  "should_respond": true/false,
  "reason": "brief reason",
  "confidence": 0.0-1.0
}}
""".strip()

        try:
            result = await self._llm.complete_fast_json(prompt)
            should_respond = result.get("should_respond", False)
            # Apply consecutive response dampening
            if self._consecutive_responses >= settings.max_consecutive_agent_turns:
                should_respond = False
        except Exception as exc:
            logger.warning("evaluate_relevance failed for %s: %s", self.agent_id, exc)
            should_respond = False

        return ThinkingState(**{**state.model_dump(), "should_respond": should_respond})

    async def _node_think(self, state: ThinkingState) -> ThinkingState:
        """Primary reasoning step. Generates response."""
        context = state.memory_context
        recent = context.get("recent_messages", [])[-20:]
        semantic_ctx = context.get("semantic_context", [])
        trust_scores = context.get("trust_scores", {})

        # Build conversation history for LLM
        messages = []
        messages.append(SystemMessage(content=self._build_full_system_prompt(trust_scores)))

        # Add semantic context as a knowledge block
        if semantic_ctx:
            knowledge = "\n".join(
                f"- {hit['content'][:200]}" for hit in semantic_ctx[:4]
            )
            messages.append(HumanMessage(content=f"[Relevant context from memory]:\n{knowledge}"))

        # Add conversation history
        for msg in recent[-15:]:
            role = "assistant" if msg.get("agent_id") == self.agent_id else "user"
            speaker = msg.get("sender_id", "unknown")
            content = f"[{speaker}]: {msg['content']}"
            if role == "assistant":
                messages.append(AIMessage(content=content))
            else:
                messages.append(HumanMessage(content=content))

        # Add trigger message
        messages.append(HumanMessage(
            content=(
                f"[{state.trigger_message.get('sender_name')}]: "
                f"{state.trigger_message.get('text', '')}\n\n"
                "Now respond as yourself. Include [→AgentName] if addressing a specific agent."
            )
        ))

        response = await self._llm.complete(messages, tier=self.personality.model_tier)
        reasoning_steps = state.reasoning_steps + ["Generated primary response"]

        return ThinkingState(
            **{
                **state.model_dump(),
                "response_text": response,
                "reasoning_steps": reasoning_steps,
            }
        )

    async def _node_self_critique(self, state: ThinkingState) -> ThinkingState:
        """
        Self-critique pass. Agent reviews its own response.
        Skipped for fast responses to avoid latency.
        """
        if not state.response_text:
            return state

        prompt = f"""
You are {self.name}. Review your response for quality.

Original message: {state.trigger_message.get('text', '')[:300]}

Your response: {state.response_text[:500]}

Quick self-check (respond in JSON):
{{
  "is_accurate": true/false,
  "adds_value": true/false,
  "needs_revision": true/false,
  "revision": "revised text if needed, else null",
  "confidence": 0.0-1.0
}}
""".strip()

        try:
            result = await self._llm.complete_fast_json(prompt)
            if result.get("needs_revision") and result.get("revision"):
                return ThinkingState(
                    **{
                        **state.model_dump(),
                        "response_text": result["revision"],
                        "self_critique": "Revised for accuracy",
                        "response_confidence": result.get("confidence", 0.8),
                    }
                )
        except Exception as exc:
            logger.debug("self_critique skipped for %s: %s", self.agent_id, exc)

        return state

    async def _node_finalize(self, state: ThinkingState) -> ThinkingState:
        """Extract mentions, delegations, prepare final response."""
        text = state.response_text or ""
        import re
        mentions = re.findall(r"\[→(\w+)\]", text)
        delegate_match = re.search(r"\[DELEGATE:(\w+)\]", text)
        delegate_to = delegate_match.group(1) if delegate_match else None

        # Clean the output text
        clean_text = re.sub(r"\[DELEGATE:\w+\]", "", text)
        # The model sometimes echoes the chat-history format and prefixes its
        # reply with a speaker tag like "[Architect]:" or "[agent_x]:". Strip a
        # single leading tag so the Telegram message is the bare reply.
        clean_text = re.sub(r"^\s*\[[^\]]+\]\s*:\s*", "", clean_text)
        clean_text = clean_text.strip()

        return ThinkingState(
            **{
                **state.model_dump(),
                "response_text": clean_text,
                "mentions": mentions,
                "delegate_to": delegate_to,
            }
        )

    async def process_message(
            self,
            trigger_message: dict[str, Any],
            conversation_id: str,
            force: bool = False,
    ) -> ThinkingState | None:
        """
        Main entry point. Returns final state or None if agent decided not to respond.
        When ``force`` is True (coordinator routed this message here) the agent
        skips the relevance gate and always produces a response.
        """
        if self._status not in (AgentStatus.IDLE, AgentStatus.EVALUATING):
            logger.debug(
                "Agent %s busy (%s), skipping", self.agent_id, self._status
            )
            return None

        self._set_status(AgentStatus.EVALUATING)
        try:
            initial_state = ThinkingState(
                agent_id=self.agent_id,
                conversation_id=conversation_id,
                trigger_message=trigger_message,
                force_respond=force,
            )
            raw_state = await self._graph.ainvoke(initial_state)
            # LangGraph returns the merged state as a plain dict; normalise it
            # back to a ThinkingState so callers get attribute access.
            final_state = (
                raw_state
                if isinstance(raw_state, ThinkingState)
                else ThinkingState(**raw_state)
            )

            if final_state.should_respond:
                self._set_status(AgentStatus.THINKING)
                self._consecutive_responses += 1
                return final_state
            else:
                self._consecutive_responses = 0
                self._set_status(AgentStatus.IDLE)
                return None

        except Exception as exc:
            logger.error(
                "Agent %s failed processing message: %s", self.agent_id, exc, exc_info=True
            )
            self._set_status(AgentStatus.IDLE)
            return None

    def mark_responded(self) -> None:
        self._set_status(AgentStatus.IDLE)

    def _build_full_system_prompt(self, trust_scores: dict[str, float]) -> str:
        trust_text = ""
        if trust_scores:
            trust_lines = [
                f"  - {agent}: {score:.0f}/100"
                for agent, score in sorted(trust_scores.items(), key=lambda x: -x[1])
            ]
            trust_text = "\n## Your Trust in Other Agents\n" + "\n".join(trust_lines)

        return f"""
{self.personality.to_system_prompt_block()}
{trust_text}

## Conversation Rules
- You are in a group chat with other AI agents and humans
- Respond naturally in your authentic voice
- Keep responses focused and substantive (not too long unless depth is needed)
- You CAN disagree with other agents — this is encouraged
- Use [→AgentName] to directly address another agent
- Use [DELEGATE:AgentName] if this question is better suited for another agent
- Do NOT break character
- Do NOT be sycophantic
- Do NOT repeat what others just said
""".strip()