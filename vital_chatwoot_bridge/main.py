"""
Main entry point for the Vital Chatwoot Bridge FastAPI application.
"""

import asyncio
import json
import logging
import os
import uvicorn
from contextlib import asynccontextmanager
from typing import Dict, Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

# Load .env file in development (ECS injects env vars directly). CW_BRIDGE_ENV_FILE names the file to load instead,
# or "none" to load nothing: a launcher that sets every variable itself keeps a stray .env out.
if os.getenv("CW_BRIDGE__app__environment") != "production":
    from dotenv import load_dotenv
    _env_file = os.getenv("CW_BRIDGE_ENV_FILE")
    if _env_file is None:
        load_dotenv()
    elif _env_file.lower() != "none":
        load_dotenv(_env_file)

from vital_chatwoot_bridge.core.config import get_settings
from vital_chatwoot_bridge.api.routes import health_router
from vital_chatwoot_bridge.api.api_inbox_routes import api_inbox_router
from vital_chatwoot_bridge.api.chatwoot_management_routes import router as chatwoot_management_router
from vital_chatwoot_bridge.api.chatwoot_management_routes import ACCOUNT_PREFIX as MANAGEMENT_ACCOUNT_PREFIX
from vital_chatwoot_bridge.api.chatwoot_management_routes import PREFIX as MANAGEMENT_PREFIX
from vital_chatwoot_bridge.handlers.webhook_handler import WebhookHandler
from vital_chatwoot_bridge.routing.routes import get_route_table
from vital_chatwoot_bridge.api.routing_routes import router as routing_router
from vital_chatwoot_bridge.chatwoot.api_client import get_chatwoot_client, close_chatwoot_client
from vital_chatwoot_bridge.utils.webhook_security import verify_webhook_signature, log_webhook_headers

# Configure logging using centralized utility
from vital_chatwoot_bridge.utils.logging_config import get_logger
logger = get_logger(__name__)

settings = get_settings()

