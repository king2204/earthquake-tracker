import logging
from contextlib import nullcontext
from datetime import date
from unittest.mock import Mock

import psycopg
import pytest
from pydantic import ValidationError

from quake import cli
from quake.alerts import AlertReport


@pytest.fixture
def cli_conn(monkeypatch: pytest.MonkeyPatch, conn: psycopg.Connection) -> psycopg.Connection:
    """Run commands on the test's rolled-back connection instead of DATABASE_URL."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://unused@localhost/unused")
    monkeypatch.setattr(cli.db, "connect", lambda url: nullcontext(conn))
    monkeypatch.setattr(cli, "UsgsClient", Mock(name="UsgsClient"))
    return conn


def test_migrate_when_up_to_date(cli_conn: psycopg.Connection, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    assert cli.main(["migrate"]) == 0
    assert "none (up to date)" in caplog.text


def test_backfill_passes_dates_and_force(
    cli_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Mock()
    monkeypatch.setattr(cli.backfill, "run_backfill", run)
    assert cli.main(["backfill", "--start", "2021-12-01", "--end", "2026-12-13", "--force"]) == 0
    conn, _client, _settings, start, end = run.call_args.args
    assert conn is cli_conn
    assert (start, end) == (date(2021, 12, 1), date(2026, 12, 13))
    assert run.call_args.kwargs == {"force": True}


def test_ingest_runs_incremental(cli_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    run = Mock()
    monkeypatch.setattr(cli.ingest, "run_incremental", run)
    assert cli.main(["ingest"]) == 0
    assert run.call_args.args[0] is cli_conn


@pytest.mark.parametrize(("failed", "exit_code"), [({}, 0), ({"line": 0}, 0), ({"discord": 1}, 1)])
def test_alert_exit_code_reflects_failed_sends(
    cli_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, failed: dict[str, int], exit_code: int
) -> None:
    monkeypatch.setattr(cli.notify, "build_notifiers", Mock(return_value=[]))
    run = Mock(return_value=AlertReport(failed=failed))
    monkeypatch.setattr(cli.alerts, "run_alerts", run)
    assert cli.main(["alert", "--dry-run"]) == exit_code
    assert run.call_args.kwargs == {"dry_run": True}


def test_insights_prints_markdown(
    cli_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli.insights, "run_insights", Mock(return_value=[]))
    monkeypatch.setattr(cli.insights, "to_markdown", Mock(return_value="### Events by region"))
    assert cli.main(["insights"]) == 0
    assert capsys.readouterr().out == "### Events by region\n"


def test_prune_raw_logs_count(
    cli_conn: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(cli.store, "prune_raw", Mock(return_value=3))
    assert cli.main(["prune-raw"]) == 0
    assert "deleted 3 raw events" in caplog.text


def test_missing_database_url_fails_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = Mock()
    monkeypatch.setattr(cli.db, "connect", connect)
    with pytest.raises(ValidationError, match="database_url"):
        cli.main(["migrate"])
    connect.assert_not_called()


def test_unknown_command_exits_with_usage_error() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["explode"])
    assert exc.value.code == 2
