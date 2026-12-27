"""Entrypoint for `python3 -m trader.web` (dual-market web dashboard & API)."""

import argparse
import os
import sys

from trader.common.database import DatabaseError, build_store_from_env, migrate_local_json_to_store, redact_dsn, sanitize_db_error
from trader.web.server import WebAuthConfig, create_http_server
from trader.web.service import DualMarketService


def main(argv=None):
    ap = argparse.ArgumentParser(description="Dual-market India NSE + US paper-trading web service (PAPER ONLY).")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    ap.add_argument("--sqlite", help="Optional local SQLite DB path for durable local testing")
    ap.add_argument("--migrate-local", action="store_true", help="Non-destructively migrate local JSON into DB at startup")
    ap.add_argument("--allow-open-local", action="store_true", help="Allow unauthenticated localhost dev access")
    ap.add_argument("--notify-startup", action="store_true", help="Send deduplicated startup notice to Telegram/Email")
    args = ap.parse_args(argv)

    is_render = os.environ.get("RENDER", "").strip().lower() in ("1", "true", "yes")
    raw_db_url = os.environ.get("DATABASE_URL", "").strip()
    if is_render and not raw_db_url:
        print(
            "trader.web: DATABASE_URL (Neon PostgreSQL) is required on Render so portfolios and trade history are never stored on ephemeral disk.",
            file=sys.stderr,
        )
        return 1

    try:
        store = build_store_from_env(sqlite_path=args.sqlite)
        if store is not None:
            hc = store.healthcheck()
            if not hc.get("ok"):
                raise DatabaseError("Database healthcheck returned unhealthy status")
            if args.migrate_local:
                migrate_local_json_to_store(store, india_base_dir="trader/india", us_base_dir="trader/us", root_trader_dir="trader")
    except Exception as exc:
        safe_dsn = redact_dsn(raw_db_url) if raw_db_url else "sqlite"
        safe_err = sanitize_db_error(exc, dsn=raw_db_url)
        print("trader.web: database startup check failed (%s): %s" % (safe_dsn, safe_err), file=sys.stderr)
        return 1

    service = DualMarketService(store=store)
    service.recover_stale_tickets()
    if args.notify_startup or os.environ.get("NOTIFY_STARTUP", "").strip().lower() in ("1", "true", "yes"):
        try:
            service.send_startup_notice()
        except Exception:
            pass
    auth = WebAuthConfig(allow_open_local=args.allow_open_local)
    httpd = create_http_server(service, auth, host=args.host, port=args.port)
    print(
        "Dual-Market Paper Trader listening on http://%s:%d (storage=%s, paper=True, live_enabled=False)"
        % (args.host, args.port, store.backend_name if store else "local_json"),
        flush=True,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
