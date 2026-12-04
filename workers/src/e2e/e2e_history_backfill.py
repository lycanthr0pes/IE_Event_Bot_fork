"""単発履歴取り込みを、run が所有する実 Google・Notion 資源で検証する。"""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe

from e2e.e2e_google_notion_probe import _configuration_error
from e2e.e2e_google_probe import (
    _delete_event, _env_text, _event_collection_url, _event_item_url, _event_matches, _google_request,
)
from e2e.e2e_notion_probe import _canonical_id, _notion_request, _property_text, _title
from e2e.e2e_schedule_notion import cleanup_notion, prepare_notion
from google_auth import get_google_access_token


_JST = timezone(timedelta(hours=9))
_RUN_PATTERN = re.compile(r"E2E-\d{8}T\d{6}Z-[0-9a-f]{8}")


class _HistoryCheckError(RuntimeError):
    """外部データを含まない固定のエラーコードを保持する。"""


def _check(condition, error: str) -> None:
    if not condition:
        raise _HistoryCheckError(f"history_{error}")


def _digest(run_id: str, purpose: str) -> str:
    return sha256(f"history-backfill:{run_id}:{purpose}".encode()).hexdigest()


@dataclass(frozen=True)
class _Event:
    event_id: str
    title: str
    hour: int


class _HistoryKV:
    def __init__(self, event_id: str, page_id: str):
        self.mapping = json.dumps({"internal": {event_id: page_id}, "external": {}})

    async def get(self, key: str) -> str | None:
        return self.mapping if key == "map:gcal_notion" else None


class _HistoryCoordinator:
    def __init__(self, coordinator, run_id: str):
        self.coordinator = coordinator
        self.name = "e2e-history-http-" + run_id

    def getByName(self, name: str):
        if name != "global":
            raise _HistoryCheckError("history_lock_scope")
        return self.coordinator.getByName(self.name)


class _HistoryEnv:
    def __init__(self, base, database_id: str, bearer: str, run_id: str,
                 archived_event_id: str, archived_page_id: str, api_token: str):
        self.base = base
        self.NOTION_EVENT_INTERNAL_ID = database_id
        self.NOTION_EVENT_ID = ""
        self.GOOGLE_API_BEARER_TOKEN = bearer
        self.HISTORY_BACKFILL_AUTH_SHA256 = sha256(api_token.encode()).hexdigest()
        self.HISTORY_BACKFILL_EXPIRES_AT = str(int(datetime.now(timezone.utc).timestamp()) + 600)
        self.HISTORY_BACKFILL_VERSION = base.CF_VERSION_METADATA
        self.STATE_KV = _HistoryKV(archived_event_id, archived_page_id)
        # 外側の検証用globalロックと内側の管理APIのロックは別インスタンスにする。
        self.SYNC_COORDINATOR = _HistoryCoordinator(base.SYNC_COORDINATOR, run_id)

    def __getattr__(self, name):
        return getattr(self.base, name)


class _HistoryRequest:
    url = "https://e2e.invalid/admin/history-backfill"
    method = "POST"

    def __init__(self, payload: dict, token: str):
        self.body = json.dumps(payload)
        self.headers = {"Authorization": f"Bearer {token}"}

    async def text(self) -> str:
        return self.body


def _fixtures(run_id: str) -> tuple[_Event, ...]:
    return tuple(_Event(f"e2ehist{_digest(run_id, role)[:24]}", f"{run_id} 履歴 {title}", hour)
                 for role, title, hour in (
                     ("restore", "復元", 8), ("active", "登録済み", 10),
                     ("early", "新規", 9), ("late", "新規", 11),
                 ))


async def _seed_google(calendar: str, bearer: str, run_id: str, first: date, event: _Event) -> None:
    start = datetime.combine(first, time(event.hour), _JST)
    payload = {
        "id": event.event_id, "summary": event.title,
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(minutes=30)).isoformat()},
        "extendedProperties": {"private": {"ie_event_bot_e2e_run": run_id}},
        "reminders": {"useDefault": False}, "visibility": "private", "transparency": "transparent",
    }
    status, created = await _google_request("POST", f"{_event_collection_url(calendar)}?sendUpdates=none", bearer, payload)
    _check(200 <= status < 300 and _event_matches(
        created, event_id=event.event_id, run_id=run_id, summary=event.title,
    ), "seed_google")


def _notion_page_matches(page: dict, database_id: str, title: str, *, page_id: str | None = None) -> bool:
    actual_id = _canonical_id(page.get("id"))
    return bool(page.get("object") == "page" and actual_id and (page_id is None or page_id == actual_id)
                and _canonical_id((page.get("parent") or {}).get("database_id")) == database_id
                and _property_text(page, "イベント名", "title") == title)


