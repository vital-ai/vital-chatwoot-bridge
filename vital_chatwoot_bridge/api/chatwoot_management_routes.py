"""
Chatwoot Management API endpoints.
Proxies authenticated requests to the Chatwoot Application API.
"""

import asyncio
import base64
import logging
import re
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status

from vital_chatwoot_bridge.core.config import get_settings
from vital_chatwoot_bridge.core.auth_models import AuthenticatedUser
from vital_chatwoot_bridge.utils.jwt_verify import get_current_user
from vital_chatwoot_bridge.chatwoot.api_client import get_chatwoot_client, ChatwootAPIError
from vital_chatwoot_bridge.chatwoot.models import ChatwootAttachment
from vital_chatwoot_bridge.chatwoot.management_models import (
    PaginatedResponse, PaginationMeta, SingleResponse, ErrorResponse,
    CreateContactRequest, UpdateContactRequest, MergeContactsRequest,
    CreateConversationRequest, UpdateConversationRequest, PostMessageRequest,
    PostMessageContact, AttachmentInput,
)
from vital_chatwoot_bridge.email.models import SendTemplatedEmailRequest
from vital_chatwoot_bridge.email.renderer import get_renderer
from vital_chatwoot_bridge.chatwoot.communication_models import (
    CommunicationSender, CommunicationMessage, CommunicationConversation,
    CommunicationContact, CommunicationSummary, CommunicationsResponse,
    CommunicationAttachment,
)
from vital_chatwoot_bridge.services.inbox_cache import get_inbox_cache
from vital_chatwoot_bridge.services.message_webhook import fire_message_event

logger = logging.getLogger(__name__)

# The account of the request being served, set by account_scope for every route below.
_current_account: ContextVar[Optional[int]] = ContextVar("chatwoot_account", default=None)

PREFIX = "/api/v1/chatwoot"
ACCOUNT_PREFIX = "/api/v1/chatwoot/accounts/{account_id}"


async def account_scope(request: Request) -> int:
    """Which Chatwoot account a management call is for.

    The router is mounted twice: at PREFIX (no account in the path) and at ACCOUNT_PREFIX.
    - single mode: the configured account; an account in the path must be that one.
    - multi mode: the account must be in the path, and must be one the routes name. The paths without it answer 400,
      so nothing falls back to a default account.
    """
    from vital_chatwoot_bridge.routing.routes import get_route_table
    settings = get_settings()
    raw = request.path_params.get("account_id")
    if raw is None:
        if settings.chatwoot_account_mode == "multi":
            raise HTTPException(status_code=400, detail=f"account required: use {ACCOUNT_PREFIX}/...")
        account = int(settings.chatwoot_account_id)
    else:
        if not str(raw).isdigit():
            raise HTTPException(status_code=404, detail="unknown account")
        account = int(raw)
        if account not in get_route_table().accounts():
            raise HTTPException(status_code=404, detail="unknown account")
    _current_account.set(account)
    return account


router = APIRouter(tags=["Chatwoot Management"], dependencies=[Depends(account_scope)])


def _account_id() -> int:
    """The Chatwoot account of the current request (see account_scope)."""
    current = _current_account.get()
    return current if current is not None else int(get_settings().chatwoot_account_id)


async def _resolve_attachments(
    inputs: List[AttachmentInput],
) -> List[ChatwootAttachment]:
    """Convert AttachmentInput items to ChatwootAttachment with file bytes."""
    results: List[ChatwootAttachment] = []
    for inp in inputs:
        if inp.data:
            try:
                file_bytes = base64.b64decode(inp.data)
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Invalid base64 in attachment '{inp.filename}': {exc}",
                )
            results.append(ChatwootAttachment(
                filename=inp.filename,
                content_type=inp.content_type,
                file_bytes=file_bytes,
            ))
        elif inp.url:
            try:
                async with httpx.AsyncClient(timeout=30.0) as http:
                    resp = await http.get(inp.url)
                    resp.raise_for_status()
                    file_bytes = resp.content
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Failed to fetch attachment '{inp.filename}' from URL: {exc}",
                )
            results.append(ChatwootAttachment(
                filename=inp.filename,
                content_type=inp.content_type,
                file_bytes=file_bytes,
            ))
    return results


def _handle_api_error(e: ChatwootAPIError) -> HTTPException:
    """Convert ChatwootAPIError to HTTPException."""
    sc = e.status_code or 502
    logger.error(f"Chatwoot API error: HTTP {sc} — {e}")
    if e.response_data:
        logger.error(f"Chatwoot API response body: {e.response_data}")
    return HTTPException(status_code=sc, detail=str(e))


# ── Contacts ─────────────────────────────────────────────────────────

