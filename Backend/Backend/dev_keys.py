"""A generated development key, saved once and shared by every process (#528)."""
import os
import time

READ_TRIES = 20


def _read(path) -> str:
    try:
        return path.read_text().strip()
    except FileNotFoundError:
        return ""


def load_or_create(path, make) -> str:
    """The key in ``path``, made by ``make`` when there is none. Raises OSError when it cannot be read or saved.

    Containers start together: the first one creates the file and the others read
    it, so nobody goes on with a key that was overwritten.
    """
    key = _read(path)
    if key:
        return key
    try:
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(READ_TRIES):
            key = _read(path)
            if key:
                return key
            time.sleep(0.1)
        raise OSError(f"{path} is empty; delete it") from None
    try:
        with os.fdopen(handle, "w") as file:
            key = make()
            file.write(key)
    except BaseException:
        path.unlink(missing_ok=True)  # an empty file would block every later start
        raise
    return key
