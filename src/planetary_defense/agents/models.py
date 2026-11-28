"""The briefing's structure: what every writer (rules, Claude Code, the Claude API agent) produces."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Level = Literal["quiet", "watch", "warning", "critical"]

class Item(BaseModel):
    neo_reference_id: str = Field(description="NASA's ID of the object")
    name: str
    when: str = Field(description="The pass date (YYYY-MM-DD), or 'ongoing' for a non-pass item")
    why: str = Field(description="One sentence: what makes it worth the operator's attention")


class Briefing(BaseModel):
    headline: str = Field(description="At most about 80 characters; this becomes the notification")
    level: Level = Field(
        description="Highest attention level the briefing calls for")
    summary: str = Field(description="Two or three sentences")
    items: list[Item] = Field(description="At most six, most important first; empty when the sky is quiet")
    data_health: str = Field(description="One sentence on how fresh and complete the data is")
    suggested_actions: list[str] = Field(description="Zero to three short, concrete next steps for the operator")
