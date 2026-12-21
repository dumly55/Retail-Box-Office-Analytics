import asyncio
import json
import sys

import pytest
import yaml
from mcp import StdioServerParameters
from mcp.client import Client

from evals.run import FROZEN_DB
from src.common import PROJECT_ROOT
from src.qa_database import QaDatabase, QueryError
from src.qa_server import build_server, find_metric, load_dictionary


def _call(server, *calls: tuple[str, dict]) -> list:
    async def run():
        async with Client(server) as client:
            return [await client.call_tool(name, arguments) for name, arguments in calls]

    return asyncio.run(run())


@pytest.fixture
def server(tmp_path):
    return build_server(QaDatabase(FROZEN_DB, None, tmp_path / "queries.jsonl"))


def test_the_four_tools(server):
    async def names():
        async with Client(server) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    assert asyncio.run(names()) == {"list_tables", "describe_table", "run_query", "explain_metric"}


def test_query_and_blocked_write_through_mcp(server):
    count, write = _call(
        server,
        ("run_query", {"sql": "SELECT COUNT(DISTINCT run_date) FROM movie_scores"}),
        ("run_query", {"sql": "DROP TABLE movie_scores"}),
    )
    assert json.loads(count.content[0].text)["rows"] == [[13]]
    assert write.is_error
    assert "read-only" in write.content[0].text


def test_the_configured_command_starts_the_server(tmp_path):
    config = json.loads((PROJECT_ROOT / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["data-qa"]
    assert config["command"] == "python"
    parameters = StdioServerParameters(
        command=sys.executable, args=config["args"], cwd=PROJECT_ROOT, env={"DATA_QA_LOG": str(tmp_path / "queries.jsonl")}
    )
    tables, metric = _call(parameters, ("list_tables", {}), ("explain_metric", {"name": "beat tracker"}))
    assert "movie_scores" in [json.loads(block.text)["table"] for block in tables.content]
    assert "Tracker Projection" in metric.content[0].text


def test_metrics_are_found_by_alias_and_unknown_ones_list_the_choices():
    dictionary = load_dictionary()
    assert find_metric("Typical  Miss", dictionary)["metric"] == "median error"
    assert find_metric("pct_error", dictionary)["metric"] == "percent error"
    with pytest.raises(QueryError, match="median error"):
        find_metric("nope", dictionary)


def test_no_name_or_alias_is_used_twice():
    names = [n for metric, entry in load_dictionary().items() for n in (metric, *entry["aliases"])]
    assert len(names) == len(set(names))
    assert all(isinstance(n, str) and n == n.lower() for n in names)


def test_the_skill_header_is_valid():
    text = (PROJECT_ROOT / ".claude" / "skills" / "data-qa" / "SKILL.md").read_text(encoding="utf-8")
    header = yaml.safe_load(text.split("---")[1])
    assert header["name"] == "data-qa"
    assert len(header["description"]) <= 1024
