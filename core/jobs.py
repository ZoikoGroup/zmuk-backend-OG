"""Safety rails for scheduled jobs (cron), per Plan change CTO Addendum V1.2 §05.

* `single_run(name)`: only one copy of a job runs at a time. On PostgreSQL it
  takes a session advisory lock; a second run that starts while the first is
  still going does nothing and says so. (Other databases, e.g. SQLite in
  tests, have no cross-process lock; per-row locks still protect the data.)
* `JobStats`: one structured summary line per run (counts and failures) so
  monitoring can alert on failures or a run that stopped doing work.

Per-row safety (row locks, idempotency keys, bounded retries, the exception
queue) lives in each job; this module only stops whole runs overlapping.
"""

from __future__ import annotations

import logging
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.db import connection

logger = logging.getLogger("core.jobs")


def _lock_key(name: str) -> int:
    # Stable 31-bit key per job name (pg advisory locks take a bigint).
    return zlib.crc32(f"zmuk-job:{name}".encode()) & 0x7FFFFFFF


@contextmanager
def single_run(name: str):
    """Yield True when this run holds the job's lock, False if another run has it."""
    if connection.vendor != "postgresql":
        yield True
        return
    key = _lock_key(name)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        held = bool(cursor.fetchone()[0])
    if not held:
        logger.warning("job=%s skipped: another run is still in progress", name)
    try:
        yield held
    finally:
        if held:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [key])


@dataclass
class JobStats:
    name: str
    counts: dict = field(default_factory=dict)
    failures: list = field(default_factory=list)

    def add(self, key: str, amount: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + amount

    def failed(self, reference: str, error: Exception | str) -> None:
        self.failures.append(reference)
        logger.error("job=%s item=%s failed: %s", self.name, reference, error)

    def log(self) -> None:
        summary = " ".join(f"{key}={value}" for key, value in sorted(self.counts.items()))
        level = logging.WARNING if self.failures else logging.INFO
        logger.log(level, "job=%s %s failures=%d", self.name, summary, len(self.failures))
