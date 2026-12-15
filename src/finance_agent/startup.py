"""Stop-aware retry of transient SQLite startup contention."""
import logging
import sqlite3
import time

logger = logging.getLogger(__name__)


def run(config, stopping):
    """Retry BUSY for at most 30 seconds between attempts, not a hard I/O deadline.

    FinanceBot.run closes initialized resources on failure. Database construction
    closes its connection on initialization failure. Never retry arbitrary errors.
    """
    from .bot import FinanceBot
    deadline = time.monotonic() + 30
    while not stopping.is_set():
        try:
            bot = FinanceBot(config)
            bot.run(stop_event=stopping)
            return
        except sqlite3.OperationalError as exc:
            remaining = deadline - time.monotonic()
            if (getattr(exc, 'sqlite_errorcode', -1) & 255 != sqlite3.SQLITE_BUSY
                    or remaining <= 0):
                raise
            logger.warning('event=bot.startup_sqlite_busy retry_ms=250')
            stopping.wait(min(.25, remaining))
