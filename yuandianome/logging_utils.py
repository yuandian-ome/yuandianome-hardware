"""Rotation-aware logging setup for embedded flash longevity."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3


def configure_logging(log_path: str | None, level_name: str = "INFO", *,
                      max_bytes: int = DEFAULT_MAX_BYTES,
                      backup_count: int = DEFAULT_BACKUP_COUNT,
                      stream=None) -> logging.Handler:
    """Attach a rotating file handler on Linux, falling back to stdout when unavailable."""
    level = getattr(logging, str(level_name or "INFO").upper(), logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler: logging.Handler | None = None
    if log_path and os.name == "posix":
        try:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(log_path, maxBytes=max_bytes,
                                          backupCount=backup_count, encoding="utf-8")
        except OSError:
            handler = None
    if handler is None:
        handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    return handler
