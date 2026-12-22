import json

import pytest

from evals.run import FROZEN_DB, answer_schema, is_correct, load_questions, parse_events, rescore, summarize
from src.qa_database import QaDatabase
from src.sales_database import SALES_DB

QUESTIONS = load_questions()

# check_sql can use these instead of repeating them in every question.
SHARED_CTES = """
WITH latest AS (SELECT * FROM movie_scores WHERE run_date = (SELECT MAX(run_date) FROM movie_scores)),
ranked AS (
    SELECT ABS(pct_error) AS miss, ROW_NUMBER() OVER (ORDER BY ABS(pct_error)) AS position, COUNT(*) OVER () AS total
    FROM latest WHERE forecaster = 'Predictions' AND status = 'Final'
)
"""


def test_fifteen_box_office_questions_with_unique_ids():
    assert sum(q["database"] == "box_office" for q in QUESTIONS) == 15
    assert len({q["id"] for q in QUESTIONS}) == len(QUESTIONS)


@pytest.mark.parametrize("question", QUESTIONS, ids=lambda q: q["id"])
def test_answers_match_the_frozen_database(question, tmp_path):
    if question["database"] == "retail" and not SALES_DB.exists():
        pytest.skip("the retail database isn't loaded")
    sql = question["check_sql"].strip()
    sql = SHARED_CTES.rstrip() + ", " + sql.removeprefix("WITH ") if sql.startswith("WITH ") else SHARED_CTES + sql
    rows = QaDatabase(FROZEN_DB, SALES_DB, tmp_path / "queries.jsonl").run_query(sql)["rows"]
    answer = [row[0] for row in rows] if isinstance(question["answer"], list) else rows[0][0]
    assert is_correct(question, answer), f"the database says {answer}"


@pytest.mark.parametrize(
    ("expected", "answer", "correct"),
    [
        (49.6, 49.62, True),
        (49.6, 49.8, False),
        (40, "40", False),
        (1, True, False),
        (40, None, False),
        (None, None, True),
        (None, 0, False),
        ("The Drama", " the drama", True),
        ("The Drama", "The Drama (76% of your forecast)", True),
        ("The Drama", "The Drama or Moana", False),
        ("The Drama", "Moana (not The Drama)", False),
        ("Toy Story", "Toy Story 5", False),
        (["A", "B"], ["a", "b"], True),
        (["A", "B"], ["B", "A"], False),
        (["A", "B"], ["A"], False),
    ],
)
def test_grading(expected, answer, correct):
    assert is_correct({"answer": expected, "tolerance": 0.1}, answer) is correct


def test_schema_follows_the_answer_and_always_allows_null():
    types = {q["id"]: answer_schema(q)["properties"]["answer"]["type"] for q in QUESTIONS}
    assert types["missing_gross"] == types["movies_scored"] == ["number", "null"]
    assert types["five_biggest_misses"] == ["array", "null"]
    assert types["worst_release_month"] == ["string", "null"]


def _events(result: dict) -> str:
    tool_calls = [
        {"type": "tool_use", "name": "Skill", "input": {"skill": "data-qa"}},
        {"type": "tool_use", "name": "mcp__data-qa__run_query", "input": {"sql": "SELECT 1"}},
    ]
    events = [{"type": "assistant", "message": {"content": tool_calls}}, {"type": "result", **result}]
    return "\n".join(json.dumps(e) for e in events)


def test_parse_events():
    parsed = parse_events(_events({"structured_output": {"answer": None, "sql": "SELECT 1"}, "total_cost_usd": 0.02}))
    assert parsed == {
        "answer": None, "sql": "SELECT 1", "error": None, "tools": ["data-qa", "mcp__data-qa__run_query"], "cost_usd": 0.02,
    }


@pytest.mark.parametrize("stdout", ["", _events({"is_error": True, "result": "Not signed in"}), _events({"subtype": "error_max_turns"})])
def test_a_failed_run_is_an_error_not_an_answer(stdout):
    assert parse_events(stdout)["error"]


def test_summary_counts_each_condition_separately():
    row = {"database": "box_office", "error": None}
    summary = summarize(
        [
            {**row, "condition": "with_skill", "correct": True, "skill_used": True},
            {**row, "condition": "with_skill", "correct": False, "skill_used": True},
            {**row, "condition": "without_skill", "correct": False, "skill_used": False},
        ]
    )
    assert summary["with_skill / box_office"] == {"correct": 1, "asked": 2, "errors": 0, "skill_used": 2}
    assert summary["without_skill / box_office"]["correct"] == 0


def test_rescoring_changes_only_the_grade():
    title = "The Hunger Games: Sunrise on the Reaping"
    row = {"id": "closest_to_forecast", "condition": "with_skill", "answer": f"{title} (99.2% of your forecast)", "correct": False}
    saved = {"results": [{**row, "error": None}, {**row, "error": "timed out"}, {**row, "error": None, "answer": "Hexed"}]}
    results = rescore(saved, QUESTIONS)
    assert [r["correct"] for r in results] == [True, False, False]
    assert [{**r, "correct": False} for r in results] == saved["results"]
