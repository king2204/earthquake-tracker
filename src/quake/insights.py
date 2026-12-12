"""Run the README insight queries in sql/insights."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

INSIGHTS_DIR = Path(__file__).resolve().parents[2] / "sql" / "insights"
TITLE_PREFIX = "-- title:"


@dataclass(frozen=True)
class InsightResult:
    name: str  # file stem, e.g. "01_by_region"
    title: str  # from the file's first line: "-- title: ..."
    columns: list[str]
    rows: list[tuple[Any, ...]]


def run_insights(conn: psycopg.Connection, insights_dir: Path = INSIGHTS_DIR) -> list[InsightResult]:
    """Run every *.sql file in name order (read-only) and collect the results."""
    results: list[InsightResult] = []
    with conn.transaction():
        conn.execute("set transaction read only")
        for path in sorted(insights_dir.glob("*.sql")):
            sql = path.read_text()
            title = _title(path, sql)
            cur = conn.execute(sql)
            rows = cur.fetchall()
            columns = [col.name for col in cur.description or ()]
            results.append(InsightResult(path.stem, title, columns, rows))
    return results


def to_markdown(results: list[InsightResult]) -> str:
    """One '### title' plus a pipe table per insight."""
    return "\n\n".join(_section(result) for result in results)


def _title(path: Path, sql: str) -> str:
    first_line = sql.partition("\n")[0]
    title = first_line.removeprefix(TITLE_PREFIX).strip()
    if not first_line.startswith(TITLE_PREFIX) or not title:
        raise ValueError(f"{path.name}: the first line must be '{TITLE_PREFIX} <title>'")
    return title


def _section(result: InsightResult) -> str:
    lines = [f"### {result.title}", ""]
    if not result.rows:
        lines.append("_no rows_")
    else:
        lines.append(_table_row(result.columns))
        lines.append(_table_row(["---"] * len(result.columns)))
        lines.extend(_table_row(row) for row in result.rows)
    return "\n".join(lines)


def _table_row(values: Sequence[Any]) -> str:
    return "| " + " | ".join(_cell(value) for value in values) + " |"


def _cell(value: Any) -> str:
    """None -> empty, float -> 2 decimals (numeric keeps the scale its query rounded to), | escaped."""
    if value is None:
        return ""
    text = f"{value:.2f}" if isinstance(value, float) else str(value)
    return text.replace("|", "\\|")
