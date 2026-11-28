"""Who reads the briefings. The same readers are who the judge reads as when scoring."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Audience:
    key: str  # also the name of the score this audience's judge gives
    title: str
    context_prompt: str


AUDIENCES = {
    "ai_team": Audience("ai_team", "AI team briefing", "audience_ai_team"),
}
