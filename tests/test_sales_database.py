import sqlite3
from contextlib import closing

import pytest

from src.clean import clean_transactions
from src.sales_database import build_sales_database
from tests.test_clean import raw_df  # noqa: F401 (a fixture)


def test_loads_the_cleaned_rows(tmp_path, raw_df):  # noqa: F811
    path = tmp_path / "sales.sqlite"
    assert build_sales_database(raw_df, path) == (2, 1)
    expected, _, _ = clean_transactions(raw_df)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT SUM(line_total) FROM sales").fetchone()[0] == pytest.approx(expected["LineTotal"].sum())
        rows = conn.execute("SELECT invoice_no, invoice_date, customer_id FROM sales ORDER BY invoice_no").fetchall()
        assert conn.execute("SELECT invoice_no, quantity FROM cancellations").fetchall() == [("C536366", -2)]
    assert rows == [("536365", "2011-11-22 08:26:00", "17850"), ("536367", "2011-11-23 10:00:00", None)]


def test_a_failed_load_keeps_the_earlier_database(tmp_path, raw_df):  # noqa: F811
    path = tmp_path / "sales.sqlite"
    build_sales_database(raw_df, path)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        build_sales_database(raw_df.drop(columns="InvoiceDate"), path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
