import html
import imaplib
import json
import os
import re
import smtplib
import time
import uuid
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import requests
import ydb
import ydb.iam

try:
    from security import log_event, mask_pii
except ImportError:
    from src.security import log_event, mask_pii

RESPONSES_URL = "https://rest-assistant.api.cloud.yandex.net/v1/responses"
METADATA_TOKEN_URL = (
    "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
)
HISTORY_LIMIT = 20
_INSTRUCTIONS_CACHE: str | None = None


def _load_agent_instructions() -> str:
    global _INSTRUCTIONS_CACHE
    if _INSTRUCTIONS_CACHE is not None:
        return _INSTRUCTIONS_CACHE
    candidates = [
        Path(__file__).with_name("agent_instructions.md"),
        Path(__file__).resolve().parent / "ydb_tickets" / "agent-instructions.md",
    ]
    for path in candidates:
        if path.is_file():
            _INSTRUCTIONS_CACHE = path.read_text(encoding="utf-8").strip()
            return _INSTRUCTIONS_CACHE
    raise RuntimeError("agent instructions file not found")


class _HtmlToText(HTMLParser):
    """Converts HTML email bodies into plain text."""

    def __init__(self) -> None:
        super().__init__()
        self._chunks: list[str] = []

    def handle_data(self, data: str) -> None:
        self._chunks.append(data)

    def get_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self._chunks)).strip()


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _fetch_iam_token() -> str:
    """Returns IAM token from Compute Metadata service."""
    response = requests.get(
        METADATA_TOKEN_URL,
        headers={"Metadata-Flavor": "Google"},
        timeout=5,
    )
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Metadata service returned empty access_token")
    return token


def _html_to_text(raw_html: str) -> str:
    parser = _HtmlToText()
    parser.feed(html.unescape(raw_html))
    return parser.get_text()


def _extract_body(msg: EmailMessage) -> str:
    plain = msg.get_body(preferencelist=("plain",))
    if plain is not None:
        payload = plain.get_content()
        if isinstance(payload, bytes):
            return payload.decode(plain.get_content_charset() or "utf-8", errors="replace").strip()
        return str(payload).strip()
    html_part = msg.get_body(preferencelist=("html",))
    if html_part is not None:
        payload = html_part.get_content()
        if isinstance(payload, bytes):
            raw = payload.decode(html_part.get_content_charset() or "utf-8", errors="replace")
        else:
            raw = str(payload)
        return _html_to_text(raw)
    if msg.get_content_type() == "text/plain":
        return str(msg.get_content()).strip()
    if msg.get_content_type() == "text/html":
        return _html_to_text(str(msg.get_content()))
    return ""


def _reply_subject(subject: str) -> str:
    cleaned = (subject or "").strip()
    if cleaned.lower().startswith("re:"):
        return cleaned
    return f"Re: {cleaned}" if cleaned else "Re:"


def _imap_mark_seen(imap: imaplib.IMAP4_SSL, num: bytes) -> None:
    imap.store(num, "+FLAGS", "\\Seen")


def _create_ydb_pool() -> tuple[ydb.Driver, ydb.SessionPool]:
    endpoint = _require_env("YDB_ENDPOINT")
    database = _require_env("YDB_DATABASE")
    driver = ydb.Driver(
        ydb.DriverConfig(
            endpoint,
            database,
            credentials=ydb.iam.MetadataUrlCredentials(),
        )
    )
    driver.wait(timeout=10)
    return driver, ydb.SessionPool(driver)


def _load_history(pool: ydb.SessionPool, user_id: str) -> list[dict[str, str]]:
    def callee(session: ydb.Session) -> list[dict[str, str]]:
        query = """
            DECLARE $user_id AS Utf8;
            SELECT role, text, created_at
            FROM messages
            WHERE user_id = $user_id
            ORDER BY created_at DESC
            LIMIT {limit};
        """.format(limit=HISTORY_LIMIT)
        prepared = session.prepare(query)
        result_sets = session.transaction().execute(
            prepared,
            {"$user_id": user_id},
            commit_tx=True,
        )
        rows: list[dict[str, str]] = []
        for row in result_sets[0].rows:
            rows.append({"role": row.role, "text": row.text})
        rows.reverse()
        return rows

    return pool.retry_operation_sync(callee)


