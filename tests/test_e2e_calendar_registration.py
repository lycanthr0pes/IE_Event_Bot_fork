"""E2E Worker からの Discord コマンド登録を確認する。"""

import asyncio
import json
from hashlib import sha256
from types import SimpleNamespace

import pytest
from workers import Response

from discord_calendar_data import CalendarReadError
from entry import Default as ApplicationWorker
from e2e import e2e_calendar_registration
from e2e.e2e_entry import Default
from tests.fakes import Request


RUN_ID = "E2E-20261130T120000Z-abcdef01"
VERSION_ID = "test-worker-version"
APPLICATION_ID = "123456789012345678"
GUILD_ID = "234567890123456789"
REGISTER_URL = "https://test.example/admin/e2e/calendar/register"


@pytest.fixture
def worker():
    instance = Default()
    instance.env = SimpleNamespace(
        INTERNAL_API_TOKEN="test-admin-token",
        DISCORD_TOKEN="test-bot-token",
        DISCORD_APPLICATION_ID=APPLICATION_ID,
        DISCORD_APPLICATION_PUBLIC_KEY="ab" * 32,
        DISCORD_GUILD_ID=GUILD_ID,
        CF_VERSION_METADATA={"id": VERSION_ID, "tag": RUN_ID},
    )
    return instance


def register_request(method: str = "POST", **overrides):
    headers = {
        "Authorization": "Bearer test-admin-token",
        "X-E2E-Run-ID": RUN_ID,
        "X-E2E-Version-Tag": RUN_ID,
        "X-E2E-Version-ID-SHA256": sha256(VERSION_ID.encode()).hexdigest(),
    }
    headers.update(overrides)
    return Request(REGISTER_URL, method=method, headers=headers, body='{"guild_id":"999"}')


@pytest.mark.parametrize("discord_status", [200, 201])
def test_registers_calendar_for_the_configured_guild(worker, monkeypatch, discord_status):
    requests = []

    async def discord(url, **options):
        requests.append((url, options))
        return Response(json.dumps({
            "name": "calendar",
            "id": "345678901234567890",
            "application_id": APPLICATION_ID,
            "guild_id": GUILD_ID,
        }), status=discord_status)

    monkeypatch.setattr(e2e_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 200
    assert asyncio.run(response.json()) == {"ok": True, "command": "calendar", "run_id": RUN_ID}
    [(url, options)] = requests
    assert url == f"https://discord.com/api/v10/applications/{APPLICATION_ID}/guilds/{GUILD_ID}/commands"
    assert options["method"] == "POST"
    assert options["redirect"] == "manual"
    assert options["headers"]["Authorization"] == "Bot test-bot-token"
    command = json.loads(options["body"])
    assert command["name"] == "calendar"
    assert command["type"] == 1
    assert [
        (option["name"], option["name_localizations"]["ja"], option["min_value"], option["max_value"])
        for option in command["options"]
    ] == [("year", "年", 1900, 9998), ("month", "月", 1, 12)]
    assert all(option["required"] is False for option in command["options"])


@pytest.mark.parametrize(("method", "headers", "status"), [
    ("POST", {"Authorization": "Bearer bad-token"}, 401),
    ("GET", {}, 405),
    ("POST", {"X-E2E-Run-ID": "invalid"}, 400),
    ("POST", {"X-E2E-Version-Tag": ""}, 409),
    ("POST", {"X-E2E-Version-ID-SHA256": "a" * 64}, 409),
])
def test_rejects_requests_before_registration(worker, monkeypatch, method, headers, status):
    async def register(*args):
        pytest.fail("登録処理を呼び出した")

    monkeypatch.setattr(e2e_calendar_registration, "register_calendar", register)

    response = asyncio.run(worker.fetch(register_request(method, **headers)))

    assert response.status == status


def test_application_worker_does_not_accept_registration(worker):
    app = ApplicationWorker()
    app.env = worker.env

    response = asyncio.run(app.fetch(register_request()))

    assert response.status == 404


@pytest.mark.parametrize("discord_status", [302, 403])
def test_discord_rejection_only_returns_status(worker, monkeypatch, discord_status):
    async def discord(*args, **kwargs):
        return Response("test-bot-token", status=discord_status)

    monkeypatch.setattr(e2e_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 502
    assert asyncio.run(response.json()) == {
        "ok": False, "error": "calendar_registration_discord_rejected", "discord_status": discord_status,
    }


def test_invalid_public_key_prevents_registration(worker, monkeypatch):
    worker.env.DISCORD_APPLICATION_PUBLIC_KEY = ""

    async def discord(*args, **kwargs):
        pytest.fail("Discord API を呼び出した")

    monkeypatch.setattr(e2e_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 503
    assert asyncio.run(response.json())["error"] == "calendar_registration_public_key_invalid"


def test_unreadable_manual_database_prevents_registration(worker, monkeypatch):
    worker.env.NOTION_DISCORD_CALENDAR_ID = "a" * 32

    async def read_calendar(env, year, month):
        assert env is worker.env
        raise CalendarReadError("notion_calendar_api_failed")

    async def discord(*args, **kwargs):
        pytest.fail("Notion の確認前に Discord API を呼び出した")

    monkeypatch.setattr(e2e_calendar_registration, "read_internal_month", read_calendar)
    monkeypatch.setattr(e2e_calendar_registration, "fetch", discord)

    response = asyncio.run(worker.fetch(register_request()))

    assert response.status == 502
    assert asyncio.run(response.json())["error"] == "calendar_registration_notion_database_unavailable"
