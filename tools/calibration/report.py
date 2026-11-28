"""Do the scores agree with the human labels? Run after labelling:
`uv run python -m tools.calibration evaluate`.

Your labels are the ground truth. For each audience this compares them with the LLM judge's 1-5
score, with Jev's deciding answer, and with the combined relevance the ranking uses.
"""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from frontier_intl.audiences import AUDIENCES
from frontier_intl.models import Score
from frontier_intl.pipeline.ranking import BARS, relevance
from frontier_intl.pipeline.score import MAIN_QUESTION

from .labels import Label

WORTH_A_LINE = 3  # a label at or above this is "worth a line" in the digest
MIN_LABELS = 20  # below this the numbers are too noisy to act on


def ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    result, i = [0.0] * len(values), 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            result[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return result


def spearman(a: list[float], b: list[float]) -> float | None:
    """Rank correlation, -1 to 1. None when either side never varies."""
    ra, rb = ranks(a), ranks(b)
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb, strict=True))
    va, vb = sum((x - ma) ** 2 for x in ra) ** 0.5, sum((y - mb) ** 2 for y in rb) ** 0.5
    return cov / (va * vb) if va and vb else None


def weighted_kappa(a: list[int], b: list[int]) -> float | None:
    """Agreement on the 1-5 scale beyond chance, where a miss by 3 costs more than a miss by 1."""
    n = len(a)
    observed, pa, pb = Counter(zip(a, b, strict=True)), Counter(a), Counter(b)
    num = den = 0.0
    for i in range(1, 6):
        for j in range(1, 6):
            weight = (i - j) ** 2 / 16
            num += weight * observed[(i, j)] / n
            den += weight * pa[i] * pb[j] / n**2
    return 1 - num / den if den else None


def auc(scores: list[float], positive: list[bool]) -> float | None:
    """Chance that a random "worth a line" insight scores above a random one that is not."""
    wins = [s for s, p in zip(scores, positive, strict=True) if p]
    losses = [s for s, p in zip(scores, positive, strict=True) if not p]
    if not wins or not losses:
        return None
    pairs = [(win > loss) + 0.5 * (win == loss) for win in wins for loss in losses]
    return sum(pairs) / len(pairs)


def fmt(value: float | None, spec: str = "+.2f") -> str:
    return "n/a" if value is None else format(value, spec)


def evaluate(session: Session) -> str:
    lines = []
    for audience in AUDIENCES.values():
        rows = session.execute(
            select(Label.value, Score.value, Score.jev)
            .join(Score, (Score.insight_id == Label.insight_id) & (Score.metric == Label.audience))
            .where(Label.audience == audience.key, Label.value.is_not(None))
        ).all()
        spread = dict(sorted(Counter(row[0] for row in rows).items()))
        lines.append(f"\n{audience.key}: {len(rows)} labelled and scored   your labels {spread}")
        if len(rows) < MIN_LABELS:
            lines.append(f"  too few to read anything into: label at least {MIN_LABELS}")
            continue
        human = [row[0] for row in rows]
        judge = [row[1] for row in rows]
        positive = [value >= WORTH_A_LINE for value in human]
        lines.append(
            f"  LLM judge vs you     exact {sum(h == j for h, j in zip(human, judge, strict=True)) / len(rows):.0%}, "
            f"within 1 point {sum(abs(h - j) <= 1 for h, j in zip(human, judge, strict=True)) / len(rows):.0%}, "
            f"kappa {fmt(weighted_kappa(human, judge), '.2f')}, "
            f"mean bias {sum(j - h for h, j in zip(human, judge, strict=True)) / len(rows):+.2f} (judge minus you)"
        )
        with_jev = [row for row in rows if row[2] is not None]
        if with_jev:
            jev = [row[2] for row in with_jev]
            lines.append(
                f"  Jev ({MAIN_QUESTION[audience.key]}) vs you    rank correlation "
                f"{fmt(spearman([r[0] for r in with_jev], jev))}, "
                f"finds your 3+ with AUC {fmt(auc(jev, [r[0] >= WORTH_A_LINE for r in with_jev]), '.2f')} "
                f"(n={len(with_jev)})"
            )
        combined = [relevance(row[1], row[2]) for row in rows]
        bar = BARS[audience.key]
        passed = [c >= bar for c in combined]
        hits = sum(1 for p, wanted in zip(passed, positive, strict=True) if p and wanted)
        lines.append(
            f"  combined relevance   rank correlation {fmt(spearman(human, combined))}, "
            f"AUC {fmt(auc(combined, positive), '.2f')}; at the bar {bar} it passes {sum(passed)} of {len(rows)}: "
            f"precision {fmt(hits / sum(passed) if sum(passed) else None, '.0%')}, "
            f"recall {fmt(hits / sum(positive) if sum(positive) else None, '.0%')} of your 3+"
        )
    return "\n".join(lines).lstrip("\n")
