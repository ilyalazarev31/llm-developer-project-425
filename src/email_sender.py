import json
import os
import smtplib
from email.message import EmailMessage
from typing import Any


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _normalize_event(event: dict[str, Any] | None) -> dict[str, Any]:
    if not event:
        return {}
    if event.get("httpMethod") or event.get("requestContext") or "headers" in event:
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


def _is_http_event(event: dict[str, Any] | None) -> bool:
    if not event:
        return False
    return bool(event.get("httpMethod") or event.get("requestContext") or "headers" in event)


def handle(event: dict[str, Any] | None = None, context: Any = None) -> Any:
    """Sends digest email to OPERATOR_EMAIL via SMTP."""
    raw_event = event if isinstance(event, dict) else {}
    payload = _normalize_event(raw_event)
    subject = str(payload.get("subject") or "Helpdesk digest").strip()
    body = str(payload.get("body") or "").strip()
    if not body:
        raise RuntimeError("body is required")
    operator = _require_env("OPERATOR_EMAIL")
    mailbox = _require_env("HELPDESK_MAILBOX")
    host = _require_env("SMTP_HOST")
    port = int(os.environ.get("SMTP_PORT", "465"))
    user = _require_env("SMTP_USER")
    password = _require_env("SMTP_PASSWORD")
    message = EmailMessage()
    message["From"] = mailbox
    message["To"] = operator
    message["Subject"] = subject
    message.set_content(body)
    with smtplib.SMTP_SSL(host, port, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(message)
    result = {"sent": True, "to": operator, "subject": subject}
    if _is_http_event(raw_event):
        return {
            "statusCode": 200,
            "headers": {"Content-Type": "application/json"},
            "body": json.dumps(result, ensure_ascii=False),
        }
    return result