@router.get("/contacts", response_model=PaginatedResponse)
async def list_contacts(
    page: int = 1,
    sort: Optional[str] = None,
    email: Optional[str] = None,
    vital_member_id: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List contacts (paginated). With ``email`` or ``vital_member_id`` (a contact custom attribute), only the contacts
    that match it exactly, through Chatwoot's contact filter."""
    try:
        client = await get_chatwoot_client()
        if email or vital_member_id:
            key, value = ("email", email.strip().lower()) if email else ("vital_member_id", vital_member_id)
            data = await client.filter_contacts(_account_id(), key, value, page=page)
        else:
            data = await client.list_contacts(_account_id(), page=page, sort=sort)
        payload = data.get("payload", [])
        meta_raw = data.get("meta", {})
        return PaginatedResponse(
            data=payload,
            meta=PaginationMeta(
                page=page,
                total_count=meta_raw.get("count"),
                total_pages=meta_raw.get("all_count"),
            ),
        )
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/contacts/search", response_model=PaginatedResponse)
async def search_contacts(
    q: str,
    page: int = 1,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Search contacts by name, email, or phone."""
    try:
        client = await get_chatwoot_client()
        data = await client.search_contacts(_account_id(), q=q, page=page)
        payload = data.get("payload", [])
        meta_raw = data.get("meta", {})
        return PaginatedResponse(
            data=payload,
            meta=PaginationMeta(
                page=page,
                total_count=meta_raw.get("count"),
                total_pages=meta_raw.get("all_count"),
            ),
        )
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/contacts/count", response_model=SingleResponse)
async def contact_count(
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get total contact count."""
    try:
        client = await get_chatwoot_client()
        data = await client.list_contacts(_account_id(), page=1)
        meta_raw = data.get("meta", {})
        return SingleResponse(data={
            "count": meta_raw.get("count", 0),
            "all_count": meta_raw.get("all_count", 0),
        })
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/contacts/merge", response_model=SingleResponse)
async def merge_contacts(
    body: MergeContactsRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Merge two contacts. The mergee is merged into the base contact."""
    try:
        client = await get_chatwoot_client()
        data = await client.merge_contacts_raw(
            _account_id(), body.base_contact_id, body.mergee_contact_id
        )
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/contacts/{contact_id}", response_model=SingleResponse)
async def get_contact(
    contact_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get contact details."""
    try:
        client = await get_chatwoot_client()
        data = await client.get_contact(_account_id(), contact_id)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/contacts/{contact_id}/conversations", response_model=PaginatedResponse)
async def get_contact_conversations(
    contact_id: int,
    page: int = 1,
    inbox_id: Optional[int] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List conversations for a contact. Optionally filter by inbox_id."""
    try:
        client = await get_chatwoot_client()
        data = await client.get_contact_conversations(_account_id(), contact_id, page=page)
        payload = data.get("payload", [])
        if inbox_id is not None:
            payload = [c for c in payload if c.get("inbox_id") == inbox_id]
        return PaginatedResponse(
            data=payload,
            meta=PaginationMeta(page=page),
        )
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.delete("/contacts/{contact_id}", response_model=SingleResponse)
async def delete_contact(
    contact_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Delete a contact."""
    try:
        client = await get_chatwoot_client()
        data = await client.delete_contact_raw(_account_id(), contact_id)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/contacts", response_model=SingleResponse, status_code=201)
async def create_contact(
    body: CreateContactRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Create a new contact."""
    try:
        client = await get_chatwoot_client()
        payload = {"name": body.name}
        if body.email:
            payload["email"] = body.email
        if body.phone_number:
            payload["phone_number"] = body.phone_number
        if body.identifier:
            payload["identifier"] = body.identifier
        if body.inbox_id:
            payload["inbox_id"] = body.inbox_id
        if body.custom_attributes:
            payload["custom_attributes"] = body.custom_attributes
        data = await client.create_contact_raw(_account_id(), payload)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/contacts/{contact_id}", response_model=SingleResponse)
async def update_contact(
    contact_id: int,
    body: UpdateContactRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Update an existing contact."""
    try:
        client = await get_chatwoot_client()
        payload = {}
        if body.name is not None:
            payload["name"] = body.name
        if body.email is not None:
            payload["email"] = body.email
        if body.phone_number is not None:
            payload["phone_number"] = body.phone_number
        if body.identifier is not None:
            payload["identifier"] = body.identifier
        if body.custom_attributes is not None:
            payload["custom_attributes"] = body.custom_attributes
        if not payload:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No fields to update",
            )
        data = await client.update_contact_raw(_account_id(), contact_id, payload)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


# ── Conversations ────────────────────────────────────────────────────

@router.get("/conversations", response_model=PaginatedResponse)
async def list_conversations(
    page: int = 1,
    status: Optional[str] = None,
    assignee_type: Optional[str] = None,
    inbox_id: Optional[int] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List conversations (paginated, filterable by status)."""
    try:
        client = await get_chatwoot_client()
        data = await client.list_conversations_raw(
            _account_id(), page=page, status=status, assignee_type=assignee_type,
            inbox_id=inbox_id
        )
        conv_data = data.get("data", {})
        payload = conv_data.get("payload", [])
        meta_raw = conv_data.get("meta", {})
        return PaginatedResponse(
            data=payload,
            meta=PaginationMeta(
                page=page,
                total_count=meta_raw.get("all_count"),
            ),
        )
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/conversations/count", response_model=SingleResponse)
async def conversation_count(
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get conversation counts by status."""
    try:
        client = await get_chatwoot_client()
        counts = await client.get_conversation_counts_raw(_account_id())
        return SingleResponse(data=counts)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/conversations/{conversation_id}", response_model=SingleResponse)
async def get_conversation(
    conversation_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get conversation details."""
    try:
        client = await get_chatwoot_client()
        data = await client.get_conversation_raw(_account_id(), conversation_id)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.delete("/conversations/{conversation_id}", response_model=SingleResponse)
async def delete_conversation(
    conversation_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Delete a conversation."""
    try:
        client = await get_chatwoot_client()
        data = await client.delete_conversation_raw(_account_id(), conversation_id)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/conversations/{conversation_id}", response_model=SingleResponse)
async def update_conversation(
    conversation_id: int,
    body: UpdateConversationRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Update a conversation (status, assignee, etc.)."""
    try:
        client = await get_chatwoot_client()
        payload = {}
        if body.status is not None:
            payload["status"] = body.status
        if body.assignee_id is not None:
            payload["assignee_id"] = body.assignee_id
        if body.team_id is not None:
            payload["team_id"] = body.team_id
        if body.label is not None:
            payload["label"] = body.label
        if body.custom_attributes is not None:
            payload["custom_attributes"] = body.custom_attributes
        if not payload:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="No fields to update",
            )
        data = await client.update_conversation_raw(_account_id(), conversation_id, payload)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/conversations", response_model=SingleResponse, status_code=201)
async def create_conversation(
    body: CreateConversationRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Create a new conversation."""
    try:
        client = await get_chatwoot_client()
        payload = {
            "inbox_id": body.inbox_id,
            "contact_id": body.contact_id,
        }
        if body.source_id:
            payload["source_id"] = body.source_id
        if body.custom_attributes:
            payload["custom_attributes"] = body.custom_attributes
        data = await client.create_conversation_raw(_account_id(), payload)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


# ── Messages ─────────────────────────────────────────────────────────

@router.get("/conversations/{conversation_id}/messages", response_model=SingleResponse)
async def list_messages(
    conversation_id: int,
    before: Optional[int] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List messages for a conversation."""
    try:
        client = await get_chatwoot_client()
        data = await client.get_conversation_messages_raw(_account_id(), conversation_id, before=before)
        return SingleResponse(data=data.get("payload", []))
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.delete(
    "/conversations/{conversation_id}/messages/{message_id}",
    response_model=SingleResponse,
)
async def delete_message(
    conversation_id: int,
    message_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Delete a message."""
    try:
        client = await get_chatwoot_client()
        data = await client.delete_message_raw(_account_id(), conversation_id, message_id)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get(
    "/conversations/{conversation_id}/messages/{message_id}",
    response_model=SingleResponse,
)
async def get_message(
    conversation_id: int,
    message_id: int,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get a single message with delivery status."""
    try:
        client = await get_chatwoot_client()
        data = await client.get_message(_account_id(), conversation_id, message_id)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/messages", response_model=SingleResponse, status_code=201)
async def post_message(
    body: PostMessageRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Post a message (inbound or outbound) to any inbox.
    Auto-resolves contact and conversation.
    """
    # Validate direction
    if body.direction not in ("inbound", "outbound"):
        detail = "direction must be 'inbound' or 'outbound'"
        logger.warning(f"POST /messages 422: {detail} (got '{body.direction}')")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=detail,
        )

    # Validate conversation_mode
    if body.conversation_mode not in ("reuse_newest", "create_new"):
        detail = "conversation_mode must be 'reuse_newest' or 'create_new'"
        logger.warning(f"POST /messages 422: {detail} (got '{body.conversation_mode}')")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=detail,
        )

    # Validate content_mode
    valid_modes = ("text", "markdown", "html", "template", "gmail_template", "zoom_sms")
    if body.content_mode not in valid_modes:
        detail = f"content_mode must be one of {valid_modes}"
        logger.warning(f"POST /messages 422: {detail} (got '{body.content_mode}')")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=detail,
        )

    if body.content_mode in ("template", "gmail_template") and not body.template_name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"template_name is required when content_mode='{body.content_mode}'",
        )

    if body.content_mode in ("html", "template"):
        from vital_chatwoot_bridge.core.config import get_settings as _get_settings
        _settings = _get_settings()
        if not _settings.mailgun:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Mailgun is not configured; html/template content_mode requires Mailgun",
            )

    if body.content_mode == "gmail_template":
        from vital_chatwoot_bridge.core.config import get_settings as _get_settings
        _settings = _get_settings()
        if not _settings.google:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Google/Gmail is not configured; gmail_template content_mode requires Google config",
            )
        if not body.gmail_sender:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="gmail_sender is required when content_mode='gmail_template'",
            )
        if (body.enable_open_tracking or body.enable_click_tracking) and body.content_mode != "gmail_template":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="enable_open_tracking / enable_click_tracking only valid with content_mode='gmail_template'",
            )
        if body.enable_click_tracking and not body.cta_url:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="cta_url is required when enable_click_tracking=True",
            )
        if body.enable_open_tracking and not _settings.google.tracking.pixel_url:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Open tracking requested but tracking.pixel_url is not configured",
            )
        if body.enable_click_tracking and not _settings.google.tracking.click_url:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Click tracking requested but tracking.click_url is not configured",
            )

    if body.content_mode == "zoom_sms":
        from vital_chatwoot_bridge.core.config import get_settings as _get_settings
        _settings = _get_settings()
        if not _settings.zoom:
            raise HTTPException(
                status_code=status.HTTP_501_NOT_IMPLEMENTED,
                detail="Zoom Phone SMS is not configured; zoom_sms content_mode requires Zoom config",
            )
        if not body.zoom_account:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="zoom_account is required when content_mode='zoom_sms'",
            )
        if body.zoom_account not in _settings.zoom.accounts:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Zoom account '{body.zoom_account}' not found in configuration",
            )

    # suppress_delivery only valid for outbound
    if body.suppress_delivery and body.direction != "outbound":
        detail = "suppress_delivery is only valid for outbound messages"
        logger.warning(f"POST /messages 422: {detail}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=detail,
        )

    # Dry-run: record every outbound message as a private note
    if body.direction == "outbound" and get_settings().dry_run:
        body.suppress_delivery = True

    try:
        logger.info(
            f"POST /messages request: direction={body.direction}, inbox_id={body.inbox_id}, "
            f"contact={{identifier={body.contact.identifier!r}, name={body.contact.name!r}, "
            f"email={body.contact.email!r}, phone_number={body.contact.phone_number!r}}}, "
            f"conversation_id={body.conversation_id}, conversation_mode={body.conversation_mode}"
        )

        client = await get_chatwoot_client()
        account_id = _account_id()

        inbox_id = body.inbox_id

        # Step 1: Find or create contact
        contact = await _resolve_contact(client, account_id, inbox_id, body.contact)

        contact_id = contact.get("id")
        if not contact_id:
            # Contact nested in payload
            contact_id = contact.get("payload", {}).get("contact", {}).get("id")
        if not contact_id:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to resolve contact ID",
            )

        # Step 2: Find or create conversation
        contact_phone = contact.get("phone_number") or _normalize_phone(body.contact.identifier) or None
        conversation_id = body.conversation_id
        if not conversation_id:
            conversation_id = await _resolve_conversation(
                client, account_id, inbox_id, contact_id, body.conversation_mode,
                source_id=contact_phone,
                subject=body.subject if body.direction == "inbound" else None,
            )

        # -----------------------------------------------------------------
        # Step 3: html / template mode → send via Mailgun, record in Chatwoot
        # -----------------------------------------------------------------
        if body.content_mode in ("html", "template"):
            from vital_chatwoot_bridge.core.config import get_settings as _gs
            from vital_chatwoot_bridge.integrations.mailgun_client import MailgunClient, MailgunClientError
            from vital_chatwoot_bridge.email.renderer import get_renderer, EmailTemplateRenderer

            _cfg = _gs()
            recipient_email = body.to_emails or body.contact.email or body.contact.identifier
            subject = body.subject or ""

            # Resolve HTML content
            if body.content_mode == "template":
                renderer = get_renderer()
                if not renderer:
                    raise HTTPException(status_code=501, detail="Email template renderer is not initialized")
                if body.template_name not in renderer.template_names:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Unknown template: {body.template_name}. Available: {renderer.template_names}",
                    )
                tpl_vars = dict(body.template_vars or {})
                html_content = renderer.render(body.template_name, tpl_vars)
                if not subject:
                    subject = renderer.render_subject(body.template_name, tpl_vars)
            else:
                # html mode — message.content IS the raw HTML
                html_content = body.message.content
                # Wrap bare HTML in a proper document if missing <html> tag
                if "<html" not in html_content.lower():
                    html_content = (
                        "<!DOCTYPE html>\n"
                        '<html lang="en">\n<head>\n'
                        '<meta charset="utf-8">\n'
                        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
                        "</head>\n<body>\n"
                        f"{html_content}\n"
                        "</body>\n</html>"
                    )

            # Send via Mailgun
            mg_client = MailgunClient(_cfg.mailgun)
            try:
                mg_result = await mg_client.send_email(
                    to=recipient_email,
                    subject=subject,
                    html=html_content,
                    from_email=body.from_email,
                    cc=body.cc_emails,
                    bcc=body.bcc_emails,
                )
            except MailgunClientError as mge:
                logger.error(f"❌ Mailgun send failed in POST /messages: {mge}")
                raise HTTPException(
                    status_code=mge.status_code or 502,
                    detail=f"Mailgun send failed: {mge}",
                )
            finally:
                await mg_client.close()

            # Record in Chatwoot as a private outgoing note.
            # - Can't use "incoming" on non-API inboxes (Chatwoot rejects it)
            # - Can't use public "outgoing" because Chatwoot would dispatch a
            #   duplicate email through its own SMTP with mangled HTML
            # - Private note is visible to agents and won't trigger delivery
            mailgun_id = mg_result.get("id", "")
            body_content = EmailTemplateRenderer.extract_body_content(html_content)
            record_content = (
                f"📧 **Email sent via Mailgun**\n\n"
                f"**To:** {recipient_email}\n"
                f"**Subject:** {subject}\n"
                f"**Mailgun ID:** {mailgun_id}\n\n"
                f"---\n\n"
                f"{body_content}"
            )
            record_payload = {
                "content": record_content,
                "content_type": "input_email",
                "message_type": "outgoing",
                "private": True,
                "content_attributes": {"mailgun_sent": True, "mailgun_id": mailgun_id},
            }

            result = await client.send_message_raw(
                account_id, conversation_id, record_payload
            )

            # Fire message event webhook (S3: Mailgun outbound)
            await fire_message_event(
                direction="outbound",
                channel="email",
                delivery_method="mailgun",
                contact={
                    "identifier": recipient_email,
                    "name": body.contact.name,
                    "email": recipient_email,
                    "phone_number": body.contact.phone_number,
                },
                message={"content": body.message.content, "subject": subject, "content_mode": body.content_mode},
                metadata={
                    "source": "management_api",
                    "inbox_id": str(inbox_id),
                    "conversation_id": str(conversation_id),
                    "sender_type": "agent",
                },
                delivery={"status": "sent", "provider_id": mailgun_id},
            )

            return SingleResponse(
                data={
                    "contact_id": contact_id,
                    "conversation_id": conversation_id,
                    "message": result,
                    "mailgun": mg_result,
                }
            )

        # -----------------------------------------------------------------
        # Step 3b: gmail_template → render, inject tracking, send via Gmail,
        #          record in Chatwoot as private outgoing note
        # -----------------------------------------------------------------
        if body.content_mode == "gmail_template":
            import uuid
            from urllib.parse import quote as _url_quote
            from vital_chatwoot_bridge.core.config import get_settings as _gs
            from vital_chatwoot_bridge.integrations.gmail_client import GmailClient, GmailClientError
            from vital_chatwoot_bridge.email.renderer import get_renderer, EmailTemplateRenderer

            _cfg = _gs()
            recipient_email = body.to_emails or body.contact.email or body.contact.identifier

            # Render template
            renderer = get_renderer()
            if not renderer:
                raise HTTPException(status_code=501, detail="Email template renderer is not initialized")
            if body.template_name not in renderer.template_names:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unknown template: {body.template_name}. Available: {renderer.template_names}",
                )

            tpl_vars = dict(body.template_vars or {})

            # CTA: caller specifies destination via body.cta_url
            # Body text may contain {cta} placeholder, replaced with the link
            original_cta = body.cta_url or ""
            tracking_msg_id = str(uuid.uuid4())
            tracking = _cfg.google.tracking
            campaign = body.campaign or tracking.default_campaign or ""
            lead = body.lead_id or ""

            if original_cta:
                if body.enable_click_tracking and tracking.click_url:
                    link_url = (
                        f"{tracking.click_url}"
                        f"?m={tracking_msg_id}&c={campaign}&l={lead}"
                        f"&e=cta_click&url={_url_quote(original_cta)}"
                    )
                else:
                    link_url = original_cta
                # Replace {{CTA}}link text{{/CTA}} in body_text with <a> tag
                if "body_text" in tpl_vars:
                    def _cta_replace(m):
                        return f'<a href="{link_url}" style="color: #1a73e8; text-decoration: underline;">{m.group(1)}</a>'
                    tpl_vars["body_text"] = re.sub(
                        r"\{\{CTA\}\}(.+?)\{\{/CTA\}\}", _cta_replace, tpl_vars["body_text"]
                    )
                # Set cta_url for templates with a dedicated CTA section
                tpl_vars["cta_url"] = link_url

            html_content = renderer.render(body.template_name, tpl_vars)
            subject = renderer.render_subject(body.template_name, tpl_vars)

            # Post-render: inject open-tracking pixel
            if body.enable_open_tracking and tracking.pixel_url:
                pixel_tag = (
                    f'<img src="{tracking.pixel_url}'
                    f"?m={tracking_msg_id}&c={campaign}&l={lead}&e=open"
                    f'" width="1" height="1" style="display:none" alt="" />'
                )
                html_content = html_content.replace("<!-- TRACKING_PIXEL -->", pixel_tag)

            # Send via Gmail
            gmail_client = GmailClient(_cfg.google)
            try:
                gmail_result = await gmail_client.send_email(
                    sender_email=body.gmail_sender,
                    to=recipient_email,
                    subject=subject,
                    html=html_content,
                    cc=body.cc_emails,
                    bcc=body.bcc_emails,
                )
            except GmailClientError as ge:
                logger.error(f"❌ Gmail send failed in POST /messages: {ge}")
                raise HTTPException(
                    status_code=ge.status_code or 502,
                    detail=f"Gmail send failed: {ge}",
                )
            finally:
                await gmail_client.close()

            # Record in Chatwoot as private outgoing note
            gmail_id = gmail_result.get("id", "")
            gmail_thread_id = gmail_result.get("threadId", "")
            body_content = EmailTemplateRenderer.extract_body_content(html_content)
            cta_line = f"**CTA:** [{original_cta}]({original_cta})\n" if original_cta else ""
            record_content = (
                f"📧 **Email sent via Gmail**\n\n"
                f"**From:** {body.gmail_sender}\n"
                f"**To:** {recipient_email}\n"
                f"**Subject:** {subject}\n"
                f"{cta_line}"
                f"**Gmail Message ID:** {gmail_id}\n"
                f"**Thread ID:** {gmail_thread_id}\n\n"
                f"---\n\n"
                f"{body_content}"
            )
            record_payload = {
                "content": record_content,
                "content_type": "input_email",
                "message_type": "outgoing",
                "private": True,
                "content_attributes": {
                    "gmail_sent": True,
                    "gmail_id": gmail_id,
                    "gmail_thread_id": gmail_thread_id,
                },
            }

            result = await client.send_message_raw(
                account_id, conversation_id, record_payload
            )

            # Fire message event webhook (S2: Gmail outbound)
            await fire_message_event(
                direction="outbound",
                channel="email",
                delivery_method="gmail",
                contact={
                    "identifier": recipient_email,
                    "name": body.contact.name,
                    "email": recipient_email,
                    "phone_number": body.contact.phone_number,
                },
                message={"content": body.message.content, "subject": subject, "content_mode": "gmail_template"},
                metadata={
                    "source": "management_api",
                    "inbox_id": str(inbox_id),
                    "conversation_id": str(conversation_id),
                    "sender_type": "agent",
                    "agent_name": body.gmail_sender,
                },
                delivery={"status": "sent", "provider_id": gmail_id},
            )

            return SingleResponse(
                data={
                    "contact_id": contact_id,
                    "conversation_id": conversation_id,
                    "message": result,
                    "gmail": gmail_result,
                    "tracking_msg_id": tracking_msg_id,
                }
            )

        # -----------------------------------------------------------------
        # Step 3d: zoom_sms → send via Zoom Phone, record in Chatwoot
        # -----------------------------------------------------------------
        if body.content_mode == "zoom_sms":
            from vital_chatwoot_bridge.core.config import get_settings as _gs
            from vital_chatwoot_bridge.integrations.zoom_sms_client import ZoomSmsClient, ZoomSmsError
            from vital_chatwoot_bridge.zoom.oauth import ZoomOAuthManager
            from vital_chatwoot_bridge.zoom.token_store import ZoomTokenStore

            _cfg = _gs()
            recipient_phone = body.contact.phone_number or body.contact.identifier
            if not recipient_phone:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="contact.phone_number or contact.identifier is required for zoom_sms",
                )

            token_store = ZoomTokenStore(
                _cfg.zoom.token_storage,
                region=_cfg.aws_region,
            )
            oauth_manager = ZoomOAuthManager(_cfg.zoom, token_store)
            zoom_client = ZoomSmsClient(_cfg.zoom, oauth_manager)

            try:
                zoom_result = await zoom_client.send_sms(
                    account_name=body.zoom_account,
                    to=recipient_phone,
                    message=body.message.content,
                )
            except ZoomSmsError as ze:
                logger.error(f"❌ Zoom SMS send failed in POST /messages: {ze}")
                raise HTTPException(
                    status_code=ze.status_code or 502,
                    detail=f"Zoom SMS send failed: {ze}",
                )
            finally:
                await zoom_client.close()
                await oauth_manager.close()

            # Record in Chatwoot as private outgoing note
            zoom_account = _cfg.zoom.accounts[body.zoom_account]
            record_content = (
                f"\U0001f4f1 **SMS sent via Zoom Phone**\n\n"
                f"**From:** {zoom_account.phone_number} ({zoom_account.display_name})\n"
                f"**To:** {recipient_phone}\n"
                f"**Message ID:** {zoom_result.message_id}\n\n"
                f"---\n\n"
                f"{body.message.content}"
            )
            record_payload = {
                "content": record_content,
                "message_type": "outgoing",
                "private": True,
                "content_attributes": {
                    "zoom_sms_sent": True,
                    "zoom_message_id": zoom_result.message_id,
                    "zoom_session_id": zoom_result.session_id,
                },
            }

            result = await client.send_message_raw(
                account_id, conversation_id, record_payload
            )

            # Fire message event webhook (S4: Zoom SMS outbound)
            await fire_message_event(
                direction="outbound",
                channel="sms",
                delivery_method="zoom_sms",
                contact={
                    "identifier": recipient_phone,
                    "name": body.contact.name,
                    "phone_number": recipient_phone,
                },
                message={"content": body.message.content},
                metadata={
                    "source": "management_api",
                    "inbox_id": str(inbox_id),
                    "conversation_id": str(conversation_id),
                    "sender_type": "agent",
                },
                delivery={"status": "sent", "provider_id": zoom_result.message_id},
            )

            return SingleResponse(
                data={
                    "contact_id": contact_id,
                    "conversation_id": conversation_id,
                    "message": result,
                    "zoom_sms": zoom_result.model_dump(),
                }
            )

        # -----------------------------------------------------------------
        # Step 3c (text / markdown): Build and send via Chatwoot as before
        # -----------------------------------------------------------------

        # URL shortening for outbound SMS
        content = body.message.content
        if body.direction == "outbound" and not body.suppress_delivery:
            from vital_chatwoot_bridge.core.config import get_settings as _get_settings
            _cfg = _get_settings()
            if (_cfg.url_shortener
                    and _cfg.url_shortener.enabled
                    and (not _cfg.url_shortener.sms_only
                         or str(inbox_id) in _cfg.url_shortener.sms_inbox_ids)):
                from vital_chatwoot_bridge.integrations.url_shortener import get_shortener
                shortener = get_shortener()
                if shortener:
                    content = await shortener.shorten_urls_in_text(content)

        msg_payload = {
            "content": content,
            "content_type": body.message.content_type,
            "private": False,
        }

        if body.direction == "inbound":
            msg_payload["message_type"] = "incoming"
        elif body.suppress_delivery:
            # Log only: use private note with marker
            msg_payload["message_type"] = "outgoing"
            msg_payload["private"] = True
            msg_payload["content_attributes"] = {"logged_outbound": True}
        else:
            msg_payload["message_type"] = "outgoing"

        # Merge caller-supplied content_attributes
        if body.content_attributes:
            # email_html_content must be a top-level Chatwoot API param
            # (MessageBuilder checks @params[:email_html_content] to bypass markdown)
            email_html = body.content_attributes.pop("email_html_content", None)
            if email_html:
                msg_payload["email_html_content"] = email_html
            if body.content_attributes:
                existing = msg_payload.get("content_attributes", {})
                existing.update(body.content_attributes)
                msg_payload["content_attributes"] = existing

        # Email-specific top-level params
        if body.subject:
            msg_payload["subject"] = body.subject
        if body.to_emails:
            msg_payload["to_emails"] = body.to_emails
        if body.cc_emails:
            msg_payload["cc_emails"] = body.cc_emails
        if body.bcc_emails:
            msg_payload["bcc_emails"] = body.bcc_emails

        # Resolve attachments (base64 decode or URL fetch)
        attachments = None
        if body.attachments:
            attachments = await _resolve_attachments(body.attachments)

        result = await client.send_message_raw(
            account_id, conversation_id, msg_payload, attachments=attachments
        )

        # Fire message event webhook (S1/R5: text/markdown via Chatwoot)
        _suppressed = body.suppress_delivery
        _mapping = get_settings().get_inbox_mapping(str(inbox_id))
        if _mapping and _mapping.from_phone:
            _channel = "sms"
        elif _mapping and _mapping.from_email:
            _channel = "email"
        else:
            _channel = "web"
        await fire_message_event(
            direction=body.direction,
            channel=_channel,
            delivery_method="chatwoot",
            contact={
                "identifier": body.contact.identifier,
                "name": body.contact.name,
                "email": body.contact.email,
                "phone_number": body.contact.phone_number,
            },
            message={"content": content, "content_mode": body.content_mode},
            metadata={
                "source": "management_api",
                "inbox_id": str(inbox_id),
                "conversation_id": str(conversation_id),
                "sender_type": "agent" if body.direction == "outbound" else "contact",
            },
            delivery={
                "status": "suppressed" if _suppressed else ("sent" if body.direction == "outbound" else "received"),
                "suppressed": _suppressed,
            },
        )

        return SingleResponse(
            data={
                "contact_id": contact_id,
                "conversation_id": conversation_id,
                "message": result,
            }
        )

    except ChatwootAPIError as e:
        raise _handle_api_error(e)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in post_message: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Message posting failed: {str(e)}",
        )


