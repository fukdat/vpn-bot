"""Coordinator-router for the bot team.

Telegram bots cannot see each other's messages, so the "team conversation"
happens here, server-side: a user message is routed to the best-fit specialist;
that specialist answers from its own bot; and if it gets stuck, the Architect is
asked for a concrete fix which is also posted. Each agent's reply is written to
shared working memory so the next agent has the full context.
"""
from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from src.config.settings import get_settings

if TYPE_CHECKING:
    from src.agents.registry import AgentRegistry
    from src.infrastructure.llm_client import LLMClient
    from src.memory.manager import MemoryManager

logger = logging.getLogger(__name__)
settings = get_settings()

ARCHITECT_ID = "agent_architect"


class Coordinator:
    def __init__(
        self,
        registry: "AgentRegistry",
        llm: "LLMClient",
        memory: "MemoryManager | None" = None,
    ) -> None:
        self._registry = registry
        self._llm = llm
        self._memory = memory

    # ---- routing -------------------------------------------------------

    # Keyword signals per agent — used as a deterministic fallback when the
    # routing LLM is unavailable (e.g. free-tier rate limits), so the team
    # still routes sensibly without a model.
    _KEYWORDS = {
        "agent_architect": (
            "код", "code", "python", "java", "api", "функци", "баг", "bug",
            "ошибк", "error", "алгоритм", "сервер", "backend", "бэкенд",
            "архитектур", "데이터", "база данных", "sql", "деплой", "скрипт",
            "программ", "рефактор", "класс", "функция", "напиши код",
        ),
        "agent_designer": (
            "дизайн", "design", "figma", "canva", "ui", "ux", "макет", "лендинг",
            "landing", "сайт", "website", "презентац", "presentation", "логотип",
            "цвет", "шрифт", "интерфейс", "верстк", "html", "css", "экран", "баннер",
        ),
        "agent_helper": (
            "переведи", "translate", "найди", "погугли", "что такое", "кто такой",
            "когда", "сколько", "напомни", "суммируй", "summary", "быстро",
        ),
    }

    def _heuristic_route(self, text: str) -> list[str]:
        valid = {a.agent_id for a in self._registry.get_all_agents()}
        low = text.lower()
        scores = {
            aid: sum(1 for kw in kws if kw in low)
            for aid, kws in self._KEYWORDS.items()
            if aid in valid
        }
        ranked = [aid for aid, s in sorted(scores.items(), key=lambda x: -x[1]) if s > 0]
        if ranked:
            return ranked[: max(1, settings.max_agents_per_turn)]
        if "agent_helper" in valid:  # default to the generalist
            return ["agent_helper"]
        agents = self._registry.get_all_agents()
        return [agents[0].agent_id] if agents else []

    async def _route(self, text: str) -> list[str]:
        """Pick which agent(s) should handle the message, best first.

        Tries the routing LLM first; on empty/failed output falls back to a
        deterministic keyword heuristic so routing never silently collapses
        to a single agent just because a free model was throttled.
        """
        agents = self._registry.get_all_agents()
        valid = {a.agent_id for a in agents}
        roster = "\n".join(
            f'- {a.agent_id} ("{a.name}", {a.personality.role}): '
            f"{a.personality.capabilities}"
            for a in agents
        )
        prompt = (
            "You route a user request to the right specialist bot(s) in a team.\n\n"
            f"Team:\n{roster}\n\n"
            f"User request:\n{text}\n\n"
            "Choose the 1-2 most suitable agent_id(s), primary first. "
            "Prefer a single agent unless the task clearly needs two. "
            'Reply ONLY as JSON: {"agents": ["agent_id", ...], "reason": "..."}'
        )
        try:
            result = await self._llm.complete_fast_json(prompt)
            chosen = [a for a in result.get("agents", []) if a in valid]
            if chosen:
                logger.info("Routed (LLM) to %s (%s)", chosen, result.get("reason", ""))
                return chosen[: max(1, settings.max_agents_per_turn)]
        except Exception as exc:
            logger.warning("LLM routing failed: %s", exc)

        chosen = self._heuristic_route(text)
        logger.info("Routed (heuristic) to %s", chosen)
        return chosen

    # ---- main entry ----------------------------------------------------

    async def handle(self, message, conversation_id: str) -> None:
        text = getattr(message, "text", "") or ""
        chat_id = message.chat_id
        user_msg_id = getattr(message, "message_id", None)
        if not text.strip():
            return

        chosen = await self._route(text)
        if not chosen:
            return

        primary_id = chosen[0]
        agents = self._registry.get_agents_by_ids([primary_id])
        if not agents:
            return
        primary = agents[0]

        trigger = {
            "message_id": user_msg_id,
            "chat_id": chat_id,
            "sender_id": getattr(message, "sender_id", 0),
            "sender_name": getattr(message, "sender_name", "User"),
            "text": text,
        }

        # --- 1) Primary specialist replies to the USER's message ---
        reply, _ = await self._run_agent(primary, trigger, conversation_id)
        if not reply:
            await self._architect_assist(
                chat_id, conversation_id, trigger,
                failed_agent=primary, problem="no usable response produced",
            )
            return

        last_msg_id = await self._send(primary, chat_id, reply, user_msg_id)
        if last_msg_id:
            await self._remember(primary, conversation_id, reply, primary.name)
        last_author = primary
        last_text = reply

        # If the primary signalled a blocker, the Architect jumps in to help.
        if primary_id != ARCHITECT_ID and self._looks_blocked(reply):
            await self._architect_assist(
                chat_id, conversation_id, trigger,
                failed_agent=primary, problem=reply, reply_to=last_msg_id,
            )

        # --- 2) Collaboration: other chosen agents SEE the reply and reply
        #        TO IT (Telegram reply), threading the team conversation. ---
        for agent_id in chosen[1:]:
            others = self._registry.get_agents_by_ids([agent_id])
            if not others:
                continue
            collaborator = others[0]
            collab_trigger = dict(trigger)
            collab_trigger["sender_name"] = last_author.name
            collab_trigger["text"] = (
                f"Пользователь спросил: «{text}»\n\n"
                f"{last_author.name} ответил:\n{last_text}\n\n"
                f"Добавь свою часть как {collaborator.name}: дополни, улучши или "
                f"укажи на проблему. Обращайся к коллеге по необходимости."
            )
            c_reply, _ = await self._run_agent(collaborator, collab_trigger, conversation_id)
            if not c_reply:
                continue
            # reply points at the PREVIOUS bot's message → visible threading
            mid = await self._send(collaborator, chat_id, c_reply, last_msg_id)
            if mid:
                await self._remember(collaborator, conversation_id, c_reply, collaborator.name)
                last_msg_id, last_author, last_text = mid, collaborator, c_reply

    async def _run_agent(self, agent, trigger, conversation_id):
        """Run one agent's graph; returns (response_text|None, state)."""
        try:
            state = await agent.process_message(trigger, conversation_id, force=True)
        except Exception as exc:
            logger.error("Agent %s crashed: %s", agent.agent_id, exc, exc_info=True)
            state = None
        finally:
            agent.mark_responded()
        return (getattr(state, "response_text", None) if state else None), state

    # ---- architect assist ---------------------------------------------

    @staticmethod
    def _looks_blocked(text: str) -> bool:
        low = text.lower()
        markers = ("ошибк", "не получается", "не могу", "застрял", "blocked",
                   "error", "не понимаю как", "нужна помощь")
        return any(m in low for m in markers)

    async def _architect_assist(self, chat_id, conversation_id, trigger, failed_agent,
                                problem, reply_to=None):
        archs = self._registry.get_agents_by_ids([ARCHITECT_ID])
        if not archs or failed_agent.agent_id == ARCHITECT_ID:
            return None
        architect = archs[0]
        assist_trigger = dict(trigger)
        assist_trigger["text"] = (
            f"Коллега {failed_agent.name} застрял на задаче пользователя:\n"
            f"«{trigger['text']}»\n\n"
            f"Его сообщение/проблема:\n{problem}\n\n"
            "Дай конкретный ключ к решению: причину и пошаговый фикс/код."
        )
        reply, _ = await self._run_agent(architect, assist_trigger, conversation_id)
        if reply:
            # Reply to the stuck colleague's message so the help is threaded to it.
            target = reply_to if reply_to is not None else trigger.get("message_id")
            mid = await self._send(architect, chat_id, reply, target)
            if mid:
                await self._remember(architect, conversation_id, reply, architect.name)
        return reply

    # ---- io helpers ----------------------------------------------------

    async def _send(self, agent, chat_id, text, reply_to) -> int | None:
        sender = self._registry.get_sender(agent.agent_id)
        bot_index = self._registry.get_bot_index(agent.agent_id)
        try:
            return await sender.send_message_id(
                chat_id=chat_id, text=text, bot_index=bot_index,
                reply_to_message_id=reply_to,
            )
        except Exception as exc:
            logger.error("Send failed from %s: %s", agent.agent_id, exc)
            return None

    async def _remember(self, agent, conversation_id, text, sender_name=None) -> None:
        if self._memory is None:
            return
        try:
            await self._memory.working.append(
                conversation_id,
                {
                    "message_id": 0, "sender_id": agent.agent_id,
                    "sender_name": agent.name, "content": text,
                    "agent_id": agent.agent_id, "is_from_agent": True,
                },
            )
        except Exception as exc:
            logger.debug("Could not persist reply: %s", exc)
