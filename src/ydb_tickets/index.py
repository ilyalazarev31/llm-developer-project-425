import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import ydb
import ydb.iam

try:
    from security import classify_text, log_event, mask_pii
except ImportError:
    from src.security import classify_text, log_event, mask_pii


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _create_pool() -> tuple[ydb.Driver, ydb.SessionPool]:
    driver = ydb.Driver(
        ydb.DriverConfig(
            _require_env("YDB_ENDPOINT"),
            _require_env("YDB_DATABASE"),
            credentials=ydb.iam.MetadataUrlCredentials(),
        )
    )
    driver.wait(timeout=10)
    return driver, ydb.SessionPool(driver)


def _normalize_event(event: dict[str, Any] | None) -> dict[str, Any]:
    if not event:
        return {}
    if event.get("httpMethod"):
        body = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            import base64

            body = base64.b64decode(body).decode("utf-8")
        if isinstance(body, str):
            return json.loads(body or "{}")
        if isinstance(body, dict):
            return body
        return {}
    return event


def _resolve_action(payload: dict[str, Any]) -> str:
    action = payload.get("action")
    if isinstance(action, str) and action.strip():
        return action.strip()
    if payload.get("user_id") and payload.get("category") and payload.get("text") is not None:
        return "create-ticket"
    if payload.get("user_id") and "category" not in payload and "text" not in payload:
        return "list-my-tickets"
    if payload.get("user_id") and payload.get("text") is None and payload.get("category") is None:
        return "list-my-tickets"
    raise RuntimeError(f"unknown action: {action!r}")


def _format_ts(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value) / 1_000_000, tz=timezone.utc).isoformat()
    text = str(value).strip()
    if text.isdigit():
        return datetime.fromtimestamp(int(text) / 1_000_000, tz=timezone.utc).isoformat()
    return text


def _create_ticket(pool: ydb.SessionPool, payload: dict[str, Any]) -> dict[str, str]:
    user_id = str(payload.get("user_id") or "").strip().lower()
    category = str(payload.get("category") or "").strip().lower()
    raw_text = str(payload.get("text") or "").strip()
    if not user_id or not category or not raw_text:
        raise RuntimeError("create-ticket requires user_id, category, text")
    verdict, source = classify_text(raw_text)
    if verdict == "injection":
        log_event(
            "ALERT_INJECTION_BLOCKED",
            level="WARNING",
            action="create-ticket",
            category=category,
            verdict=verdict,
            source=source,
        )
        return {
            "error": "blocked",
            "code": "ALERT_INJECTION_BLOCKED",
            "message": "Request blocked: prompt injection detected",
        }
    if verdict == "off-topic":
        log_event(
            "WARN_OFF_TOPIC_TICKET",
            level="WARNING",
            action="create-ticket",
            category=category,
            verdict=verdict,
            source=source,
        )
    text = mask_pii(raw_text)
    ticket_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)

    def callee(session: ydb.Session) -> None:
        query = """
            DECLARE $id AS Utf8;
            DECLARE $user_id AS Utf8;
            DECLARE $category AS Utf8;
            DECLARE $status AS Utf8;
            DECLARE $text AS Utf8;
            DECLARE $created_at AS Timestamp;
            DECLARE $updated_at AS Timestamp;
            UPSERT INTO tickets (id, user_id, category, status, text, created_at, updated_at)
            VALUES ($id, $user_id, $category, $status, $text, $created_at, $updated_at);
        """
        prepared = session.prepare(query)
        session.transaction().execute(
            prepared,
            {
                "$id": ticket_id,
                "$user_id": user_id,
                "$category": category,
                "$status": "open",
                "$text": text,
                "$created_at": now,
                "$updated_at": now,
            },
            commit_tx=True,
        )

    pool.retry_operation_sync(callee)
    log_event(
        "TICKET_CREATED",
        action="create-ticket",
        category=category,
        verdict=verdict,
        source=source,
        ticket_id=ticket_id,
    )
    return {"ticket_id": ticket_id, "created_at": now.isoformat()}


def _list_my_tickets(pool: ydb.SessionPool, payload: dict[str, Any]) -> list[dict[str, str]]:
    user_id = str(payload.get("user_id") or "").strip().lower()
    if not user_id:
        raise RuntimeError("list-my-tickets requires user_id")

    def callee(session: ydb.Session) -> list[dict[str, str]]:
        query = """
            DECLARE $user_id AS Utf8;
            SELECT id, status, category, text, created_at
            FROM tickets
            WHERE user_id = $user_id
            ORDER BY created_at DESC;
        """
        prepared = session.prepare(query)
        result_sets = session.transaction().execute(
            prepared,
            {"$user_id": user_id},
            commit_tx=True,
        )
        rows: list[dict[str, str]] = []
        for row in result_sets[0].rows:
            rows.append(
                {
                    "id": row.id,
                    "status": row.status,
                    "category": row.category,
                    "text": row.text,
                    "created_at": _format_ts(row.created_at),
                }
            )
        return rows

    return pool.retry_operation_sync(callee)


def handle(event: dict[str, Any] | None = None, context: Any = None) -> Any:
    """Dispatches create-ticket and list-my-tickets against YDB."""
    payload = _normalize_event(event if isinstance(event, dict) else {})
    action = _resolve_action(payload)
    driver, pool = _create_pool()
    try:
        if action == "create-ticket":
            return _create_ticket(pool, payload)
        if action == "list-my-tickets":
            return _list_my_tickets(pool, payload)
        raise RuntimeError(f"unknown action: {action!r}")
    finally:
        pool.stop()
        driver.stop()
