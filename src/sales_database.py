"""Loads the cleaned retail sales into SQLite, so the data Q&A server can query them.

Usage:
    python -m src.sales_database
"""

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pandas as pd
from rich.console import Console

from .clean import clean_transactions
from .common import PROJECT_ROOT, describe_error
from .download_data import load_demo_dataset
from .normalize import standardize

SALES_DB = PROJECT_ROOT / "data" / "retail_sales.sqlite"

SCHEMA = """
CREATE TABLE sales (
    invoice_no    TEXT NOT NULL,
    stock_code    TEXT NOT NULL,
    description   TEXT,
    quantity      INTEGER NOT NULL,
    invoice_date  TEXT NOT NULL,    -- YYYY-MM-DD HH:MM:SS
    unit_price    REAL NOT NULL,    -- GBP
    customer_id   TEXT,             -- NULL when the source row has none
    country       TEXT NOT NULL,
    line_total    REAL NOT NULL     -- quantity * unit_price, GBP
);
CREATE TABLE cancellations (
    invoice_no    TEXT NOT NULL,    -- starts with "C"
    stock_code    TEXT NOT NULL,
    description   TEXT,
    quantity      INTEGER NOT NULL, -- negative
    invoice_date  TEXT NOT NULL,
    unit_price    REAL NOT NULL,
    customer_id   TEXT,
    country       TEXT NOT NULL,
    line_total    REAL NOT NULL     -- negative
);
"""


def _table_rows(df: pd.DataFrame) -> list[tuple]:
    """The cleaned rows as plain Python values, in the order of the table's columns."""
    customer = df["CustomerID"].map(
        # Excel reads the IDs as decimals (17850.0), because some are blank.
        lambda v: None if pd.isna(v) else str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)
    )
    description = df["Description"].map(lambda v: None if pd.isna(v) else str(v))
    columns = [
        df["InvoiceNo"].astype(str),
        df["StockCode"].astype(str),
        description,
        df["Quantity"].astype(int),
        df["InvoiceDate"].dt.strftime("%Y-%m-%d %H:%M:%S"),
        df["UnitPrice"].astype(float),
        customer,
        df["Country"].astype(str),
        df["LineTotal"].astype(float),
    ]
    # An all-blank or partly blank column can turn None back into NaN, which isn't NULL to SQLite.
    return [tuple(None if pd.isna(v) else v for v in row) for row in zip(*(c.tolist() for c in columns), strict=True)]


def build_sales_database(raw: pd.DataFrame, path: Path = SALES_DB) -> tuple[int, int]:
    """Cleans `raw` and writes it to `path`, replacing any earlier copy. Returns (sales rows, cancelled rows)."""
    standardized, _ = standardize(raw)
    sales, cancellations, _ = clean_transactions(standardized)

    path.parent.mkdir(parents=True, exist_ok=True)
    # Built beside the real file and swapped in at the end, so a failed load never leaves half a database.
    partial = path.with_suffix(".partial")
    partial.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(partial)) as conn:
            conn.executescript(SCHEMA)
            for table, df in [("sales", sales), ("cancellations", cancellations)]:
                conn.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", _table_rows(df))
            conn.commit()
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)
    return len(sales), len(cancellations)


def main() -> None:
    console = Console()
    try:
        sales_rows, cancelled_rows = build_sales_database(load_demo_dataset())
    except Exception as exc:
        console.print(f"[bold red]Error:[/bold red] {describe_error(exc)}")
        sys.exit(1)
    console.print(f"Loaded {sales_rows:,} sales rows and {cancelled_rows:,} cancelled rows into {SALES_DB}")


if __name__ == "__main__":
    main()