# ── Account Summary ─────────────────────────────────────────────

@router.get("/account/summary", response_model=SingleResponse)
async def account_summary(
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get account summary: contact count, conversation counts, agent count, inbox count."""
    try:
        client = await get_chatwoot_client()
        account_id = _account_id()

        contacts_data, conv_counts, agents, inboxes = await asyncio.gather(
            client.list_contacts(account_id, page=1),
            client.get_conversation_counts_raw(account_id),
            client.list_agents(account_id),
            client.list_inboxes(account_id),
        )

        contact_meta = contacts_data.get("meta", {})

        return SingleResponse(data={
            "contacts": {
                "count": contact_meta.get("count", 0),
                "all_count": contact_meta.get("all_count", 0),
            },
            "conversations": conv_counts,
            "agents": len(agents) if isinstance(agents, list) else 0,
            "inboxes": len(inboxes.get("payload", [])) if isinstance(inboxes, dict) else 0,
        })
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


# ── Communications Timeline ──────────────────────────────────────────

MAX_CONVERSATIONS = 20
MAX_MESSAGES_PER_CONVERSATION = 50

# Chatwoot serves at most 20 messages per call regardless of the cap we apply
# locally, and paginates backwards through the `before` cursor. Measured against
# production: a 1,018-message conversation returns 20 in one call, 80 over four
# pages. A local cap alone can therefore never see older messages — for a date
# window we must page until the window is covered.
CHATWOOT_MESSAGE_PAGE_SIZE = 20
# Safety bound on backward paging per conversation. A wide window over a busy
# conversation would otherwise issue an unbounded number of calls; when this
# binds the result is reported as truncated rather than presented as complete.
MAX_MESSAGE_PAGES = 10



def _to_datetime(value: Any) -> Optional[datetime]:
    """Parse a Chatwoot timestamp (ISO 8601 string or epoch seconds) to UTC."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _message_in_window(
    msg: Dict[str, Any], since_dt: Optional[datetime], until_dt: Optional[datetime]
) -> bool:
    """True when a message falls inside the requested date window."""
    ts = _parse_message_created_at(msg)
    msg_dt = _to_datetime(ts) if ts else None
    if msg_dt is None:
        # Undateable messages cannot be shown to satisfy a date filter.
        return False
    if since_dt and msg_dt < since_dt:
        return False
    if until_dt and msg_dt > until_dt:
        return False
    return True


