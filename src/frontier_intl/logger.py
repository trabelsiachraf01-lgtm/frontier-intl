"""Central logging setup. Modules only call get_logger."""

import logging

NOISY_LOGGERS = ("httpx", "httpx2", "httpcore", "openai", "trafilatura")


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.ERROR)


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
