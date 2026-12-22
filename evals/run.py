"""Asks Claude Code every eval question, with and without the data-qa skill, and scores the answers.

Usage (uses your Claude Code sign-in, so it counts toward your plan's usage or API bill):
    python -m evals.run --dry-run          # show what would run, without calling Claude
    python -m evals.run                    # all questions, with and without the skill
    python -m evals.run --only beat_tracker --condition with_skill
    python -m evals.run --rescore evals/results/<file>.json    # grade saved answers again, without calling Claude

Both conditions get the same MCP server and the same prompt, in an empty folder with no other project files.
The only difference is whether that folder holds .claude/skills/data-qa. Answers come back as JSON and are
compared in code, so no model grades another model.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import yaml
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from src.common import PROJECT_ROOT
from src.sales_database import SALES_DB

EVALS_DIR = PROJECT_ROOT / "evals"
FROZEN_DB = EVALS_DIR / "prediction_history_2026-12-21.sqlite"
SKILL_DIR = PROJECT_ROOT / ".claude" / "skills" / "data-qa"
CONDITIONS = ("with_skill", "without_skill")
DEFAULT_MODEL = "claude-sonnet-5-6"
QUESTION_TIMEOUT_SECONDS = 300
MAX_BUDGET_USD = 1.0  # per question, as a safety net

console = Console()


def load_questions() -> list[dict]:
    questions = yaml.safe_load((EVALS_DIR / "questions.yaml").read_text(encoding="utf-8"))
    return [{"database": "box_office", "tolerance": 0, **q} for q in questions]


def answer_type(question: dict) -> str:
    """'number', 'text' or 'list'."""
    if "type" in question:
        return question["type"]
    answer = question["answer"]
    if isinstance(answer, list):
        return "list"
    return "number" if isinstance(answer, int | float) else "text"


def answer_schema(question: dict) -> dict:
    """The JSON shape Claude must answer in. Every question allows null, so allowing it gives nothing away."""
    shape = {
        "number": {"type": ["number", "null"]},
        "text": {"type": ["string", "null"]},
        "list": {"type": ["array", "null"], "items": {"type": "string"}},
    }[answer_type(question)]
    return {
        "type": "object",
        "properties": {
            "answer": {**shape, "description": "The answer alone, or null if the data doesn't say."},
            "sql": {"type": "string", "description": "The final SQL query the answer came from."},
        },
        "required": ["answer", "sql"],
    }


def _same_text(a: object, b: object) -> bool:
    return str(a).strip().casefold() == str(b).strip().casefold()


def _names(answer: object, expected: str) -> bool:
    """Whether a text answer is `expected`, allowing a note in brackets after it, like "Moana (134% off)"."""
    text = str(answer).strip()
    if _same_text(text, expected):
        return True
    note = text[len(expected):].strip()
    return _same_text(text[: len(expected)], expected) and note.startswith("(") and note.endswith(")")


def is_correct(question: dict, answer: object) -> bool:
    expected = question["answer"]
    if expected is None or answer is None:
        return expected is answer
    if isinstance(expected, list):
        return (
            isinstance(answer, list)
            and len(answer) == len(expected)
            and all(_same_text(a, e) for a, e in zip(answer, expected, strict=True))
        )
    if isinstance(expected, int | float):
        if isinstance(answer, bool) or not isinstance(answer, int | float):
            return False
        return abs(answer - expected) <= question["tolerance"] + 1e-9
    return _names(answer, expected)


def mcp_config(log_path: Path) -> dict:
    return {
        "mcpServers": {
            "data-qa": {
                "command": sys.executable,
                "args": ["-m", "src.qa_server"],
                "env": {
                    "PYTHONPATH": str(PROJECT_ROOT),
                    "DATA_QA_HISTORY_DB": str(FROZEN_DB),
                    "DATA_QA_LOG": str(log_path),
                },
            }
        }
    }


def build_command(question: dict, config_path: Path, model: str) -> list[str]:
    # The full path matters on Windows, where npm installs Claude Code as claude.cmd.
    claude = shutil.which("claude")
    if not claude:
        raise SystemExit("Claude Code isn't installed, or `claude` isn't on your PATH.")
    return [
        claude, "-p",
        "--model", model,
        "--mcp-config", str(config_path),
        "--strict-mcp-config",
        "--setting-sources", "project",  # leaves out your own settings, skills and CLAUDE.md
        "--tools", "Skill",
        "--allowedTools", "Skill,mcp__data-qa",
        "--json-schema", json.dumps(answer_schema(question)),
        "--max-budget-usd", str(MAX_BUDGET_USD),
        "--no-session-persistence",
        "--output-format", "stream-json", "--verbose",
    ]


def parse_events(stdout: str) -> dict:
    """Pulls the answer, the cost and the tools used out of Claude Code's stream of JSON events."""
    tools, result = [], None
    for line in stdout.splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        if event.get("type") == "assistant":
            tools += [
                block["input"].get("skill", "Skill") if block["name"] == "Skill" else block["name"]
                for block in event["message"]["content"]
                if block["type"] == "tool_use"
            ]
        elif event.get("type") == "result":
            result = event
    if result is None:
        return {"error": "Claude Code stopped without a result", "tools": tools, "cost_usd": 0.0}
    output = result.get("structured_output")
    error = None
    if result.get("is_error") or not output:
        error = result.get("result") or result.get("subtype") or "no structured answer"
    return {
        "answer": (output or {}).get("answer"),
        "sql": (output or {}).get("sql"),
        "error": error,
        "tools": tools,
        "cost_usd": result.get("total_cost_usd") or 0.0,
    }