def _conversation_in_window(
    conv: Dict[str, Any], since_dt: Optional[datetime], until_dt: Optional[datetime]
) -> bool:
    """True unless the conversation provably cannot contain a message in window.

    Conservative on purpose — a conversation is only excluded when its whole
    lifetime falls outside the window. Anything ambiguous (missing or
    unparseable timestamps) is kept and filtered at the message level.
    """
    last_activity = _to_datetime(conv.get("last_activity_at"))
    created = _to_datetime(conv.get("created_at"))

    if since_dt and last_activity and last_activity < since_dt:
        return False          # went quiet before the window opened
    if until_dt and created and created > until_dt:
        return False          # started after the window closed
    return True


def _parse_message_created_at(msg: Dict[str, Any]) -> Optional[str]:
    """Extract an ISO 8601 timestamp from a Chatwoot message dict."""
    raw = msg.get("created_at")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return datetime.utcfromtimestamp(raw).isoformat() + "Z"
    return str(raw)


def _message_direction(msg: Dict[str, Any]) -> str:
    mt = msg.get("message_type")
    if mt in ("incoming", 0):
        return "inbound"
    return "outbound"


def _message_attachments(msg: Dict[str, Any]) -> List["CommunicationAttachment"]:
    """Map Chatwoot's attachment payload, deriving a filename from the data_url.

    Chatwoot exposes no filename field — it lives in the last path segment of
    the ActiveStorage URL (".../IMG_4279.png"). Query strings and URL-encoding
    are stripped; anything unparseable yields None rather than a guess.
    """
    out: List[CommunicationAttachment] = []
    for att in msg.get("attachments") or []:
        filename = None
        data_url = att.get("data_url")
        if data_url:
            tail = unquote(urlparse(str(data_url)).path.rsplit("/", 1)[-1])
            filename = tail or None
        out.append(CommunicationAttachment(
            id=int(att.get("id", 0)),
            file_type=att.get("file_type") or "file",
            filename=filename,
            extension=att.get("extension"),
            file_size=att.get("file_size"),
            data_url=data_url,
            thumb_url=att.get("thumb_url"),
            width=att.get("width"),
            height=att.get("height"),
        ))
    return out


def _message_sender(msg: Dict[str, Any]) -> CommunicationSender:
    sender = msg.get("sender") or {}
    name = sender.get("name") or sender.get("available_name") or "Unknown"
    stype = sender.get("type", "contact")
    if stype == "user":
        stype = "agent"
    return CommunicationSender(name=name, type=stype)


