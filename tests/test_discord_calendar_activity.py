"""Activity プロキシの署名と内部予定の表示範囲を検証する。"""

import asyncio
import base64
import json
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

import discord_calendar_activity as activity
from discord_calendar_data import CalendarEvent, CalendarReadError
from entry import Default
from tests.fakes import Request


_NOW = int(datetime(2026, 11, 28, tzinfo=timezone.utc).timestamp())
_ORIGIN = "https://worker.example"
_PUBLIC_KEY = "01" * 32
_SIGNATURE = b"\xff" * 64


@pytest.fixture
def worker(monkeypatch):
    instance = Default()
    instance.env = SimpleNamespace(
        DISCORD_CALENDAR_ACTIVITY_ENABLED="true", DISCORD_APPLICATION_ID="800", DISCORD_APPLICATION_PUBLIC_KEY=_PUBLIC_KEY,
        NOTION_TOKEN="test-notion-token", NOTION_EVENT_INTERNAL_ID="b" * 32,
    )
    monkeypatch.setattr(activity.time, "time", lambda: _NOW)
    return instance


def _proxy_headers(*, created=_NOW, expires=_NOW + 60, encoding="base64", padding=True):
    payload = json.dumps(
        {"created_at": created, "expires_at": expires, "context": "🚀"},
        ensure_ascii=False, separators=(",", ":"),
    ).encode()
    encoder = base64.urlsafe_b64encode if encoding == "base64url" else base64.b64encode

    def encode(raw):
        value = encoder(raw).decode()
        return value if padding else value.rstrip("=")

    headers = {
        "X-Discord-Proxy-Payload": encode(payload),
        "X-Signature-Ed25519": _SIGNATURE.hex() if encoding == "hex" else encode(_SIGNATURE),
        "X-Signature-Timestamp": str(created),
    }
    return headers, payload


@pytest.mark.parametrize(("path", "encoding", "padding"), [
    ("/", "base64", True),
    ("/activity", "hex", True),
    ("/", "base64", False),
    ("/activity", "base64url", True),
    ("/activity", "base64url", False),
])
def test_activity_accepts_verified_proxy_and_displays_internal_calendar(worker, monkeypatch, path, encoding, padding):
    headers, payload = _proxy_headers(encoding=encoding, padding=padding)

    async def verify(key, signature, message):
        return (key, signature, message) == (bytes.fromhex(_PUBLIC_KEY), _SIGNATURE, payload)

    async def read_month(env, year, month):
        assert (env, year, month) == (worker.env, 2026, 12)
        return {18: [CalendarEvent("fixture", "内部定例会", date(2026, 12, 18), date(2026, 12, 19), "内部会場", None)]}

    monkeypatch.setattr(activity, "verify_ed25519", verify)
    monkeypatch.setattr(activity, "read_internal_month", read_month)
    url = f"{_ORIGIN}{path}?frame_id=frame&platform=desktop&instance_id=instance&year=2026&month=12&day=18"
    response = asyncio.run(worker.fetch(Request(url, headers=headers)))
    content = asyncio.run(response.text())
    assert response.status == 200 and "内部定例会" in content and "内部会場" in content
    assert '<section data-day-panel="18">' in content
    assert 'src="/activity.js"' in content and 'href="/activity.css"' in content
    assert 'data-activity-application-id="800"' in content
    assert 'data-calendar-url="/activity?year=2027&amp;month=1"' in content
    assert response.headers["Cache-Control"] == "private, no-store"
    assert "connect-src 'self'" in response.headers["Content-Security-Policy"]
    assert "Set-Cookie" not in response.headers


def test_activity_initial_month_uses_command_channel(worker, monkeypatch):
    headers, _ = _proxy_headers()
    months = []

    async def verify(*args):
        return True

    async def load_month(env, channel_id):
        assert env is worker.env and channel_id == "200"
        return 2027, 4

    async def read_month(env, year, month):
        months.append((year, month))
        return {}

    monkeypatch.setattr(activity, "verify_ed25519", verify)
    monkeypatch.setattr(activity, "load_activity_month", load_month)
    monkeypatch.setattr(activity, "read_internal_month", read_month)
    url = f"{_ORIGIN}/?frame_id=frame&instance_id=instance&channel_id=200"
    response = asyncio.run(worker.fetch(Request(url, headers=headers)))

    assert response.status == 200
    assert '<button class="day"' in asyncio.run(response.text())
    assert months == [(2027, 4)]


