from dataclasses import dataclass, field

from src.core.ports import EmailDeliveryError, EmailTemplate


@dataclass(frozen=True)
class SentEmail:
    to: str
    template: EmailTemplate
    link: str


@dataclass
class RecordingEmailSender:
    fail_times: int = 0
    sent: list[SentEmail] = field(default_factory=list)

    async def send(self, *, to: str, template: EmailTemplate, link: str) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise EmailDeliveryError("simulated failure")
        self.sent.append(SentEmail(to, template, link))
