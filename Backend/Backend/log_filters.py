import logging


class WarningsOnly(logging.Filter):
    """Drops a logger's routine lines. Unlike a level, no later ``setLevel`` can bring them back."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING
