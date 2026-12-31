from structlog import get_logger

from src.core.config import Settings
from src.core.ports import EmailTemplate

_logger = get_logger(__name__)


class ConsoleEmailSender:
    """Development adapter (A8): logs the link only when ENVIRONMENT=local, never addresses."""

    def __init__(self, settings: Settings) -> None:
        self._log_links = settings.environment == "local"

    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None:
        _logger.info("email.sent", template=template.value, link=link if self._log_links else None)