async def _resolve_contact_by_query(
    client, account_id: int, email: Optional[str], phone: Optional[str],
) -> Dict[str, Any]:
    """Search for a contact matching the given email/phone.

    If both are provided, prefer a contact matching both; otherwise
    return the first exact match. Raises HTTPException on failure.
    """
    candidates: List[Dict[str, Any]] = []

    # Prefer indexed equality lookups; fall back to the fuzzy ILIKE search only
    # for a phone we cannot normalize to E.164.
    normalized_phone = _normalize_phone(phone) if phone else ""
    lookups: List[tuple] = []
    if email:
        lookups.append(("email", email))
    if normalized_phone:
        lookups.append(("phone_number", normalized_phone))
    elif phone:
        lookups.append(("search", phone))

    for attribute_key, term in lookups:
        try:
            if attribute_key == "search":
                data = await client.search_contacts(account_id, q=term)
            else:
                data = await client.filter_contacts(account_id, attribute_key, term)
            for c in data.get("payload", []):
                if c.get("id") not in [x.get("id") for x in candidates]:
                    candidates.append(c)
        except ChatwootAPIError:
            pass

    if not candidates:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Contact not found",
        )

    # Score candidates: +1 for each field match.  Compare against the
    # normalized phone — stored numbers are always E.164, so a display-format
    # `phone` would score 0 and 404 even when the contact was found.
    match_phone = normalized_phone or phone

    def _score(c: Dict) -> int:
        s = 0
        if email and (c.get("email") or "").lower() == email.lower():
            s += 1
        if match_phone and c.get("phone_number") == match_phone:
            s += 1
        return s

    candidates.sort(key=_score, reverse=True)
    best = candidates[0]
    if _score(best) == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Contact not found",
        )
    if len(candidates) > 1:
        logger.warning(
            f"Ambiguous contact match for email={email} phone={phone}: "
            f"returning contact {best.get('id')} (score={_score(best)})"
        )
    return best


@router.get("/communications", response_model=CommunicationsResponse)
async def get_communications(
    email: Optional[str] = None,
    phone: Optional[str] = None,
    inbox_id: Optional[int] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """Get unified communications timeline for a contact.

    Resolve the contact by ``email`` and/or ``phone``, then return up to
    20 most recent conversations with up to 50 most recent messages each.
    Optionally filter by ``inbox_id`` and ``since``/``until`` (ISO 8601).
    """
    if not email and not phone:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one of 'email' or 'phone' is required",
        )

    # Parse date filters
    since_dt: Optional[datetime] = None
    until_dt: Optional[datetime] = None
    try:
        # Assume UTC when the caller omits an offset — message timestamps are
        # always timezone-aware, and comparing them against a naive datetime
        # raises TypeError rather than returning a wrong answer.
        if since:
            since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
            if since_dt.tzinfo is None:
                since_dt = since_dt.replace(tzinfo=timezone.utc)
        if until:
            until_dt = datetime.fromisoformat(until.replace("Z", "+00:00"))
            if until_dt.tzinfo is None:
                until_dt = until_dt.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid date format: {exc}",
        )

    try:
        client = await get_chatwoot_client()
        account_id = _account_id()
        inbox_cache = get_inbox_cache()

        # Step 1: Resolve contact
        contact = await _resolve_contact_by_query(client, account_id, email, phone)
        contact_id = int(contact["id"])

        # Step 2: Fetch conversations (cap at MAX_CONVERSATIONS)
        convs_data = await client.get_contact_conversations(account_id, contact_id)
        all_convs = convs_data.get("payload", [])

        # Filter by inbox_id if specified
        if inbox_id is not None:
            all_convs = [c for c in all_convs if c.get("inbox_id") == inbox_id]

        # Exclude conversations that cannot contain a message in the requested
        # window BEFORE capping.  Capping first would drop the oldest
        # conversations regardless of the window, so a historical query against
        # a contact with many conversations silently lost the ones it asked for.
        #
        # The bound is deliberately conservative: a conversation is only dropped
        # when it provably cannot contribute — it went quiet before `since`, or
        # it started after `until`.  Filtering on last_activity_at alone would
        # wrongly discard a still-active conversation that holds older messages.
        if since_dt or until_dt:
            all_convs = [c for c in all_convs if _conversation_in_window(c, since_dt, until_dt)]

        # Sort by last_activity_at (newest first) and cap
        all_convs.sort(
            key=lambda c: c.get("last_activity_at") or c.get("created_at") or 0,
            reverse=True,
        )
        capped_convs = all_convs[:MAX_CONVERSATIONS]
        conversations_truncated = len(all_convs) > MAX_CONVERSATIONS
        if conversations_truncated:
            logger.warning(
                f"Communications: contact {contact_id} matched {len(all_convs)} conversations, "
                f"returning newest {MAX_CONVERSATIONS}"
            )

        # Step 3: Fetch messages for each conversation in parallel
        async def _fetch_messages(conv: Dict) -> Tuple[List[Dict], bool]:
            """Return (messages, truncated) for one conversation.

            Chatwoot serves 20 messages per call, newest first, and pages
            backwards via the `before` cursor. When a date window is requested
            we follow that cursor until the window is covered — otherwise the
            older messages the caller asked for are never fetched, and filtering
            locally can only ever narrow the newest 20.

            Without a window we keep the original single-call behaviour, since
            paging every conversation to fill the local cap would triple the
            request count on the common path for data nobody asked for.

            The date filter is applied BEFORE the local cap either way: capping
            first meant a conversation whose newest messages all post-date
            `until` returned nothing instead of the older ones in range.
            """
            cid = int(conv["id"])
            windowed = bool(since_dt or until_dt)
            collected: List[Dict] = []
            seen: set = set()
            before: Optional[int] = None
            truncated = False

            try:
                for page in range(MAX_MESSAGE_PAGES if windowed else 1):
                    data = await client.get_conversation_messages_raw(
                        account_id, cid, before=before
                    )
                    batch = data.get("payload", [])
                    fresh = [m for m in batch if m.get("id") not in seen]
                    if not fresh:
                        break
                    seen.update(m.get("id") for m in fresh)

                    collected.extend(
                        m for m in fresh
                        if not windowed or _message_in_window(m, since_dt, until_dt)
                    )

                    # Paging runs newest -> oldest, so once the cap is filled
                    # every further page can only yield older messages that the
                    # cap would discard. Keep paging while `collected` is short,
                    # which is the case when the window excludes recent traffic.
                    if len(collected) >= MAX_MESSAGES_PER_CONVERSATION:
                        truncated = True
                        break

                    if not windowed:
                        # A full page means Chatwoot may be holding more.
                        truncated = len(batch) >= CHATWOOT_MESSAGE_PAGE_SIZE
                        break

                    oldest = min(
                        (d for d in (_to_datetime(_parse_message_created_at(m)) for m in fresh)
                         if d is not None),
                        default=None,
                    )
                    if since_dt and oldest and oldest < since_dt:
                        break          # paged past the start of the window
                    if len(batch) < CHATWOOT_MESSAGE_PAGE_SIZE:
                        break          # start of the conversation reached

                    page_ids = [m["id"] for m in fresh if m.get("id") is not None]
                    if not page_ids:
                        # No cursor to page from. Theoretical — Chatwoot always
                        # sets message ids — but min() on an empty sequence
                        # raises ValueError, which this handler does not catch
                        # and would surface as a 500.
                        truncated = True
                        break
                    before = min(page_ids)
                else:
                    # Loop exhausted its page budget with more history available.
                    truncated = True
                    logger.warning(
                        f"Communications: conversation {cid} hit the {MAX_MESSAGE_PAGES}-page "
                        f"fetch bound; older messages in range were not retrieved"
                    )

                collected.sort(key=lambda m: m.get("created_at") or 0, reverse=True)
                if len(collected) > MAX_MESSAGES_PER_CONVERSATION:
                    logger.warning(
                        f"Communications: conversation {cid} matched {len(collected)} messages, "
                        f"returning newest {MAX_MESSAGES_PER_CONVERSATION}"
                    )
                    return collected[:MAX_MESSAGES_PER_CONVERSATION], True
                return collected, truncated
            except ChatwootAPIError as e:
                # A failed fetch means messages were omitted, so the result is
                # truncated — NOT an empty-but-complete conversation. This path
                # is reached on 429s in particular: ChatwootAPIClient has no
                # backoff or Retry-After handling (see issues/002), so rate
                # limiting lands here, and reporting completeness would turn a
                # throttled request into silently missing history.
                logger.warning(
                    f"Failed to fetch messages for conversation {cid} "
                    f"(reporting as truncated): {e}"
                )
                # Keep whatever pages did succeed rather than discarding them.
                collected.sort(key=lambda m: m.get("created_at") or 0, reverse=True)
                return collected[:MAX_MESSAGES_PER_CONVERSATION], True

        # The fan-out is bounded by ChatwootAPIClient's own management
        # semaphore (see chatwoot/throttle.py), so no route-level bound is
        # needed here — a second, differently-sized limit would only obscure
        # which one is actually binding.
        fetched = await asyncio.gather(
            *[_fetch_messages(c) for c in capped_convs]
        )
        message_lists = [m for m, _ in fetched]
        message_truncation = [t for _, t in fetched]

        # Step 4: Build enriched response
        result_conversations: List[CommunicationConversation] = []
        all_channels: set = set()
        total_messages = 0
        all_timestamps: List[str] = []

        for conv, msgs, msgs_truncated in zip(capped_convs, message_lists, message_truncation):
            conv_inbox_id = int(conv.get("inbox_id", 0))
            channel = await inbox_cache.get_channel(conv_inbox_id)
            inbox_name = await inbox_cache.get_inbox_name(conv_inbox_id)
            all_channels.add(channel)

            enriched_msgs: List[CommunicationMessage] = []
            for m in msgs:
                ts = _parse_message_created_at(m)
                if ts is None:
                    continue

                # Date filtering already applied in _fetch_messages, before the
                # per-conversation cap — see the comment there.

                # Extract subject from content_attributes if present
                ca = m.get("content_attributes") or {}
                subject = ca.get("email", {}).get("subject") if isinstance(ca.get("email"), dict) else None

                raw_type = m.get("message_type")
                enriched_msgs.append(CommunicationMessage(
                    id=int(m.get("id", 0)),
                    message_type=raw_type if isinstance(raw_type, int) else None,
                    direction=_message_direction(m),
                    content=m.get("content") or "",
                    content_type=m.get("content_type", "text"),
                    channel=channel,
                    subject=subject,
                    sender=_message_sender(m),
                    private=m.get("private", False),
                    created_at=ts,
                    attachments=_message_attachments(m),
                ))
                all_timestamps.append(ts)

            total_messages += len(enriched_msgs)

            conv_created = conv.get("created_at")
            if isinstance(conv_created, (int, float)):
                conv_created = datetime.utcfromtimestamp(conv_created).isoformat() + "Z"

            result_conversations.append(CommunicationConversation(
                id=int(conv["id"]),
                inbox_id=conv_inbox_id,
                inbox_name=inbox_name,
                channel=channel,
                status=conv.get("status", "unknown"),
                created_at=str(conv_created or ""),
                messages=enriched_msgs,
                messages_truncated=msgs_truncated,
            ))

        # Build summary
        date_range = {}
        if all_timestamps:
            sorted_ts = sorted(all_timestamps)
            date_range = {"earliest": sorted_ts[0], "latest": sorted_ts[-1]}

        summary = CommunicationSummary(
            total_conversations=len(result_conversations),
            total_messages=total_messages,
            channels=sorted(all_channels),
            date_range=date_range,
            truncated=conversations_truncated or any(message_truncation),
            conversations_available=len(all_convs),
            conversations_returned=len(result_conversations),
        )

        contact_out = CommunicationContact(
            id=contact_id,
            name=contact.get("name"),
            email=contact.get("email"),
            phone_number=contact.get("phone_number"),
        )

        return CommunicationsResponse(
            success=True,
            data={
                "contact": contact_out.model_dump(),
                "conversations": [c.model_dump() for c in result_conversations],
                "summary": summary.model_dump(),
            },
        )

    except HTTPException:
        raise
    except ChatwootAPIError as e:
        raise _handle_api_error(e)
    except Exception as e:
        logger.error(f"Error in get_communications: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Communications lookup failed: {str(e)}",
        )


