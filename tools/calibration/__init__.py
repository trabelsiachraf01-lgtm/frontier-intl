"""Calibration: the hand labels the scoring is judged against, collected in an app of its own.

It is not part of the product: it has its own pages and its own table (`labels`), nothing in the
pipeline or the board reads what it writes, and the Docker image does not ship it.
Run it with `uv run python -m tools.calibration` (see __main__.py).
"""

from .app import create_app

__all__ = ["create_app"]
