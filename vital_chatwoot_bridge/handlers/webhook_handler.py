"""
Clean webhook handler with simplified models - temporary file for reference.
"""

import asyncio
import json
import logging
import uuid
from datetime import datetime
from typing import Dict, Any, Optional, List
from pydantic import ValidationError

from vital_chatwoot_bridge.core.config import get_settings
from vital_chatwoot_bridge.core.models import (
    BridgeToAgentMessage, MessageSender, MessageContext, ResponseMode,
    WebhookResponse, ErrorResponse
)
from vital_chatwoot_bridge.chatwoot.models import (
    ChatwootWebhookEvent, ChatwootWebhookMessageData
)
from vital_chatwoot_bridge.agents.aimp_message_client import AimpMessageClient
from vital_chatwoot_bridge.agents.models import AgentChatResponse
from vital_chatwoot_bridge.chatwoot.api_client import ChatwootAPIClient
from vital_chatwoot_bridge.services.api_inbox_service import APIInboxService
from vital_chatwoot_bridge.chatwoot.client_models import LoopMessageOutboundRequest
from vital_chatwoot_bridge.services.message_webhook import fire_message_event
from vital_chatwoot_bridge.routing.agent_tokens import token_for
from vital_chatwoot_bridge.routing.deliveries import get_reporter
from vital_chatwoot_bridge.routing.pauses import get_pause_store
from vital_chatwoot_bridge.routing.platform import deliver_to_platform
from vital_chatwoot_bridge.routing.routes import get_route_table

logger = logging.getLogger(__name__)


def _account_of(account: Any) -> Optional[int]:
    """The Chatwoot account id from a webhook's ``account`` object."""
    try:
        return int((account or {}).get("id")) if (account or {}).get("id") is not None else None
    except (TypeError, ValueError):
        return None


