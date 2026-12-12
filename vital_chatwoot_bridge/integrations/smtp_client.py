"""
SMTP client for the replies emailed from an API inbox where Mailgun isn't configured. The same send_email as
MailgunClient; the standard library's smtplib, run off the event loop.
"""

import asyncio
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Any, Dict, Optional

from vital_chatwoot_bridge.email.models import SmtpConfig
from vital_chatwoot_bridge.utils.dry_run import fake_provider_id, is_dry_run, log_skipped_send

logger = logging.getLogger(__name__)


class SmtpClientError(Exception):
    """Exception raised when the SMTP server refuses or can't be reached."""


class SmtpClient:
    def __init__(self, config: SmtpConfig):
        self.config = config

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return None

    def message(self, to: str, subject: str, sender: str, html: Optional[str] = None, text: Optional[str] = None,
                cc: Optional[str] = None, reply_to: Optional[str] = None) -> EmailMessage:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = sender, to, subject
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1].strip(">") or None)
        if cc:
            msg["Cc"] = cc
        if reply_to:
            msg["Reply-To"] = reply_to
        msg.set_content(text or "")
        if html:
            msg.add_alternative(html, subtype="html")
        return msg

    async def send_email(self, to: str, subject: str, html: Optional[str] = None, text: Optional[str] = None,
                         from_email: Optional[str] = None, cc: Optional[str] = None, bcc: Optional[str] = None,
                         reply_to: Optional[str] = None) -> Dict[str, Any]:
        """Send one email; returns {"id": its Message-ID}. Raises SmtpClientError."""
        if not html and not text:
            raise SmtpClientError("At least one of 'html' or 'text' must be provided")
        sender = from_email or self.config.from_email
        if not sender:
            raise SmtpClientError("No sender address: provide from_email or configure smtp.from_email")
        if is_dry_run():
            log_skipped_send("smtp", from_email=sender, to=to, cc=cc, bcc=bcc, subject=subject)
            return {"id": f"<{fake_provider_id('smtp')}>", "message": "Dry run: not sent"}
        msg = self.message(to, subject, sender, html=html, text=text, cc=cc, reply_to=reply_to)
        recipients = [a.strip() for part in (to, cc, bcc) if part for a in part.split(",") if a.strip()]
        try:
            await asyncio.to_thread(self._send, msg, sender, recipients)
        except smtplib.SMTPException as e:
            raise SmtpClientError(f"SMTP refused the message: {type(e).__name__}") from e
        except OSError as e:
            raise SmtpClientError(f"Network error contacting the SMTP server: {type(e).__name__}") from e
        logger.info(f"✅ SMTP email sent: {msg['Message-ID']}")
        return {"id": msg["Message-ID"], "message": "Sent"}

    def _send(self, msg: EmailMessage, sender: str, recipients: list) -> None:
        c = self.config
        with smtplib.SMTP(c.host, c.port, timeout=c.timeout) as smtp:
            if c.starttls:
                smtp.starttls(context=ssl.create_default_context())
            if c.username:
                smtp.login(c.username, c.password)
            smtp.send_message(msg, from_addr=sender, to_addrs=recipients)

    async def close(self):
        return None
