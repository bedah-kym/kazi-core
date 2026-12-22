"""Run the start-up steps (migrate, bot user, static files) in one container at a time.

Every service starts through ``entrypoint.sh``. On an empty database they would
all create the same tables at the same moment, and all but one would stop. The
first one does the work; the others wait, and then find nothing left to do.
"""
import os
import subprocess  # nosec B404 - runs our own manage.py with fixed arguments
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

LOCK_KEY = 7_020_653_841  # any fixed number that nothing else in Kazi locks on
WAIT_MINUTES = 15
STEPS = (
    ("migrate", "--no-input"),
    ("seed_kazi",),
    ("collectstatic", "--no-input"),
)


@contextmanager
def one_at_a_time(database_url):
    if not database_url.startswith(("postgres://", "postgresql://")):
        yield
        return
    # Hosted URLs can carry options for other tools (?pgbouncer=true), and
    # psycopg refuses the ones it does not know.
    address = urlsplit(database_url)._replace(query="").geturl()
    connection = psycopg.connect(address, connect_timeout=10)
    try:
        # A transaction lock, not a session lock: behind a transaction pooler a
        # session lock would stay on a shared connection and block every later start.
        connection.execute(f"SET LOCAL lock_timeout = '{WAIT_MINUTES}min'")
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_KEY,))
        yield
    finally:
        connection.close()


def main():
    backend = Path(__file__).resolve().parent / "Backend"
    with one_at_a_time(os.environ.get("DATABASE_URL", "")):
        for step in STEPS:
            done = subprocess.run([sys.executable, "manage.py", *step], cwd=backend)  # nosec B603 - fixed arguments
            if done.returncode:
                return done.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