class WebhookHandler:
    """Handle Chatwoot webhook events."""
    
    def __init__(self, api_client: ChatwootAPIClient):
        self.websocket_client = AimpMessageClient()
        self.api_client = api_client
        self.settings = get_settings()
        self.api_inbox_service = APIInboxService()
        self._debouncer = None
        self.unrouted = 0           # messages for an account or inbox with no route: counted, handed to no agent

    def set_debouncer(self, debouncer) -> None:
        """Attach the message debouncer (called from lifespan after init)."""
        self._debouncer = debouncer
    
    async def handle_webhook(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle incoming webhook from Chatwoot."""
        try:
            logger.info(f"📨 REST: Received Chatwoot webhook")
            logger.info(f"📨 REST: Webhook payload keys: {list(payload.keys())}")
            
            # First, determine the event type without parsing the full payload
            event_type = payload.get("event", "unknown")
            logger.info(f"📨 REST: Processing webhook event type: {event_type}")
            
            # Route based on event type
            if event_type == "message_created":
                # Only parse as ChatwootWebhookEvent for message_created events
                webhook_event = ChatwootWebhookEvent(**payload)
                return await self._handle_message_created(webhook_event)
            else:
                logger.info(f"📨 REST: Ignoring event type: {event_type}")
                return WebhookResponse(
                    status="ignored",
                    message=f"Event type {event_type} not handled"
                ).model_dump()
        
        except Exception as e:
            logger.error(f"Webhook handling error: {str(e)}", exc_info=True)
            return ErrorResponse(
                error=f"Failed to process webhook: {str(e)}",
                error_code="webhook_processing_error"
            ).model_dump()
    
    async def _handle_message_created(self, event_data: ChatwootWebhookEvent) -> Dict[str, Any]:
        """Handle message_created webhook event."""
        try:
            # Convert integer message_type to string if needed
            message_type_str = self._normalize_message_type(event_data.message_type)
            
            # Main webhook only handles inbound messages for agent processing
            # Outbound messages are handled by separate endpoint: /api/v1/inboxes/loopmessage/messages/outbound
            
            # A public reply in an API inbox whose route has from_email is emailed to the contact as well
            if message_type_str == "outgoing" and not event_data.private:
                emailed = await self._email_api_inbox_reply(event_data)
                if emailed is not None:
                    return emailed

            # Check if this is an incoming message (from customer)
            if message_type_str != "incoming":
                logger.debug(f"Ignoring message type {message_type_str} ({event_data.message_type}) for message {event_data.id}")
                return WebhookResponse(
                    status="ignored",
                    message=f"Message type {message_type_str} ignored"
                ).model_dump()
            
            # Check if sender is an agent (not a contact) to prevent responding to our own messages
            sender_type = event_data.sender.get("type", "").lower()
            if sender_type == "user" or sender_type == "agent":
                logger.debug(f"Ignoring message from agent/user {event_data.id}")
                return WebhookResponse(
                    status="ignored",
                    message="Agent/user message ignored"
                ).model_dump()
            
            # Find agent configuration for this inbox
            inbox_id = None
            if "inbox_id" in event_data.conversation:
                inbox_id = str(event_data.conversation.get("inbox_id"))
            elif hasattr(event_data, 'inbox') and event_data.inbox:
                inbox_id = str(event_data.inbox.get("id")) if isinstance(event_data.inbox, dict) else None
            
            if not inbox_id:
                logger.error(f"Could not extract inbox_id from webhook payload")
                return WebhookResponse(
                    status="error",
                    message="Could not extract inbox_id from payload"
                ).model_dump()
            
            logger.info(f"🎯 WEBHOOK: Extracted inbox_id: '{inbox_id}' from webhook payload")

            account_id = _account_of(event_data.account)
            route = get_route_table().get(account_id, inbox_id)
            if not route:
                logger.warning(f"No agent configured for account {account_id} inbox {inbox_id}")
                self.unrouted += 1
                await get_reporter().report(app=None, account_id=account_id or 0, inbox_id=inbox_id,
                                            conversation_id=event_data.conversation.get("id"), message_id=event_data.id,
                                            agent_id=None, status="unrouted", attempts=0)
                return WebhookResponse(
                    status="ignored",
                    message=f"No agent configured for inbox {inbox_id}"
                ).model_dump()

            paused = await get_pause_store().get(route.account_id, inbox_id)
            if paused:
                logger.info(f"⏸️  WEBHOOK: inbox {inbox_id} of account {route.account_id} is paused: message "
                            f"{event_data.id} not handed to {route.agent_id}")
                await get_reporter().report(app=route.app, account_id=route.account_id, inbox_id=inbox_id,
                                            conversation_id=event_data.conversation.get("id"), message_id=event_data.id,
                                            agent_id=route.agent_id, status="paused", attempts=0)
                return WebhookResponse(status="ignored", message=f"Inbox {inbox_id} is paused").model_dump()

            if route.deliver == "platform":         # to the app's platform, never debounced or copied
                return await deliver_to_platform(route, event_data)
            if not (event_data.content or "").strip():
                # only a photo, voice note or file: agents take text (before, such a message failed to parse)
                logger.info(f"📎 WEBHOOK: message {event_data.id} has no text; not handed to {route.agent_id}")
                return WebhookResponse(status="ignored", message="No text in the message").model_dump()

            inbox_mapping = route.mapping()
            agent_config = inbox_mapping.agent_config
            logger.info(f"🎯 WEBHOOK: Selected agent '{agent_config.agent_id}' for inbox '{inbox_id}' ({inbox_mapping.inbox_name})")

            # --- Debounce path ---
            if self._debouncer is not None:
                result = await self._debouncer.handle_message(
                    message_id=str(event_data.id),
                    conversation_id=str(event_data.conversation.get("id")),
                    content=event_data.content or "",
                    inbox_id=inbox_id,
                    full_payload={
                        "event_data": event_data.model_dump(),
                        "inbox_mapping_inbox_id": inbox_mapping.inbox_id,
                        "account_id": route.account_id,
                    },
                )
                if result == "duplicate":
                    return WebhookResponse(
                        status="ignored",
                        message="Duplicate message (dedup)"
                    ).model_dump()
                elif result == "buffered":
                    return WebhookResponse(
                        status="accepted",
                        message="Message buffered for debounce"
                    ).model_dump()
                # result == "passthrough" — continue to immediate processing below

            # Extract email subject from content_attributes if present
            email_attrs = event_data.content_attributes.get("email", {})
            subject = email_attrs.get("subject") if isinstance(email_attrs, dict) else None

            # Fire message event webhook (R1: Chatwoot inbound)
            sender_phone = event_data.sender.get("phone_number")
            sender_email_addr = event_data.sender.get("email")
            channel = event_data.conversation.get("channel", "web_widget")
            await fire_message_event(
                direction="inbound",
                channel=self._detect_channel(channel, inbox_id),
                delivery_method="chatwoot",
                contact={
                    "identifier": sender_phone or sender_email_addr or str(event_data.sender.get("id", "")),
                    "name": event_data.sender.get("name"),
                    "email": sender_email_addr,
                    "phone_number": sender_phone,
                },
                message={"content": event_data.content, "subject": subject},
                metadata={
                    "source": "chatwoot_webhook",
                    "inbox_id": inbox_id,
                    "inbox_name": inbox_mapping.inbox_name,
                    "conversation_id": str(event_data.conversation.get("id", "")),
                    "chatwoot_message_id": str(event_data.id),
                    "sender_type": "contact",
                },
            )

            # Create bridge message
            message_id = str(uuid.uuid4())
            bridge_message = BridgeToAgentMessage(
                message_id=message_id,
                inbox_id=inbox_id,
                inbox_name=inbox_mapping.inbox_name,
                aimp_intent_type=inbox_mapping.aimp_intent_type,
                conversation_id=event_data.conversation.get("id"),
                chatwoot_account_id=route.account_id,
                chatwoot_message_id=event_data.id,
                app=route.app,
                content=event_data.content,
                subject=subject,
                sender=MessageSender(
                    id=str(event_data.sender.get("id", "unknown")),
                    name=event_data.sender.get("name", "Unknown"),
                    email=event_data.sender.get("email"),
                    phone=event_data.sender.get("phone_number"),
                    type=event_data.sender.get("type", "contact")
                ),
                context=MessageContext(
                    channel=event_data.conversation.get("channel", "web_widget"),
                    created_at=datetime.fromisoformat(event_data.created_at.replace('Z', '+00:00')),
                    additional_attributes=event_data.conversation.get("additional_attributes", {})
                ),
                response_mode=ResponseMode.SYNC
            )
            
            logger.info(f"Sending message {message_id} to agent {agent_config.agent_id}")

            # Hand it to the agent, with the route's retries; the outcome is reported
            responses = await self._deliver(route, bridge_message, event_data.conversation.get("id"), event_data.id)
            
            if responses:
                account_id = event_data.account.get("id")
                conversation_id = event_data.conversation.get("id")
                
                channel = event_data.conversation.get("channel", "")
                sender_email = event_data.sender.get("email")

                delivered_count = 0
                for response in responses:
                    if response.success and response.deliver_to_chatwoot:
                        if "Email" in channel and sender_email and inbox_mapping.from_email:
                            await self._send_email_via_mailgun(
                                account_id,
                                conversation_id,
                                response.content,
                                recipient_email=sender_email,
                                subject=subject,
                                from_email=inbox_mapping.from_email,
                            )
                        else:
                            await self._post_response_to_chatwoot(
                                account_id,
                                conversation_id,
                                response.content,
                                private=False,
                                inbox_id=inbox_id
                            )
                        delivered_count += 1
                    elif response.success:
                        logger.info(f"📨 Response received but not posted to Chatwoot (deliver_to_chatwoot=False)")
                
                # Always return response content in webhook response
                first_response = responses[0]
                return WebhookResponse(
                    status="processed_sync",
                    message=f"Message processed: {len(responses)} response(s), {delivered_count} delivered to Chatwoot",
                    data={
                        "response_content": first_response.content,
                        "total_responses": len(responses),
                        "delivered_to_chatwoot": delivered_count,
                    }
                ).model_dump()
            else:
                # Agent returned no responses — log but do NOT send a
                # customer-facing fallback so the conversation stays clean.
                logger.warning(
                    f"⚠️ Agent returned no responses for conversation "
                    f"{event_data.conversation.get('id')} (message {message_id})"
                )
                
                return WebhookResponse(
                    status="processed_no_response",
                    message="Agent returned no responses"
                ).model_dump()
        
        except ValidationError as e:
            logger.error(f"Invalid message_created payload: {e}")
            return ErrorResponse(
                error="invalid_payload",
                error_code="invalid_payload"
            ).model_dump()
        
        except Exception as e:
            logger.error(f"Error processing message: {str(e)}", exc_info=True)
            return ErrorResponse(
                error="processing_error",
                error_code="message_processing_failed"
            ).model_dump()
    
    async def _handle_outbound_message(self, event_data: ChatwootWebhookEvent) -> Dict[str, Any]:
        """Handle outbound message for LoopMessage integration."""
        try:
            # Private notes are internal only — Chatwoot still fires webhooks for
            # them, but they must never be delivered to the contact.
            if event_data.private:
                logger.info(
                    f"🔒 Ignoring private note {event_data.id} — internal notes are not sent to LoopMessage"
                )
                return WebhookResponse(
                    status="ignored",
                    message="Private note ignored"
                ).model_dump()

            # Extract inbox information - use internal inbox ID from conversation
            chatwoot_inbox_id = None
            if "inbox_id" in event_data.conversation:
                chatwoot_inbox_id = str(event_data.conversation.get("inbox_id"))
            elif hasattr(event_data, 'inbox') and event_data.inbox:
                chatwoot_inbox_id = str(event_data.inbox.get("id")) if isinstance(event_data.inbox, dict) else None
            
            if not chatwoot_inbox_id:
                logger.error(f"Could not extract chatwoot_inbox_id from outbound message webhook")
                return WebhookResponse(
                    status="error",
                    message="Could not extract chatwoot_inbox_id from payload"
                ).model_dump()
            
            logger.info(f"📤 WEBHOOK: Processing outbound message for Chatwoot inbox ID: {chatwoot_inbox_id}")
            
            # Check if this is an API inbox by looking up the internal Chatwoot inbox ID
            logger.info(f"🔍 DEBUG: Looking up API inbox config for Chatwoot inbox ID: {chatwoot_inbox_id}")
            api_inbox_config = self.settings.get_api_inbox_by_chatwoot_id(chatwoot_inbox_id)
            logger.info(f"🔍 DEBUG: API inbox config result: {api_inbox_config}")
            if not api_inbox_config:
                logger.info(f"🔍 DEBUG: Chatwoot inbox ID {chatwoot_inbox_id} is not an API inbox, ignoring outbound message")
                return WebhookResponse(
                    status="ignored",
                    message="Not an API inbox"
                ).model_dump()
            
            # Check if it's specifically a LoopMessage inbox that supports outbound
            logger.info(f"🔍 DEBUG: Found API inbox config: {api_inbox_config.name}")
            logger.info(f"🔍 DEBUG: API inbox identifier: {api_inbox_config.inbox_identifier}")
            
            # Check if this is the LoopMessage inbox by comparing with known LoopMessage config
            loopmessage_config = self.settings.get_api_inbox_config("loopmessage")
            if not loopmessage_config or api_inbox_config.inbox_identifier != loopmessage_config.inbox_identifier:
                logger.info(f"🔍 DEBUG: This is not the LoopMessage inbox (found: {api_inbox_config.name}), ignoring outbound message")
                return WebhookResponse(
                    status="ignored",
                    message="Not a LoopMessage inbox"
                ).model_dump()
            
            if not api_inbox_config.supports_outbound:
                logger.debug(f"LoopMessage inbox does not support outbound messages")
                return WebhookResponse(
                    status="ignored",
                    message="LoopMessage inbox does not support outbound"
                ).model_dump()
            
            # Check sender type - only allow agent/bot responses, NOT customer messages
            sender_type = event_data.sender.get("type", "").lower()
            logger.info(f"🔍 DEBUG: Sender type: {sender_type}")
            
            # Only process outbound messages from agents/bots, NOT from customers
            if sender_type in ["contact"]:
                logger.info(f"🔍 DEBUG: Ignoring outbound message from {sender_type} - customer messages should not be sent back to customer")
                return WebhookResponse(
                    status="ignored",
                    message=f"Customer message ignored - not sending back to customer"
                ).model_dump()
            
            # Only exclude system messages and customer messages
            if sender_type in ["system"]:
                logger.info(f"🔍 DEBUG: Ignoring outbound message from {sender_type} - system messages not sent to LoopMessage")
                return WebhookResponse(
                    status="ignored",
                    message=f"System message ignored"
                ).model_dump()
            
            # Only allow agent/bot responses to be sent outbound
            if sender_type in ["user", "agent", "agent_bot", "bot"]:
                logger.info(f"🔍 DEBUG: Processing outbound message from {sender_type}")
            else:
                logger.info(f"🔍 DEBUG: Unknown sender type {sender_type} - ignoring to be safe")
                return WebhookResponse(
                    status="ignored",
                    message=f"Unknown sender type {sender_type} ignored"
                ).model_dump()
            
            # For outbound webhooks, try to extract phone number from conversation metadata first
            contact_phone = None
            
            # Check if phone number is available in conversation meta or other fields
            logger.info(f"🔍 DEBUG: Checking webhook payload for phone number")
            logger.info(f"🔍 DEBUG: Full conversation data: {event_data.conversation}")
            
            # Try to get phone from conversation meta if available
            if "meta" in event_data.conversation:
                meta = event_data.conversation["meta"]
                logger.info(f"🔍 DEBUG: Conversation meta: {meta}")
                if "sender" in meta:
                    sender_info = meta["sender"]
                    contact_phone = sender_info.get("phone_number") or sender_info.get("phone")
                    logger.info(f"🔍 DEBUG: Phone from conversation meta.sender: {contact_phone}")
            
            # If no phone number found, try API call as fallback (will fail with bot token)
            if not contact_phone:
                try:
                    conversation_id = event_data.conversation.get("id")
                    logger.info(f"🔍 DEBUG: No phone in webhook payload, trying Chatwoot API for conversation {conversation_id}")
                    
                    # Create Chatwoot API client instance
                    from vital_chatwoot_bridge.chatwoot.api_client import ChatwootAPIClient
                    api_client = ChatwootAPIClient()
                    
                    conversation_data = await api_client.get_conversation(
                        account_id=self.settings.chatwoot_account_id,
                        conversation_id=conversation_id
                    )
                    
                    if conversation_data:
                        logger.info(f"🔍 DEBUG: Fetched conversation data from API")
                        
                        # Convert Pydantic model to dict if needed
                        if hasattr(conversation_data, 'model_dump'):
                            conversation_dict = conversation_data.model_dump()
                        elif hasattr(conversation_data, 'dict'):
                            conversation_dict = conversation_data.dict()
                        else:
                            conversation_dict = conversation_data
                        
                        # Try to get contact phone from the API response
                        if "contact" in conversation_dict:
                            contact_info = conversation_dict["contact"]
                            contact_phone = contact_info.get("phone_number") or contact_info.get("phone")
                            logger.info(f"🔍 DEBUG: Phone from API contact: {contact_phone}")
                        
                        # Try meta sender if available
                        if not contact_phone and "meta" in conversation_dict and "sender" in conversation_dict["meta"]:
                            sender_info = conversation_dict["meta"]["sender"]
                            contact_phone = sender_info.get("phone_number") or sender_info.get("phone")
                            logger.info(f"🔍 DEBUG: Phone from API meta.sender: {contact_phone}")
                    else:
                        logger.warning(f"🔍 DEBUG: No conversation data returned from API")
                        
                except Exception as e:
                    logger.warning(f"🔍 DEBUG: Error fetching conversation from API: {e}")
            
            logger.info(f"🔍 DEBUG: Final phone number: {contact_phone}")
            if not contact_phone:
                logger.warning(f"🔍 DEBUG: Could not extract phone number for LoopMessage outbound message - ignoring this webhook call")
                return WebhookResponse(
                    status="ignored",
                    message="Could not extract phone number - likely duplicate webhook call"
                ).model_dump()
            
            # Get agent information
            agent_name = "Chatwoot Agent"
            if event_data.sender.get("type") in ["user", "agent"]:
                agent_name = event_data.sender.get("name", "Chatwoot Agent")
            
            logger.info(f"🔍 DEBUG: Agent name: {agent_name}")
            logger.info(f"🔍 DEBUG: Message content: {event_data.content}")
            
            # Create LoopMessage outbound request
            outbound_request = LoopMessageOutboundRequest(
                phone_number=contact_phone,
                message_content=event_data.content,
                conversation_id=str(event_data.conversation.get("id")),
                chatwoot_message_id=str(event_data.id),
                agent_name=agent_name
            )
            
            logger.info(f"📤 WEBHOOK: Sending LoopMessage to {contact_phone}: {event_data.content[:50]}...")
            logger.info(f"🔍 DEBUG: About to call process_loopmessage_outbound")
            
            # Process the outbound message via API inbox service
            result = await self.api_inbox_service.process_loopmessage_outbound(outbound_request)
            logger.info(f"🔍 DEBUG: LoopMessage API result: {result}")
            
            logger.info(f"✅ WEBHOOK: LoopMessage outbound processed successfully")

            # Fire message event webhook (S7: LoopMessage outbound)
            await fire_message_event(
                direction="outbound",
                channel="imessage",
                delivery_method="loopmessage",
                contact={"identifier": contact_phone, "phone_number": contact_phone},
                message={"content": event_data.content},
                metadata={
                    "source": "loopmessage_outbound",
                    "conversation_id": str(event_data.conversation.get("id", "")),
                    "chatwoot_message_id": str(event_data.id),
                    "sender_type": "agent",
                    "agent_name": agent_name,
                },
                delivery={
                    "status": "sent",
                    "provider_id": result.get("loopmessage_result", {}).get("message_id"),
                },
            )

            return WebhookResponse(
                status="processed",
                message="LoopMessage outbound sent successfully",
                data={
                    "phone_number": contact_phone,
                    "delivery_status": result.get("delivery_status", "unknown"),
                    "loopmessage_message_id": result.get("loopmessage_result", {}).get("message_id")
                }
            ).model_dump()
            
        except Exception as e:
            logger.error(f"Error processing LoopMessage outbound: {str(e)}", exc_info=True)
            return WebhookResponse(
                status="error",
                message=f"Failed to process LoopMessage outbound: {str(e)}"
            ).model_dump()
    
    async def _handle_conversation_created(self, event_data: ChatwootWebhookMessageData) -> Dict[str, Any]:
        """Handle conversation_created webhook event."""
        try:
            logger.info(f"New conversation created: {event_data.conversation.get('id')} in inbox {event_data.conversation.get('inbox_id')}")
            
            return WebhookResponse(
                status="acknowledged",
                message=f"Conversation {event_data.conversation.get('id')} created"
            ).model_dump()
        
        except ValidationError as e:
            logger.error(f"Invalid conversation_created payload: {e}")
            return ErrorResponse(
                error="invalid_payload",
                error_code="invalid_payload"
            ).model_dump()
        
        except Exception as e:
            logger.error(f"Error processing conversation creation: {str(e)}", exc_info=True)
            return ErrorResponse(
                error="processing_error",
                error_code="conversation_creation_failed"
            ).model_dump()
    
    async def _handle_webwidget_triggered(self, event_data: ChatwootWebhookMessageData) -> Dict[str, Any]:
        """Handle webwidget_triggered webhook event."""
        try:
            logger.info(f"Web widget triggered for contact {event_data.sender.get('id')} in inbox {event_data.conversation.get('inbox_id')}")
            
            return WebhookResponse(
                status="acknowledged",
                message="Web widget triggered"
            ).model_dump()
        
        except ValidationError as e:
            logger.error(f"Invalid webwidget_triggered payload: {e}")
            return ErrorResponse(
                error="invalid_payload",
                error_code="invalid_payload"
            ).model_dump()
        
        except Exception as e:
            logger.error(f"Error processing web widget trigger: {str(e)}", exc_info=True)
            return ErrorResponse(
                error="processing_error",
                error_code="webwidget_processing_failed"
            ).model_dump()
    
    async def _deliver(self, route, bridge_message: BridgeToAgentMessage, conversation_id, chatwoot_message_id) -> List[AgentChatResponse]:
        """Hand a message to its route's agent, trying again up to the route's retries, and report the outcome. An
        agent that answers with nothing has still received the message: that is delivered."""
        agent = route.agent
        reporter = get_reporter()
        attempts, error = 0, None
        for attempt in range(route.retries + 1):
            attempts = attempt + 1
            try:
                token = await token_for(route.agent_auth)
                responses = await self.websocket_client.send_message_with_responses(
                    agent.websocket_url, bridge_message, timeout=agent.timeout_seconds,
                    max_responses=getattr(agent, "max_responses", 5), strict=True,
                    **({"jwt_token": token, "jwt_mode": "payload"} if token else {}))
            except Exception as e:  # noqa: BLE001 - any failure to reach the agent is retried, then reported
                error = f"{type(e).__name__}: {e}"
                reporter.agent_result(agent.agent_id, agent.websocket_url, ok=False, error=error)
                logger.warning(f"🔁 DELIVERY: attempt {attempts} of {route.retries + 1} to {agent.agent_id} failed: {error}")
                if attempt < route.retries:
                    await asyncio.sleep(min(2 ** attempt, 10))
                continue
            reporter.agent_result(agent.agent_id, agent.websocket_url, ok=True)
            await reporter.report(app=route.app, account_id=route.account_id, inbox_id=route.inbox_id,
                                  conversation_id=conversation_id, message_id=chatwoot_message_id,
                                  agent_id=agent.agent_id, status="delivered", attempts=attempts)
            return responses
        await reporter.report(app=route.app, account_id=route.account_id, inbox_id=route.inbox_id,
                              conversation_id=conversation_id, message_id=chatwoot_message_id, agent_id=agent.agent_id,
                              status="failed", attempts=attempts, error=error)
        return []

    async def _send_message_to_agent(self, agent_config, bridge_message: BridgeToAgentMessage) -> List[AgentChatResponse]:
        """Send message to agent and handle multiple responses."""
        try:
            # Send message and get all responses
            responses = await self.websocket_client.send_message_with_responses(
                agent_config.websocket_url,
                bridge_message,
                timeout=agent_config.timeout_seconds,
                max_responses=getattr(agent_config, 'max_responses', 5)
            )
            
            return responses
        
        except Exception as e:
            logger.error(f"Error sending message to agent: {str(e)}")
            return []
    
    async def _send_email_via_mailgun(
        self,
        account_id: int,
        conversation_id: int,
        content: str,
        recipient_email: str,
        subject: Optional[str] = None,
        from_email: Optional[str] = None,
    ):
        """Send agent response via Mailgun and record as private note in Chatwoot."""
        try:
            from vital_chatwoot_bridge.integrations.mailgun_client import MailgunClient, MailgunClientError

            if not self.settings.mailgun:
                logger.error("❌ Mailgun not configured — cannot send email response")
                return

            # Wrap plain text in basic HTML
            html_content = (
                "<!DOCTYPE html>\n"
                '<html lang="en">\n<head>\n'
                '<meta charset="utf-8">\n'
                '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
                "</head>\n<body>\n"
                f"<p>{content}</p>\n"
                "</body>\n</html>"
            )

            reply_subject = f"Re: {subject}" if subject else self.settings.mailgun.reply_subject

            mg_client = MailgunClient(self.settings.mailgun)
            try:
                mg_result = await mg_client.send_email(
                    to=recipient_email,
                    subject=reply_subject,
                    html=html_content,
                    from_email=from_email,
                )
            except MailgunClientError as mge:
                logger.error(f"❌ Mailgun send failed for agent response: {mge}")
                return
            finally:
                await mg_client.close()

            mailgun_id = mg_result.get("id", "")
            record_content = (
                f"📧 **Email sent via Mailgun**\n\n"
                f"**To:** {recipient_email}\n"
                f"**Subject:** {reply_subject}\n"
                f"**Mailgun ID:** {mailgun_id}\n\n"
                f"---\n\n"
                f"{content}"
            )

            await self.api_client.send_message(
                account_id=account_id,
                conversation_id=conversation_id,
                content=record_content,
                message_type="outgoing",
                private=True,
            )
            logger.info(f"📧 Agent response sent via Mailgun to {recipient_email}, recorded in conversation {conversation_id}")

            # Fire message event webhook (S6: agent auto-reply email)
            await fire_message_event(
                direction="outbound",
                channel="email",
                delivery_method="agent_reply",
                contact={"identifier": recipient_email, "email": recipient_email},
                message={"content": content, "subject": reply_subject},
                metadata={
                    "source": "agent_auto_reply_email",
                    "conversation_id": str(conversation_id),
                    "sender_type": "bot",
                },
                delivery={"status": "sent", "provider_id": mailgun_id},
            )

        except Exception as e:
            logger.error(f"Failed to send email via Mailgun: {str(e)}", exc_info=True)

    async def _post_response_to_chatwoot(self, account_id: int, conversation_id: int, content: str, private: bool = False, inbox_id: str = None):
        """Post response back to Chatwoot."""
        try:
            # URL shortening for SMS inboxes
            if inbox_id and self.settings.url_shortener and self.settings.url_shortener.enabled:
                if not self.settings.url_shortener.sms_only or str(inbox_id) in self.settings.url_shortener.sms_inbox_ids:
                    from vital_chatwoot_bridge.integrations.url_shortener import get_shortener
                    shortener = get_shortener()
                    if shortener:
                        content = await shortener.shorten_urls_in_text(content)

            await self.api_client.send_message(
                account_id=account_id,
                conversation_id=conversation_id,
                content=content,
                message_type="outgoing",
                private=private,
            )
            logger.info(f"Posted response to Chatwoot conversation {conversation_id}")

            # Fire message event webhook (S5: agent auto-reply via Chatwoot)
            await fire_message_event(
                direction="outbound",
                channel=self._detect_channel_for_inbox(inbox_id),
                delivery_method="agent_reply",
                contact={},
                message={"content": content},
                metadata={
                    "source": "agent_auto_reply",
                    "inbox_id": inbox_id or "",
                    "conversation_id": str(conversation_id),
                    "sender_type": "bot",
                },
            )
        
        except Exception as e:
            logger.error(f"Failed to post response to Chatwoot: {str(e)}")
    
    async def handle_debounced_batch(
        self, conversation_id: str, concatenated_content: str, meta: Dict[str, Any]
    ) -> None:
        """Called by the debouncer drain worker when a batch is ready.

        Sends the concatenated content to the agent and posts the response
        back to Chatwoot.
        """
        try:
            last_payload = meta.get("last_message_payload", {})
            event_dict = last_payload.get("event_data", {})
            inbox_id = meta.get("inbox_id", "")

            # Rebuild the inbox mapping from the routes
            route = get_route_table().get(last_payload.get("account_id") or _account_of(event_dict.get("account", {})),
                                          inbox_id)
            if not route or route.deliver == "platform":
                logger.error(f"⏱️  DEBOUNCE-DRAIN: No agent mapping for inbox {inbox_id}")
                return
            inbox_mapping = route.mapping()
            agent_config = inbox_mapping.agent_config

            # Extract context from the last message payload
            conversation = event_dict.get("conversation", {})
            sender = event_dict.get("sender", {})
            content_attributes = event_dict.get("content_attributes", {})
            account = event_dict.get("account", {})

            email_attrs = content_attributes.get("email", {})
            subject = email_attrs.get("subject") if isinstance(email_attrs, dict) else None

            message_id = str(uuid.uuid4())
            bridge_message = BridgeToAgentMessage(
                message_id=message_id,
                inbox_id=inbox_id,
                inbox_name=inbox_mapping.inbox_name,
                aimp_intent_type=inbox_mapping.aimp_intent_type,
                conversation_id=conversation.get("id"),
                chatwoot_account_id=route.account_id,
                chatwoot_message_id=event_dict.get("id"),
                app=route.app,
                content=concatenated_content,
                subject=subject,
                sender=MessageSender(
                    id=str(sender.get("id", "unknown")),
                    name=sender.get("name", "Unknown"),
                    email=sender.get("email"),
                    phone=sender.get("phone_number"),
                    type=sender.get("type", "contact")
                ),
                context=MessageContext(
                    channel=conversation.get("channel", "web_widget"),
                    created_at=datetime.utcnow(),
                    additional_attributes=conversation.get("additional_attributes", {})
                ),
                response_mode=ResponseMode.SYNC
            )

            # Fire inbound message event webhook (R1: debounced inbound)
            sender_phone = sender.get("phone_number")
            sender_email_addr = sender.get("email")
            await fire_message_event(
                direction="inbound",
                channel=self._detect_channel_for_inbox(inbox_id),
                delivery_method="chatwoot",
                contact={
                    "identifier": sender_phone or sender_email_addr or str(sender.get("id", "")),
                    "name": sender.get("name"),
                    "email": sender_email_addr,
                    "phone_number": sender_phone,
                },
                message={"content": concatenated_content, "subject": subject},
                metadata={
                    "source": "chatwoot_webhook",
                    "inbox_id": inbox_id,
                    "inbox_name": inbox_mapping.inbox_name,
                    "conversation_id": str(conversation_id),
                    "message_count": meta.get("message_count", 1),
                    "sender_type": "contact",
                    "debounced": True,
                },
            )

            logger.info(
                f"⏱️  DEBOUNCE-DRAIN: Sending batched message to agent "
                f"{agent_config.agent_id} for conv={conversation_id} "
                f"({meta.get('message_count', '?')} msgs, {len(concatenated_content)} chars)"
            )

            responses = await self._deliver(route, bridge_message, conversation.get("id"), event_dict.get("id"))

            if responses:
                account_id = account.get("id")
                conv_id_int = conversation.get("id")
                channel = conversation.get("channel", "")
                sender_email = sender.get("email")

                for response in responses:
                    if response.success and response.deliver_to_chatwoot:
                        if "Email" in channel and sender_email and inbox_mapping.from_email:
                            await self._send_email_via_mailgun(
                                account_id, conv_id_int, response.content,
                                recipient_email=sender_email,
                                subject=subject,
                                from_email=inbox_mapping.from_email,
                            )
                        else:
                            await self._post_response_to_chatwoot(
                                account_id, conv_id_int, response.content,
                                private=False, inbox_id=inbox_id
                            )
            else:
                logger.warning(
                    f"⏱️  DEBOUNCE-DRAIN: Agent returned no responses for conv={conversation_id}"
                )

        except Exception as e:
            logger.error(
                f"⏱️  DEBOUNCE-DRAIN: Error processing batch for conv={conversation_id}: {e}",
                exc_info=True,
            )

    def _detect_channel(self, chatwoot_channel: str, inbox_id: Optional[str] = None) -> str:
        """Map Chatwoot channel string / inbox ID to normalized channel name."""
        ch = (chatwoot_channel or "").lower()
        if "email" in ch:
            return "email"
        if "sms" in ch or "twilio" in ch:
            return "sms"
        if inbox_id:
            return self._detect_channel_for_inbox(inbox_id)
        return "web"

    def _detect_channel_for_inbox(self, inbox_id: Optional[str]) -> str:
        """Best-effort channel detection from inbox ID alone."""
        if not inbox_id:
            return "web"
        # Check inbox mapping for from_phone / from_email
        mapping = self.settings.get_inbox_mapping(str(inbox_id))
        if mapping:
            if mapping.from_phone:
                return "sms"
            if mapping.from_email:
                return "email"
        # Check if it's an SMS inbox via url_shortener config
        if self.settings.is_sms_inbox(inbox_id):
            return "sms"
        # Check API inboxes
        api_cfg = self.settings.get_api_inbox_by_chatwoot_id(inbox_id)
        if api_cfg:
            mtypes = api_cfg.message_types
            if "imessage" in mtypes:
                return "imessage"
            if "sms" in mtypes:
                return "sms"
            if "email" in mtypes:
                return "email"
        return "web"

    async def _email_api_inbox_reply(self, event_data: ChatwootWebhookEvent) -> Optional[Dict[str, Any]]:
        """An API inbox (a contact form, say) has no channel back to the contact, so a public reply there is emailed
        from the route's ``from_email``, once per message: through Mailgun, else SMTP (which may send as its own
        ``from_email`` instead). None when this message isn't such a reply."""
        conversation = event_data.conversation or {}
        if conversation.get("channel") != "Channel::Api" or not (event_data.content or "").strip():
            return None
        inbox_id = str(conversation.get("inbox_id") or (event_data.inbox or {}).get("id") or "")
        route = get_route_table().get(_account_of(event_data.account), inbox_id)
        mailgun, smtp = self.settings.mailgun, getattr(self.settings, "smtp", None)
        if route is None or not route.from_email:
            return None
        contact = ((conversation.get("meta") or {}).get("sender") or {})
        to = contact.get("email")
        if not to or (mailgun is None and smtp is None):
            logger.warning(f"reply {event_data.id} in API inbox {inbox_id} not emailed: "
                           f"{'no address for the contact' if not to else 'neither Mailgun nor SMTP is configured'}")
            return WebhookResponse(status="ignored", message="reply not emailed").model_dump()
        mail_subject = (conversation.get("additional_attributes") or {}).get("mail_subject")
        subject = f"Re: {mail_subject}" if mail_subject else (route.reply_subject or f"Re: your message to {route.inbox_name}")

        async def send():
            if mailgun is not None:
                from vital_chatwoot_bridge.integrations.mailgun_client import MailgunClient
                async with MailgunClient(mailgun) as mg:
                    return await mg.send_email(to=to, subject=subject, text=event_data.content,
                                               from_email=route.from_email, reply_to=route.from_email)
            from vital_chatwoot_bridge.integrations.smtp_client import SmtpClient
            sender = smtp.from_email or route.from_email
            async with SmtpClient(smtp) as mail:
                return await mail.send_email(to=to, subject=subject, text=event_data.content, from_email=sender,
                                             reply_to=sender)

        from vital_chatwoot_bridge.routing.idempotency import InProgress, get_idempotency_store
        try:
            _, replayed = await get_idempotency_store().run(f"{route.account_id}:emailed", str(event_data.id), send)
        except InProgress:
            return WebhookResponse(status="ignored", message="already being emailed").model_dump()
        except Exception as e:
            logger.error(f"reply {event_data.id} in API inbox {inbox_id}: email failed ({type(e).__name__})")
            return WebhookResponse(status="error", message="reply not emailed").model_dump()
        logger.info(f"reply {event_data.id} in API inbox {inbox_id} emailed{' (already)' if replayed else ''}")
        return WebhookResponse(status="success", message="reply emailed").model_dump()

    def _normalize_message_type(self, message_type) -> str:
        """Convert integer message_type to string format."""
        if isinstance(message_type, int):
            # Chatwoot integer message types: 0=incoming, 1=outgoing, 2=activity/template
            if message_type == 0:
                return "incoming"
            elif message_type == 1:
                return "outgoing"
            elif message_type == 2:
                return "activity"
            else:
                return "unknown"
        elif isinstance(message_type, str):
            return message_type.lower()
        else:
            return "unknown"
