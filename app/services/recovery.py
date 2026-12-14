"""Deliver password recovery links to the configured mail relay only."""

import logging
import smtplib
import ssl
from email.message import EmailMessage

from app.config import settings


def deliver_reset_link(recipient: str, token: str) -> None:
    # A fragment keeps the bearer secret out of HTTP request URLs and logs.
    url = f"{settings.frontend_origin.rstrip('/')}/recover#{token}"
    message = EmailMessage()
    message["Subject"] = "Reset your Kosh password"
    message["From"] = settings.smtp_from
    message["To"] = recipient
    message.set_content(
        "Open this link within 15 minutes to choose a new Kosh password. "
        "You can use the link once.\n\n"
        f"{url}\n\nIf you did not request a reset, ignore this message."
    )
    try:
        with smtplib.SMTP_SSL(
            settings.smtp_host,
            settings.smtp_port,
            context=ssl.create_default_context(),
            timeout=10,
        ) as smtp:
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException):
        # SMTP exceptions can contain addresses. Never log their payloads.
        logging.getLogger("app").error(
            "Password reset delivery failed. Check the mail relay."
        )
