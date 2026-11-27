"""Platform routes (``deliver: platform``): an inbox's incoming messages go to vital-ai-api, not to an agent.

For an app whose AI agent talks with members on their own messaging apps (Celeste's WhatsApp, Telegram and email inboxes;
planning_vital_ai_api/14). vital-ai-api finds the member, picks the conversation, charges and runs the turn, and posts
the answer back through this bridge's ``/replies``; so here a message is only passed on:

    POST {platform.url}/v1/channels/inbound
    {inbox, transport, sender, sender_name, chatwoot: {account_id, conversation_id, message_id, contact_id}, text, subject,
     locale, attachments: [{type}], email: {message_id, in_reply_to, copied, auth}}

with the route file's ``agent_auth`` token (the bridge's client in the app's realm). The sender is how the channel knows
the person: the WhatsApp number in E.164 (``+`` and the ``waid``), the Telegram user id, or the email address. The locale
is the Telegram user's language when there is one, else the route's. Attachments go as their kinds only (``image``,
``audio``, ``file``, ...; Chatwoot's ``file_type``): Celeste reads text only, so vital-ai-api answers the words and tells
the member the rest didn't reach her (planning_vital_ai_api 14 §3a step 4). A photo also has its Chatwoot ``url``, so
vital-ai-api can keep it for the conversation in the app; nothing else's URL is passed on.

Email (planning_vital_ai_api 16 §4-§6): the text is only the member's new words (the quoted history and a signature cut),
with the subject, the mail's Message-ID and In-Reply-To (so a reply to Celeste's own mail finds its conversation), and
whether anyone was on cc, and ``auth``: whether SPF or DKIM passed (``pass``/``fail``; absent when the Chatwoot doesn't
keep the headers). Mail from a machine (``noreply@``, ``mailer-daemon@``, ...) and list or bulk mail isn't passed on.

vital-ai-api handles each Chatwoot message once, so a retry is always safe. A 503 or no answer is retried with the
route's ``retries``; anything else it refuses (4xx) isn't. The outcome is reported like an agent's (``vital-ai-api`` as the
agent), so a failed one shows in the delivery reports and can be retried from there. Messages from these inboxes are
never debounced (each has its own Chatwoot id) and never copied to the message-event webhook.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict, Optional

import httpx

from vital_chatwoot_bridge.core.models import WebhookResponse
from vital_chatwoot_bridge.routing.agent_tokens import token_for
from vital_chatwoot_bridge.routing.deliveries import get_reporter

logger = logging.getLogger(__name__)

TIMEOUT_S = 30
_transport: Optional[httpx.AsyncBaseTransport] = None      # tests


def set_transport(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    global _transport
    _transport = transport


def _contact_source(conversation: dict) -> Optional[str]:
    ci = conversation.get("contact_inbox") or {}
    v = ci.get("source_id") if isinstance(ci, dict) else None
    return str(v) if v not in (None, "") else None


def sender_of(transport: str, event) -> Optional[str]:
    """How the channel knows the sender, as vital-ai-api's channel identities record it."""
    sender = event.sender or {}
    attrs = sender.get("additional_attributes") or {}
    source = _contact_source(event.conversation or {})
    if transport == "whatsapp":
        # WhatsApp's own inbox: the contact's source_id is the waid; an API inbox standing in for it (locally) has an id
        # of its own there, and the number on the contact
        for v in (source, sender.get("phone_number")):
            digits = (v or "").lstrip("+")
            if digits.isdigit():
                return f"+{digits}"
        return None
    if transport == "telegram":
        v = attrs.get("social_telegram_user_id") or source
        return str(v) if v not in (None, "") else None
    if transport == "email":
        v = (sender.get("email") or "").strip().lower()
        return v or None
    return source                                  # LINE, Messenger, Instagram: the channel's own id for the person


def locale_of(route, event) -> Optional[str]:
    attrs = (event.sender or {}).get("additional_attributes") or {}
    return attrs.get("language_code") or route.locale


