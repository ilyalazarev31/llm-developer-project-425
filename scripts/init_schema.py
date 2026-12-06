#!/usr/bin/env python3
import os
import sys

import ydb


def _load_statements(path: str) -> list[str]:
    lines: list[str] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if line.lstrip().startswith("--"):
                continue
            lines.append(line)
    text = "".join(lines)
    parts = [part.strip() for part in text.split(";")]
    return [part for part in parts if part]


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: python scripts/init_schema.py <schema.sql>", file=sys.stderr)
        return 1
    schema_path = sys.argv[1]
    endpoint = os.environ["YDB_ENDPOINT"]
    database = os.environ["YDB_DATABASE"]
    token = os.environ["YC_IAM_TOKEN"]
    statements = _load_statements(schema_path)
    driver = ydb.Driver(
        ydb.DriverConfig(
            endpoint,
            database,
            credentials=ydb.AccessTokenCredentials(token),
        )
    )
    driver.wait(timeout=15)
    pool = ydb.SessionPool(driver)

    def execute_all(session: ydb.Session) -> None:
        for statement in statements:
            session.execute_scheme(statement)

    pool.retry_operation_sync(execute_all)
    pool.stop()
    driver.stop()
    print(f"Applied {len(statements)} statements from {schema_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
