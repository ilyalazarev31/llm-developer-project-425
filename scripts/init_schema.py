"""Одноразовый инициализатор YDB-схемы. Запуск локально.

Использование:
  source .venv/bin/activate
  export YDB_ENDPOINT=grpcs://ydb.serverless.yandexcloud.net:2135
  export YDB_DATABASE=/ru-central1/<cloud-id>/<db-id>
  export YC_IAM_TOKEN=$(~/yandex-cloud/bin/yc iam create-token)
  python scripts/init_schema.py src/ydb_tickets/schema.sql
"""

from __future__ import annotations

import os
import sys

import ydb


def main(schema_path: str) -> None:
    endpoint = os.environ["YDB_ENDPOINT"]
    database = os.environ["YDB_DATABASE"]
    iam_token = os.environ["YC_IAM_TOKEN"]

    with open(schema_path, encoding="utf-8") as f:
        schema = f.read()

    # Убираем однострочные комментарии, потом разбиваем на statements
    schema_no_comments = "\n".join(
        line for line in schema.splitlines()
        if not line.strip().startswith("--")
    )
    statements = [s.strip() for s in schema_no_comments.split(";") if s.strip()]
    print(f"Executing {len(statements)} statements from {schema_path}")

    driver = ydb.Driver(
        endpoint=endpoint,
        database=database,
        credentials=ydb.AccessTokenCredentials(iam_token),
    )
    driver.wait(fail_fast=True, timeout=10)
    session_pool = ydb.SessionPool(driver, size=2)

    def _run(session: ydb.Session, stmt: str) -> None:
        print(f"  → {stmt.split(chr(10))[0][:80]}...")
        session.execute_scheme(stmt)

    for i, stmt in enumerate(statements, 1):
        print(f"[{i}/{len(statements)}]")
        session_pool.retry_operation_sync(lambda s, st=stmt: _run(s, st))

    session_pool.stop()
    driver.stop()
    print("Done.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python init_schema.py <schema.sql>")
        sys.exit(1)
    main(sys.argv[1])