#: senders that are machines, not people: never answered (Chatwoot itself already skips auto-replies and bounces by their
#: headers, but keeps no List-Id or Precedence header to check; planning_vital_ai_api 16 §5)
MACHINE_SENDERS = re.compile(r"^(no-?reply|do-?not-?reply|mailer-daemon|postmaster|bounces?|notifications?)([+._-].*)?@",
                             re.IGNORECASE)


def machine_sender(transport: str, sender: Optional[str]) -> bool:
    return transport == "email" and bool(sender) and bool(MACHINE_SENDERS.match(sender))


def _headers(event) -> Dict[str, str]:
    """The headers the fork keeps for judging the sender (vital-ai/chatwoot vital/mail-auth-headers): lower-cased names."""
    email = (event.content_attributes or {}).get("email") or {}
    h = email.get("headers") if isinstance(email, dict) else None
    return {str(k).lower(): str(v) for k, v in h.items()} if isinstance(h, dict) else {}


def list_mail(event) -> bool:
    """A mailing list or bulk mail (List-Id, Precedence: bulk/list/junk): never answered (16 §5)."""
    h = _headers(event)
    return bool(h.get("list-id")) or h.get("precedence", "").strip().lower() in ("bulk", "list", "junk")


_RESULT = re.compile(r"\b(spf|dkim)=(\w+)", re.IGNORECASE)


def mail_auth(event) -> Optional[str]:
    """``pass`` when SPF or DKIM passed as the receiving service checked them (Mailgun's headers, else
    Authentication-Results), ``fail`` when they were checked and neither passed, None when nothing says (a Chatwoot
    without the fork's change, or mail that didn't come through Mailgun)."""
    h = _headers(event)
    results = {k: v.strip().lower() for k, v in (("spf", h.get("x-mailgun-spf")), ("dkim", h.get("x-mailgun-dkim-check-result")))
               if v}
    if not results and h.get("authentication-results"):
        for kind, value in _RESULT.findall(h["authentication-results"]):
            results.setdefault(kind.lower(), value.lower())
    if not results:
        return None
    return "pass" if "pass" in results.values() else "fail"


def _email_text(email: dict, fallback: str) -> str:
    """Only the member's new words: Chatwoot's ``quoted`` version (EmailReplyTrimmer's output, the quoted history
    cut), from the text part, else the HTML part's; the message's content is the whole body, quotes and all (16 §4)."""
    for part in ("text_content", "html_content"):
        v = (email.get(part) or {}).get("quoted") if isinstance(email.get(part), dict) else None
        if isinstance(v, str) and v.strip():
            return strip_signature(v)
    return strip_signature(fallback)


def strip_signature(text: str) -> str:
    """The trimmer leaves a signature below "-- " (the standard delimiter) and the phones' "Sent from my ..." lines."""
    lines = text.replace("\r\n", "\n").split("\n")
    for i, line in enumerate(lines):
        if line.rstrip() == "--" and line.startswith("--"):
            lines = lines[:i]
            break
    while lines and (not lines[-1].strip() or SENT_FROM.match(lines[-1].strip())):
        lines.pop()
    return "\n".join(lines).strip()


SENT_FROM = re.compile(r"^(sent from my |get outlook for |enviado desde mi |enviado do meu |從我的 |从我的 )", re.IGNORECASE)


