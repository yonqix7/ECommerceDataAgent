"""Build and query a three-order dbt project to verify the local metrics stack."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NotRequired, TypedDict

import duckdb
from langgraph.graph import END, START, StateGraph


class MetricRequest(TypedDict):
    metrics: list[str]
    group_by: list[str]
    order_by: list[str]


class QueryState(TypedDict):
    request: MetricRequest
    sql: NotRequired[str]
    columns: NotRequired[list[str]]
    rows: NotRequired[list[tuple[str, int]]]


def run_cli(command: list[str], project_dir: Path) -> str:
    result = subprocess.run(
        command,
        cwd=project_dir,
        env={
            **os.environ,
            "DBT_PROJECT_DIR": str(project_dir),
            "DBT_PROFILES_DIR": str(project_dir),
            "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
            "PYTHONIOENCODING": "utf-8",
        },
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"{' '.join(command)} failed (exit {result.returncode}):\n"
            f"{result.stdout}{result.stderr}"
        )
    return result.stdout


def query_orders(project_dir: Path, request: MetricRequest) -> QueryState:
    def compile_sql(state: QueryState) -> dict[str, str]:
        query = state["request"]
        sql = run_cli(
            [
                "mf", "query", "--explain", "--quiet",
                "--metrics", ",".join(query["metrics"]),
                "--group-by", ",".join(query["group_by"]),
                "--order", ",".join(query["order_by"]),
            ],
            project_dir,
        )
        return {"sql": sql}

    def execute_sql(state: QueryState) -> dict[str, list[str] | list[tuple[str, int]]]:
        with duckdb.connect(str(project_dir / "smoke.duckdb"), read_only=True) as connection:
            query = connection.execute(state["sql"])
            return {
                "columns": [column[0] for column in query.description],
                "rows": query.fetchall(),
            }

    graph = (
        StateGraph(QueryState)
        .add_node("compile_sql", compile_sql)
        .add_node("execute_sql", execute_sql)
        .add_edge(START, "compile_sql")
        .add_edge("compile_sql", "execute_sql")
        .add_edge("execute_sql", END)
        .compile()
    )
    return graph.invoke({"request": request})


def main() -> None:
    request: MetricRequest = {
        "metrics": ["order_count"],
        "group_by": ["order__customer_state"],
        "order_by": ["order__customer_state"],
    }
    with TemporaryDirectory(prefix="olist-metricflow-") as temp_dir:
        project_dir = Path(temp_dir) / "dbt"
        shutil.copytree(Path(__file__).with_name("dbt"), project_dir)
        run_cli(["dbt", "--quiet", "build"], project_dir)
        result = query_orders(project_dir, request)

    expected_columns = ["order__customer_state", "order_count"]
    expected_rows = [("RJ", 1), ("SP", 2)]
    if result["columns"] != expected_columns or result["rows"] != expected_rows:
        raise RuntimeError(f"Unexpected query result: {result}")

    print(f"Request: {json.dumps(request)}")
    print(f"\nMetricFlow SQL:\n{result['sql'].rstrip()}")
    print(f"\nDuckDB columns: {result['columns']}")
    print(f"DuckDB rows: {result['rows']}")
    print("PASS: LangGraph -> MetricFlow -> DuckDB")


if __name__ == "__main__":
    main()
