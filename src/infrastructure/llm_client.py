from __future__ import annotations

import json
import logging
from typing import Any

import litellm

from src.config.settings import get_settings

logger = logging.getLogger(__name__)


class LLMClient:
    def __init__(self, cfg=None) -> None:
        self._cfg = cfg or get_settings()

    async def initialize(self) -> None:
        # NOTE: do NOT set a global litellm.api_base here — it would be applied
        # to every provider (incl. Anthropic) and send Claude calls to the
        # OpenRouter URL. api_base/api_key are attached per-call in _build_kwargs.
        if self._cfg.anthropic_api_key:
            litellm.anthropic_key = self._cfg.anthropic_api_key.get_secret_value()

        # Отключаем телеметрию litellm
        litellm.telemetry = False

        logger.info(
            "LLMClient ready | provider=%s base_url=%s default=%s fast=%s",
            self._cfg.llm_provider,
            self._cfg.openai_base_url,
            self._cfg.default_model,
            self._cfg.fast_model,
        )

    @property
    def has_smart(self) -> bool:
        """True when the strong (Anthropic) tier is actually usable."""
        return bool(self._cfg.anthropic_api_key)

    def resolve_model(self, tier: str | None) -> str:
        """Map a tier name to a concrete model slug.

        ``smart`` needs an Anthropic key; without it we degrade to the fast
        model so the bot still answers (just less capably) instead of erroring.
        """
        if tier == "smart":
            if self.has_smart:
                return self._cfg.smart_model
            logger.warning("smart tier requested but ANTHROPIC_API_KEY missing — using fast model")
            return self._cfg.fast_model
        if tier == "fast":
            return self._cfg.fast_model
        return self._cfg.default_model

    def _build_kwargs(self, model: str, max_tokens: int, temperature: float) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if model.startswith("anthropic/"):
            # Direct Anthropic route — do NOT attach OpenRouter base/key.
            if self._cfg.anthropic_api_key:
                kwargs["api_key"] = self._cfg.anthropic_api_key.get_secret_value()
        else:
            # OpenRouter (or other OpenAI-compatible) — attach base + key.
            if self._cfg.openai_base_url:
                kwargs["api_base"] = self._cfg.openai_base_url
            if self._cfg.openai_api_key:
                kwargs["api_key"] = self._cfg.openai_api_key.get_secret_value()
        return kwargs

    async def complete(
        self,
        messages: list,
        model: str | None = None,
        temperature: float = 0.7,
        max_tokens: int = 2000,
        tier: str | None = None,
    ) -> str:
        model = model or self.resolve_model(tier)
        formatted = self._format_messages(messages)

        kwargs = self._build_kwargs(model, max_tokens, temperature)
        kwargs["messages"] = formatted

        try:
            response = await litellm.acompletion(**kwargs)
            return response.choices[0].message.content or ""
        except Exception as exc:
            logger.error("LLM complete error model=%s: %s", model, exc)
            # If the smart tier failed (e.g. bad key / quota), retry on fast.
            if model != self._cfg.fast_model:
                logger.warning("Retrying on fast model after error")
                fb = self._build_kwargs(self._cfg.fast_model, max_tokens, temperature)
                fb["messages"] = formatted
                response = await litellm.acompletion(**fb)
                return response.choices[0].message.content or ""
            raise

    async def complete_fast(self, prompt: str, temperature: float = 0.3) -> str:
        kwargs = self._build_kwargs(self._cfg.fast_model, 300, temperature)
        kwargs["messages"] = [{"role": "user", "content": prompt}]

        try:
            response = await litellm.acompletion(**kwargs)
            return response.choices[0].message.content or ""
        except Exception as exc:
            logger.error("LLM fast error: %s", exc)
            return ""

    async def complete_fast_json(self, prompt: str) -> dict[str, Any]:
        # Добавляем явное требование JSON в промпт
        json_prompt = prompt + "\n\nОтветь ТОЛЬКО валидным JSON объектом без markdown блоков."
        result = await self.complete_fast(json_prompt)
        return self._parse_json(result)

    async def complete_json(
        self,
        messages: list,
        model: str | None = None,
    ) -> dict[str, Any]:
        # Добавляем инструкцию в последнее сообщение
        formatted = self._format_messages(messages)
        if formatted:
            last = formatted[-1]
            formatted[-1] = {
                **last,
                "content": last["content"] + "\n\nОтветь ТОЛЬКО валидным JSON объектом без markdown блоков.",
            }

        model = model or self._cfg.fast_model
        kwargs = self._build_kwargs(model, 500, 0.2)
        kwargs["messages"] = formatted

        try:
            response = await litellm.acompletion(**kwargs)
            return self._parse_json(response.choices[0].message.content or "")
        except Exception as exc:
            logger.error("LLM json error: %s", exc)
            return {}

    async def embed(self, text: str) -> list[float]:
        """
        OpenRouter не поддерживает embeddings.
        Используем lokalna заглушку для разработки.
        В проде — подключи отдельный endpoint.
        """
        try:
            response = await litellm.aembedding(
                model="openai/text-embedding-3-small",
                input=text[:8000],
                api_key=self._cfg.openai_api_key.get_secret_value() if self._cfg.openai_api_key else None,
            )
            return response.data[0]["embedding"]
        except Exception as exc:
            logger.warning("Embedding failed, using zeros: %s", exc)
            # Заглушка — 1536-мерный нулевой вектор
            # Замени на реальный embedding endpoint в проде
            return [0.0] * 1536

    def _format_messages(self, messages: list) -> list[dict[str, str]]:
        """Конвертирует LangChain messages или dict в формат OpenAI."""
        result = []
        for m in messages:
            if isinstance(m, dict):
                result.append(m)
            elif hasattr(m, "type"):
                # LangChain message types
                role_map = {
                    "human": "user",
                    "ai": "assistant",
                    "system": "system",
                    "tool": "tool",
                }
                result.append({
                    "role": role_map.get(m.type, "user"),
                    "content": m.content,
                })
            else:
                result.append({"role": "user", "content": str(m)})
        return result

    @staticmethod
    def _parse_json(raw: str) -> dict[str, Any]:
        if not raw:
            return {}
        # Убираем markdown блоки если есть
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            lines = cleaned.split("\n")
            cleaned = "\n".join(lines[1:-1] if lines[-1] == "```" else lines[1:])
        try:
            start = cleaned.find("{")
            end = cleaned.rfind("}") + 1
            if start >= 0 and end > start:
                return json.loads(cleaned[start:end])
        except json.JSONDecodeError as exc:
            logger.error("JSON parse failed: %s | raw: %.200s", exc, raw)
        return {}