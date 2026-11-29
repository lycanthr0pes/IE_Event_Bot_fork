"""Discord Activity の照合を E2E 専用データに限定する。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import discord_calendar_instance as instance
from tests.conftest import Response


_INSTANCE_ID = "i-100-gc-200-300"
_DEDICATED_DB = "a" * 32


@pytest.fixture
def env():
    return SimpleNamespace(
        E2E_CALENDAR_ACTIVITY_INSTANCE_AUTH_ENABLED="true",
        NOTION_DISCORD_CALENDAR_ID=_DEDICATED_DB,
        NOTION_EVENT_INTERNAL_ID="b" * 32,
        NOTION_EVENT_ID="c" * 32,
        DISCORD_APPLICATION_ID="800",
        DISCORD_GUILD_ID="200",
        DISCORD_TOKEN="test-bot-token",
    )


def test_activity_instance_returns_discord_channel(env, monkeypatch):
    requests = []

    async def fetch(url, **options):
        requests.append((url, options))
        return Response(json.dumps({
            "application_id": "800", "instance_id": _INSTANCE_ID,
            "location": {"guild_id": "200", "channel_id": "300"},
        }))

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_e2e_activity_channel(env, _INSTANCE_ID)) == "300"
    [(url, options)] = requests
    assert url == f"https://discord.com/api/v10/applications/800/activity-instances/{_INSTANCE_ID}"
    assert options["method"] == "GET"
    assert options["redirect"] == "manual"
    assert options["headers"]["Authorization"] == "Bot test-bot-token"


@pytest.mark.parametrize(("key", "value"), [
    ("E2E_CALENDAR_ACTIVITY_INSTANCE_AUTH_ENABLED", "false"),
    ("NOTION_DISCORD_CALENDAR_ID", ""),
    ("NOTION_DISCORD_CALENDAR_ID", "invalid"),
    ("NOTION_EVENT_INTERNAL_ID", "AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA"),
    ("NOTION_EVENT_ID", _DEDICATED_DB),
])
def test_invalid_dedicated_calendar_settings_disable_instance_auth(env, key, value):
    setattr(env, key, value)

    assert not instance.e2e_calendar_instance_auth_enabled(env)


@pytest.mark.parametrize(("key", "value", "instance_id"), [
    ("DISCORD_APPLICATION_ID", "../other", _INSTANCE_ID),
    ("DISCORD_GUILD_ID", "0", _INSTANCE_ID),
    ("DISCORD_TOKEN", "", _INSTANCE_ID),
    ("DISCORD_TOKEN", "invalid token", _INSTANCE_ID),
    ("DISCORD_TOKEN", "test-bot-token", "a/b"),
    ("DISCORD_TOKEN", "test-bot-token", "some?parameter=true"),
    ("DISCORD_TOKEN", "test-bot-token", "i" * 161),
])
def test_invalid_instance_credentials_or_identifier_do_not_call_discord(env, monkeypatch, key, value, instance_id):
    setattr(env, key, value)
    requests = []

    async def fetch(*args, **kwargs):
        requests.append(args)

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_e2e_activity_channel(env, instance_id)) is None
    assert requests == []


@pytest.mark.parametrize(("app", "instance_id", "location"), [
    ("801", _INSTANCE_ID, {"guild_id": "200", "channel_id": "300"}),
    ("800", "different", {"guild_id": "200", "channel_id": "300"}),
    ("800", _INSTANCE_ID, {"guild_id": "201", "channel_id": "300"}),
    ("800", _INSTANCE_ID, {"channel_id": "300"}),
    ("800", _INSTANCE_ID, {"guild_id": "200", "channel_id": 300}),
    ("800", _INSTANCE_ID, {"guild_id": "200", "channel_id": "../300"}),
    ("800", _INSTANCE_ID, []),
])
def test_activity_instance_rejects_unexpected_discord_scope(env, monkeypatch, app, instance_id, location):
    async def fetch(*args, **kwargs):
        return Response(json.dumps({"application_id": app, "instance_id": instance_id, "location": location}))

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_e2e_activity_channel(env, _INSTANCE_ID)) is None


@pytest.mark.parametrize(("status", "body"), [(404, ""), (429, ""), (200, "not JSON"), (200, "[]")])
def test_unavailable_activity_instance_is_rejected(env, monkeypatch, status, body):
    async def fetch(*args, **kwargs):
        return Response(body, status=status)

    monkeypatch.setattr(instance, "fetch", fetch)

    assert asyncio.run(instance.verified_e2e_activity_channel(env, _INSTANCE_ID)) is None


def test_activity_instance_times_out_while_reading_discord_response(env, monkeypatch):
    class SlowResponse:
        status = 200

        async def text(self):
            await asyncio.Event().wait()

    async def fetch(*args, **kwargs):
        return SlowResponse()

    monkeypatch.setattr(instance, "fetch", fetch)
    monkeypatch.setattr(instance, "_REQUEST_TIMEOUT_SECONDS", 0.01)

    assert asyncio.run(instance.verified_e2e_activity_channel(env, _INSTANCE_ID)) is None
