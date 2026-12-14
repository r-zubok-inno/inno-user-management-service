from structlog.testing import capture_logs

from src.core.config import Settings
from src.core.ports import EmailTemplate
from src.integrations.console_email import ConsoleEmailSender

_LINK = "http://localhost:3000/reset-password?token=abc"


async def test__console_email__logs_link_only_in_local_environment(settings: Settings) -> None:
    local = ConsoleEmailSender(settings.model_copy(update={"environment": "local"}))
    other = ConsoleEmailSender(settings.model_copy(update={"environment": "production"}))

    with capture_logs() as logs:
        await local.send(to="player@example.com", template=EmailTemplate.PASSWORD_RESET, link=_LINK)
        await other.send(to="player@example.com", template=EmailTemplate.PASSWORD_RESET, link=_LINK)

    assert logs == [
        {"event": "email.sent", "template": "password_reset", "link": _LINK, "log_level": "info"},
        {"event": "email.sent", "template": "password_reset", "link": None, "log_level": "info"},
    ]
