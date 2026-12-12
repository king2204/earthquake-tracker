"""Command line: quake migrate | backfill | ingest | alert | insights | prune-raw."""

import argparse
import logging
import sys
from datetime import date

from quake import alerts, backfill, db, ingest, insights, notify, store
from quake.config import load_settings
from quake.usgs import UsgsClient

log = logging.getLogger("quake")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quake", description="USGS earthquake pipeline")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="apply pending database migrations")
    p = sub.add_parser("backfill", help="load history one month at a time (resumable)")
    p.add_argument("--start", type=date.fromisoformat, required=True, help="first day, YYYY-MM-DD")
    p.add_argument("--end", type=date.fromisoformat, required=True, help="day after the last, YYYY-MM-DD")
    p.add_argument("--force", action="store_true", help="reload months that already succeeded")
    sub.add_parser("ingest", help="fetch events updated since the last run")
    p = sub.add_parser("alert", help="send alerts for big quakes near Bangkok")
    p.add_argument("--dry-run", action="store_true", help="list what would be sent, send nothing")
    sub.add_parser("insights", help="print the README insights as Markdown")
    sub.add_parser("prune-raw", help="delete raw events older than 30 days")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings()

    with db.connect(settings.database_url.get_secret_value()) as conn:
        if args.command == "migrate":
            log.info("applied migrations: %s", db.migrate(conn) or "none (up to date)")
        elif args.command == "backfill":
            client = UsgsClient(settings.usgs_base_url, settings.user_agent)
            report = backfill.run_backfill(conn, client, settings, args.start, args.end, force=args.force)
            log.info("backfill finished: %s", report)
        elif args.command == "ingest":
            client = UsgsClient(settings.usgs_base_url, settings.user_agent)
            log.info("ingest finished: %s", ingest.run_incremental(conn, client, settings))
        elif args.command == "alert":
            notifiers = notify.build_notifiers(settings)
            report = alerts.run_alerts(conn, settings, notifiers, dry_run=args.dry_run)
            log.info("alerts finished: %s", report)
            if any(report.failed.values()):
                return 1
        elif args.command == "insights":
            print(insights.to_markdown(insights.run_insights(conn)))
        elif args.command == "prune-raw":
            log.info("deleted %d raw events", store.prune_raw(conn))
    return 0


if __name__ == "__main__":
    sys.exit(main())