async def _seed_notion(env, database_id: str, title: str, first: date, *, archived: bool) -> str:
    status, page, _ = await _notion_request(env, "POST", "/pages", {
        "parent": {"database_id": database_id},
        "properties": {"イベント名": _title(title), "日時": {"date": {"start": first.isoformat()}}},
    })
    _check(200 <= status < 300 and isinstance(page, dict) and _notion_page_matches(page, database_id, title), "seed_notion")
    assert isinstance(page, dict)
    page_id = _canonical_id(page["id"])
    if archived:
        status, page, _ = await _notion_request(env, "PATCH", f"/pages/{page_id}", {"archived": True})
        _check(200 <= status < 300 and isinstance(page, dict)
               and _notion_page_matches(page, database_id, title, page_id=page_id)
               and (page.get("archived") is True or page.get("in_trash") is True), "seed_notion_archive")
    return page_id


async def _check_notion_rows(env, database_id: str, expected: dict[str, tuple[str | None, str | None]]) -> None:
    status, body, _ = await _notion_request(env, "POST", f"/databases/{database_id}/query", {"page_size": 4})
    _check(200 <= status < 300 and isinstance(body, dict) and body.get("has_more") is False, "verify_notion_query")
    assert isinstance(body, dict)
    rows = body.get("results")
    _check(isinstance(rows, list) and len(rows) == len(expected) and all(isinstance(row, dict) for row in rows),
           "verify_notion_count")
    assert isinstance(rows, list)
    matched = set()
    for row in rows:
        title = _property_text(row, "イベント名", "title")
        _check(title in expected and title not in matched, "verify_notion_title")
        expected_id, expected_google_id = expected[title]
        _check(_notion_page_matches(row, database_id, title, page_id=expected_id), "verify_notion_identity")
        _check(not row.get("archived") and not row.get("in_trash"), "verify_notion_active")
        if expected_google_id is not None:
            _check(_property_text(row, "GoogleイベントID", "rich_text") == expected_google_id, "verify_notion_google_id")
        matched.add(title)


async def _check_archived(env, database_id: str, title: str, page_id: str) -> None:
    status, page, _ = await _notion_request(env, "GET", f"/pages/{page_id}")
    _check(status == 200 and isinstance(page, dict) and _notion_page_matches(page, database_id, title, page_id=page_id)
           and (page.get("in_trash") is True or page.get("archived") is True), "verify_notion_still_archived")


async def _exercise(env, database_id: str, calendar: str, bearer: str, run_id: str, fixtures: tuple[_Event, ...]) -> dict:
    from entry import Application
    from historical_google import GoogleHistoryReadError, read_google_history

    archived, active, early, late = fixtures
    # 毎回同じ日時を使い、別 run の予定と重なる範囲を小さくする。
    first = date(2020, 1, 1) + timedelta(days=int(_digest(run_id, "date")[:8], 16) % 1500)
    following = first + timedelta(days=1)
    for event in fixtures:
        await _seed_google(calendar, bearer, run_id, first, event)
    archived_id = await _seed_notion(env, database_id, archived.title, first, archived=True)
    active_id = await _seed_notion(env, database_id, active.title, first, archived=False)
    api_token = token_urlsafe(32)
    scoped_env = _HistoryEnv(env, database_id, bearer, run_id, archived.event_id, archived_id, api_token)

    try:
        source = await read_google_history(scoped_env, first, following)
    except GoogleHistoryReadError:
        raise _HistoryCheckError("history_google_fixture_list") from None
    owners = {event.event_id: event for event in fixtures}
    _check(len(source) == len(fixtures) and {entry.get("id") for entry in source} == owners.keys(), "google_fixture_scope")
    for entry in source:
        event = owners[entry["id"]]
        _check(_event_matches(entry, event_id=event.event_id, run_id=run_id, summary=event.title), "google_fixture_owner")

    application = Application(scoped_env)
    request_body = {"start_date": first.isoformat(), "end_date": following.isoformat()}
    expected_version = str(env.CF_VERSION_METADATA.id)
    _check(bool(expected_version), "http_version_missing")

    async def call(payload: dict, label: str, status: int = 200) -> dict:
        response = await application.fetch(_HistoryRequest(payload, api_token))
        _check(int(response.status) == status, f"http_{label}_status")
        _check(response.headers.get("x-ie-backfill-version") == expected_version
               and response.headers.get("cache-control") == "no-store", f"http_{label}_headers")
        data = json.loads(await response.text())
        _check(isinstance(data, dict), f"http_{label}_payload")
        return data

    rejected = await application.fetch(_HistoryRequest(request_body, token_urlsafe(32)))
    _check(int(rejected.status) == 404, "http_unauthorized")
    _check(await call({**request_body, "restore_page_ids": [archived_id]}, "restore_rejected", 400)
           == {"ok": False, "error": "invalid_history_request"}, "http_restore_rejected_body")
    preview = await call(request_body, "preview")
    _check(preview.get("ok") is True and preview.get("counts") == {"archived": 1, "existing": 1, "create": 1},
           "preview_counts")
    rows = {row["title"]: row for row in preview["items"]}
    _check(rows.keys() == {archived.title, active.title, early.title}, "preview_fixture_scope")
    _check(rows[archived.title]["action"] == "archived" and rows[archived.title]["notion_page_ids"] == [archived_id],
           "preview_archived_owner")
    _check(rows[active.title]["action"] == "existing" and rows[active.title]["notion_page_ids"] == [active_id],
           "preview_existing_owner")
    _check(rows[early.title]["action"] == "create" and rows[early.title]["google_event_id"] == early.event_id
           and rows[early.title]["google_event_id"] != late.event_id, "preview_duplicate_choice")
    _check(await call({**request_body, "apply_digest": "0" * 64}, "stale_digest", 409)
           == {"ok": False, "error": "history_plan_changed"}, "http_stale_digest_body")
    await _check_notion_rows(env, database_id, {active.title: (active_id, None)})
    await _check_archived(env, database_id, archived.title, archived_id)

    applied = await call({**request_body, "apply_digest": preview["apply_digest"]}, "apply")
    _check(applied == {"ok": True, "created": 1, "remaining": 0}, "apply")
    expected = {active.title: (active_id, None), early.title: (None, early.event_id)}
    await _check_notion_rows(env, database_id, expected)
    await _check_archived(env, database_id, archived.title, archived_id)

    repeated = await call(request_body, "repeat_preview")
    _check(repeated.get("counts") == {"archived": 1, "existing": 2}, "repeat_preview")
    _check(await call({**request_body, "apply_digest": repeated["apply_digest"]}, "repeat_apply")
           == {"ok": True, "created": 0, "remaining": 0}, "repeat_apply")
    await _check_notion_rows(env, database_id, expected)
    await _check_archived(env, database_id, archived.title, archived_id)
    return {"archived_preserved": 1, "created": 1, "repeat_created": 0}


