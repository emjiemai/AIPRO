"""Loguru to stderr (Render keeps the service log). Never local variables — they can hold credentials."""

from __future__ import annotations

import sys

from loguru import logger

from aipro.config import settings

_CONFIGURED = False
_FORMAT = ("<green>{time:YYYY-MM-DD HH:mm:ss.SSS!UTC}Z</green> | <level>{level: <8}</level> | "
           "<cyan>{extra[agent]}</cyan> | <cyan>{name}:{function}:{line}</cyan> - <level>{message}</level>")


def setup_logging(agent: str = "aipro") -> "logger.__class__":
    global _CONFIGURED
    if not _CONFIGURED:
        logger.remove()
        logger.configure(extra={"agent": agent})
        logger.add(sys.stderr, level=settings.log_level, format=_FORMAT, backtrace=False, diagnose=False)
        _CONFIGURED = True
    return logger.bind(agent=agent)
