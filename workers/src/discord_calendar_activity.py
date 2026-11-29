"""署名付きの Discord Activity プロキシ経由で内部予定を表示する。"""

import asyncio
import base64
import json
import re
import time
from datetime import datetime
from typing import Literal
from urllib.parse import parse_qs, urlencode, urlsplit

from workers import Response

from discord_calendar_data import CALENDAR_TIMEZONE, CalendarReadError
from discord_calendar_instance import e2e_calendar_instance_auth_enabled, verified_e2e_activity_channel
from discord_calendar_launch import load_activity_month
from discord_calendar_web import _CALENDAR_TIMEOUT, _date_selection, _response
from discord_calendar_web_view import (
    calendar_activity_script,
    calendar_activity_styles,
    render_calendar_activity_bootstrap,
    render_calendar_notice,
    render_calendar_page,
)
from discord_signature import verify_ed25519
from notion_calendar_data import internal_calendar_configured, read_internal_month


_APPLICATION_ID = re.compile(r"[0-9]{1,20}")
_PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
_HEX_SIGNATURE = re.compile(r"[0-9a-fA-F]{128}")
_STANDARD_BASE64 = re.compile(r"[a-zA-Z0-9+/]+={0,2}")
_URLSAFE_BASE64 = re.compile(r"[a-zA-Z0-9_-]+={0,2}")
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


def _decode_proxy_base64(value: str) -> bytes:
    if not (_STANDARD_BASE64.fullmatch(value) or _URLSAFE_BASE64.fullmatch(value)):
        raise ValueError("invalid_proxy_base64")
    padding = -len(value) % 4
    if padding and value.endswith("="):
        raise ValueError("invalid_proxy_base64_padding")
    return base64.b64decode(value + "=" * padding, altchars=b"-_", validate=True)


async def _proxy_auth_error(request, public_key: str, now: int) -> Literal["missing_headers", "invalid_signature"] | None:
    signature_text = str(request.headers.get("X-Signature-Ed25519") or "")
    payload_text = str(request.headers.get("X-Discord-Proxy-Payload") or "")
    timestamp = str(request.headers.get("X-Signature-Timestamp") or "")
    if not payload_text or not signature_text or not timestamp:
        return "missing_headers"
    if len(payload_text) > 8192 or len(signature_text) > 128:
        return "invalid_signature"

    try:
        payload = _decode_proxy_base64(payload_text)
        signature = (
            bytes.fromhex(signature_text) if _HEX_SIGNATURE.fullmatch(signature_text)
            else _decode_proxy_base64(signature_text)
        )
        claims = json.loads(payload.decode("utf-8"))
    except (ValueError, RecursionError):
        return "invalid_signature"

    if not isinstance(claims, dict) or len(signature) != 64:
        return "invalid_signature"
    created_at, expires_at = claims.get("created_at"), claims.get("expires_at")
    if (type(created_at) is not int or type(expires_at) is not int
            or not 0 < created_at <= now + _CLOCK_SKEW_SECONDS
            or expires_at <= max(created_at, now) or timestamp != str(created_at)):
        return "invalid_signature"
    if not await verify_ed25519(bytes.fromhex(public_key), signature, payload):
        return "invalid_signature"
    return None


def _has_activity_launch_context(query: str) -> bool:
    try:
        parameters = parse_qs(query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        return False
    frame = parameters.get("frame_id", [])
    instance = parameters.get("instance_id", [])
    return len(frame) == len(instance) == 1 and 1 <= len(frame[0]) <= 256 and 1 <= len(instance[0]) <= 256


async def _verify_activity_instance(env, query: str) -> str | None:
    try:
        parameters = parse_qs(query, keep_blank_values=True, max_num_fields=32)
    except ValueError:
        return None
    instances = parameters.get("instance_id", [])
    return await verified_e2e_activity_channel(env, instances[0]) if len(instances) == 1 else None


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
    query = urlsplit(request.url).query
    auth_error = await _proxy_auth_error(request, _activity_public_key(env), now)
    if auth_error and path == "/" and _has_activity_launch_context(query):
        # 起動 HTML で Discord の接続を確立し、/activity で予定取得の認証を行う。
        return _response(render_calendar_activity_bootstrap(_activity_application_id(env)), activity=True)
    verified_channel = None
    if auth_error == "missing_headers":
        message = "Discord のプロキシ認証ヘッダーが届きませんでした。Activity の Proxy Authentication を確認してください。"
        if path == "/activity" and e2e_calendar_instance_auth_enabled(env):
            verified_channel = await _verify_activity_instance(env, query)
            message = "起動中の Activity を確認できませんでした。E2E サーバーで /calendar を実行し直してください。"
        if verified_channel is None:
            return _activity_notice(401, "カレンダーを表示できません", message)
    if auth_error == "invalid_signature":
        return _activity_notice(401, "カレンダーを表示できません", "Discord のプロキシ署名を確認できませんでした。カレンダーを開き直してください。")

    today = datetime.fromtimestamp(now, CALENDAR_TIMEZONE).date()
    try:
        params = parse_qs(query, keep_blank_values=True, max_num_fields=32)
        channels = [verified_channel] if verified_channel is not None else params.get("channel_id", [])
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