async def _google_absent(calendar: str, bearer: str, event_id: str) -> bool:
    status, event = await _google_request("GET", _event_item_url(calendar, event_id), bearer)
    return status in (404, 410) or (status == 200 and event.get("id") == event_id and event.get("status") == "cancelled")


async def _cleanup_google(calendar: str, bearer: str, run_id: str, fixtures: tuple[_Event, ...]) -> bool:
    ok = True
    for event in fixtures:
        try:
            if await _google_absent(calendar, bearer, event.event_id):
                continue
            deleted, _, _, _ = await _delete_event(calendar, event.event_id, run_id, bearer)
            if not deleted or not await _google_absent(calendar, bearer, event.event_id):
                ok = False
        except Exception:
            ok = False
    return ok


async def run_history_backfill(env, state, run_id: str, *, cleanup: bool = False) -> dict:
    """共有ステージング設定を検証し、所有資源だけを作成・回収する。"""
    summary = {"run_id": run_id}
    if not _RUN_PATTERN.fullmatch(run_id) or _configuration_error(env):
        return {**summary, "ok": False, "dirty": cleanup, "cleanup_ok": False, "error": "history_configuration"}
    try:
        bearer = await get_google_access_token(env, state)
    except Exception:
        bearer = None
    calendar = _env_text(env, "GOOGLE_CALENDAR_ID")
    fixtures = _fixtures(run_id)
    # 日程変更 E2E に同じ run ID が使われても、別のアンカーとして管理する。
    anchor_run = f"{run_id.rsplit('-', 1)[0]}-{_digest(run_id, 'anchor')[:8]}"
    anchor_id = None

    async def record_anchor(value: str) -> None:
        nonlocal anchor_id
        anchor_id = value

    if not bearer and not cleanup:
        return {**summary, "ok": False, "dirty": False, "cleanup_ok": False, "error": "history_google_auth"}
    error = ""
    phase = "history_prepare_notion"
    try:
        if not cleanup:
            assert bearer
            database_id, _ = await prepare_notion(env, anchor_run, record_anchor)
            phase = "history_service_operation"
            summary.update(await _exercise(env, database_id, calendar, bearer, run_id, fixtures))
    except _HistoryCheckError as exc:
        error = str(exc)
    except Exception:
        error = phase
    finally:
        try:
            await cleanup_notion(env, anchor_run, anchor_id)
            notion_clean = True
        except Exception:
            notion_clean = False
        google_clean = bool(bearer and await _cleanup_google(calendar, bearer, run_id, fixtures))
    clean = notion_clean and google_clean
    if not clean and not error:
        error = "history_cleanup_incomplete"
    result = {**summary, "ok": not error, "dirty": not clean, "cleanup_ok": clean}
    if error:
        result["error"] = error
    return result