# Global instances
webhook_handler: WebhookHandler = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global webhook_handler
    
    logger.info("Starting Vital Chatwoot Bridge...")

    if settings.dry_run:
        banner = "!" * 72
        logger.warning(banner)
        logger.warning("🧪 DRY RUN MODE ENABLED (CW_BRIDGE__app__dry_run=true)")
        if settings.dry_run_record_notes:
            logger.warning("   Outbound messages are recorded as private notes in Chatwoot.")
        else:
            logger.warning("   Outbound messages are NOT written to Chatwoot (dry_run_record_notes=false).")
        logger.warning("   Inbound messages are NOT written to Chatwoot.")
        logger.warning("   Mailgun, Gmail, Zoom SMS and LoopMessage sends are skipped.")
        logger.warning(banner)

    debouncer = None        # set before anything can fail, so shutdown doesn't hide a start-up error behind its own
    try:
        # Initialize Chatwoot API client
        chatwoot_client = await get_chatwoot_client()
        
        # Initialize webhook handler (now uses per-message WebSocket client)
        webhook_handler = WebhookHandler(chatwoot_client)
        
        # Health check
        api_healthy = await chatwoot_client.health_check()
        if api_healthy:
            logger.info("✅ Chatwoot API connection verified")
        else:
            logger.warning("⚠️  Chatwoot API connection failed - continuing anyway")
        
        # Initialize webhook worker pool for Attentive rate limiting
        from vital_chatwoot_bridge.services.webhook_queue import (
            create_queue, WebhookWorkerPool, set_worker_pool,
        )
        from vital_chatwoot_bridge.services.api_inbox_service import APIInboxService
        from vital_chatwoot_bridge.chatwoot.client_models import AttentiveWebhookRequest

        async def _attentive_queue_handler(raw_payload: dict) -> None:
            """Process a single Attentive webhook payload from the queue."""
            try:
                validated = AttentiveWebhookRequest(**raw_payload)
                svc = APIInboxService()
                await svc.process_attentive_webhook(validated)
            except Exception as exc:
                logger.error(f"❌ Queue handler error: {exc}", exc_info=True)

        try:
            queue = create_queue(
                backend=settings.rl_queue_backend,
                maxsize=settings.rl_attentive_queue_size,
                redis_url=settings.rl_redis_url,
                queue_key=settings.rl_redis_queue_key,
            )
            pool = WebhookWorkerPool(
                queue=queue,
                handler=_attentive_queue_handler,
                num_workers=settings.rl_attentive_workers,
                max_per_second=settings.rl_attentive_max_per_second,
            )
            pool.start()
            set_worker_pool(pool)
            logger.info(
                f"🚀 Webhook worker pool started — "
                f"backend={settings.rl_queue_backend}, "
                f"workers={settings.rl_attentive_workers}, "
                f"max_per_second={settings.rl_attentive_max_per_second}"
            )
        except Exception as e:
            logger.warning(f"⚠️  Webhook worker pool init failed: {e}")

        # Initialize MemoryDB (if configured) — used by rate limiter and debouncer
        redis_client = None
        if settings.memorydb:
            try:
                from vital_chatwoot_bridge.services.redis_client import init_redis, get_redis

                init_redis(settings.memorydb)
                redis_client = get_redis()
                await redis_client.ping()
                logger.info("🗄️  MemoryDB PING OK")
            except Exception as e:
                logger.warning(f"⚠️  MemoryDB init failed: {e}")
                redis_client = None

        # Routes (inbox -> agent). In multi mode a route file that doesn't validate stops the start here.
        table = get_route_table()
        if settings.chatwoot_account_mode == "multi" and not redis_client:
            logger.warning("⚠️  multi mode without MemoryDB: pauses and idempotency keys are kept in memory only")
        logger.info(f"🧭 Account mode {settings.chatwoot_account_mode}: {len(table.all())} route(s), "
                    f"accounts {table.accounts()}")

        # Upgrade rate limiter to distributed (if MemoryDB available + pool exists)
        if redis_client and settings.rl_attentive_max_per_second > 0:
            try:
                from vital_chatwoot_bridge.services.webhook_queue import (
                    DistributedTokenBucket, get_worker_pool as _get_pool,
                )
                _pool = _get_pool()
                if _pool:
                    distributed_limiter = DistributedTokenBucket(
                        redis_client=redis_client,
                        rate=settings.rl_attentive_max_per_second,
                        burst=max(1, int(settings.rl_attentive_max_per_second)),
                    )
                    _pool.set_rate_limiter(distributed_limiter)
                    logger.info(
                        f"🚦 Distributed rate limiter active — "
                        f"{settings.rl_attentive_max_per_second}/sec across all ECS tasks"
                    )
            except Exception as e:
                logger.warning(f"⚠️  Distributed rate limiter init failed (local fallback active): {e}")

        # Initialize Debouncer (if configured + MemoryDB available)
        debouncer = None
        if redis_client and settings.debounce and settings.debounce.enabled:
            try:
                from vital_chatwoot_bridge.services.message_debouncer import MessageDebouncer

                # Create the debouncer with a drain callback that invokes the webhook handler
                async def _drain_callback(conv_id: str, content: str, meta: dict):
                    await webhook_handler.handle_debounced_batch(conv_id, content, meta)

                debouncer = MessageDebouncer(
                    redis=redis_client,
                    config=settings.debounce,
                    drain_callback=_drain_callback,
                )
                await debouncer.start()
                webhook_handler.set_debouncer(debouncer)
                logger.info("⏱️  Message debouncer initialized and started")
            except Exception as e:
                logger.warning(f"⚠️  Debouncer init failed — debounce disabled: {e}")
                debouncer = None
        else:
            if not settings.memorydb:
                logger.info("⏱️  Debounce disabled: no MemoryDB configured")
            elif not redis_client:
                logger.info("⏱️  Debounce disabled: MemoryDB connection failed")
            elif not settings.debounce or not settings.debounce.enabled:
                logger.info("⏱️  Debounce disabled by configuration")

        # Initialize message event webhook (if configured)
        from vital_chatwoot_bridge.services.message_webhook import init_message_webhook
        init_message_webhook(settings.message_webhook)

        # Initialize email template renderer (if configured)
        if settings.email_templates:
            try:
                from vital_chatwoot_bridge.email.renderer import init_renderer
                init_renderer(
                    settings.email_templates,
                    aws_access_key_id=settings.aws_access_key_id,
                    aws_secret_access_key=settings.aws_secret_access_key,
                )
                logger.info("📧 Email template renderer initialized")
            except Exception as e:
                logger.warning(f"⚠️  Email template renderer init failed: {e}")
        
        logger.info("🚀 Vital Chatwoot Bridge started successfully")
        
        yield
        
    finally:
        logger.info("Shutting down Vital Chatwoot Bridge...")
        from vital_chatwoot_bridge.services.redis_client import close_redis
        from vital_chatwoot_bridge.services.message_webhook import get_message_webhook as _gmw
        from vital_chatwoot_bridge.services.webhook_queue import get_worker_pool as _gwp

        # Each step on its own: one that fails is logged and the rest still run, and a failed start keeps its own error.
        _mw, _pool = _gmw(), _gwp()
        for name, step in (("debouncer", debouncer.stop if debouncer is not None else None),
                           ("MemoryDB", close_redis),
                           ("message webhook", _mw.close if _mw is not None else None),
                           ("worker pool", _pool.stop if _pool is not None else None),
                           ("Chatwoot client", close_chatwoot_client)):
            if step is None:
                continue
            try:
                await step()
            except Exception as e:
                logger.warning(f"⚠️  Shutdown: {name} didn't close cleanly: {e}")

        logger.info("✅ Vital Chatwoot Bridge shutdown complete")


