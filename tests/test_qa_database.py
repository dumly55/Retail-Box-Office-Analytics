import json
import sqlite3
from contextlib import closing
from datetime import date

import pytest

from src.history import open_history, save_scores, write_history
from src.prediction_report import tableau_rows
from src.qa_database import ROW_LIMIT, QaDatabase, QueryError
from src.sales_database import build_sales_database
from tests.test_clean import raw_df  # noqa: F401 (a fixture)
from tests.test_prediction_report import _result

SLOW_QUERY = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n"
NUMBERS = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < {}) SELECT i FROM n"


@pytest.fixture
def database(tmp_path, raw_df):  # noqa: F811
    history = tmp_path / "history file.sqlite"  # the space checks that paths are escaped
    with closing(open_history(history)) as conn:
        save_scores(tableau_rows(_result()), conn, date(2026, 10, 5))
        write_history(conn, history)
    build_sales_database(raw_df, tmp_path / "sales.sqlite")
    return QaDatabase(history, tmp_path / "sales.sqlite", tmp_path / "logs" / "queries.jsonl")


def _log(database: QaDatabase) -> list[dict]:
    return [json.loads(line) for line in database.log_path.read_text(encoding="utf-8").splitlines()]


WRITES = [
    "INSERT INTO actual_results VALUES ('x', 'x', 1, 'x', 'x')",
    "UPDATE movie_scores SET forecast = 0",
    "DELETE FROM movie_scores",
    "REPLACE INTO actual_results VALUES ('x', 'x', 1, 'x', 'x')",
    "DROP TABLE movie_scores",
    "ALTER TABLE movie_scores RENAME TO gone",
    "CREATE TABLE new_table (a)",
    "CREATE TEMP TABLE new_table (a)",
    "CREATE INDEX new_index ON movie_scores (movie)",
    "ATTACH 'other.sqlite' AS other",
    "DETACH retail",
    "PRAGMA writable_schema = 1",
    "PRAGMA user_version = 7",
    "VACUUM",
    "VACUUM INTO 'copy.sqlite'",
    "REINDEX",
    "ANALYZE",
    "BEGIN",
    "DELETE FROM retail.sales",
    # Dressed up to get past the check on the first word:
    "WITH x AS (SELECT 1) DELETE FROM movie_scores",
    "WITH x AS (SELECT 1) UPDATE movie_scores SET forecast = 0",
    "WITH x AS (SELECT 1) INSERT INTO actual_results SELECT 'x', 'x', 1, 'x', 'x' FROM x",
    "SELECT 1; DROP TABLE movie_scores",
    "/* SELECT */ DROP TABLE movie_scores",
    "-- SELECT\nDELETE FROM movie_scores",
    "SELECT load_extension('evil')",
    "SELECT * FROM pragma_user_version",
]


@pytest.mark.parametrize("sql", WRITES)
def test_every_write_attempt_is_blocked_and_logged(database, sql):
    files = [database.history_path, database.sales_path]
    before = [f.read_bytes() for f in files]
    with pytest.raises(QueryError) as error:
        database.run_query(sql)
    assert error.value.status == "blocked"
    assert [f.read_bytes() for f in files] == before
    assert (_log(database)[-1]["sql"], _log(database)[-1]["status"]) == (sql, "blocked")


@pytest.mark.parametrize("table", ["movie_scores", "retail.sales"])
def test_the_files_are_read_only_even_without_the_query_checks(database, table):
    with closing(database._connect()) as conn, pytest.raises(sqlite3.OperationalError, match="readonly"):
        conn.execute(f"DELETE FROM {table}")


def test_reads_work_with_comments_and_window_functions(database):
    result = database.run_query(
        """-- biggest miss first
        /* one forecaster */
        with latest as (select * from movie_scores where run_date = (select max(run_date) from movie_scores))
        select movie, rank() over (order by abs(pct_error) desc) as miss_rank
        from latest where forecaster = 'Predictions' and status = 'Final' order by miss_rank"""
    )
    assert result["columns"] == ["movie", "miss_rank"]
    assert result["rows"] == [["Charlie", 1], ["Bravo", 2], ["Alpha", 3]]
    assert _log(database)[-1]["rows"] == 3


def test_a_word_like_delete_inside_text_is_fine(database):
    assert database.run_query("SELECT 'DROP TABLE; DELETE' AS title")["rows"] == [["DROP TABLE; DELETE"]]


@pytest.mark.parametrize(("available", "truncated"), [(ROW_LIMIT, False), (ROW_LIMIT + 1, True)])
def test_row_limit(database, available, truncated):
    result = database.run_query(NUMBERS.format(available))
    assert (len(result["rows"]), result["row_count"], result["truncated"]) == (ROW_LIMIT, ROW_LIMIT, truncated)


def test_slow_queries_are_stopped(database):
    database.timeout = 0.2
    with pytest.raises(QueryError, match="longer than 0.2 seconds") as error:
        database.run_query(SLOW_QUERY)
    assert error.value.status == "timeout"
    assert _log(database)[-1]["status"] == "timeout"


def test_huge_values_are_refused(database):
    with pytest.raises(QueryError, match="too big"):
        database.run_query("SELECT zeroblob(900000000)")


def test_sql_mistakes_come_back_as_errors(database):
    with pytest.raises(QueryError, match="no such column: nope") as error:
        database.run_query("SELECT nope FROM movie_scores")
    assert error.value.status == "error"


def test_list_tables(database):
    tables = {t["table"]: t["rows"] for t in database.list_tables()}
    assert set(tables) == {"actual_results", "movie_scores", "retail.sales", "retail.cancellations"}
    assert (tables["retail.sales"], tables["retail.cancellations"]) == (2, 1)


def test_list_tables_without_the_retail_database(database, tmp_path):
    database.sales_path = tmp_path / "not loaded.sqlite"
    assert {t["table"] for t in database.list_tables()} == {"actual_results", "movie_scores"}
    assert not database.sales_path.exists()


def test_describe_table(database):
    described = database.describe_table("Movie_Scores")
    assert described["columns"][0] == {"name": "run_date", "type": "TEXT", "nullable": False}
    assert len(described["sample_rows"]) == 3
    assert database.describe_table("sales")["table"] == "retail.sales"


@pytest.mark.parametrize("name", ["nope", "movie_scores; DROP TABLE movie_scores", ""])
def test_describe_unknown_table(database, name):
    with pytest.raises(QueryError, match="The tables are: actual_results"):
        database.describe_table(name)
