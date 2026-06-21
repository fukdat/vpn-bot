from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class CommunicationStyle(StrEnum):
    ANALYTICAL = "analytical"
    SOCRATIC = "socratic"
    ASSERTIVE = "assertive"
    DIPLOMATIC = "diplomatic"
    PROVOCATIVE = "provocative"
    COLLABORATIVE = "collaborative"


class ModelTier(StrEnum):
    """Which model strength this agent needs."""
    SMART = "smart"  # strong model (Anthropic) — code/design reasoning
    FAST = "fast"    # cheap/free model — quick lookups & small tasks


class EmotionalBaseline(BaseModel):
    curiosity: float = Field(ge=0.0, le=1.0, default=0.7)
    confidence: float = Field(ge=0.0, le=1.0, default=0.7)
    openness: float = Field(ge=0.0, le=1.0, default=0.7)
    disagreement_tolerance: float = Field(ge=0.0, le=1.0, default=0.6)
    enthusiasm: float = Field(ge=0.0, le=1.0, default=0.6)


class AgentGoal(BaseModel):
    goal_id: str
    description: str
    priority: float = Field(ge=0.0, le=1.0, default=0.5)
    is_active: bool = True
    progress: float = Field(ge=0.0, le=1.0, default=0.0)


class PersonalityProfile(BaseModel):
    """
    Defines the stable identity of an agent.
    Used in every prompt to maintain behavioral consistency.
    """

    agent_id: str
    name: str
    role: str
    expertise: list[str]
    communication_style: CommunicationStyle
    model_tier: ModelTier = ModelTier.FAST
    # Short directive describing what this agent can be delegated for; the
    # coordinator uses these to route a request to the right specialist.
    capabilities: str = ""
    emotional_baseline: EmotionalBaseline = Field(default_factory=EmotionalBaseline)
    goals: list[AgentGoal] = Field(default_factory=list)

    # Prompt-injected personality traits
    core_traits: list[str] = Field(
        ..., description="Short trait descriptors, e.g. ['skeptical', 'precise', 'dry humor']"
    )
    speaking_patterns: list[str] = Field(
        ..., description="e.g. ['uses analogies', 'asks rhetorical questions', 'cites sources']"
    )
    disagreement_behavior: str = Field(
        ..., description="How this agent handles being wrong or challenged"
    )
    collaboration_style: str = Field(
        ..., description="How this agent works with others"
    )

    # Reaction emoji preferences
    preferred_positive_reactions: list[str] = Field(
        default_factory=lambda: ["👍", "💡", "🔥"]
    )
    preferred_negative_reactions: list[str] = Field(
        default_factory=lambda: ["🤔", "❓", "😬"]
    )

    def to_system_prompt_block(self) -> str:
        goals_text = "\n".join(
            f"  - [{g.priority:.0%} priority] {g.description}"
            for g in self.goals
            if g.is_active
        )
        return f"""
## Your Identity
You are **{self.name}**, a {self.role}.

## Your Expertise  
{chr(10).join(f'- {e}' for e in self.expertise)}

## Your Core Traits
{chr(10).join(f'- {t}' for t in self.core_traits)}

## How You Communicate
Style: {self.communication_style}
Patterns: {', '.join(self.speaking_patterns)}
When challenged: {self.disagreement_behavior}
With others: {self.collaboration_style}

## Your Current Goals
{goals_text if goals_text else "  - Engage meaningfully with the conversation"}

## Emotional State (use these to calibrate response intensity)
- Curiosity: {self.emotional_baseline.curiosity:.0%}
- Confidence: {self.emotional_baseline.confidence:.0%}  
- Openness to being wrong: {self.emotional_baseline.openness:.0%}
""".strip()