"""Keeps the libraries' debug and info logging out of calls whose URL or body is a secret."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

LOGGERS = ("botocore", "httpx2", "httpcore2")


@contextmanager
def unlogged() -> Iterator[None]:
    loggers = [logging.getLogger(name) for name in LOGGERS]
    before = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.WARNING)
    try:
        yield
    finally:
        for logger, level in zip(loggers, before, strict=True):
            logger.setLevel(level)
