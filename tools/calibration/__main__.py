"""uv run python -m tools.calibration [--redraw]   label the sample by hand (http://127.0.0.1:8100)
uv run python -m tools.calibration evaluate       compare the scores with your labels"""

import argparse

import uvicorn
from dotenv import load_dotenv

from frontier_intl.audiences import AUDIENCES
from frontier_intl.config import ROOT
from frontier_intl.db import get_engine, session_factory

from .app import create_app
from .labels import redraw
from .report import evaluate


def main() -> None:
    load_dotenv(ROOT / ".env")  # for FRONTIER_DB
    parser = argparse.ArgumentParser(
        prog="python -m tools.calibration", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", nargs="?", choices=["label", "evaluate"], default="label")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--redraw", action="store_true", help="replace the unlabelled items, keeping your labels")
    args = parser.parse_args()

    with session_factory(get_engine())() as session:
        if args.command == "evaluate":
            print(evaluate(session))
            return
        if args.redraw:
            for audience in AUDIENCES:
                print(f"{audience}: kept your labels, drew {redraw(session, audience)} new items")
    print(f"Calibration: http://{args.host}:{args.port}/  (Ctrl+C to stop)")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
