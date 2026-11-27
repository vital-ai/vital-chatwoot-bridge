"""Platform routes (``deliver: platform``): an inbox's incoming messages go to vital-ai-api's /v1/channels/inbound, not
to an agent (planning_vital_ai_api 14 §3a). vital-ai-api and the token are fakes here."""

import asyncio
import json
from types import SimpleNamespace

import fakeredis
import httpx
import pytest

from tests.test_routing_modes import settings
from vital_chatwoot_bridge.handlers.webhook_handler import WebhookHandler
from vital_chatwoot_bridge.routing import deliveries, pauses, platform, routes
from vital_chatwoot_bridge.routing.pauses import PauseStore
from vital_chatwoot_bridge.routing.routes import RouteFileError, RouteTable

ROUTES = """
app: starsign
chatwoot_account_id: 3
agent_auth: {token_url: "http://kc/realms/starsign/token", client_id: vital-chatwoot-bridge, client_secret_env: STARSIGN_SECRET}
platform: {url: "http://vital-ai-api:8000/"}
inboxes:
  - {inbox_id: 21, name: celeste_whatsapp, deliver: platform, transport: whatsapp, locale: es, retries: 2}
  - {inbox_id: 22, name: celeste_telegram, deliver: platform, transport: telegram}
  - {inbox_id: 23, name: celeste_email, deliver: platform, transport: email}
  - {inbox_id: 1, name: support, agent: {agent_id: celeste, websocket_url: "ws://celeste/ws"}}
"""


