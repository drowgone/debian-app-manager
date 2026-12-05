"""Bounded local diagnostics; never collect credentials or send telemetry."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re


class _PrivacyFilter(logging.Filter):
    """Remove common secrets and the user's home path from log messages."""
    _secret = re.compile(r'(?i)\b(password|passwd|token|authorization|secret)\s*[:=]\s*\S+')

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        message = self._secret.sub(r'\1=[REDACTED]', message)
        home = os.path.expanduser('~')
        if home and home != '/':
            message = message.replace(home, '~')
        record.msg = message
        record.args = ()
        return True


def _make_logger() -> logging.Logger:
    logger = logging.getLogger('debian-app-manager')
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    state_root = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state')
    log_dir = state_root / 'debian-app-manager'
    try:
        log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Do not change permissions on parent directories owned by the user.
        os.chmod(log_dir, 0o700)
        log_file = log_dir / 'application.log'
        fd = os.open(log_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        handler = RotatingFileHandler(log_file, maxBytes=1024 * 1024, backupCount=3, encoding='utf-8')
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s'))
    handler.addFilter(_PrivacyFilter())
    logger.addHandler(handler)
    return logger


def get_logger() -> logging.Logger:
    return _make_logger()
