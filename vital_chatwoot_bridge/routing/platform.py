"""Platform routes (``deliver: platform``): an inbox's incoming messages go to vital-ai-api, not to an agent.

For an app whose AI agent talks with members on their own messaging apps (Celeste's WhatsApp, Telegram and email inboxes;
planning_vital_ai_api/14). vital-ai-api finds the member, picks the conversation, charges and runs the turn, and posts
the answer back through this bridge's ``/replies``; so here a message is only passed on:

    POST {platform.url}/v1/channels/inbound
    {inbox, transport, sender, sender_name, chatwoot: {account_id, conversation_id, message_id, contact_id}, text, subject,
     locale, attachments: [{type}]}

with the route file's ``agent_auth`` token (the bridge's client in the app's realm). The sender is how the channel knows
the person: the WhatsApp number in E.164 (``+`` and the ``waid``), the Telegram user id, or the email address. The locale
is the Telegram user's language when there is one, else the route's. Attachments go as their kinds only (``image``,
``audio``, ``file``, ...; Chatwoot's ``file_type``): Celeste reads text only for now, so vital-ai-api answers the words and
tells the member the rest didn't reach her (planning_vital_ai_api 14 §3a step 4). Their URLs are never passed on.

vital-ai-api handles each Chatwoot message once, so a retry is always safe. A 503 or no answer is retried with the
route's ``retries``; anything else it refuses (4xx) isn't. The outcome is reported like an agent's (``vital-ai-api`` as the
agent), so a failed one shows in the delivery reports and can be retried from there. Messages from these inboxes are
never debounced (each has its own Chatwoot id) and never copied to the message-event webhook.
"""

from __future__ import annotations

import asyncio
import logging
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


def inbound_body(route, event) -> Optional[Dict[str, Any]]:
    sender = sender_of(route.transport, event)
    if not sender:
        return None
    email_attrs = (event.content_attributes or {}).get("email") or {}
    subject = email_attrs.get("subject") if isinstance(email_attrs, dict) else None
    contact = (event.sender or {}).get("id")
    body = {"inbox": route.inbox_name or str(route.inbox_id), "transport": route.transport, "sender": sender,
            "chatwoot": {"account_id": route.account_id, "conversation_id": int(event.conversation.get("id")),
                         "message_id": int(event.id), "contact_id": int(contact) if contact is not None else None},
            "text": event.content or ""}
    if subject:
        body["subject"] = str(subject)[:300]
    locale = locale_of(route, event)
    if locale:
        body["locale"] = str(locale)[:20]
    kinds = [{"type": str(a.get("file_type") or "file")[:20]} for a in (event.attachments or []) if isinstance(a, dict)]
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