class Platform:
    """vital-ai-api's POST /v1/channels/inbound."""

    def __init__(self):
        self.calls, self.answers = [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((str(request.url), request.headers.get("authorization"), json.loads(request.content)))
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(200, json={"outcome": "queued", "duplicate": False})


@pytest.fixture
def wired(tmp_path, monkeypatch):
    (tmp_path / "chatwoot_bridge.yml").write_text(ROUTES)
    monkeypatch.setenv("STARSIGN_SECRET", "s")
    table = RouteTable(settings(files=[str(tmp_path)], tokens={3: "t3"}))
    routes.set_route_table(table)
    pauses.set_pause_store(PauseStore(fakeredis.FakeAsyncRedis(decode_responses=True), "cw_bridge:test:"))
    reports = []

    class Reporter(deliveries.DeliveryReporter):
        async def report(self, **kw):
            reports.append(kw)

    deliveries.set_reporter(Reporter(enabled=True, report_url="http://reports.test"))
    api = Platform()
    platform.set_transport(httpx.MockTransport(api))

    async def token_for(auth):
        return f"token-for-{auth['client_id']}"

    async def no_sleep(*_a, **_k):
        return None

    monkeypatch.setattr(platform, "token_for", token_for)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    handler = WebhookHandler(api_client=None)

    class NoAgent:
        async def send_message_with_responses(self, *a, **k):
            raise AssertionError("a platform route never reaches an agent")

    handler.websocket_client = NoAgent()
    yield SimpleNamespace(handler=handler, api=api, reports=reports, table=table)
    platform.set_transport(None)
    for reset in (routes.set_route_table, pauses.set_pause_store, deliveries.set_reporter):
        reset(None)


def whatsapp(message_id=900, waid="5511987654321", **over):
    return {"event": "message_created", "id": message_id, "content": "Vou mudar de emprego?",
            "created_at": "2026-11-27T10:00:00Z", "message_type": "incoming",
            "sender": {"id": 5, "name": "Ana", "phone_number": f"+{waid}", "type": "contact"},
            "conversation": {"id": 42, "inbox_id": 21, "channel": "Channel::Whatsapp", "contact_inbox": {"source_id": waid}},
            "account": {"id": 3}, "inbox": {"id": 21}, **over}


def telegram(message_id=910):
    return {"event": "message_created", "id": message_id, "content": "hello", "created_at": "2026-11-27T10:00:00Z",
            "message_type": "incoming",
            "sender": {"id": 6, "name": "Bo", "type": "contact",
                       "additional_attributes": {"social_telegram_user_id": 777001, "language_code": "zh-hant"}},
            "conversation": {"id": 43, "inbox_id": 22, "channel": "Channel::Telegram", "contact_inbox": {"source_id": "777001"}},
            "account": {"id": 3}, "inbox": {"id": 22}}


def mail(message_id=920):
    return {"event": "message_created", "id": message_id, "content": "About my reading", "created_at": "2026-11-27T10:00:00Z",
            "message_type": "incoming", "content_attributes": {"email": {"subject": "My November reading"}},
            "sender": {"id": 7, "name": "Cy", "email": "Cy@Example.com", "type": "contact"},
            "conversation": {"id": 44, "inbox_id": 23, "channel": "Channel::Email"},
            "account": {"id": 3}, "inbox": {"id": 23}}


async def test_a_whatsapp_message_goes_to_vital_ai_api_with_the_number_and_where_it_is(wired):
    out = await wired.handler.handle_webhook(whatsapp())
    assert out["status"] == "processed" and out["data"] == {"outcome": "queued", "duplicate": False}
    (url, auth, body), = wired.api.calls
    assert url == "http://vital-ai-api:8000/v1/channels/inbound" and auth == "Bearer token-for-vital-chatwoot-bridge"
    assert body == {"inbox": "celeste_whatsapp", "transport": "whatsapp", "sender": "+5511987654321",
                    "chatwoot": {"account_id": 3, "conversation_id": 42, "message_id": 900, "contact_id": 5},
                    "text": "Vou mudar de emprego?", "locale": "es", "sender_name": "Ana"}
    assert wired.reports[-1] | {} == {"app": "starsign", "account_id": 3, "inbox_id": "21", "conversation_id": 42,
                                      "message_id": 900, "agent_id": "vital-ai-api", "status": "delivered",
                                      "attempts": 1, "error": None}


async def test_telegram_sends_the_user_id_and_their_language(wired):
    await wired.handler.handle_webhook(telegram())
    body = wired.api.calls[0][2]
    assert (body["transport"], body["sender"], body["locale"], body["sender_name"]) == ("telegram", "777001", "zh-hant", "Bo")


async def test_email_sends_the_address_and_the_subject(wired):
    await wired.handler.handle_webhook(mail())
    body = wired.api.calls[0][2]
    assert (body["sender"], body["subject"]) == ("cy@example.com", "My November reading") and "locale" not in body


async def test_unavailable_is_retried_and_a_refusal_is_not(wired):
    wired.api.answers = [httpx.Response(503, json={}), httpx.ConnectError("down")]
    await wired.handler.handle_webhook(whatsapp(901))
    assert len(wired.api.calls) == 3 and wired.reports[-1]["status"] == "delivered" and wired.reports[-1]["attempts"] == 3
    wired.api.answers = [httpx.Response(422, json={"detail": "bad"})]
    out = await wired.handler.handle_webhook(whatsapp(902))
    assert len(wired.api.calls) == 4 and out["status"] == "error"
    assert (wired.reports[-1]["status"], wired.reports[-1]["attempts"]) == ("failed", 1) and "422" in wired.reports[-1]["error"]
    wired.api.answers = [httpx.Response(503, json={})] * 3
    await wired.handler.handle_webhook(whatsapp(903))
    assert (wired.reports[-1]["status"], wired.reports[-1]["attempts"]) == ("failed", 3)
    assert deliveries.get_reporter().health["vital-ai-api"].consecutive_failures == 4


async def test_an_api_inbox_standing_in_for_whatsapp_gives_the_contacts_number(wired):
    ev = whatsapp(908)
    ev["conversation"]["contact_inbox"] = {"source_id": "5f0c3a52-9d1e-4c7a-8b5e-2a1f0c9d7e61"}
    await wired.handler.handle_webhook(ev)
    assert wired.api.calls[0][2]["sender"] == "+5511987654321"


async def test_no_sender_id_is_reported_not_posted(wired):
    ev = whatsapp(904)
    ev["sender"].pop("phone_number")
    ev["conversation"].pop("contact_inbox")
    await wired.handler.handle_webhook(ev)
    assert not wired.api.calls and wired.reports[-1]["status"] == "failed"


async def test_outgoing_messages_notes_and_agents_are_never_passed_on(wired):
    await wired.handler.handle_webhook(whatsapp(905, message_type="outgoing"))
    await wired.handler.handle_webhook(whatsapp(906, sender={"id": 1, "type": "user"}))
    assert not wired.api.calls


async def test_a_paused_inbox_holds_its_messages(wired):
    await pauses.get_pause_store().pause(3, "21", "pat", "checking replies")
    await wired.handler.handle_webhook(whatsapp(907))
    assert not wired.api.calls and wired.reports[-1]["status"] == "paused"
    assert wired.reports[-1]["agent_id"] == "vital-ai-api"


def test_platform_routes_need_the_platform_and_a_token(tmp_path, monkeypatch):
    monkeypatch.setenv("STARSIGN_SECRET", "s")
    cases = {
        "no platform": ROUTES.replace('platform: {url: "http://vital-ai-api:8000/"}\n', ""),
        "no token": "\n".join(line for line in ROUTES.splitlines() if not line.startswith("agent_auth")),
        "no transport": ROUTES.replace(", transport: telegram", ""),
        "an agent too": ROUTES.replace("transport: email}", "transport: email, agent: {agent_id: x, websocket_url: 'ws://x'}}"),
    }
    for name, text in cases.items():
        (tmp_path / "chatwoot_bridge.yml").write_text(text)
        with pytest.raises(RouteFileError):
            RouteTable(settings(files=[str(tmp_path)], tokens={3: "t3"}))
            pytest.fail(name)


def test_the_route_table_describes_platform_routes(wired):
    d = wired.table.get(3, "21").describe()
    assert (d["deliver"], d["agent_id"], d["agent_url"], d["transport"]) == \
        ("platform", "vital-ai-api", "http://vital-ai-api:8000", "whatsapp")
    assert wired.table.get(3, "1").describe()["deliver"] == "agent"


async def test_a_voice_note_goes_with_its_kind_only_and_a_photo_with_its_address(wired):
    """Chatwoot sends a photo or voice note with no text as content null (planning_vital_ai_api 14 §3a step 4)."""
    voice = {"id": 1, "file_type": "audio", "data_url": "https://chatwoot.test/rails/active_storage/x.ogg", "file_size": 9000}
    photo = {"id": 2, "file_type": "image", "data_url": "https://chatwoot.test/rails/active_storage/y.jpg"}
    out = await wired.handler.handle_webhook(whatsapp(901, content=None, attachments=[voice, photo]))
    assert out["status"] == "processed"
    body = wired.api.calls[0][2]
    assert body["text"] == "" and body["attachments"] == [
        {"type": "audio"}, {"type": "image", "url": "https://chatwoot.test/rails/active_storage/y.jpg"}]
    assert "x.ogg" not in json.dumps(body)                     # only a photo's address, for the app to keep it
    await wired.handler.handle_webhook(whatsapp(902))
    assert "attachments" not in wired.api.calls[1][2]


async def test_an_agent_route_skips_a_message_with_no_text(wired):
    event = {**whatsapp(903, content=None, attachments=[{"file_type": "image"}]),
             "conversation": {"id": 45, "inbox_id": 1, "channel": "Channel::Api"}, "inbox": {"id": 1}}
    out = await wired.handler.handle_webhook(event)
    assert out["status"] == "ignored" and not wired.api.calls


def mail_reply(message_id=930, sender="cy@example.com", **email):
    m = mail(message_id)
    m["content"] = "Thanks! And April?\n\nOn Mon, Celeste wrote:\n> March is good for moving."
    m["sender"] = {**m["sender"], "email": sender}
    m["content_attributes"] = {"email": {
        "subject": "Re: My November reading", "message_id": "<abc@mail.example.com>",
        "in_reply_to": "<celeste-1@mail.starsign.ai>", "cc": ["friend@example.com"],
        "text_content": {"full": "...", "reply": m["content"],
                         "quoted": "Thanks! And April?\n\n-- \nCy Example\nAcme Ltd\n\nSent from my iPhone"},
        **email}}
    return m


async def test_email_passes_only_the_new_words_and_the_thread(wired):
    await wired.handler.handle_webhook(mail_reply())
    body = wired.api.calls[0][2]
    assert body["text"] == "Thanks! And April?"                       # no quoted history, no signature
    assert body["subject"] == "Re: My November reading"
    assert body["email"] == {"message_id": "<abc@mail.example.com>", "in_reply_to": "<celeste-1@mail.starsign.ai>",
                             "copied": True}


async def test_email_falls_back_to_the_html_part_then_the_content(wired):
    await wired.handler.handle_webhook(mail_reply(931, text_content={}, html_content={"quoted": "From the HTML part"}))
    await wired.handler.handle_webhook(mail_reply(932, text_content={}, html_content={}))
    assert wired.api.calls[0][2]["text"] == "From the HTML part"
    assert wired.api.calls[1][2]["text"].startswith("Thanks! And April?")


@pytest.mark.parametrize("sender", ["noreply@shop.example", "no-reply@x.example", "Mailer-Daemon@mx.example",
                                    "notifications+abc@github.example", "do-not-reply@bank.example"])
async def test_mail_from_a_machine_is_never_passed_on(wired, sender):
    out = await wired.handler.handle_webhook(mail_reply(940, sender=sender))
    assert out["status"] == "ignored" and not wired.api.calls


def test_a_person_isnt_taken_for_a_machine():
    assert not platform.machine_sender("email", "noreen@example.com")
    assert not platform.machine_sender("whatsapp", "+15550001111")


def judged(**headers):
    return mail_reply(950, headers=headers)


@pytest.mark.parametrize("headers, auth", [
    ({"x-mailgun-spf": "Pass", "x-mailgun-dkim-check-result": "Fail"}, "pass"),
    ({"x-mailgun-spf": "SoftFail", "x-mailgun-dkim-check-result": "Fail"}, "fail"),
    ({"authentication-results": "mx.mailgun.org; dkim=pass header.d=example.com; spf=neutral"}, "pass"),
    ({"authentication-results": "mx; spf=fail smtp.mailfrom=example.com"}, "fail"),
    ({}, None),
])
async def test_email_says_whether_the_sender_passed_spf_or_dkim(wired, headers, auth):
    await wired.handler.handle_webhook(judged(**headers))
    body = wired.api.calls[0][2]
    assert body["email"].get("auth") == auth


@pytest.mark.parametrize("headers", [{"list-id": "News <news.example.com>"}, {"precedence": "bulk"}, {"Precedence": "list"}])
async def test_list_and_bulk_mail_is_never_passed_on(wired, headers):
    out = await wired.handler.handle_webhook(judged(**headers))
    assert out["status"] == "ignored" and not wired.api.calls
