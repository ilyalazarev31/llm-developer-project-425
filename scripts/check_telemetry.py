import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import ydb


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def _resolve_iam_token() -> str:
    token = os.environ.get("YC_IAM_TOKEN", "").strip()
    if token:
        return token
    yc_bin = os.environ.get("YC_BIN", str(Path.home() / "yandex-cloud/bin/yc"))
    return subprocess.check_output([yc_bin, "iam", "create-token"], text=True).strip()


def _format_ts(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value) / 1_000_000, tz=timezone.utc).isoformat()
    return str(value)


def _query_rows(pool: ydb.SessionPool, query: str) -> list[Any]:
    def callee(session: ydb.Session) -> list[Any]:
        result_sets = session.transaction().execute(query, commit_tx=True)
        return list(result_sets[0].rows)

    return pool.retry_operation_sync(callee)


def main() -> None:
    """Prints recent YDB tickets, messages, and aggregated token telemetry."""
    _load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    endpoint = os.environ["YDB_ENDPOINT"]
    database = os.environ["YDB_DATABASE"]
    credentials = ydb.AccessTokenCredentials(_resolve_iam_token())
    driver = ydb.Driver(ydb.DriverConfig(endpoint, database, credentials=credentials))
    driver.wait(timeout=10)
    pool = ydb.SessionPool(driver)
    try:
        tickets = _query_rows(
            pool,
            """
            SELECT id, user_id, category, status, text, created_at
            FROM tickets
            ORDER BY created_at DESC
            LIMIT 10;
            """,
        )
        messages = _query_rows(
            pool,
            """
            SELECT id, user_id, ticket_id, role, model, tokens_in, tokens_out, latency_ms, text, created_at
            FROM messages
            ORDER BY created_at DESC
            LIMIT 20;
            """,
        )
        summary_rows = _query_rows(
            pool,
            """
            SELECT
                COUNT(*) AS agent_replies,
                COALESCE(SUM(tokens_in), 0ul) AS total_in,
                COALESCE(SUM(tokens_out), 0ul) AS total_out,
                COALESCE(AVG(CAST(latency_ms AS Double)), 0.0) AS avg_latency_ms
            FROM messages
            WHERE role = 'agent';
            """,
        )
        report = {
            "tickets_recent": [
                {
                    "id": row.id,
                    "user_id": row.user_id,
                    "category": row.category,
                    "status": row.status,
                    "text": row.text,
                    "created_at": _format_ts(row.created_at),
                }
                for row in tickets
            ],
            "messages_recent": [
                {
                    "id": row.id,
                    "role": row.role,
                    "ticket_id": row.ticket_id,
                    "model": row.model,
                    "tokens_in": int(row.tokens_in or 0),
                    "tokens_out": int(row.tokens_out or 0),
                    "latency_ms": int(row.latency_ms or 0),
                    "text_preview": (row.text or "")[:120],
                    "created_at": _format_ts(row.created_at),
                }
                for row in messages
            ],
            "agent_telemetry": {
                "agent_replies": int(summary_rows[0].agent_replies or 0),
                "total_tokens_in": int(summary_rows[0].total_in or 0),
                "total_tokens_out": int(summary_rows[0].total_out or 0),
                "avg_latency_ms": round(float(summary_rows[0].avg_latency_ms or 0.0), 1),
            },
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        pool.stop()
        driver.stop()


if __name__ == "__main__":
    main()
