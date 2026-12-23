"""Static files with their content's hash in the name, compressed ahead of time."""
import logging

from whitenoise.storage import CompressedManifestStaticFilesStorage

logger = logging.getLogger(__name__)


class StaticStorage(CompressedManifestStaticFilesStorage):
    """A file that was not collected keeps its plain address, where Django would fail the whole page.

    That is what a start or an update without ``collectstatic`` looks like.
    """

    _warned = False

    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:
            if not self._warned:
                self._warned = True
                logger.warning("Static file %s is not collected; run collectstatic after each update.", name)
            return name
