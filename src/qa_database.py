"""Read-only access to the project's databases for the data Q&A server.

Three separate layers keep a query from changing anything:
1. Only a single SELECT or WITH statement is accepted.
2. SQLite itself asks `_allow_reads_only` about every action a statement would take, and anything
   other than reading a table or calling a function is refused.
3. The database files are opened in read-only mode.

Every query is logged to logs/queries.jsonl, including the refused ones.
"""

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from .common import LOGS_DIR
from .history import HISTORY_DB
from .sales_database import SALES_DB

ROW_LIMIT = 200
TIMEOUT_SECONDS = 5.0
MAX_VALUE_BYTES = 1_000_000  # one huge value could use up the memory before the timeout is ever checked

_READ_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE}
_LEADING_COMMENTS = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.DOTALL)


class QueryError(Exception):
    """A query that was refused or failed. The message is written for the agent to act on."""

    def __init__(self, status: str, message: str):
        super().__init__(message)
        self.status = status  # 'blocked', 'timeout' or 'error'


def _allow_reads_only(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trigger: str | None) -> int:
    if action in _READ_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() != "load_extension":
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _read_only_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


class QaDatabase:
    """The box office history, plus the retail sales (as `retail.sales`, `retail.cancellations`) once they're loaded."""

    def __init__(
        self,
        history_path: Path = HISTORY_DB,
        sales_path: Path | None = SALES_DB,
        log_path: Path = LOGS_DIR / "queries.jsonl",
        timeout: float = TIMEOUT_SECONDS,
    ):
        self.history_path = history_path
        self.sales_path = sales_path
        self.log_path = log_path
        self.timeout = timeout

    @classmethod
    def from_environment(cls) -> "QaDatabase":
        """The project's own files, unless DATA_QA_* variables point elsewhere (the evals use a frozen copy)."""
        return cls(
            Path(os.environ.get("DATA_QA_HISTORY_DB", HISTORY_DB)),
            Path(os.environ.get("DATA_QA_SALES_DB", SALES_DB)),
            Path(os.environ.get("DATA_QA_LOG", LOGS_DIR / "queries.jsonl")),
        )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(_read_only_uri(self.history_path), uri=True)
        if self.sales_path and self.sales_path.exists():
            conn.execute("ATTACH ? AS retail", (_read_only_uri(self.sales_path),))
        return conn

    @staticmethod
    def _table_names(conn: sqlite3.Connection) -> list[str]:
        schemas = [row[1] for row in conn.execute("PRAGMA database_list")]
        names = []
        for schema in schemas:
            tables = conn.execute(
                f"SELECT name FROM {schema}.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
            names += [name if schema == "main" else f"{schema}.{name}" for (name,) in tables]
        return names

    def list_tables(self) -> list[dict]:
        with closing(self._connect()) as conn:
            return [
                {"table": name, "rows": conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]}
                for name in self._table_names(conn)
            ]

    def describe_table(self, name: str) -> dict:
        with closing(self._connect()) as conn:
            tables = self._table_names(conn)
            # Only a name from the database's own list ever reaches the SQL below.
            matches = [t for t in tables if name.strip().lower() in (t.lower(), t.lower().removeprefix("retail."))]
            if not matches:
                raise QueryError("error", f"There is no table '{name}'. The tables are: {', '.join(tables)}.")
            table = matches[0]
            schema, _, bare_name = table.rpartition(".")
            columns = conn.execute(f"PRAGMA {schema or 'main'}.table_info({bare_name})").fetchall()
            sample = conn.execute(f"SELECT * FROM {table} LIMIT 3")
            headers = [column[0] for column in sample.description]
            return {
                "table": table,
                "columns": [{"name": c[1], "type": c[2], "nullable": not c[3] and not c[5]} for c in columns],
                "sample_rows": [dict(zip(headers, row, strict=True)) for row in sample],
            }

    def run_query(self, sql: str) -> dict:
        """Runs one read-only statement. Raises QueryError if it's refused, too slow or wrong."""
        started = time.monotonic()
        entry = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "sql": sql}
        try:
            result = self._execute(sql)
            entry |= {"status": "ok", "rows": result["row_count"], "truncated": result["truncated"]}
            return result
        except QueryError as exc:
            entry |= {"status": exc.status, "error": str(exc)}
            raise
        finally:
            entry["ms"] = round((time.monotonic() - started) * 1000)
            self._log(entry)

    def _execute(self, sql: str) -> dict:
        body = _LEADING_COMMENTS.sub("", sql)
        if not re.match(r"(?:SELECT|WITH)\b", body, re.IGNORECASE):
            raise QueryError("blocked", "Only SELECT or WITH queries are allowed. This database is read-only.")

        with closing(self._connect()) as conn:
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
            conn.set_authorizer(_allow_reads_only)
            deadline = time.monotonic() + self.timeout
            conn.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            try:
                cursor = conn.execute(sql)
                rows = cursor.fetchmany(ROW_LIMIT + 1)
            except sqlite3.Error as exc:
                raise self._explain(exc) from exc
            columns = [column[0] for column in cursor.description]

        return {
            "columns": columns,
            # Lists rather than one object per row, because two columns can share a name.
            "rows": [[value.hex() if isinstance(value, bytes) else value for value in row] for row in rows[:ROW_LIMIT]],
            "row_count": min(len(rows), ROW_LIMIT),
            "truncated": len(rows) > ROW_LIMIT,
        }

    def _explain(self, exc: sqlite3.Error) -> QueryError:
        code = getattr(exc, "sqlite_errorcode", None)
        if code == sqlite3.SQLITE_INTERRUPT:
            return QueryError("timeout", f"The query took longer than {self.timeout:g} seconds and was stopped.")
        refusals = ("not authorized", "prohibited", "one statement at a time")
        if code == sqlite3.SQLITE_AUTH or any(text in str(exc) for text in refusals):
            return QueryError("blocked", f"Blocked: {exc}. Send a single read-only SELECT or WITH query.")
        return QueryError("error", f"SQL error: {exc}")

    def _log(self, entry: dict) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(entry, ensure_ascii=False) + "\n")