# ── Inbox Inbound Messages ────────────────────────────────────────────

MAX_INBOX_CONV_PAGES = 20  # max conversation pages to scan per status
DEFAULT_INBOUND_LIMIT = 10
MAX_INBOUND_LIMIT = 200


@router.get("/inboxes/{inbox_id}/messages/inbound", response_model=SingleResponse)
async def list_inbound_messages(
    inbox_id: int,
    before: Optional[int] = None,
    limit: int = DEFAULT_INBOUND_LIMIT,
    status: Optional[str] = None,
    since: Optional[datetime] = None,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List recent inbound (incoming) messages for an inbox, newest first.

    ``since`` (ISO 8601) keeps only messages created at or after that time, and stops reading conversations whose
    last activity is older: a periodic check reads only its window.

    Supports cursor-based pagination via the ``before`` parameter:
    pass the ``next_before`` value from a previous response to fetch
    the next page of older messages.

    Args:
        inbox_id: Chatwoot inbox ID to query.
        before: Optional message ID cursor — only return messages with
                ID less than this value (i.e. older messages).
        limit: Max messages to return (default 50, max 200).
        status: Optional conversation status filter (open, resolved,
                pending). Omit to include all statuses.
    """
    if limit < 1:
        limit = DEFAULT_INBOUND_LIMIT
    if limit > MAX_INBOUND_LIMIT:
        limit = MAX_INBOUND_LIMIT

    try:
        client = await get_chatwoot_client()
        account_id = _account_id()
        inbox_cache = get_inbox_cache()

        # Collect inbound messages across conversations in this inbox
        inbound_messages: List[Dict[str, Any]] = []
        # We need limit+1 to detect has_more
        target = limit + 1

        # Chatwoot's GET /conversations supports inbox_id filtering via the
        # ConversationFinder. Key: pass status=all to include all statuses
        # (default is 'open' only).
        conv_status = status if status else "all"
        since_ts = int(since.timestamp()) if since else None

        # Conversations come sorted by last_activity_at desc from Chatwoot.
        # Process sequentially: fetch messages for each conversation, fill a
        # sorted queue of size target. Stop when the next conversation's
        # last_activity_at < the oldest message in the queue.
        done = False

        for pg in range(1, MAX_INBOX_CONV_PAGES + 1):
            if done:
                break
            try:
                data = await client.list_conversations_raw(
                    account_id, page=pg, status=conv_status, inbox_id=inbox_id
                )
            except ChatwootAPIError:
                break
            conv_payload = data.get("data", {}).get("payload", [])
            if not conv_payload:
                break

            for conv in conv_payload:
                cid = int(conv["id"])
                conv_activity = conv.get("last_activity_at") or 0
                if since_ts is not None and conv_activity < since_ts:
                    done = True             # sorted by activity: every later conversation is older too
                    break

                # Stop: queue full and this conv's activity is older than
                # the oldest message in our queue
                if len(inbound_messages) >= target:
                    if conv_activity < inbound_messages[-1].get("created_at", 0):
                        done = True
                        break

                # Skip: queue full and this conv's newest real message is
                # older than queue's oldest — no message here can displace
                # a queue entry
                if len(inbound_messages) >= target:
                    last_msg = conv.get("last_non_activity_message") or {}
                    last_msg_ts = last_msg.get("created_at", 0)
                    if last_msg_ts < inbound_messages[-1].get("created_at", 0):
                        continue

                # Fetch messages for this conversation
                try:
                    msg_data = await client.get_conversation_messages_raw(
                        account_id, cid, before=before
                    )
                except ChatwootAPIError:
                    continue

                pre_count = len(inbound_messages)
                for m in msg_data.get("payload", []):
                    if m.get("message_type") not in (0, "incoming"):
                        continue
                    msg_id = m.get("id")
                    if before is not None and msg_id is not None and msg_id >= before:
                        continue
                    m["_conversation_id"] = cid
                    msg_ts = m.get("created_at", 0)
                    if since_ts is not None and isinstance(msg_ts, (int, float)) and msg_ts < since_ts:
                        continue

                    # Add to queue if not full, or replace oldest if newer
                    if len(inbound_messages) < target:
                        inbound_messages.append(m)
                        inbound_messages.sort(
                            key=lambda x: x.get("created_at", 0), reverse=True
                        )
                    elif msg_ts > inbound_messages[-1].get("created_at", 0):
                        inbound_messages[-1] = m
                        inbound_messages.sort(
                            key=lambda x: x.get("created_at", 0), reverse=True
                        )
                added = len(inbound_messages) - pre_count
                logger.info(
                    f"conv {cid}: activity={conv_activity} added={added} "
                    f"queue={len(inbound_messages)}/{target} "
                    f"oldest={inbound_messages[-1].get('created_at') if inbound_messages else 'empty'}"
                )

        # Sort by message ID descending (IDs are sequential in Chatwoot)
        inbound_messages.sort(key=lambda m: m.get("id", 0), reverse=True)

        # Determine has_more
        has_more = len(inbound_messages) > limit
        page_messages = inbound_messages[:limit]

        # Build enriched response
        channel = await inbox_cache.get_channel(inbox_id)
        inbox_name = await inbox_cache.get_inbox_name(inbox_id)

        enriched: List[Dict[str, Any]] = []
        for m in page_messages:
            ts = _parse_message_created_at(m)
            sender = m.get("sender") or {}
            contact_info = {
                "id": sender.get("id"),
                "name": sender.get("name") or sender.get("available_name"),
                "email": sender.get("email"),
                "phone_number": sender.get("phone_number"),
            }
            ca = m.get("content_attributes") or {}
            subject = (
                ca.get("email", {}).get("subject")
                if isinstance(ca.get("email"), dict) else None
            )
            enriched.append({
                "id": m.get("id"),
                "conversation_id": m.get("_conversation_id"),
                "content": m.get("content") or "",
                "content_type": m.get("content_type", "text"),
                "channel": channel,
                "subject": subject,
                "sender": contact_info,
                "created_at": ts,
            })

        # Pagination cursor
        next_before = None
        if has_more and page_messages:
            next_before = page_messages[-1].get("id")

        return SingleResponse(data={
            "inbox_id": inbox_id,
            "inbox_name": inbox_name,
            "channel": channel,
            "messages": enriched,
            "pagination": {
                "has_more": has_more,
                "next_before": next_before,
                "count": len(enriched),
                "limit": limit,
            },
        })

    except ChatwootAPIError as e:
        raise _handle_api_error(e)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in list_inbound_messages: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to list inbound messages: {str(e)}",
        )


# ── Agents ───────────────────────────────────────────────────────────

@router.get("/agents", response_model=SingleResponse)
async def list_agents(
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List all agents."""
    try:
        client = await get_chatwoot_client()
        data = await client.list_agents(_account_id())
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


# ── Inboxes ──────────────────────────────────────────────────────────

@router.get("/inboxes", response_model=SingleResponse)
async def list_inboxes(
    user: AuthenticatedUser = Depends(get_current_user),
):
    """List all inboxes in the account."""
    try:
        client = await get_chatwoot_client()
        data = await client.list_inboxes(_account_id())
        return SingleResponse(data=data.get("payload", []))
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


# ── Helpers ──────────────────────────────────────────────────────────

def _normalize_phone(raw: str, require_explicit_prefix: bool = False) -> str:
    """Return E.164 phone string (+<digits>) or empty string if not a phone.

    Accepts display formats — "(843) 518-3122", "812-820-9091", "843.518.3122"
    — because callers pass human-entered numbers.  Chatwoot validates
    phone_number as E.164 on write, so every stored number is "+<digits>";
    anything not normalized here can never match an exact lookup and falls back
    to the fuzzy ILIKE search (or returns 404).

    A bare 10-digit number is assumed to be NANP and gets a "+1" prefix.  For a
    value the caller actually called a phone number, that only widens what
    resolves — the previous "+<10 digits>" output matched no stored E.164 number
    either.

    ``require_explicit_prefix=True`` disables every inference except an explicit
    "+" country code.  Use it for values that are NOT declared phone numbers —
    notably ``identifier``, which in production is usually a sequential internal
    ID.  Guessing there is unsafe in a way it is not for a phone field: "+1" on
    a bare 10-digit ID produces a structurally valid US number, so an exact
    filter could resolve to a real but unrelated person's contact.
    """
    if not raw:
        return ""

    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""

    # Explicit international prefix — trust the caller's country code.
    if raw.lstrip().startswith("+"):
        return f"+{digits}" if 8 <= len(digits) <= 15 else ""

    if require_explicit_prefix:
        return ""

    if len(digits) == 10:                      # NANP without country code
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if 11 <= len(digits) <= 15:                # already includes a country code
        return f"+{digits}"
    return ""


async def _resolve_contact(client, account_id: int, inbox_id: int, contact_info) -> dict:
    """Find existing contact or create a new one, via the shared contact cache.

    Uses the same process-wide ContactCache as client_api rather than a second
    cache, so both paths coalesce concurrent lookups for the same contact and
    share a single TTL. Keys are namespaced: this path caches raw Chatwoot
    payload dicts while client_api caches ChatwootContactResponse objects, and
    an unprefixed key would let one path receive the other's type.
    """
    from vital_chatwoot_bridge.chatwoot.contact_cache import get_contact_cache

    # Auto-infer phone_number from identifier when caller omits it. Only an
    # explicit "+" counts here: identifiers are frequently sequential internal
    # IDs (production has 891 contacts with a bare 10-digit identifier and no
    # phone), and inferring "+1" from one would build a structurally valid US
    # number that an exact filter could resolve to an unrelated person.
    phone = contact_info.phone_number
    if not phone and contact_info.identifier:
        inferred = _normalize_phone(contact_info.identifier, require_explicit_prefix=True)
        if inferred:
            phone = inferred
            logger.info(f"Auto-inferred phone_number={phone} from identifier={contact_info.identifier!r}")

    cache_key = phone or contact_info.email or contact_info.identifier
    if not cache_key:
        return await _resolve_contact_uncached(client, account_id, inbox_id, contact_info, phone)

    async def _factory() -> dict:
        return await _resolve_contact_uncached(client, account_id, inbox_id, contact_info, phone)

    return await get_contact_cache().get_or_create(f"mgmt:{cache_key}", _factory)


async def _resolve_contact_uncached(
    client, account_id: int, inbox_id: int, contact_info, phone: Optional[str],
) -> dict:
    """Find existing contact or create a new one (called through the cache)."""
    search_key = phone or contact_info.email or contact_info.identifier
    if search_key:
        try:
            # Indexed equality lookups — /contacts/search?q= ORs five fuzzy
            # ILIKE predicates and can sequentially scan the whole contacts
            # table.  Identifier has no safe exact-match filter (FilterService
            # downcases the value), so it stays on search.
            if phone:
                search_data = await client.filter_contacts_by_phone(account_id, phone)
            elif contact_info.email:
                search_data = await client.filter_contacts_by_email(account_id, contact_info.email)
            else:
                search_data = await client.search_contacts(account_id, q=search_key)
            # Each comparison requires the field to be populated on both sides —
            # comparing directly lets None == None match, so a contact with no
            # email would match any candidate that also lacks one.
            for c in search_data.get("payload", []):
                for field, wanted in (("phone_number", phone),
                                      ("email", contact_info.email),
                                      ("identifier", contact_info.identifier)):
                    if wanted and c.get(field) == wanted:
                        logger.info(f"Found existing contact: {c['id']}")
                        return c
        except ChatwootAPIError:
            pass

    # Create new contact
    payload = {"inbox_id": inbox_id, "identifier": contact_info.identifier}
    if contact_info.name:
        payload["name"] = contact_info.name
    if contact_info.email:
        payload["email"] = contact_info.email
    if phone:
        payload["phone_number"] = phone
    data = await client.create_contact_raw(account_id, payload)
    return data.get("payload", {}).get("contact", data)


async def _resolve_conversation(
    client, account_id: int, inbox_id: int, contact_id: int,
    mode: str = "reuse_newest",
    source_id: str = None,
    subject: Optional[str] = None,
) -> int:
    """Find or create a conversation based on mode.

    Modes:
        reuse_newest — reuse the most recently active open/pending conversation
                       on this inbox, or create one if none exist.
        create_new   — always create a new conversation.

    A new conversation keeps ``subject`` as its ``mail_subject``, as an email conversation does: replies emailed from an
    API inbox (a contact form) then go out as "Re: <subject>", in the contact's own words or language.
    """
    if mode == "reuse_newest":
        try:
            convs_data = await client.get_contact_conversations(account_id, contact_id)
            # Chatwoot returns newest first; pick the first open match
            for conv in convs_data.get("payload", []):
                if conv.get("inbox_id") == inbox_id and conv.get("status") in ("open", "pending"):
                    logger.info(f"Reusing conversation {conv['id']}")
                    return conv["id"]
        except ChatwootAPIError:
            pass

    # create_new  — or no reusable conversation found
    conv_payload = {
        "inbox_id": inbox_id,
        "contact_id": contact_id,
        "source_id": source_id or f"contact_{contact_id}",
    }
    if subject and subject.strip():
        conv_payload["additional_attributes"] = {"mail_subject": subject.strip()[:200]}
    result = await client.create_conversation_raw(account_id, conv_payload)
    conv_id = result.get("id") or result.get("payload", {}).get("id")
    if not conv_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create conversation",
        )
    logger.info(f"Created new conversation {conv_id}")
    return conv_id


