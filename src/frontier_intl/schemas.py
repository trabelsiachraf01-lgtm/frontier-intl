"""Structured outputs. Field descriptions are the instructions the model receives."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExtractedInsight(StrictModel):
    insight: str = Field(
        description=(
            "One paragraph on what's new, how it works, and why it matters, with specifics "
            "such as numbers, names, and dates. Use only what the document says for what's "
            "new and how it works. Why it matters is your inference."
        )
    )
    quote: str = Field(
        description=(
            "One contiguous passage copied verbatim from the document, at most 40 words, "
            "with no ellipses or edits. It is machine-checked against the source."
        )
    )


class Extraction(StrictModel):
    insights: list[ExtractedInsight]


class Summary(StrictModel):
    summary: str = Field(
        description=(
            "150 to 300 words of what the document says, most important first, keeping the "
            "names, numbers, dates and prices. Only what the document says, no commentary."
        )
    )


class Story(StrictModel):
    title: str = Field(
        description=(
            "A headline a colleague would click: specific, with an active verb and the key name or number, "
            "no period. Not a label such as 'X adds Y' or 'X brings a new candidate'."
        )
    )
    text: str = Field(
        description=(
            "Narrative prose, no bullets. Say what changed and why it matters to this reader, and give your "
            "view, marked as yours. Paragraphs are separated by a blank line."
        )
    )
    insight_ids: list[int] = Field(
        description=(
            "The id of every insight this draws on. Citations are generated from these, so an item with "
            "no valid id is deleted."
        )
    )


class QuickHit(StrictModel):
    text: str = Field(description="One sentence under 30 words: the fact and why it matters to this reader.")
    insight_ids: list[int] = Field(description="The ids of the insights it draws on.")


class MoveLine(StrictModel):
    text: str = Field(description="One sentence: who moved, from where to where, and why it matters to this reader.")
    insight_ids: list[int] = Field(description="The id of the people_move insight it reports.")


class Watch(StrictModel):
    text: str = Field(description="One sentence: a date, a pending release or an open question the evidence raises.")
    insight_ids: list[int] = Field(description="The ids of the insights it rests on; an item without one is deleted.")


class Briefing(StrictModel):
    lead: Story = Field(
        description=(
            "The story of the day, in two or three short paragraphs: what was true before and what changed; "
            "why this reader should care; and a last paragraph that starts with 'Our take:'."
        )
    )
    stories: list[Story] = Field(
        description=(
            "Up to four more developments that deserve a paragraph each (two to four sentences), most important first."
        )
    )
    quick_hits: list[QuickHit] = Field(description="Up to six more developments worth one line each.")
    people_moves: list[MoveLine] = Field(
        description="Every insight flagged people_move, one line each, most significant first. Empty if none are given."
    )
    watch: list[Watch] = Field(description="One to three things to watch next, each grounded in the insights.")
    tldr: list[str] = Field(
        description=(
            "Written last: three bullets for a reader who stops here, one development each, most important "
            "first, under 25 words, saying what it means for them, not just what happened."
        )
    )
    headline: str = Field(
        description=(
            "Written last: the day in one line of under 14 words, the subject line of the email. Make it the "
            "point, not a topic: 'Memory beats search, by Anthropic's own numbers', not 'Agent memory update'."
        )
    )


class Judgment(StrictModel):
    reason: str = Field(
        description=(
            "One sentence, written before the score. For a 3 or higher, state the concrete fact "
            "and what you would do or think differently because of it. For a 1 or 2, say what is "
            "missing: no consequence for you, no concrete detail, marketing, or a restatement."
        )
    )
    score: Literal[1, 2, 3, 4, 5] = Field(
        description=(
            "Your verdict on this insight for your digest. "
            "1: noise: marketing, a customer story, a tutorial, an event, a restatement, or "
            "nothing you would act on. "
            "2: background: true and on topic, but you would not miss it. "
            "3: worth a line: a concrete fact (a number, name, price or date) with a clear "
            "consequence for you, but not a lead. "
            "4: a lead item: it changes what you do or think this week. "
            "5: rare: you would interrupt your day for it. "
            "Most insights are a 1 or 2, and fewer than one in ten deserve a 4 or 5. "
            "If unsure between two scores, give the lower."
        )
    )


class Move(StrictModel):
    person: str = Field(description="The person's full name.")
    from_org: str = Field(description="Where they were; 'unknown' if the reports don't say.")
    to_org: str = Field(description="Where they are going; 'own startup' or 'undisclosed' if not named.")
    role: str = Field(description="Their new role, or their old one if they only left.")
    announced: str = Field(description="When the move was first reported, as YYYY-MM-DD.")
    source_url: str = Field(description="A URL from your search results that reports the move, exactly as given.")
    summary: str = Field(
        description="One or two sentences from the reports: what they did before, what they will do, why it matters."
    )


class Moves(StrictModel):
    moves: list[Move] = Field(description="Every move found; an empty list if there are none.")