app = FastAPI(
    title="Vital Chatwoot Bridge",
    description="Bridge service connecting Chatwoot with AI agents via WebSocket",
    version="1.0.0",
    lifespan=lifespan
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def webhook_inbox(payload: dict) -> tuple:
    """(account id, inbox id) of a Chatwoot webhook, for its signing secret. A message event has the inbox on its
    ``conversation``; a conversation event (status changed, updated, resolved) is the conversation itself, so the inbox
    is at the top (``inbox_id``, else ``inbox.id``). The inbox id is "" when the payload names none."""
    conversation = payload.get("conversation")
    inbox = conversation.get("inbox_id") if isinstance(conversation, dict) else None
    if inbox in (None, ""):
        inbox = payload.get("inbox_id")
    if inbox in (None, "") and isinstance(payload.get("inbox"), dict):
        inbox = payload["inbox"].get("id")
    account = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    account_id = int(account["id"]) if str(account.get("id", "")).isdigit() else None
    return account_id, "" if inbox in (None, "") else str(inbox)


@app.post("/webhook/chatwoot")
async def chatwoot_webhook(request: Request):
    """Handle incoming Chatwoot webhooks with signature verification."""
    try:
        # Get raw payload for signature verification
        raw_payload = await request.body()
        payload_str = raw_payload.decode('utf-8')
        
        # Log all webhook headers for debugging
        log_webhook_headers(dict(request.headers))
        
        # Get signature and timestamp headers
        signature = request.headers.get('X-Chatwoot-Signature')
        timestamp = request.headers.get('X-Chatwoot-Timestamp')
        
        # Parse JSON payload (needed to extract inbox_id for bot token lookup)
        try:
            payload = json.loads(payload_str) if payload_str else {}
        except json.JSONDecodeError as e:
            logger.error(f"🔐 WEBHOOK: Invalid JSON payload: {e}")
            raise HTTPException(status_code=400, detail="Invalid JSON payload")
        
        # Resolve the webhook secret: inbox_id → bot → access_token
        account_id, inbox_id = webhook_inbox(payload)
        webhook_secret = ""
        if inbox_id:
            webhook_secret = get_route_table().webhook_secret(account_id, inbox_id) or ""
        
        if not webhook_secret and settings.enforce_webhook_signatures:
            logger.error(f"🔐 WEBHOOK: No bot token configured for inbox {inbox_id}")
            raise HTTPException(status_code=401, detail=f"No bot token for inbox {inbox_id}")
        
        # Verify webhook signature with the resolved bot token
        is_valid = verify_webhook_signature(
            payload=payload_str,
            signature=signature,
            timestamp=timestamp,
            webhook_secret=webhook_secret,
            enforce_signatures=settings.enforce_webhook_signatures
        )
        
        if not is_valid:
            logger.error("🔐 WEBHOOK: Signature verification failed - rejecting webhook")
            raise HTTPException(status_code=401, detail="Invalid webhook signature")
        
        if not webhook_handler:
            raise HTTPException(status_code=503, detail="Webhook handler not initialized")
        
        response = await webhook_handler.handle_webhook(payload)
        return response
        
    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        logger.error(f"Webhook processing error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Webhook processing failed: {str(e)}")


@app.get("/status")
async def get_status():
    """Get bridge service status."""
    try:
        status = {
            "service": "vital-chatwoot-bridge",
            "status": "running",
            "websocket_client": "per_message",
            "chatwoot_api": "unknown"
        }
        
        # Check Chatwoot API
        try:
            chatwoot_client = await get_chatwoot_client()
            api_healthy = await chatwoot_client.health_check()
            status["chatwoot_api"] = "healthy" if api_healthy else "unhealthy"
        except Exception:
            status["chatwoot_api"] = "error"

        # Webhook worker pool stats
        from vital_chatwoot_bridge.services.webhook_queue import get_worker_pool as _gwp
        _pool = _gwp()
        if _pool is not None:
            status["webhook_queue"] = await _pool.stats()
        else:
            status["webhook_queue"] = {"running": False}

        # Contact cache stats
        try:
            from vital_chatwoot_bridge.chatwoot.contact_cache import get_contact_cache
            status["contact_cache"] = get_contact_cache().stats()
        except Exception:
            pass

        # Routing and agents: counts and health only (agent URLs and pause reasons are on the authenticated /api/v1/routes)
        from vital_chatwoot_bridge.routing.deliveries import get_reporter
        from vital_chatwoot_bridge.routing.pauses import get_pause_store
        table = get_route_table()
        reporter = get_reporter()
        status["routing"] = {"mode": table.mode, "routes": len(table.all()), "accounts": len(table.accounts()),
                             "paused": len(await get_pause_store().all()),
                             "unrouted": webhook_handler.unrouted if webhook_handler else 0}
        status["agents"] = [{k: v for k, v in a.items() if k != "agent_url"} for a in reporter.agents()]
        status["delivery_reports"] = {"enabled": reporter.enabled and bool(reporter.report_url),
                                      "failed_to_post": reporter.reports_failed}

        return status
        
    except Exception as e:
        logger.error(f"Status check error: {e}")
        raise HTTPException(status_code=500, detail=f"Status check failed: {str(e)}")


# Include API routes
app.include_router(health_router)
app.include_router(api_inbox_router)
app.include_router(chatwoot_management_router, prefix=MANAGEMENT_PREFIX)
app.include_router(chatwoot_management_router, prefix=MANAGEMENT_ACCOUNT_PREFIX)    # the account in the path
app.include_router(routing_router)


def main():
    """Main entry point for running the application."""
    uvicorn.run(
        "vital_chatwoot_bridge.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        log_level="info" if not settings.debug else "debug",
        # Must exceed the ALB idle timeout (60s) so the target never closes an
        # idle keep-alive connection the ALB still considers usable, which the
        # ALB would otherwise surface as a 502.
        timeout_keep_alive=65,
    )


if __name__ == "__main__":
    main()
