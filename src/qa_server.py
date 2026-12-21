"""MCP server that lets Claude answer questions about the box office and retail databases.

Claude Code starts it from .mcp.json. To run it by hand:
    python -m src.qa_server
"""

import yaml
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .common import PROJECT_ROOT
from .qa_database import QaDatabase, QueryError

DICTIONARY_FILE = PROJECT_ROOT / "data" / "data_dictionary.yaml"


def load_dictionary() -> dict[str, dict]:
    return yaml.safe_load(DICTIONARY_FILE.read_text(encoding="utf-8"))


def find_metric(name: str, dictionary: dict[str, dict]) -> dict:
    """Looks a metric up by its name or one of its aliases, ignoring case."""
    wanted = " ".join(name.lower().replace("_", " ").split())
    for metric, entry in dictionary.items():
        if wanted in (metric, *entry.get("aliases", [])):
            return {"metric": metric, **entry}
    raise QueryError("error", f"No definition for '{name}'. Defined metrics: {', '.join(dictionary)}.")


def build_server(database: QaDatabase) -> MCPServer:
    server = MCPServer(
        "data-qa",
        instructions="Read-only SQL access to Miko's box office prediction history and retail sales (SQLite).",
    )
    dictionary = load_dictionary()

    @server.tool()
    def list_tables() -> list[dict]:
        """List every table with its row count."""
        return database.list_tables()

    @server.tool()
    def describe_table(name: str) -> dict:
        """Show a table's columns, their types and 3 sample rows."""
        try:
            return database.describe_table(name)
        except QueryError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def run_query(sql: str) -> dict:
        """Run one read-only SQLite query (SELECT or WITH). Returns at most 200 rows, and stops after 5 seconds.

        If "truncated" is true there were more rows: aggregate in SQL instead of counting the rows returned.
        """
        try:
            return database.run_query(sql)
        except QueryError as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def explain_metric(name: str) -> dict:
        """Look up how this project defines a metric, such as "median error" or "beat tracker"."""
        try:
            return find_metric(name, dictionary)
        except QueryError as exc:
            raise ToolError(str(exc)) from exc

    return server


if __name__ == "__main__":
    build_server(QaDatabase.from_environment()).run()