def _insert_message(
    pool: ydb.SessionPool,
    *,
    message_id: str,
    user_id: str,
    role: str,
    text: str,
    model: str | None,
    tokens_in: int,
    tokens_out: int,
    latency_ms: int,
    ticket_id: str | None = None,
) -> None:
    now = datetime.now(timezone.utc)
    safe_text = mask_pii(text)

    def callee(session: ydb.Session) -> None:
        query = """
            DECLARE $id AS Utf8;
            DECLARE $user_id AS Utf8;
            DECLARE $ticket_id AS Utf8?;
            DECLARE $role AS Utf8;
            DECLARE $text AS Utf8;
            DECLARE $model AS Utf8?;
            DECLARE $tokens_in AS Uint64;
            DECLARE $tokens_out AS Uint64;
            DECLARE $latency_ms AS Uint32;
            DECLARE $created_at AS Timestamp;
            UPSERT INTO messages (
                id, user_id, ticket_id, role, text, model,
                tokens_in, tokens_out, latency_ms, created_at
            )
            VALUES (
                $id, $user_id, $ticket_id, $role, $text, $model,
                $tokens_in, $tokens_out, $latency_ms, $created_at
            );
        """
        prepared = session.prepare(query)
        session.transaction().execute(
            prepared,
            {
                "$id": message_id,
                "$user_id": user_id,
                "$ticket_id": ticket_id,
                "$role": role,
                "$text": safe_text,
                "$model": model,
                "$tokens_in": tokens_in,
                "$tokens_out": tokens_out,
                "$latency_ms": latency_ms,
                "$created_at": now,
            },
            commit_tx=True,
        )

    pool.retry_operation_sync(callee)


def _attach_ticket_id(
    pool: ydb.SessionPool,
    user_id: str,
    message_ids: list[str],
    ticket_id: str,
) -> None:
    def callee(session: ydb.Session) -> None:
        query = """
            DECLARE $user_id AS Utf8;
            DECLARE $id AS Utf8;
            DECLARE $ticket_id AS Utf8;
            UPDATE messages
            SET ticket_id = $ticket_id
            WHERE user_id = $user_id AND id = $id;
        """
        prepared = session.prepare(query)
        for message_id in message_ids:
            session.transaction().execute(
                prepared,
                {
                    "$user_id": user_id,
                    "$id": message_id,
                    "$ticket_id": ticket_id,
                },
                commit_tx=True,
            )

    pool.retry_operation_sync(callee)


