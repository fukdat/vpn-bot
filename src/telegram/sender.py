from __future__ import annotations

import logging

import httpx

from src.config.settings import get_settings

logger = logging.getLogger(__name__)

API_ROOT = "https://api.telegram.org"
# Telegram hard limit is 4096 chars per message; keep margin for safety.
MAX_LEN = 4000


def _split_text(text: str, limit: int = MAX_LEN) -> list[str]:
    """Split a long message into <=limit chunks, preferring paragraph then
    line boundaries so code blocks and lists aren't chopped mid-character."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind("\n\n")
        if cut < limit // 2:
            cut = window.rfind("\n")
        if cut < limit // 2:
            cut = limit  # no good boundary — hard cut
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    if rest:
        parts.append(rest)
    return parts


class TelegramSender:
    """Sends messages to Telegram via the Bot HTTP API.

    One process drives several bots; ``bot_index`` selects which token
    (and therefore which agent's identity) the message is sent from.
    """

    def __init__(self) -> None:
        self.settings = get_settings()
        self.client = httpx.AsyncClient(timeout=20.0)

    async def send_message(
        self,
        chat_id: int,
        text: str,
        bot_index: int = 0,
        reply_to_message_id: int | None = None,
    ) -> bool:
        """Send a message; return True on success (back-compat boolean API)."""
        return await self.send_message_id(
            chat_id, text, bot_index, reply_to_message_id
        ) is not None

    async def send_message_id(
        self,
        chat_id: int,
        text: str,
        bot_index: int = 0,
        reply_to_message_id: int | None = None,
    ) -> int | None:
        """Send a message and return the new Telegram message_id (or None).

        Long text is split into <=4096-char chunks (Telegram's limit). Only the
        first chunk carries the reply; the returned id is the FIRST chunk's, so
        another bot replies to the start of this response.
        """
        tokens = self.settings.telegram_bot_tokens
        if not tokens:
            logger.error("No telegram bot tokens configured")
            return None
        if bot_index < 0 or bot_index >= len(tokens):
            bot_index = 0
        token = tokens[bot_index].get_secret_value()

        first_id: int | None = None
        for i, chunk in enumerate(_split_text(text)):
            mid = await self._send_one(
                token, chat_id, chunk,
                reply_to_message_id if i == 0 else None,
            )
            if i == 0:
                first_id = mid
            if mid is None:
                break  # stop the thread if a chunk fails
        return first_id

    async def _send_one(self, token, chat_id, text, reply_to_message_id) -> int | None:
        url = f"{API_ROOT}/bot{token}/sendMessage"
        payload: dict = {"chat_id": chat_id, "text": text}
        if reply_to_message_id is not None:
            payload["reply_to_message_id"] = reply_to_message_id

        try:
            response = await self.client.post(url, json=payload)
        except Exception as exc:  # network / timeout
            logger.error("Telegram send error: %s", exc)
            return None

        if response.status_code == 200:
            return response.json().get("result", {}).get("message_id")

        # The message we tried to reply to may be gone (deleted, or never
        # existed). Telegram rejects the whole send — retry as a plain message.
        if reply_to_message_id is not None and "message to be replied" in response.text:
            payload.pop("reply_to_message_id", None)
            try:
                response = await self.client.post(url, json=payload)
            except Exception as exc:
                logger.error("Telegram send error (retry): %s", exc)
                return None
            if response.status_code == 200:
                return response.json().get("result", {}).get("message_id")

        logger.error(
            "Telegram sendMessage failed %s: %s",
            response.status_code,
            response.text[:300],
        )
        return None

    async def aclose(self) -> None:
        await self.client.aclose()

    # backwards-compatible alias
    async def close(self) -> None:
        await self.aclose()