def ask(question: dict, condition: str, model: str, log_path: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="data-qa-eval-", ignore_cleanup_errors=True) as folder:
        workdir = Path(folder)
        if condition == "with_skill":
            shutil.copytree(SKILL_DIR, workdir / ".claude" / "skills" / "data-qa")
        config_path = workdir / "mcp.json"
        config_path.write_text(json.dumps(mcp_config(log_path)), encoding="utf-8")
        try:
            process = subprocess.run(
                build_command(question, config_path, model),
                input=question["question"],
                cwd=workdir,
                env=os.environ,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=QUESTION_TIMEOUT_SECONDS,
            )
            outcome = parse_events(process.stdout)
            if outcome["error"] and process.stderr.strip():
                outcome["error"] += f" ({process.stderr.strip()[-300:]})"
        except subprocess.TimeoutExpired:
            outcome = {"error": f"no answer within {QUESTION_TIMEOUT_SECONDS} seconds", "tools": [], "cost_usd": 0.0}
    return {
        "id": question["id"],
        "database": question["database"],
        "condition": condition,
        "expected": question["answer"],
        **outcome,
        "correct": not outcome["error"] and is_correct(question, outcome["answer"]),
        "skill_used": "data-qa" in outcome["tools"],
    }


def summarize(results: list[dict]) -> dict[str, dict]:
    """Scores per condition and database, e.g. {"with_skill / box_office": {"correct": 14, "asked": 15, ...}}."""
    summary: dict[str, dict] = {}
    for r in results:
        row = summary.setdefault(f"{r['condition']} / {r['database']}", {"correct": 0, "asked": 0, "errors": 0, "skill_used": 0})
        row["asked"] += 1
        row["correct"] += r["correct"]
        row["errors"] += bool(r["error"])
        row["skill_used"] += r["skill_used"]
    return summary


def rescore(saved: dict, questions: list[dict]) -> list[dict]:
    """Grades a saved run's answers again with the current grading rules."""
    by_id = {q["id"]: q for q in questions}
    return [
        {**r, "correct": not r["error"] and is_correct(by_id[r["id"]], r["answer"])}
        for r in saved["results"]
    ]


def print_scores(summary: dict[str, dict], model: str) -> None:
    table = Table("Condition", "Correct", "Used the skill", "Errors", title=f"Eval scores ({model})")
    for name, row in summary.items():
        table.add_row(name, f"{row['correct']}/{row['asked']}", str(row["skill_used"]), str(row["errors"]))
    console.print(table)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score the data Q&A agent with and without its skill.")
    parser.add_argument("--condition", choices=CONDITIONS, help="Run only one condition (default: both).")
    parser.add_argument("--only", nargs="+", metavar="ID", help="Run only these question ids.")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Claude model to test (default: %(default)s).")
    parser.add_argument("--workers", type=int, default=3, help="Questions to ask at the same time (default: %(default)s).")
    parser.add_argument("--rescore", type=Path, metavar="FILE", help="Grade a saved results file again without calling Claude.")
    parser.add_argument("--dry-run", action="store_true", help="List what would run without calling Claude.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    questions = load_questions()
    if args.rescore:
        saved = json.loads(args.rescore.read_text(encoding="utf-8"))
        results = rescore(saved, questions)
        for before, after in zip(saved["results"], results, strict=True):
            if before["correct"] != after["correct"]:
                change = "now right" if after["correct"] else "now wrong"
                console.print(f"  {change}  {after['condition']}  {after['id']}: answered {escape(str(after['answer']))}")
        print_scores(summarize(results), saved["model"])
        return
    if args.only:
        unknown = set(args.only) - {q["id"] for q in questions}
        if unknown:
            raise SystemExit(f"Unknown question ids: {', '.join(sorted(unknown))}")
        questions = [q for q in questions if q["id"] in args.only]
    if not SALES_DB.exists():
        skipped = [q["id"] for q in questions if q["database"] == "retail"]
        questions = [q for q in questions if q["database"] != "retail"]
        if skipped:
            console.print(f"Skipping {len(skipped)} retail questions: run `python -m src.sales_database` first.")

    conditions = [args.condition] if args.condition else CONDITIONS
    jobs = [(q, c) for c in conditions for q in questions]
    console.print(f"{len(questions)} questions x {len(conditions)} condition(s) = {len(jobs)} Claude Code runs on {args.model}")
    if args.dry_run:
        for question in questions:
            console.print(f"  {question['id']}: {escape(question['question'])}")
        return
    if not jobs:
        raise SystemExit("Nothing to run.")

    results_dir = EVALS_DIR / "results"
    results_dir.mkdir(exist_ok=True)
    stamp = f"{datetime.now():%Y-%m-%d_%H%M%S}"

    def run_job(job: tuple[dict, str]) -> dict:
        result = ask(*job, args.model, results_dir / f"{stamp}_queries.jsonl")
        mark = "[yellow]failed[/yellow]" if result["error"] else "[green]right[/green]" if result["correct"] else "[red]wrong[/red]"
        detail = result["error"] or f"answered {result['answer']}, expected {result['expected']}"
        console.print(f"  {mark}  {result['condition']}  {result['id']}: {escape(str(detail))}")
        return result

    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(run_job, jobs))

    summary = summarize(results)
    print_scores(summary, args.model)
    cost = sum(r["cost_usd"] for r in results)
    out_path = results_dir / f"{stamp}.json"
    out_path.write_text(
        json.dumps({"model": args.model, "cost_usd": cost, "summary": summary, "results": results}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    console.print(f"Estimated cost ${cost:.2f}. Details saved to {out_path}")
    failed = sum(bool(r["error"]) for r in results)
    if failed:
        console.print(f"[bold red]{failed} run(s) failed before giving an answer, so these scores aren't valid.[/bold red]")
        sys.exit(1)


if __name__ == "__main__":
    main()
