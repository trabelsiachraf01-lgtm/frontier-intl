"""How an insight is ranked for a digest: how relevant it is, and how fresh.

relevance  the plain average of two independent opinions, each between 0 and 1: the LLM judge's
           1-5 score as (score - 1) / 4, and Jev's answer to the audience's deciding question.
           An insight with no Jev answer is ranked on the judge alone.
freshness  1 for something published today, halved every HALF_LIFE_DAYS.
rank       relevance x freshness. Both must be high for a high rank.
bar        each audience has its own, applied to relevance alone, so freshness can reorder what
           clears it and can never lift something over it.

The bar comes from reading a random sample of 250 insights scored this way (the strict GLM judge
and Jev): a third pass at 0.60 and 12% at 0.65. Re-run the sample if the judge model or its
prompt changes.
"""

BARS = {"ai_team": 0.65}
HALF_LIFE_DAYS = 3.0


def relevance(score: int, jev: float | None = None) -> float:
    judge = (score - 1) / 4
    return judge if jev is None else (judge + jev) / 2


def freshness(age_days: float) -> float:
    return 0.5 ** (max(age_days, 0.0) / HALF_LIFE_DAYS)


def rank(score: int, jev: float | None, age_days: float) -> float:
    return relevance(score, jev) * freshness(age_days)