def _build_agent_input(history: list[dict[str, str]], user_text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for item in history:
        role = item.get("role", "")
        if role == "agent":
            api_role = "assistant"
        elif role == "user":
            api_role = "user"
        else:
            continue
        content = (item.get("text") or "").strip()
        if not content:
            continue
        items.append({"role": api_role, "content": content})
    items.append({"role": "user", "content": user_text})
    return items


def _extract_output_text(payload: dict[str, Any]) -> str:
    text = payload.get("output_text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    chunks: list[str] = []
    for item in payload.get("output") or []:
        if item.get("type") != "message":
            continue
        for part in item.get("content") or []:
            if part.get("type") in {"output_text", "text"} and part.get("text"):
                chunks.append(str(part["text"]))
    return "\n".join(chunks).strip()


def _extract_tool_calls(payload: dict[str, Any]) -> list[str]:
    calls: list[str] = []
    for item in payload.get("output") or []:
        item_type = str(item.get("type") or "")
        if item_type == "file_search_call":
            calls.append("file_search")
        elif item_type == "mcp_call":
            name = item.get("name") or item.get("tool_name") or "unknown"
            calls.append(f"mcp:{name}")
    return calls


def _extract_ticket_id(payload: dict[str, Any]) -> str | None:
    for item in payload.get("output") or []:
        if item.get("type") != "mcp_call":
            continue
        name = item.get("name") or item.get("tool_name") or ""
        if name != "create-ticket":
            continue
        raw_output = item.get("output")
        parsed: Any = raw_output
        if isinstance(raw_output, str):
            try:
                parsed = json.loads(raw_output)
            except json.JSONDecodeError:
                parsed = {}
        if isinstance(parsed, dict):
            ticket_id = parsed.get("ticket_id") or parsed.get("id")
            if ticket_id:
                return str(ticket_id)
    return None


def _responses_authorization(iam_token: str) -> str:
    api_key = os.environ.get("AI_STUDIO_API_KEY", "").strip()
    if api_key:
        return f"Api-Key {api_key}"
    return f"Bearer {iam_token}"


def _call_responses_api(
    iam_token: str,
    folder_id: str,
    prompt_id: str,
    agent_input: list[dict[str, str]],
    mcp_server_url: str,
    vector_store_id: str,
) -> dict[str, Any]:
    """Calls Yandex AI Studio Responses API and returns the full JSON payload."""
    body: dict[str, Any] = {
        "prompt": {"id": prompt_id},
        "instructions": _load_agent_instructions(),
        "input": agent_input,
        "tools": [
            {
                "type": "file_search",
                "vector_store_ids": [vector_store_id],
            },
            {
                "type": "mcp",
                "server_label": "ydb-tickets",
                "server_url": mcp_server_url,
                "require_approval": "never",
            },
        ],
    }
    response = requests.post(
        RESPONSES_URL,
        headers={
            "Authorization": _responses_authorization(iam_token),
            "Content-Type": "application/json",
            "OpenAI-Project": folder_id,
            "x-folder-id": folder_id,
        },
        data=json.dumps(body, ensure_ascii=False),
        timeout=90,
    )
    response.raise_for_status()
    return response.json()


def _send_reply(
    to_addr: str,
    subject: str,
    body: str,
    in_reply_to: str,
    references: str,
) -> None:
    mailbox = _require_env("HELPDESK_MAILBOX")
    host = _require_env("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = _require_env("SMTP_USER")
    password = _require_env("SMTP_PASSWORD")
    message = EmailMessage()
    message["From"] = mailbox
    message["To"] = to_addr
    message["Subject"] = _reply_subject(subject)
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = references
    elif in_reply_to:
        message["References"] = in_reply_to
    message.set_content(body)
    with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(message)


def _process_message(
    imap: imaplib.IMAP4_SSL,
    num: bytes,
    pool: ydb.SessionPool,
    iam_token: str,
    folder_id: str,
    prompt_id: str,
    mcp_server_url: str,
    vector_store_id: str,
    agent_model: str,
) -> None:
    status, data = imap.fetch(num, "(RFC822)")
    if status != "OK" or not data or not data[0]:
        raise RuntimeError(f"Failed to fetch message {num!r}")
    raw = data[0][1]
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    _, from_addr = parseaddr(msg.get("From", ""))
    if not from_addr:
        raise RuntimeError("Message has empty From address")
    body = _extract_body(msg)
    if not body:
        raise RuntimeError("Message has empty body")
    user_id = from_addr.lower()
    subject = msg.get("Subject", "") or ""
    message_id = (msg.get("Message-ID") or "").strip()
    references = (msg.get("References") or "").strip()
    history = _load_history(pool, user_id)
    agent_input = _build_agent_input(history, body)
    user_msg_id = str(uuid.uuid4())
    _insert_message(
        pool,
        message_id=user_msg_id,
        user_id=user_id,
        role="user",
        text=body,
        model=None,
        tokens_in=0,
        tokens_out=0,
        latency_ms=0,
    )
    started = time.monotonic()
    payload = _call_responses_api(
        iam_token,
        folder_id,
        prompt_id,
        agent_input,
        mcp_server_url,
        vector_store_id,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    answer = _extract_output_text(payload)
    if not answer:
        response_id = payload.get("id")
        response_status = payload.get("status")
        raise RuntimeError(
            f"Empty response from Responses API (id={response_id}, status={response_status})"
        )
    usage = payload.get("usage") or {}
    tokens_in = int(usage.get("input_tokens") or 0)
    tokens_out = int(usage.get("output_tokens") or 0)
    total_tokens = int(usage.get("total_tokens") or (tokens_in + tokens_out))
    tool_calls = _extract_tool_calls(payload)
    log_event(
        "AGENT_OK",
        latency_ms=latency_ms,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        total_tokens=total_tokens,
        tool_calls=tool_calls,
    )
    agent_msg_id = str(uuid.uuid4())
    _insert_message(
        pool,
        message_id=agent_msg_id,
        user_id=user_id,
        role="agent",
        text=answer,
        model=agent_model,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=latency_ms,
    )
    ticket_id = _extract_ticket_id(payload)
    if ticket_id:
        _attach_ticket_id(pool, user_id, [user_msg_id, agent_msg_id], ticket_id)
    _send_reply(from_addr, subject, answer, message_id, references)
    log_event(
        "SEND_OK",
        latency_ms=latency_ms,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        has_ticket=bool(ticket_id),
        ticket_id=ticket_id,
    )


def handle(event: dict[str, Any] | None = None, context: Any = None) -> dict[str, Any]:
    """Polls UNSEEN mailbox messages, replies via AI Studio, stores history in YDB."""
    processed = 0
    errors: list[str] = []
    driver: ydb.Driver | None = None
    pool: ydb.SessionPool | None = None
    try:
        imap_host = _require_env("IMAP_HOST")
        imap_user = _require_env("IMAP_USER")
        imap_password = _require_env("IMAP_PASSWORD")
        folder_id = _require_env("YC_FOLDER_ID")
        prompt_id = _require_env("PROMPT_ID")
        mcp_server_url = _require_env("MCP_SERVER_URL")
        vector_store_id = _require_env("VECTOR_STORE_ID")
        agent_model = os.environ.get("AGENT_MODEL", "").strip() or f"prompt/{prompt_id}"
        iam_token = _fetch_iam_token()
        driver, pool = _create_ydb_pool()
        with imaplib.IMAP4_SSL(imap_host, 993) as imap:
            imap.login(imap_user, imap_password)
            imap.select("INBOX")
            status, data = imap.search(None, "UNSEEN")
            if status != "OK":
                raise RuntimeError("IMAP SEARCH UNSEEN failed")
            numbers = data[0].split() if data and data[0] else []
            log_event("GOT_UNSEEN", count=len(numbers))
            for num in numbers:
                try:
                    _process_message(
                        imap,
                        num,
                        pool,
                        iam_token,
                        folder_id,
                        prompt_id,
                        mcp_server_url,
                        vector_store_id,
                        agent_model,
                    )
                    processed += 1
                except Exception as err:
                    safe_err = mask_pii(str(err))
                    errors.append(f"{num!r}: {safe_err}")
                    log_event("MESSAGE_ERROR", level="ERROR", reason=type(err).__name__)
                finally:
                    try:
                        _imap_mark_seen(imap, num)
                    except Exception as mark_err:
                        errors.append(f"mark_seen {num!r}: {mask_pii(str(mark_err))}")
    except Exception as err:
        safe_err = mask_pii(str(err))
        errors.append(safe_err)
        log_event("POLL_ERROR", level="ERROR", reason=type(err).__name__)
    finally:
        if pool is not None:
            pool.stop()
        if driver is not None:
            driver.stop()
    log_event("POLL_COMPLETED", processed=processed, error_count=len(errors))
    return {"processed": processed, "errors": errors}