@pytest.mark.parametrize("reason", (
    "missing", "missing_timestamp", "expired", "future", "timestamp", "payload", "signature", "other_key",
    "mixed_alphabet", "partial_padding",
))
def test_unverified_activity_never_reads_internal_calendar(worker, monkeypatch, reason):
    headers, _ = _proxy_headers()
    if reason == "missing":
        headers = {}
    elif reason == "missing_timestamp":
        del headers["X-Signature-Timestamp"]
    elif reason == "expired":
        headers, _ = _proxy_headers(created=_NOW - 60, expires=_NOW)
    elif reason == "future":
        headers, _ = _proxy_headers(created=_NOW + 31)
    elif reason == "timestamp":
        headers["X-Signature-Timestamp"] = str(_NOW - 1)
    elif reason == "payload":
        headers["X-Discord-Proxy-Payload"] = "?"
    elif reason == "signature":
        headers["X-Signature-Ed25519"] = "ff"
    elif reason == "mixed_alphabet":
        headers["X-Signature-Ed25519"] = headers["X-Signature-Ed25519"].replace("/", "_", 1)
    elif reason == "partial_padding":
        headers["X-Signature-Ed25519"] = headers["X-Signature-Ed25519"][:-1]

    async def verify(*args):
        assert reason == "other_key"
        return False

    async def unexpected_read(*args):
        pytest.fail("署名前に内部 DB を参照した")

    monkeypatch.setattr(activity, "verify_ed25519", verify)
    monkeypatch.setattr(activity, "read_internal_month", unexpected_read)
    monkeypatch.setattr(activity, "load_activity_month", unexpected_read)
    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/?channel_id=200", headers=headers)))
    assert response.status == 401
    content = asyncio.run(response.text())
    if reason.startswith("missing"):
        assert "プロキシ認証ヘッダーが届きませんでした" in content
    else:
        assert "プロキシ署名を確認できませんでした" in content


def test_unsigned_activity_launch_serves_only_the_startup_page(worker, monkeypatch):
    async def unexpected_read(*args):
        pytest.fail("起動ページで予定または初期表示月を読み込んだ")

    monkeypatch.setattr(activity, "read_internal_month", unexpected_read)
    monkeypatch.setattr(activity, "load_activity_month", unexpected_read)
    context = "?frame_id=frame&instance_id=instance&channel_id=200"
    initial = asyncio.run(worker.fetch(Request(_ORIGIN + "/" + context)))
    data = asyncio.run(worker.fetch(Request(_ORIGIN + "/activity" + context)))

    assert initial.status == 200
    html = asyncio.run(initial.text())
    assert 'data-activity-loading' in html and 'src="/activity.js"' in html
    assert 'data-day-panel' not in html
    assert data.status == 401


def test_unsigned_e2e_activity_reads_the_month_for_the_verified_channel(worker, monkeypatch):
    worker.env.E2E_CALENDAR_ACTIVITY_INSTANCE_AUTH_ENABLED = "true"
    worker.env.NOTION_DISCORD_CALENDAR_ID = "c" * 32

    async def verify_instance(env, instance_id):
        assert env is worker.env and instance_id == "verified-instance"
        return "201"

    async def load_month(env, channel_id):
        assert env is worker.env and channel_id == "201"
        return 2027, 4

    async def read_month(env, year, month):
        assert (env, year, month) == (worker.env, 2027, 4)
        return {}

    monkeypatch.setattr(activity, "verified_e2e_activity_channel", verify_instance)
    monkeypatch.setattr(activity, "load_activity_month", load_month)
    monkeypatch.setattr(activity, "read_internal_month", read_month)

    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/activity?instance_id=verified-instance&channel_id=200")))

    assert response.status == 200
    assert "<h1>2027年4月</h1>" in asyncio.run(response.text())


def test_invalid_proxy_signature_does_not_use_the_e2e_instance_check(worker, monkeypatch):
    worker.env.E2E_CALENDAR_ACTIVITY_INSTANCE_AUTH_ENABLED = "true"
    worker.env.NOTION_DISCORD_CALENDAR_ID = "c" * 32
    headers, _ = _proxy_headers()
    headers["X-Signature-Ed25519"] = "ff"

    async def unexpected_read(*args):
        pytest.fail("署名が無効なリクエストで Activity または予定を照会した")

    monkeypatch.setattr(activity, "verified_e2e_activity_channel", unexpected_read)
    monkeypatch.setattr(activity, "read_internal_month", unexpected_read)
    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/activity?instance_id=verified-instance", headers=headers)))

    assert response.status == 401


def test_activity_routes_require_configuration_and_get(worker, monkeypatch):
    assert asyncio.run(worker.fetch(Request(_ORIGIN + "/activity", method="POST"))).status == 405
    assert asyncio.run(worker.fetch(Request(_ORIGIN + "/activity.js"))).headers["Content-Type"].startswith("text/javascript")
    assert asyncio.run(worker.fetch(Request(_ORIGIN + "/activity.css"))).headers["Content-Type"].startswith("text/css")
    worker.env.DISCORD_CALENDAR_ACTIVITY_ENABLED = "false"
    for path in ("/", "/activity", "/activity.js", "/activity.css"):
        assert asyncio.run(worker.fetch(Request(_ORIGIN + path))).status == 404


def test_activity_preserves_navigation_on_upstream_failure(worker, monkeypatch):
    headers, _ = _proxy_headers()

    async def verify(*args):
        return True

    async def read_month(*args):
        raise CalendarReadError("internal_details")

    monkeypatch.setattr(activity, "verify_ed25519", verify)
    monkeypatch.setattr(activity, "read_internal_month", read_month)
    response = asyncio.run(worker.fetch(Request(_ORIGIN + "/activity", headers=headers)))
    content = asyncio.run(response.text())
    assert response.status == 503 and "取得できませんでした" in content and "更新" in content
    assert "internal_details" not in content
