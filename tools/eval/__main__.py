"""uv run python -m tools.eval check [--online]   deterministic checks: figures, links, repetition (free)
uv run python -m tools.eval judge              the model grades every digest: usefulness, factuality, engagement
uv run python -m tools.eval grade              you grade the same digests, blind (http://127.0.0.1:8200)
uv run python -m tools.eval report             checks, plus how the model's grades compare with yours"""

import argparse
import asyncio

import httpx
import uvicorn
from dotenv import load_dotenv

from frontier_intl.config import ROOT
from frontier_intl.db import get_engine, session_factory
from frontier_intl.llm import CostTracker, LLMClient
from frontier_intl.logger import setup_logging

from .app import create_app
from .checks import reachable, sources_of
from .judge import JUDGE, eval_digests, judge
from .report import agreement_report, checks_report


async def judge_all(session) -> None:
    llm = LLMClient.from_env(CostTracker(session))
    try:
        for report in eval_digests(session):
            score = await judge(session, llm, report)
            print(
                f"{report.created_at.date()} {report.audience:<10} usefulness {score.usefulness} · "
                f"factuality {score.factuality} · engagement {score.engagement}"
            )
    finally:
        session.commit()
        await llm.aclose()


def main() -> None:
    load_dotenv(ROOT / ".env")
    setup_logging()
    parser = argparse.ArgumentParser(
        prog="python -m tools.eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=["check", "judge", "grade", "report"])
    parser.add_argument("--online", action="store_true", help="check: also fetch every cited url")
    parser.add_argument("--port", type=int, default=8200)
    args = parser.parse_args()

    with session_factory(get_engine())() as session:
        if args.command in ("check", "report"):
            print(checks_report(session))
        if args.command == "check" and args.online:
            urls = sorted({url for r in eval_digests(session) for url in sources_of(r.markdown).values()})
            with httpx.Client(follow_redirects=True, timeout=15, headers={"User-Agent": "frontier-intl-eval"}) as http:
                statuses = reachable(urls, http.get)
            bad = {url: status for url, status in statuses.items() if not (isinstance(status, int) and status < 400)}
            print(
                f"\nOnline: {len(urls) - len(bad)} of {len(urls)} cited urls answer; "
                "403 usually means bots are refused."
            )
            for url, status in sorted(bad.items()):
                print(f"  {status}  {url}")
        if args.command == "report":
            print("\n" + agreement_report(session))
        if args.command == "judge":
            print(f"Grading {len(eval_digests(session))} digests with {JUDGE.model}…")
            asyncio.run(judge_all(session))
        if args.command == "grade":
            print(f"Grading page: http://127.0.0.1:{args.port}/  (Ctrl+C to stop)")
            uvicorn.run(create_app(), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
