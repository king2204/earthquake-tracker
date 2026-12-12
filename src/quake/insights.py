"""Run the README insight queries in sql/insights."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

INSIGHTS_DIR = Path(__file__).resolve().parents[2] / "sql" / "insights"


@dataclass(frozen=True)
class InsightResult:
    name: str  # file stem, e.g. "01_by_region"
    title: str  # from the file's first line: "-- title: ..."
    columns: list[str]
    rows: list[tuple[Any, ...]]


def run_insights(conn: psycopg.Connection, insights_dir: Path = INSIGHTS_DIR) -> list[InsightResult]:
    """Run every *.sql file in name order (read-only) and collect the results."""
    raise NotImplementedError


def to_markdown(results: list[InsightResult]) -> str:
    """One '### title' plus a pipe table per insight."""
    raise NotImplementedError
