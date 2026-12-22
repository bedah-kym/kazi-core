"""How an invite reaches the invited person: by email where there is a mail server, else as a link."""
from django.conf import settings
from django.urls import reverse

SMTP_BACKEND = "django.core.mail.backends.smtp.EmailBackend"


def mail_is_configured() -> bool:
    """Django falls back to SMTP on localhost when nothing is set, so a missing host means "no email"."""
    return settings.EMAIL_BACKEND != SMTP_BACKEND or bool(settings.EMAIL_HOST)


def invite_link(request, invite) -> str:
    return request.build_absolute_uri(reverse("users:register") + f"?invite={invite.token}")