# ---------------------------------------------------------------------------
# Templated Email
# ---------------------------------------------------------------------------

@router.post("/email/send-template", response_model=SingleResponse)
async def send_templated_email(
    body: SendTemplatedEmailRequest,
    user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Render a Jinja2 email template and send via Chatwoot.

    The template is rendered with the provided variables, then delivered
    as an HTML email using ``content_type="input_email"``.
    """
    # Dry-run: record as a private note instead of dispatching
    if get_settings().dry_run:
        body.suppress_delivery = True

    renderer = get_renderer()
    if renderer is None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Email templates are not configured (missing CW_BRIDGE__email_templates__* env vars)",
        )

    if body.template_name not in renderer.template_names:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown template: {body.template_name}. "
                   f"Available: {renderer.template_names}",
        )

    # Merge reserved keys into template vars for subject rendering
    all_vars = {**body.template_vars, "to": body.to}
    if body.subject:
        all_vars["subject"] = body.subject

    try:
        full_html = renderer.render(body.template_name, all_vars)
        # Chatwoot wraps emails in its own layout (base.liquid) which provides
        # <!DOCTYPE>, <html>, <head>, <body>.  Extract only the inner body
        # content so it nests cleanly inside Chatwoot's layout.
        html = renderer.extract_body_content(full_html)
        subject = body.subject or renderer.render_subject(body.template_name, all_vars)
    except Exception as e:
        logger.error(f"Template render error: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Template render failed: {e}",
        )

    # Build a PostMessageRequest-compatible call through the existing pipeline
    try:
        client = await get_chatwoot_client()
        account_id = _account_id()
        inbox_id = body.inbox_id

        # Resolve contact
        contact_info = {"identifier": body.to, "email": body.to}
        if body.contact_name:
            contact_info["name"] = body.contact_name

        contact = await _resolve_contact(client, account_id, inbox_id, PostMessageContact(**contact_info))

        contact_id = contact.get("id") or contact.get("payload", {}).get("contact", {}).get("id")
        if not contact_id:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to resolve contact ID",
            )

        conversation_id = await _resolve_conversation(
            client, account_id, inbox_id, contact_id, "reuse_newest"
        )

        # Body-only HTML (outer document wrapper stripped) goes in content.
        # CommonMarker with :DEFAULT preserves raw HTML, and Chatwoot's
        # base.liquid layout provides the outer document structure.
        msg_payload = {
            "content": html,
            "content_type": "input_email",
            "message_type": "outgoing",
            "private": body.suppress_delivery,
        }
        if body.suppress_delivery:
            msg_payload["content_attributes"] = {"logged_outbound": True}
        if subject:
            msg_payload["subject"] = subject
        if body.to:
            msg_payload["to_emails"] = body.to
        if body.cc:
            msg_payload["cc_emails"] = body.cc
        if body.bcc:
            msg_payload["bcc_emails"] = body.bcc

        result = await client.send_message_raw(account_id, conversation_id, msg_payload)

        return SingleResponse(
            data={
                "contact_id": contact_id,
                "conversation_id": conversation_id,
                "template_name": body.template_name,
                "subject": subject,
                "message": result,
            }
        )

    except ChatwootAPIError as e:
        raise _handle_api_error(e)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in send_templated_email: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e),
        )


# ── Conversation operations: notes, replies, labels, status, assignment, attachments ─────────────
#
# Available at both prefixes (see account_scope). Notes and replies take an Idempotency-Key header: a repeat with the
# same key returns the first result and sends nothing again. The key is also sent to Chatwoot as the message's echo_id,
# so a write whose response was lost can be matched afterwards.

from fastapi import Header  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from vital_chatwoot_bridge.routing.idempotency import InProgress, get_idempotency_store  # noqa: E402

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
STATUSES = ("open", "pending", "resolved", "snoozed")


REPLY_IMAGE_BYTES = 5 * 1024 * 1024        # WhatsApp's limit for an image, the smallest of the channels'
REPLY_IMAGE_TYPES = ("image/png", "image/jpeg")


class ReplyImageIn(BaseModel):
    """An image sent with a reply (planning_starsign.ai 75 §4 A2-A3: a chart or a tarot draw), base64 in the JSON body."""
    filename: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    content_type: str
    data: str = Field(min_length=1, max_length=REPLY_IMAGE_BYTES * 4 // 3 + 8)


class ConversationMessageIn(BaseModel):
    content: str = Field(min_length=1, max_length=50_000)
    content_attributes: Optional[Dict[str, Any]] = None
    attachments: List[ReplyImageIn] = Field(default_factory=list, max_length=4)


def _images(items: List[ReplyImageIn]) -> List[Any]:
    """The reply's images as Chatwoot uploads: PNG or JPEG only, each within WhatsApp's 5 MB."""
    import base64
    import binascii

    from vital_chatwoot_bridge.chatwoot.models import ChatwootAttachment
    out = []
    for a in items:
        if a.content_type not in REPLY_IMAGE_TYPES:
            raise HTTPException(status_code=422, detail=f"an image must be one of {', '.join(REPLY_IMAGE_TYPES)}")
        try:
            data = base64.b64decode(a.data, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=422, detail="an image's data isn't base64")
        if len(data) > REPLY_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="an image is over 5 MB")
        out.append(ChatwootAttachment(filename=a.filename, content_type=a.content_type, file_bytes=data))
    return out


class LabelsIn(BaseModel):
    labels: List[str] = Field(min_length=1, max_length=20)


class StatusIn(BaseModel):
    status: str
    snoozed_until: Optional[int] = Field(None, description="Unix time, with status snoozed")


class AssigneeIn(BaseModel):
    assignee_id: Optional[int] = None
    team_id: Optional[int] = None


def _label(name: str) -> str:
    name = name.strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]{1,64}", name):
        raise HTTPException(status_code=422, detail=f"invalid label {name!r}: lower case letters, digits, _ and - only")
    return name


async def _write_message(conversation_id: int, body: ConversationMessageIn, private: bool, key: Optional[str]) -> Dict:
    account = _account_id()
    payload: Dict[str, Any] = {"content": body.content, "message_type": "outgoing", "private": private}
    images = _images(body.attachments) if body.attachments and not private else None
    if body.content_attributes:
        payload["content_attributes"] = body.content_attributes
    if key:
        payload["echo_id"] = key

    async def write():
        client = await get_chatwoot_client()
        return await client.send_message_raw(account, conversation_id, payload, attachments=images)

    kind = "note" if private else "reply"
    try:
        result, replayed = await get_idempotency_store().run(f"{account}:{kind}", key, write)
    except InProgress:
        raise HTTPException(status_code=409, detail="a write with this Idempotency-Key is still in progress")
    except ChatwootAPIError as e:
        raise _handle_api_error(e)
    return {"message": result, "replayed": replayed}


@router.post("/conversations/{conversation_id}/notes", response_model=SingleResponse, status_code=201)
async def add_note(conversation_id: int, body: ConversationMessageIn,
                   idempotency_key: Optional[str] = Header(None, max_length=200),
                   user: AuthenticatedUser = Depends(get_current_user)):
    """A private note on the conversation: staff see it in Chatwoot, the contact never does."""
    return SingleResponse(data=await _write_message(conversation_id, body, True, idempotency_key))


@router.post("/conversations/{conversation_id}/replies", response_model=SingleResponse, status_code=201)
async def add_reply(conversation_id: int, body: ConversationMessageIn,
                    idempotency_key: Optional[str] = Header(None, max_length=200),
                    user: AuthenticatedUser = Depends(get_current_user)):
    """A reply to the contact, sent by the conversation's inbox (by email for an email inbox). The inbox and contact come
    from the conversation. With an Idempotency-Key it's never sent twice. ``attachments``: images sent with it (PNG or
    JPEG, 5 MB each, at most 4); each channel sends them its own way (planning_starsign.ai 75 §4 A2)."""
    return SingleResponse(data=await _write_message(conversation_id, body, False, idempotency_key))


@router.get("/conversations/{conversation_id}/labels", response_model=SingleResponse)
async def get_labels(conversation_id: int, user: AuthenticatedUser = Depends(get_current_user)):
    try:
        client = await get_chatwoot_client()
        return SingleResponse(data={"labels": await client.conversation_labels(_account_id(), conversation_id)})
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/conversations/{conversation_id}/labels", response_model=SingleResponse)
async def add_labels(conversation_id: int, body: LabelsIn, user: AuthenticatedUser = Depends(get_current_user)):
    """Adds labels, keeping the ones it has (Chatwoot's call replaces the whole set, so the bridge reads and merges)."""
    wanted = [_label(x) for x in body.labels]
    try:
        client = await get_chatwoot_client()
        account = _account_id()
        have = await client.conversation_labels(account, conversation_id)
        merged = have + [x for x in wanted if x not in have]
        labels = merged if merged == have else await client.set_conversation_labels(account, conversation_id, merged)
        return SingleResponse(data={"labels": labels})
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.delete("/conversations/{conversation_id}/labels/{label}", response_model=SingleResponse)
async def remove_label(conversation_id: int, label: str, user: AuthenticatedUser = Depends(get_current_user)):
    name = _label(label)
    try:
        client = await get_chatwoot_client()
        account = _account_id()
        have = await client.conversation_labels(account, conversation_id)
        if name not in have:
            return SingleResponse(data={"labels": have})
        labels = await client.set_conversation_labels(account, conversation_id, [x for x in have if x != name])
        return SingleResponse(data={"labels": labels})
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/conversations/{conversation_id}/status", response_model=SingleResponse)
async def set_status(conversation_id: int, body: StatusIn, user: AuthenticatedUser = Depends(get_current_user)):
    """Open, pending, resolved or snoozed, through Chatwoot's toggle_status."""
    if body.status not in STATUSES:
        raise HTTPException(status_code=422, detail=f"status must be one of {', '.join(STATUSES)}")
    try:
        client = await get_chatwoot_client()
        data = await client.toggle_conversation_status(_account_id(), conversation_id, body.status, body.snoozed_until)
        return SingleResponse(data=data)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.post("/conversations/{conversation_id}/assignee", response_model=SingleResponse)
async def set_assignee(conversation_id: int, body: AssigneeIn, user: AuthenticatedUser = Depends(get_current_user)):
    """Assign the conversation to an agent (and/or a team), through Chatwoot's assignments."""
    if body.assignee_id is None and body.team_id is None:
        raise HTTPException(status_code=422, detail="give assignee_id or team_id")
    try:
        client = await get_chatwoot_client()
        return SingleResponse(data=await client.assign_conversation(_account_id(), conversation_id, body.assignee_id,
                                                                     body.team_id))
    except ChatwootAPIError as e:
        raise _handle_api_error(e)


@router.get("/conversations/{conversation_id}/messages/{message_id}/attachments/{attachment_id}")
async def get_attachment(conversation_id: int, message_id: int, attachment_id: int,
                         user: AuthenticatedUser = Depends(get_current_user)):
    """The attachment's bytes, streamed from Chatwoot's storage. Only if the attachment is on that message in that
    conversation. The type is Chatwoot's; the caller decides how (and whether) to show it. 25 MB at most."""
    try:
        client = await get_chatwoot_client()
        message = await client.get_message(_account_id(), conversation_id, message_id)
    except ChatwootAPIError as e:
        raise _handle_api_error(e)
    attachment = next((a for a in (message or {}).get("attachments") or [] if a.get("id") == attachment_id), None)
    if attachment is None or not attachment.get("data_url"):
        raise HTTPException(status_code=404, detail="no such attachment")
    if (attachment.get("file_size") or 0) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail="attachment too large")
    stream = await client.open_attachment(attachment["data_url"])
    if stream.status_code != 200:
        await stream.aclose()
        raise HTTPException(status_code=502, detail=f"Chatwoot's storage answered {stream.status_code}")

    async def body():
        sent = 0
        try:
            async for chunk in stream.aiter_bytes():
                sent += len(chunk)
                if sent > MAX_ATTACHMENT_BYTES:
                    break
                yield chunk
        finally:
            await stream.aclose()

    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if stream.headers.get("content-length"):
        headers["Content-Length"] = stream.headers["content-length"]
    return StreamingResponse(body(), media_type=stream.headers.get("content-type", "application/octet-stream"),
                             headers=headers)
