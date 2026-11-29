"""E2E Discord サーバーにカレンダーコマンドを登録する。"""

import asyncio
import json
import re
from datetime import datetime

from workers import fetch

from discord_calendar_data import CALENDAR_TIMEZONE, MAX_CALENDAR_YEAR, MIN_CALENDAR_YEAR, CalendarReadError
from e2e.e2e_discord_probe import _DISCORD_API_BASE, _USER_AGENT, _env_text
from notion_calendar_data import read_internal_month


_SNOWFLAKE = re.compile(r"[1-9][0-9]{0,19}")
_PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
_REQUEST_TIMEOUT_SECONDS = 15
_CALENDAR_COMMAND = {
    "type": 1,
    "name": "calendar",
    "description": "Show the calendar for a month.",
    "description_localizations": {"ja": "指定した月のカレンダーを表示します"},
    "options": [
        {
            "type": 4,
            "name": "year",
            "name_localizations": {"ja": "年"},
            "description": "Year. Defaults to the current year in Japan.",
            "description_localizations": {"ja": "年。省略すると日本時間の現在年になります"},
            "required": False,
            "min_value": MIN_CALENDAR_YEAR,
            "max_value": MAX_CALENDAR_YEAR,
        },
        {
            "type": 4,
            "name": "month",
            "name_localizations": {"ja": "月"},
            "description": "Month. Defaults to the current month in Japan.",
            "description_localizations": {"ja": "月。省略すると日本時間の現在月になります"},
            "required": False,
            "min_value": 1,
            "max_value": 12,
        },
    ],
}


async def _post_calendar_command(url: str, headers: dict[str, str]) -> tuple[int, object]:
    response = await fetch(
        url, method="POST", headers=headers, body=json.dumps(_CALENDAR_COMMAND), redirect="manual",
    )
    # エラー応答本文は登録結果に含めない。
    command = await response.json() if response.status in (200, 201) else None
    return response.status, command


async def register_calendar(env, run_id: str) -> tuple[dict, int]:
    application_id = _env_text(env, "DISCORD_APPLICATION_ID")
    guild_id = _env_text(env, "DISCORD_GUILD_ID")
    token = _env_text(env, "DISCORD_TOKEN")
    public_key = _env_text(env, "DISCORD_APPLICATION_PUBLIC_KEY")
    if not _SNOWFLAKE.fullmatch(application_id):
        return {"ok": False, "error": "calendar_registration_application_id_invalid"}, 503
    if not _SNOWFLAKE.fullmatch(guild_id):
        return {"ok": False, "error": "calendar_registration_guild_id_invalid"}, 503
    if not token or any(char.isspace() for char in token):
        return {"ok": False, "error": "calendar_registration_token_invalid"}, 503
    if not _PUBLIC_KEY.fullmatch(public_key):
        return {"ok": False, "error": "calendar_registration_public_key_invalid"}, 503

    if _env_text(env, "NOTION_DISCORD_CALENDAR_ID"):
        today = datetime.now(CALENDAR_TIMEZONE).date()
        try:
            await asyncio.wait_for(read_internal_month(env, today.year, today.month), timeout=_REQUEST_TIMEOUT_SECONDS)
        except (CalendarReadError, asyncio.TimeoutError):
            return {"ok": False, "error": "calendar_registration_notion_database_unavailable"}, 502

    url = f"{_DISCORD_API_BASE}/applications/{application_id}/guilds/{guild_id}/commands"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json",
        "User-Agent": _USER_AGENT,
    }
    try:
        discord_status, command = await asyncio.wait_for(
            _post_calendar_command(url, headers), timeout=_REQUEST_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return {"ok": False, "error": "calendar_registration_discord_timeout"}, 504
    except Exception:
        return {"ok": False, "error": "calendar_registration_discord_failed"}, 502

    if discord_status not in (200, 201):
        return {"ok": False, "error": "calendar_registration_discord_rejected", "discord_status": discord_status}, 502
    if (
        not isinstance(command, dict)
        or command.get("name") != "calendar"
        or command.get("application_id") != application_id
        or command.get("guild_id") != guild_id
        or not _SNOWFLAKE.fullmatch(str(command.get("id") or ""))
    ):
        return {"ok": False, "error": "calendar_registration_response_invalid"}, 502
    return {"ok": True, "run_id": run_id, "command": "calendar"}, 200
