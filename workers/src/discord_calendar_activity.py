"""署名付きの Discord Activity プロキシ経由で内部予定を表示する。"""

import asyncio
import base64
import json
import re
import time
from datetime import datetime
from urllib.parse import parse_qs, urlencode, urlsplit

from workers import Response

from discord_calendar_data import CALENDAR_TIMEZONE, CalendarReadError
from discord_calendar_launch import load_activity_month
from discord_calendar_web import _CALENDAR_TIMEOUT, _date_selection, _response
from discord_calendar_web_view import (
    calendar_activity_script,
    calendar_activity_styles,
    render_calendar_notice,
    render_calendar_page,
)
from discord_signature import verify_ed25519
from notion_calendar_data import internal_calendar_configured, read_internal_month


_APPLICATION_ID = re.compile(r"[0-9]{1,20}")
_PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
_HEX_SIGNATURE = re.compile(r"[0-9a-fA-F]{128}")
_CLOCK_SKEW_SECONDS = 30


def _activity_application_id(env) -> str:
    return str(getattr(env, "DISCORD_APPLICATION_ID", "") or "").strip()


def _activity_public_key(env) -> str:
    return str(getattr(env, "DISCORD_APPLICATION_PUBLIC_KEY", "") or "").strip()


def calendar_activity_enabled(env) -> bool:
    enabled = str(getattr(env, "DISCORD_CALENDAR_ACTIVITY_ENABLED", "") or "").strip().lower()
    return (
        enabled == "true"
        and _APPLICATION_ID.fullmatch(_activity_application_id(env)) is not None
        and _PUBLIC_KEY.fullmatch(_activity_public_key(env)) is not None
        and internal_calendar_configured(env)
    )


async def _verify_proxy_request(request, public_key: str, now: int) -> bool:
    signature_text = str(request.headers.get("X-Signature-Ed25519") or "")
    payload_text = str(request.headers.get("X-Discord-Proxy-Payload") or "")
    timestamp = str(request.headers.get("X-Signature-Timestamp") or "")
    if not 1 <= len(payload_text) <= 8192 or not 1 <= len(signature_text) <= 128:
        return False

    try:
        payload = base64.b64decode(payload_text, validate=True)
        signature = (
            bytes.fromhex(signature_text) if _HEX_SIGNATURE.fullmatch(signature_text)
            else base64.b64decode(signature_text, validate=True)
        )
        claims = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        return False

    if not isinstance(claims, dict) or len(signature) != 64:
        return False
    created_at, expires_at = claims.get("created_at"), claims.get("expires_at")
    if (type(created_at) is not int or type(expires_at) is not int
            or not 0 < created_at <= now + _CLOCK_SKEW_SECONDS
            or expires_at <= max(created_at, now) or timestamp != str(created_at)):
        return False
    return await verify_ed25519(bytes.fromhex(public_key), signature, payload)


def _activity_notice(status: int, title: str, message: str) -> Response:
    return _response(render_calendar_notice(title, message), status, activity=True)


def _activity_asset(path: str) -> Response:
    if path == "/activity.js":
        content, content_type = calendar_activity_script(), "text/javascript; charset=utf-8"
    else:
        content, content_type = calendar_activity_styles(), "text/css; charset=utf-8"
    return Response(content, headers={
        "Content-Type": content_type, "Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff",
    })


async def serve_calendar_activity(env, request, *, path: str, method: str) -> Response:
    if not calendar_activity_enabled(env):
        return _activity_notice(404, "ページが見つかりません", "Discord からカレンダーを開いてください。")
    if method != "GET":
        return _activity_notice(405, "カレンダーを表示できません", "Discord からカレンダーを開いてください。")
    if path in ("/activity.js", "/activity.css"):
        return _activity_asset(path)
    now = int(time.time())
    if not await _verify_proxy_request(request, _activity_public_key(env), now):
        return _activity_notice(401, "カレンダーを表示できません", "Discord からカレンダーを開き直してください。")

    today = datetime.fromtimestamp(now, CALENDAR_TIMEZONE).date()
    query = urlsplit(request.url).query
    try:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=32)
        channels = params.get("channel_id", [])
        if len(channels) == 1 and params.keys().isdisjoint(("year", "month", "day")):
            launch_month = await load_activity_month(env, channels[0])
            if launch_month is not None:
                query = urlencode({"year": launch_month[0], "month": launch_month[1]})
        year, month, day = _date_selection(query, today, activity=True)
    except ValueError:
        return _activity_notice(400, "日付が正しくありません", "年・月・日の指定を確認してください。")

    try:
        days = await asyncio.wait_for(read_internal_month(env, year, month), timeout=_CALENDAR_TIMEOUT)
        status = 200
    except (CalendarReadError, TimeoutError):
        days = {}
        status = 503
    html = render_calendar_page(
        year, month, days, today=today, selected_day=day, error=status != 200,
        activity_application_id=_activity_application_id(env),
    )
    return _response(html, status, activity=True)