def inbound_body(route, event) -> Optional[Dict[str, Any]]:
    sender = sender_of(route.transport, event)
    if not sender:
        return None
    email_attrs = (event.content_attributes or {}).get("email") or {}
    email_attrs = email_attrs if isinstance(email_attrs, dict) else {}
    subject = email_attrs.get("subject")
    contact = (event.sender or {}).get("id")
    text = _email_text(email_attrs, event.content or "") if route.transport == "email" else (event.content or "")
    body = {"inbox": route.inbox_name or str(route.inbox_id), "transport": route.transport, "sender": sender,
            "chatwoot": {"account_id": route.account_id, "conversation_id": int(event.conversation.get("id")),
                         "message_id": int(event.id), "contact_id": int(contact) if contact is not None else None},
            "text": text}
    if subject:
        body["subject"] = str(subject)[:300]
    if route.transport == "email":
        email = {"message_id": email_attrs.get("message_id"), "in_reply_to": email_attrs.get("in_reply_to"),
                 "copied": bool(email_attrs.get("cc")),            # Celeste answers the member only (16 §6)
                 "auth": mail_auth(event)}                          # SPF/DKIM: a failed check is an unknown sender (§5)
        body["email"] = {k: (str(v)[:998] if isinstance(v, str) else v) for k, v in email.items() if v not in (None, "")}
    locale = locale_of(route, event)
    if locale:
        body["locale"] = str(locale)[:20]
    kinds = [{"type": str(a.get("file_type") or "file")[:20],
              # a photo's Chatwoot address, for vital-ai-api to keep it for the app (it fetches only from Chatwoot)
              **({"url": str(a["data_url"])[:2000]} if a.get("file_type") == "image" and a.get("data_url") else {})}
             for a in (event.attachments or []) if isinstance(a, dict)]
    if kinds:
        body["attachments"] = kinds[:20]
    name = (event.sender or {}).get("name")
    if name and str(name).strip():
        body["sender_name"] = str(name).strip()[:200]     # Telegram: shown to the member to confirm ("Is this you?")
    return body


async def deliver_to_platform(route, event) -> Dict[str, Any]:
    reporter = get_reporter()
    conversation_id, message_id = event.conversation.get("id"), event.id

    async def report(status: str, attempts: int, error: Optional[str] = None) -> None:
        await reporter.report(app=route.app, account_id=route.account_id, inbox_id=route.inbox_id,
                              conversation_id=conversation_id, message_id=message_id, agent_id=route.agent_id,
                              status=status, attempts=attempts, error=error)

    if machine_sender(route.transport, sender_of(route.transport, event)) or (route.transport == "email" and list_mail(event)):
        logger.info(f"🛰️  PLATFORM: message {message_id} is from a machine sender; not passed on")
        return WebhookResponse(status="ignored", message="machine sender").model_dump()
    body = inbound_body(route, event)
    if body is None:
        logger.warning(f"🛰️  PLATFORM: message {message_id} in inbox {route.inbox_id} has no {route.transport} sender id")
        await report("failed", 0, f"no {route.transport} sender id")
        return WebhookResponse(status="error", message="no sender id for this channel").model_dump()
    url = f"{route.platform_url}/v1/channels/inbound"
    attempts, error = 0, None
    for attempt in range(route.retries + 1):
        attempts = attempt + 1
        try:
            token = await token_for(route.agent_auth)
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=_transport) as http:
                r = await http.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
        except Exception as e:  # noqa: BLE001 - no token or no answer: tried again, then reported
            error = f"{type(e).__name__}: {e}"
        else:
            if r.status_code == 200:
                out = r.json()
                reporter.agent_result(route.agent_id, url, ok=True)
                await report("delivered", attempts)
                logger.info(f"🛰️  PLATFORM: message {message_id} -> {out.get('outcome')}"
                            f"{' (duplicate)' if out.get('duplicate') else ''}")
                return WebhookResponse(status="processed", message=f"platform: {out.get('outcome')}",
                                       data={"outcome": out.get("outcome"), "duplicate": out.get("duplicate")}).model_dump()
            error = f"HTTP {r.status_code}: {r.text[:300]}"
            if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
                reporter.agent_result(route.agent_id, url, ok=False, error=error)
                break                                # refused: trying again gives the same answer
        reporter.agent_result(route.agent_id, url, ok=False, error=error)
        logger.warning(f"🛰️  PLATFORM: attempt {attempts} of {route.retries + 1} for message {message_id} failed: {error}")
        if attempt < route.retries:
            await asyncio.sleep(min(2 ** attempt, 10))
    await report("failed", attempts, error)
    return WebhookResponse(status="error", message="vital-ai-api didn't take the message").model_dump()
