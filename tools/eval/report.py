"""What the evaluation found: the deterministic checks, and how the model's grades compare with yours."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from tools.calibration.report import fmt, spearman

from .checks import check
from .judge import HUMAN, RUBRIC, DigestScore, eval_digests


def checks_report(session: Session) -> str:
    lines = ["Deterministic checks (no model):", ""]
    lines.append(f"  {'digest':<24}{'figures':>8}{'unsupported':>13}{'links':>8}{'headline':>10}{'lead':>8}")
    results = [check(session, report) for report in eval_digests(session)]
    for r in results:
        name = f"{r.report.created_at.date()} {r.report.audience}"
        links = "ok" if not r.broken_links else f"{len(r.broken_links)} bad"
        lead = "repeat" if r.lead_repeats else "new"
        lines.append(
            f"  {name:<24}{r.numbers:>8}{len(r.unsupported):>13}{links:>8}{r.headline_overlap:>10.2f}{lead:>8}"
        )
    figures = sum(r.numbers for r in results)
    unsupported = sum(len(r.unsupported) for r in results)
    lines += [
        "",
        f"  {len(results)} digests · {figures} figures, {unsupported} not found in their cited sources "
        f"({unsupported / figures:.0%})"
        if figures
        else f"  {len(results)} digests · no figures",
        f"  links: {sum(not r.broken_links for r in results)} of {len(results)} digests fully consistent",
        f"  leads re-using a recent lead's sources: {sum(r.lead_repeats for r in results)} of {len(results)}",
        f"  headline overlap with the closest recent headline: mean "
        f"{sum(r.headline_overlap for r in results) / max(len(results), 1):.2f} (0 = no shared words, 1 = same)",
    ]
    flagged = [(r, value) for r in results for value in r.unsupported]
    if flagged:
        lines += ["", "  Figures to look at (invented, or derived by the writer):"]
        lines += [f"    {r.report.created_at.date()} {r.report.audience}: {value}" for r, value in flagged]
    return "\n".join(lines)


def agreement_report(session: Session) -> str:
    """For each model that graded, how its scores compare with yours on the digests you both graded."""
    rows = session.scalars(select(DigestScore)).all()
    mine = {row.report_id: row for row in rows if row.rater == HUMAN}
    raters = sorted({row.rater for row in rows} - {HUMAN})
    lines = [f"Grades: you graded {sum(all(getattr(r, d) for d in RUBRIC) for r in mine.values())} digests."]
    for rater in raters:
        theirs = {row.report_id: row for row in rows if row.rater == rater}
        both = [i for i in theirs if i in mine]
        lines.append(f"\n{rater}: graded {len(theirs)}, {len(both)} also graded by you")
        for dimension in RUBRIC:
            pairs = [(getattr(mine[i], dimension), getattr(theirs[i], dimension)) for i in both]
            pairs = [(h, m) for h, m in pairs if h and m]
            model_mean = sum(getattr(row, dimension) for row in theirs.values()) / max(len(theirs), 1)
            if len(pairs) < 3:
                lines.append(f"  {dimension:<11} model mean {model_mean:.2f}; too few shared grades to compare")
                continue
            human, model = [h for h, _ in pairs], [m for _, m in pairs]
            within = sum(abs(h - m) <= 1 for h, m in pairs) / len(pairs)
            bias = sum(m - h for h, m in pairs) / len(pairs)
            lines.append(
                f"  {dimension:<11} model mean {model_mean:.2f} · within 1 point {within:.0%}"
                f" · bias {bias:+.2f} (model minus you) · rank correlation {fmt(spearman(human, model))}"
            )
    if not raters:
        lines.append("No model has graded yet: run `python -m tools.eval judge`.")
    return "\n".join(lines)
