import html
import imaplib
import json
import os
import re
import smtplib
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from html.parser import HTMLParser
from typing import Any

import requests
import ydb
import ydb.iam

RESPONSES_URL = "https://rest-assistant.api.cloud.yandex.net/v1/responses"
METADATA_TOKEN_URL = (
    "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
)
HISTORY_LIMIT = 20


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


def _load_history(pool: ydb.SessionPool, thread_id: str) -> list[dict[str, str]]:
    def callee(session: ydb.Session) -> list[dict[str, str]]:
        query = """
            DECLARE $thread_id AS Utf8;
            SELECT role, content
            FROM messages
            WHERE thread_id = $thread_id
            ORDER BY created_at
            LIMIT {limit};
        """.format(limit=HISTORY_LIMIT)
        prepared = session.prepare(query)
        result_sets = session.transaction().execute(
            prepared,
            {"$thread_id": thread_id},
            commit_tx=True,
        )
        rows: list[dict[str, str]] = []
        for row in result_sets[0].rows:
            rows.append({"role": row.role, "content": row.content})
        return rows

    return pool.retry_operation_sync(callee)


def _append_message(
    pool: ydb.SessionPool,
    thread_id: str,
    role: str,
    content: str,
    created_at: datetime,
) -> None:
    def callee(session: ydb.Session) -> None:
        query = """
            DECLARE $thread_id AS Utf8;
            DECLARE $created_at AS Timestamp;
            DECLARE $role AS Utf8;
            DECLARE $content AS Utf8;
            UPSERT INTO messages (thread_id, created_at, role, content)
            VALUES ($thread_id, $created_at, $role, $content);
        """
        prepared = session.prepare(query)
        session.transaction().execute(
            prepared,
            {
                "$thread_id": thread_id,
                "$created_at": created_at,
                "$role": role,
                "$content": content,
            },
            commit_tx=True,
        )

    pool.retry_operation_sync(callee)


def _build_agent_input(history: list[dict[str, str]], user_text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for item in history:
        role = item.get("role", "")
        if role not in {"user", "assistant"}:
            continue
        content = (item.get("content") or "").strip()
        if not content:
            continue
        items.append({"role": role, "content": content})
    items.append({"role": "user", "content": user_text})
    return items


def _call_responses_api(
    iam_token: str,
    folder_id: str,
    prompt_id: str,
    agent_input: list[dict[str, str]],
) -> str:
    """Calls Yandex AI Studio Responses API and returns assistant text."""
    response = requests.post(
        RESPONSES_URL,
        headers={
            "Authorization": f"Bearer {iam_token}",
            "Content-Type": "application/json",
            "OpenAI-Project": folder_id,
            "x-folder-id": folder_id,
        },
        data=json.dumps(
            {
                "prompt": {"id": prompt_id},
                "input": agent_input,
            },
            ensure_ascii=False,
        ),
        timeout=90,
    )
    response.raise_for_status()
    payload = response.json()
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
    joined = "\n".join(chunks).strip()
    if not joined:
        raise RuntimeError(f"Empty response from Responses API: {payload}")
    return joined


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
    subject = msg.get("Subject", "") or ""
    message_id = (msg.get("Message-ID") or "").strip()
    references = (msg.get("References") or "").strip()
    history = _load_history(pool, from_addr.lower())
    agent_input = _build_agent_input(history, body)
    answer = _call_responses_api(iam_token, folder_id, prompt_id, agent_input)
    _send_reply(from_addr, subject, answer, message_id, references)
    now = datetime.now(timezone.utc)
    _append_message(pool, from_addr.lower(), "user", body, now)
    _append_message(
        pool,
        from_addr.lower(),
        "assistant",
        answer,
        datetime.now(timezone.utc),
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
        iam_token = _fetch_iam_token()
        driver, pool = _create_ydb_pool()
        with imaplib.IMAP4_SSL(imap_host, 993) as imap:
            imap.login(imap_user, imap_password)
            imap.select("INBOX")
            status, data = imap.search(None, "UNSEEN")
            if status != "OK":
                raise RuntimeError("IMAP SEARCH UNSEEN failed")
            numbers = data[0].split() if data and data[0] else []
            for num in numbers:
                try:
                    _process_message(imap, num, pool, iam_token, folder_id, prompt_id)
                    processed += 1
                except Exception as err:
                    errors.append(f"{num!r}: {err}")
                finally:
                    try:
                        _imap_mark_seen(imap, num)
                    except Exception as mark_err:
                        errors.append(f"mark_seen {num!r}: {mark_err}")
    except Exception as err:
        errors.append(str(err))
    finally:
        if pool is not None:
            pool.stop()
        if driver is not None:
            driver.stop()
    return {"processed": processed, "errors": errors}
